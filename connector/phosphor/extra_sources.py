"""추가 프로바이더 소스 9종 — phosphor-hud ExtraSources.swift 포팅
(spec 011 T036).

네이티브 소스(claude/codex/…)가 아닌 카탈로그 프로바이더의 숫자를 읽는다.
공개 사용량 API가 없는 프로바이더는 정직하게 idle/unavailable로 보고하고
billing-screens.json 판독분을 안내한다. 모든 fetch는 동기식 — collector의
전용 스레드에서 실행된다.
"""

from __future__ import annotations

import logging
import os
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connector.phosphor import _core as core

logger = logging.getLogger("agentcenter.phosphor.extra_sources")

GetJson = Callable[..., dict[str, Any]]


# ---------------------------------------------------------------------------
# 소스 계약 — UsageSource.fetch() → list[ProviderSnapshot]
# ---------------------------------------------------------------------------


@dataclass
class ExtraSource:
    """spec 1개의 추가 소스 — fetch()가 스냅샷 목록을 반환."""

    spec: Any
    evidence: str | None = None
    logs: Any = None
    http_get: GetJson | None = None
    shell_run: Callable[..., str] | None = None
    shell_which: Callable[..., str | None] | None = None
    env: dict[str, str] | None = None

    def _info(self) -> Any:
        return core.provider_info(self.spec.id)

    def _get(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 15.0
    ) -> dict[str, Any]:
        fn = self.http_get or core.http_json_get
        return fn(url, headers=headers, timeout=timeout)

    def _run(self, path: str, args: list[str], *, timeout: float = 20.0) -> str:
        fn = self.shell_run or core.shell_run
        return fn(path, args, timeout=timeout)

    def _which(self, name: str, extra: list[str] | None = None) -> str | None:
        fn = self.shell_which or core.shell_which
        return fn(name, list(extra or []))

    def _env(self) -> dict[str, str]:
        return self.env if self.env is not None else dict(os.environ)

    def fetch(self) -> list[Any]:
        sid = self.spec.id
        if sid == "lmstudio":
            return _lmstudio(self)
        if sid == "openrouter":
            return _openrouter(self)
        if sid == "openai-api":
            return _openai_cost(self)
        if sid == "anthropic-api":
            return _anthropic_cost(self)
        if sid == "gemini-api":
            return _gemini_api(self)
        if sid == "vertex":
            return _vertex(self)
        if core.has_source(self.spec, "localLogs"):
            return _logusage(self)
        return _installed(self)


def source_for(
    spec: Any, evidence: str | None = None, logs: Any = None, **deps: Any
) -> ExtraSource:
    """ExtraSources.source(for:) — spec/evidence/logs로 소스 생성."""
    return ExtraSource(spec=spec, evidence=evidence, logs=logs, **deps)


def fetch_extra(spec: Any, evidence: str | None = None, logs: Any = None, **deps: Any) -> list[Any]:
    """한 프로바이더의 추가 소스 스냅샷 — 편의 함수."""
    return source_for(spec, evidence, logs, **deps).fetch()


# ---------------------------------------------------------------------------
# 개별 소스
# ---------------------------------------------------------------------------


def _installed(self: ExtraSource) -> list[Any]:
    """InstalledSource — 사용량 API 없음: 설치 여부 + billing-screen 안내."""
    spec = self.spec
    ev = self.evidence
    if ev == "billing-screens.json":
        msg = "No usage API · plan/price from its billing screen (hover)"
        state = ("idle", msg, None)
    elif ev:
        msg = f"Installed ({ev}) · no usage API — hover for billing screen"
        state = ("idle", msg, None)
    elif spec.screen_only:
        url = spec.billing_url or "its settings page"
        msg = f"Web only · read {url} into billing-screens.json"
        state = ("idle", msg, None)
    else:
        msg = "Turned on · not found on this Mac"
        state = ("unavailable", msg, None)
    return [
        core.ProviderSnapshot(
            info=self._info(),
            state=state[0],
            state_message=state[1],
            plan=state[2],
            updated_at=datetime.now().astimezone(),
        )
    ]


