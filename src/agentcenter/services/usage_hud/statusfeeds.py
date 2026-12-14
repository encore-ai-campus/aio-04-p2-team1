"""StatusFeeds 포팅 (phosphor-hud ServiceStatus.swift + StatusMonitor.swift).

6개 공개 상태 피드를 서버가 5분 주기로 폴링해 usage_service_health에
저장한다. 피드는 전역 캐시(org 무관) — 매칭은 조회 시 프로바이더별
StatusRef로 계산한다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from .catalog import StatusRef, spec_for

logger = logging.getLogger("agentcenter.usage_hud.statusfeeds")

POLL_INTERVAL_SECONDS = 300
_FETCH_TIMEOUT = 15.0

FEED_URLS: dict[str, str] = {
    "anthropic": "https://status.claude.com/api/v2/summary.json",
    "openai": "https://status.openai.com/api/v2/summary.json",
    "github": "https://www.githubstatus.com/api/v2/summary.json",
    "xai": "https://status.x.ai/api/compat/summary.json",
    "googleCloud": "https://status.cloud.google.com/incidents.json",
}

FEED_PAGES: dict[str, str] = {
    "anthropic": "https://status.claude.com",
    "openai": "https://status.openai.com",
    "github": "https://www.githubstatus.com",
    "xai": "https://status.x.ai",
    "googleCloud": "https://status.cloud.google.com",
}

# HealthLevel raw 순서 — operational < maintenance < degraded <
# partialOutage < majorOutage (Swift Comparable 포팅).
_LEVEL_ORDER = {
    "operational": 0,
    "maintenance": 1,
    "degraded": 2,
    "partialOutage": 3,
    "majorOutage": 4,
}
_LEVEL_LABEL = {
    "operational": "Operational",
    "maintenance": "Maintenance",
    "degraded": "Degraded",
    "partialOutage": "Partial outage",
    "majorOutage": "Major outage",
}


def _level_from_statuspage(status: str) -> str:
    s = (status or "").lower()
    if s in ("degraded_performance", "minor"):
        return "degraded"
    if s == "partial_outage":
        return "partialOutage"
    if s in ("major_outage", "major", "critical"):
        return "majorOutage"
    if s in ("under_maintenance", "maintenance"):
        return "maintenance"
    return "operational"


@dataclass
class Incident:
    name: str
    level: str
    components: list[str] = field(default_factory=list)


@dataclass
class FeedStatus:
    """한 피드의 정규화 결과 — components{이름: level}, incidents[]."""

    components: dict[str, str] = field(default_factory=dict)
    incidents: list[Incident] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "components": dict(self.components),
            "incidents": [
                {"name": i.name, "level": i.level, "components": list(i.components)}
                for i in self.incidents
            ],
        }

    @classmethod
    def from_dict(cls, d: Any) -> FeedStatus:
        if not isinstance(d, dict):
            return cls()
        comps = d.get("components")
        incs = d.get("incidents")
        return cls(
            components={str(k): str(v) for k, v in comps.items()}
            if isinstance(comps, dict)
            else {},
            incidents=[
                Incident(
                    name=str(i.get("name") or "Incident"),
                    level=str(i.get("level") or "degraded"),
                    components=[str(c) for c in i.get("components") or []],
                )
                for i in incs
                if isinstance(i, dict)
            ]
            if isinstance(incs, list)
            else [],
        )


def parse_statuspage(data: bytes) -> FeedStatus:
    """Atlassian Statuspage summary.json (및 호환 피드) 파싱."""
    root = json.loads(data)
    if not isinstance(root, dict):
        raise ValueError("statuspage root must be an object")
    comps: dict[str, str] = {}
    for c in root.get("components") or []:
        if isinstance(c, dict) and isinstance(c.get("name"), str):
            comps[c["name"]] = _level_from_statuspage(str(c.get("status") or ""))
    incidents: list[Incident] = []
    for i in root.get("incidents") or []:
        if not isinstance(i, dict):
            continue
        st = str(i.get("status") or "")
        if st in ("resolved", "postmortem"):
            continue
        names = [
            str(c.get("name"))
            for c in i.get("components") or []
            if isinstance(c, dict) and isinstance(c.get("name"), str)
        ]
        level = _level_from_statuspage(str(i.get("impact") or "minor"))
        if level == "operational":
            level = "degraded"
        incidents.append(
            Incident(
                name=str(i.get("name") or "Incident"),
                level=level,
                components=names,
            )
        )
    return FeedStatus(components=comps, incidents=incidents)


def parse_google_cloud(data: bytes) -> FeedStatus:
    """Google Cloud incidents.json — end가 없는(미해결) 인시던트만."""
    arr = json.loads(data)
    if not isinstance(arr, list):
        raise ValueError("google cloud incidents root must be an array")
    incidents: list[Incident] = []
    for i in arr:
        if not isinstance(i, dict):
            continue
        end = i.get("end")
        if isinstance(end, str) and end:
            continue
        products = [
            str(p.get("title"))
            for p in i.get("affected_products") or []
            if isinstance(p, dict) and isinstance(p.get("title"), str)
        ]
        sev = str(i.get("severity") or "").lower()
        if sev == "high":
            level = "majorOutage"
        elif sev == "medium":
            level = "partialOutage"
        else:
            level = "degraded"
        desc = i.get("external_desc")
        name = str(desc).split("\n", 1)[0] if isinstance(desc, str) and desc else "Incident"
        incidents.append(Incident(name=name, level=level, components=products))
    return FeedStatus(components={}, incidents=incidents)


def parse_feed(feed: str, data: bytes) -> FeedStatus:
    if feed == "googleCloud":
        return parse_google_cloud(data)
    return parse_statuspage(data)


@dataclass(frozen=True)
class ProviderHealth:
    level: str
    summary: str
    page_url: str

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "summary": self.summary, "page_url": self.page_url}


def _contains(name: str, needles: tuple[str, ...]) -> bool:
    low = name.lower()
    return any(n.lower() in low for n in needles)


def health_for(ref: StatusRef, feed: FeedStatus) -> ProviderHealth | None:
    """StatusFeeds.health 포팅 — ref가 보는 컴포넌트/인시던트의 최악 상태.
    전부 정상(operational)이면 None."""
    worst = "operational"
    notes: list[str] = []

    def bump(level: str) -> None:
        nonlocal worst
        if _LEVEL_ORDER.get(level, 0) > _LEVEL_ORDER.get(worst, 0):
            worst = level

    for name, level in feed.components.items():
        if _contains(name, ref.components) and _LEVEL_ORDER.get(level, 0) > 0:
            bump(level)
            notes.append(f"{name}: {_LEVEL_LABEL.get(level, level)}")
    for inc in feed.incidents:
        hit = any(_contains(c, ref.components) for c in inc.components) or _contains(
            inc.name, ref.incident_keywords
        )
        if hit:
            bump(inc.level)
            notes.append(inc.name)
    if worst == "operational":
        return None
    return ProviderHealth(
        level=worst,
        summary=" · ".join(notes[:3]),
        page_url=FEED_PAGES.get(ref.feed, ""),
    )


def _fetch_feed(feed: str, fetch: Any) -> FeedStatus | None:
    """fetch(url, timeout) -> bytes 주입 가능. 실패 시 None."""
    try:
        data = fetch(FEED_URLS[feed], _FETCH_TIMEOUT)
        return parse_feed(feed, data)
    except Exception as e:
        logger.info("status feed %s fetch/parse failed: %s", feed, e)
        return None


def _default_fetch(url: str, timeout: float) -> bytes:
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.content


def poll_all(store: Any, *, fetch: Any = None) -> dict[str, int]:
    """6개 피드를 순차 폴링해 usage_service_health에 upsert.

    반환: {feed: 1|0} 성공 여부. 실패 피드는 error만 기록하고
    마지막 정상 feed_status_json은 유지한다."""
    fetch = fetch or _default_fetch
    results: dict[str, int] = {}
    for feed, url in FEED_URLS.items():
        status: FeedStatus | None = None
        error = ""
        try:
            data = fetch(url, _FETCH_TIMEOUT)
            status = parse_feed(feed, data)
        except Exception as e:
            error = str(e)[:256]
            logger.info("status feed %s failed: %s", feed, e)
        if status is not None:
            store.upsert_service_health(feed, status.to_dict(), error="")
            results[feed] = 1
        else:
            # 실패 시 마지막 정상 feed_status는 유지하고 error만 갱신한다 —
            # 기존 행의 JSON을 그대로 다시 써서 덮어쓰지 않는다.
            prev = store.get_service_health(feed) or {}
            store.upsert_service_health(feed, prev.get("feed_status_json") or {}, error=error)
            results[feed] = 0
    return results


def feed_status(store: Any, feed: str) -> FeedStatus | None:
    row = store.get_service_health(feed)
    if not row:
        return None
    raw = row.get("feed_status_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return None
    return FeedStatus.from_dict(data)


def health_for_provider(store: Any, provider_id: str) -> ProviderHealth | None:
    """프로바이더 instance의 StatusRef로 캐시된 피드에서 health 계산."""
    spec = spec_for(provider_id)
    if spec is None or spec.status is None:
        return None
    feed = feed_status(store, spec.status.feed)
    if feed is None:
        return None
    return health_for(spec.status, feed)
