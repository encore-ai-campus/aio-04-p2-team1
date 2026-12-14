"""usage_hud 목록 뷰 — accounts/devstats/alerts/status/events-export 조립."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import alerts as alerts_mod
from . import catalog as cat
from . import devstats as devstats_mod
from . import events_export as events_mod
from .accounts import account_to_api
from .constants import ACTIVITY_KIND
from .formatting import day_key, money, now_utc
from .models import DevCounts, _loads
from .pricing import load_price_table
from .queries import accounts_by_instance, monthly_sums_for_org
from .statusfeeds import health_for_provider


def build_accounts_view(store: Any, *, organization_id: str) -> dict[str, Any]:
    """GET /usage/hud/accounts — 계정 정보 + 월 합계."""
    accounts = accounts_by_instance(store, organization_id)
    out: dict[str, Any] = {}
    for inst, (_cid, info) in accounts.items():
        out[inst] = account_to_api(info)
    return {
        "accounts": out,
        "monthly_sums": monthly_sums_for_org(store, organization_id),
    }


def build_devstats_view(
    store: Any,
    *,
    organization_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """GET /usage/hud/devstats — 최신 머신의 DevCounts + Efficiency/ROI.

    다중 머신이면 fetched_at 최신 1대를 대표로 쓴다(계약이 단일 객체)."""
    now = now or now_utc()
    rows = store.list_usage_devstats(organization_id)
    if not rows:
        return {"devstats": None, "problem": None}
    row = max(rows, key=lambda r: str(r.get("fetched_at") or ""))
    problem = str(row.get("problem") or "") or None
    counts = DevCounts.from_dict(_loads(row.get("devstats_json"), {}))
    if counts is None:
        return {"devstats": None, "problem": problem}
    connector_id = str(row.get("connector_id") or "")

    # Efficiency — 해당 connector의 token_daily + org 월 합계 + fx.
    monthly_sums = monthly_sums_for_org(store, organization_id)
    token_rows = store.list_token_daily(organization_id, connector_id=connector_id, limit=50000)
    table = load_price_table(store)
    eff = devstats_mod.efficiency(
        counts,
        token_rows=token_rows,
        price_table=table,
        monthly_sums=monthly_sums,
        fx=_loads(row.get("fx_json"), {}),
        today=day_key(now),
    )
    placement = devstats_mod.PRBenchmark.place(counts.prs_per_week)

    return {
        "devstats": {
            "login": counts.login,
            "merged_today": counts.merged_today,
            "merged_7": counts.merged_7,
            "merged_30": counts.merged_30,
            "opened_today": counts.opened_today,
            "opened_7": counts.opened_7,
            "opened_30": counts.opened_30,
            "commits_today": counts.commits_today,
            "commits_7": counts.commits_7,
            "commits_30": counts.commits_30,
            "local_commits_7": counts.local_commits_7,
            "local_commits_30": counts.local_commits_30,
            "local_repos": counts.local_repos,
            "prs_per_week": counts.prs_per_week,
            "placement": placement,
            "efficiency": eff,
        },
        "problem": problem,
    }


def build_alerts_view(store: Any, *, organization_id: str, limit: int = 50) -> dict[str, Any]:
    """GET /usage/hud/alerts — 알림 + 활동 로그(combat log)."""
    limit = max(1, min(int(limit or 50), 500))
    # activity 행도 같은 테이블 — 최근 500행을 가져와 두 종류로 분리한다.
    rows = store.list_usage_alerts(organization_id, limit=500)
    alerts: list[dict[str, Any]] = []
    activity: list[dict[str, Any]] = []
    for r in rows:
        kind = str(r.get("kind") or "")
        fired = r.get("fired_at")
        if kind == ACTIVITY_KIND:
            activity.append(
                {
                    "kind": str(r.get("body") or "info"),
                    "text": str(r.get("title") or ""),
                    "at": fired,
                }
            )
        else:
            provider_instance = str(r.get("provider_instance") or "")
            if cat.is_retired(provider_instance):
                continue
            alerts.append(
                {
                    "id": str(r.get("id") or ""),
                    "kind": alerts_mod.api_kind(kind),
                    "provider": provider_instance or None,
                    "window": str(r.get("window_label") or "") or None,
                    "title": str(r.get("title") or ""),
                    "body": str(r.get("body") or ""),
                    "fired_at": fired,
                }
            )
        if len(alerts) >= limit:
            break
    activity.sort(key=lambda a: str(a.get("at") or ""))
    return {"alerts": alerts[:limit], "activity": activity[-50:]}


def build_status_view(store: Any, *, organization_id: str) -> dict[str, Any]:
    """GET /usage/hud/status — 프로바이더별 health + 피드 checked_at."""
    rows = store.list_usage_snapshots(organization_id)
    providers: dict[str, Any] = {}
    seen: set[str] = set()
    for r in rows:
        inst = str(r.get("provider_instance") or "")
        if not inst or inst in seen or cat.is_retired(inst):
            continue
        seen.add(inst)
        h = health_for_provider(store, inst)
        if h is not None:
            providers[inst] = h.to_dict()
    feeds: dict[str, Any] = {}
    for r in store.list_service_health():
        feeds[str(r.get("feed") or "")] = {
            "checked_at": r.get("fetched_at"),
            "error": str(r.get("error") or "") or None,
        }
    return {"providers": providers, "feeds": feeds}


def build_events_export(
    store: Any,
    *,
    organization_id: str,
    provider_name: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """GET /usage/hud/events-export — EventsExport JSON 문서."""
    name_fn = provider_name or (lambda i: cat.provider_info(i).name)
    accounts = accounts_by_instance(store, organization_id)
    inputs = []
    for inst, (_cid, info) in accounts.items():
        credits = [
            events_mod.ExportCredit(title=c.title, amount=c.amount or None, expires=c.expires)
            for c in info.credits
            if c.expires is not None
        ]
        if info.next_bill is None and not credits:
            continue
        inputs.append(
            events_mod.ExportInput(
                provider=inst,
                provider_name=name_fn(inst),
                next_bill=info.next_bill,
                price=money(info.monthly_price, info.currency)
                if info.monthly_price is not None
                else None,
                credits=credits,
                source=info.screen_source or info.source,
                checked_at=info.screen_checked_at,
            )
        )
    return events_mod.build_events_export(inputs, now=now)