def _logusage(self: ExtraSource) -> list[Any]:
    """LogUsageSource — gemini/cline/roo의 로컬 로그 토큰(TODAY/7D/7D EST)."""
    info = self._info()
    logs = self.logs or {}
    week = _summary_get(logs, "week", self.spec.id)
    tokens = _summary_value(week, "tokens") or 0
    if tokens <= 0:
        scanned = logs.get("scanned_at") if isinstance(logs, dict) else None
        why = (
            "Scanning local logs…"
            if scanned is None
            else "Installed · no token usage in its logs (35 days)"
        )
        if self.evidence is None:
            return [
                core.ProviderSnapshot(
                    info=info,
                    state="unavailable",
                    state_message=why,
                    updated_at=datetime.now().astimezone(),
                )
            ]
        return [
            core.ProviderSnapshot(
                info=info, state="idle", state_message=why, updated_at=datetime.now().astimezone()
            )
        ]
    today = _summary_value(_summary_get(logs, "today", self.spec.id), "tokens") or 0
    cost = _summary_value(week, "cost") or 0.0
    UW = core.UsageWindow
    windows = [
        UW.meter_window("TODAY", float(today), "tokens"),
        UW.meter_window("7D", float(tokens), "tokens"),
    ]
    if cost > 0:
        windows.append(UW.meter_window("7D EST", cost, "usd"))
    return core.single(info, lambda: (windows, "local logs"))


def _summary_get(logs: Any, period: str, source: str) -> Any:
    if isinstance(logs, dict):
        bucket = logs.get(period)
        if isinstance(bucket, dict):
            return bucket.get(source)
    return None


def _summary_value(summary: Any, key: str) -> float | None:
    """Summary(dict|object)에서 숫자 필드 — 없으면 None."""
    if summary is None:
        return None
    if isinstance(summary, dict):
        return core.num(summary.get(key))
    return core.num(getattr(summary, key, None))


# -- Google ------------------------------------------------------------------


def _gemini_api(self: ExtraSource) -> list[Any]:
    """GeminiAPISource — GEMINI_API_KEY로 models 목록 확인(키 유효성만)."""

    def body() -> tuple[list[Any], str | None]:
        key = core.api_key(self.spec)
        if not key:
            raise core.ProviderError.not_configured(core.how_to(self.spec))
        obj = self._get(
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
            headers={"x-goog-api-key": key},
        )
        models = obj.get("models")
        n = len(models) if isinstance(models, list) else 0
        raise core.ProviderError.idle(
            f"Key works ({n} models) · Google reports usage only in AI Studio "
            "(aistudio.google.com/usage)"
        )

    return core.single(self._info(), body)


def _vertex(self: ExtraSource) -> list[Any]:
    """VertexSource — gcloud 프로젝트 확인(지출은 BigQuery export뿐)."""

    def body() -> tuple[list[Any], str | None]:
        bin_path = self._which(
            "gcloud",
            [
                "/opt/homebrew/share/google-cloud-sdk/bin/gcloud",
                str(Path.home() / "google-cloud-sdk/bin/gcloud"),
            ],
        )
        if not bin_path:
            raise core.ProviderError.not_configured("gcloud not installed")
        try:
            project = self._run(bin_path, ["config", "get-value", "project"], timeout=15)
        except core.ProviderError:
            raise core.ProviderError.idle(
                "gcloud found but not working (reinstall the Cloud SDK)"
            ) from None
        except Exception:
            raise core.ProviderError.idle(
                "gcloud found but not working (reinstall the Cloud SDK)"
            ) from None
        if not project or project == "(unset)":
            raise core.ProviderError.idle("gcloud works · no project set")
        raise core.ProviderError.idle(
            "gcloud project set · Vertex spend is only in Cloud Billing (BigQuery export)"
        )

    return core.single(self._info(), body)


# -- Local model servers ------------------------------------------------------


def _lmstudio(self: ExtraSource) -> list[Any]:
    """LMStudioSource — 127.0.0.1:1234/v1/models."""

    def body() -> tuple[list[Any], str | None]:
        try:
            obj = self._get("http://127.0.0.1:1234/v1/models")
        except Exception:
            raise core.ProviderError.idle("Installed · server not running") from None
        data = obj.get("data")
        n = len(data) if isinstance(data, list) else 0
        return [core.UsageWindow.meter_window("MODELS", float(n), "available")], "Local · free"

    return core.single(self._info(), body)


def _model_names(rows: Any) -> list[str]:
    out: list[str] = []
    items = rows if isinstance(rows, list) else []
    for row in items:
        if not isinstance(row, dict):
            continue
        raw = row.get("name") or row.get("model")
        if isinstance(raw, str) and raw:
            out.append(raw)
    return out


def _unique(names: list[str]) -> list[str]:
    return list(dict.fromkeys(names))


# -- API keys -----------------------------------------------------------------


def _month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now().astimezone()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _openrouter(self: ExtraSource) -> list[Any]:
    """OpenRouterSource — /api/v1/credits + /key → CREDIT/KEY + 1D/30D."""

    def body() -> tuple[list[Any], str | None]:
        key = core.api_key(self.spec)
        if not key:
            raise core.ProviderError.not_configured(core.how_to(self.spec))

        def get(path: str) -> dict[str, Any]:
            obj = self._get(
                f"https://openrouter.ai/api/v1/{path}", headers={"Authorization": f"Bearer {key}"}
            )
            data = obj.get("data")
            return data if isinstance(data, dict) else {}

        UW = core.UsageWindow
        windows: list[Any] = []
        try:
            c = get("credits")
            total = core.num(c.get("total_credits"))
            used = core.num(c.get("total_usage"))
            if total is not None and used is not None:
                windows.append(
                    UW.balance_window("CREDIT", left=total - used, total=total, unit="usd")
                )
        except core.ProviderError:
            pass
        k = get("key")
        limit = core.num(k.get("limit"))
        left = core.num(k.get("limit_remaining"))
        if limit is not None and limit > 0 and left is not None:
            windows.append(UW.balance_window("KEY", left=left, total=limit, unit="usd"))
        daily = core.num(k.get("usage_daily"))
        if daily is not None:
            windows.append(UW.meter_window("1D", daily, "usd"))
        monthly = core.num(k.get("usage_monthly"))
        if monthly is not None:
            windows.append(UW.meter_window("30D", monthly, "usd"))
        else:
            usage = core.num(k.get("usage"))
            if usage is not None:
                windows.append(UW.meter_window("ALL", usage, "usd"))
        if not windows:
            raise core.ProviderError.idle("Key works · nothing to report")
        plan = "Free tier" if k.get("is_free_tier") is True else "Pay as you go"
        return windows, plan

    return core.single(self._info(), body)


def _openai_cost(self: ExtraSource) -> list[Any]:
    """OpenAICostSource — /v1/organization/costs 월 누적(ADMIN 키)."""

    def body() -> tuple[list[Any], str | None]:
        key = core.api_key(self.spec)
        if not key:
            raise core.ProviderError.not_configured(core.how_to(self.spec))
        start = int(_month_start().timestamp())
        total = 0.0
        page: str | None = None
        pages = 0
        while True:
            qs = f"start_time={start}&bucket_width=1d&limit=31" + (
                f"&page={urllib.parse.quote(page)}" if page else ""
            )
            obj = self._get(
                f"https://api.openai.com/v1/organization/costs?{qs}",
                headers={"Authorization": f"Bearer {key}"},
            )
            rows = obj.get("data")
            for b in rows if isinstance(rows, list) else []:
                results = b.get("results") if isinstance(b, dict) else None
                for res in results if isinstance(results, list) else []:
                    if isinstance(res, dict):
                        amount = res.get("amount")
                        if isinstance(amount, dict):
                            total += core.num(amount.get("value")) or 0.0
            page = obj.get("next_page") if obj.get("has_more") is True else None
            page = page if isinstance(page, str) else None
            pages += 1
            if page is None or pages >= 5:
                break
        return [core.UsageWindow.meter_window("MONTH", total, "usd")], "API · this month"

    return core.single(self._info(), body)


def _anthropic_cost(self: ExtraSource) -> list[Any]:
    """AnthropicCostSource — /v1/organizations/cost_report(센트 문자열)."""

    def body() -> tuple[list[Any], str | None]:
        key = core.api_key(self.spec)
        if not key:
            raise core.ProviderError.not_configured(core.how_to(self.spec))
        start = _month_start().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cents = 0.0
        page: str | None = None
        pages = 0
        while True:
            qs = f"starting_at={urllib.parse.quote(start)}&limit=31"
            if page:
                qs += f"&page={urllib.parse.quote(page)}"
            obj = self._get(
                f"https://api.anthropic.com/v1/organizations/cost_report?{qs}",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            )
            rows = obj.get("data")
            for b in rows if isinstance(rows, list) else []:
                results = b.get("results") if isinstance(b, dict) else None
                for res in results if isinstance(results, list) else []:
                    if isinstance(res, dict):
                        cents += core.num(res.get("amount")) or 0.0
            page = obj.get("next_page") if obj.get("has_more") is True else None
            page = page if isinstance(page, str) else None
            pages += 1
            if page is None or pages >= 5:
                break
        return [core.UsageWindow.meter_window("MONTH", cents / 100, "usd")], "API · this month"

    return core.single(self._info(), body)
