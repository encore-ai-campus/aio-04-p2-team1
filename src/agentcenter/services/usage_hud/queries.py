"""usage_hud 조회 프리미티브 — 계정/머신/토큰/쿼터/가격 집계 쿼리."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from . import catalog as cat
from .accounts import screen_merge
from .formatting import now_utc, today
from .models import AccountInfo, TokenUsage, UsageWindow, _dt, _loads, _num
from .ordering import ProviderFamilies
from .pricing import load_price_table

_FORECAST_SAMPLE_HOURS = 8  # lookback 최대 6h + 여유
_LAST_KNOWN_WINDOW_SECONDS = 600
_SPARK_DAYS = 14


def machine_names(store: Any, organization_id: str, machine_ids: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for mid in machine_ids:
        if not mid:
            continue
        m = store.get_machine(mid)
        if m is not None and str(m.get("organization_id") or "") == organization_id:
            out[mid] = str(m.get("name") or mid)
        else:
            out[mid] = mid
    return out


def accounts_by_instance(
    store: Any, organization_id: str
) -> dict[str, tuple[str, AccountInfo]]:
    """org 전체 accounts — instance별 최신 행 + screen merge."""
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    for row in store.list_usage_accounts(organization_id):
        inst = str(row.get("provider_instance") or "")
        if cat.is_retired(inst):
            continue
        cur = latest.get(inst)
        if cur is None or str(row.get("updated_at") or "") >= str(cur[1].get("updated_at") or ""):
            latest[inst] = (str(row.get("connector_id") or ""), row)
    out: dict[str, tuple[str, AccountInfo]] = {}
    screens_by_conn: dict[str, dict[str, Any]] = {}
    for inst, (cid, row) in latest.items():
        info = AccountInfo.from_dict(_loads(row.get("account_json"), {}))
        if info is None:
            continue
        if cid not in screens_by_conn:
            screens_by_conn[cid] = {
                str(r.get("provider_id") or ""): _loads(r.get("reading_json"), {})
                for r in store.list_usage_billing_screens(organization_id, connector_id=cid)
            }
        screens = screens_by_conn[cid]
        reading = screens.get(inst) or screens.get(cat.base_id(inst))
        screen_merge(info, reading)
        out[inst] = (cid, info)
    return out


def merged_accounts_for_connector(
    store: Any, organization_id: str, connector_id: str
) -> list[tuple[str, AccountInfo]]:
    """connector의 accounts + billing_screens 병합 결과."""
    out: list[tuple[str, AccountInfo]] = []
    screens = {
        str(r.get("provider_id") or ""): _loads(r.get("reading_json"), {})
        for r in store.list_usage_billing_screens(organization_id, connector_id=connector_id)
    }
    for row in store.list_usage_accounts(organization_id, connector_id=connector_id):
        info = AccountInfo.from_dict(_loads(row.get("account_json"), {}))
        if info is None:
            continue
        instance = str(row.get("provider_instance") or "")
        if cat.is_retired(instance):
            continue
        reading = screens.get(instance) or screens.get(cat.base_id(instance))
        screen_merge(info, reading)
        out.append((instance, info))
    return out


def token_week(
    store: Any, organization_id: str, connector_id: str, source: str
) -> tuple[int, float, int]:
    """최근 7일 (tokens, cost_usd, unpriced_tokens) — attachLogSpend용."""
    since = (now_utc() - timedelta(days=6)).isoformat()[:10]
    rows = store.list_token_daily(
        organization_id, since_day=since, connector_id=connector_id, limit=20000
    )
    table = load_price_table(store)
    tokens = 0
    cost = 0.0
    unpriced = 0
    for r in rows:
        if str(r.get("source") or "") != source:
            continue
        u = TokenUsage(
            input=int(r.get("input_tokens") or 0),
            output=int(r.get("output_tokens") or 0),
            cache_read=int(r.get("cache_read_tokens") or 0),
            cache_write=int(r.get("cache_write_tokens") or 0),
            logged_cost=_num(r.get("logged_cost")),
        )
        tokens += u.total
        c = table.cost(u, str(r.get("model") or ""))
        if c is None:
            unpriced += u.total
        else:
            cost += c
    return tokens, cost, unpriced


def log_source_key(instance: str) -> str | None:
    base = cat.base_id(instance)
    if base in ("claude", "codex", "gemini"):
        return base
    return None


def daily_cost_series(
    store: Any, organization_id: str, connector_id: str, source: str, *, cost: bool
) -> list[float]:
    """최근 7일 일별 시리즈(오래된→최신, 0 포함) — attachLogSpend sparkline."""
    since = (now_utc() - timedelta(days=6)).strftime("%Y-%m-%d")
    rows = store.list_token_daily(
        organization_id, since_day=since, connector_id=connector_id, limit=20000
    )
    table = load_price_table(store)
    by_day: dict[str, float] = {}
    for r in rows:
        if str(r.get("source") or "") != source:
            continue
        day = str(r.get("day") or "")
        u = TokenUsage(
            input=int(r.get("input_tokens") or 0),
            output=int(r.get("output_tokens") or 0),
            cache_read=int(r.get("cache_read_tokens") or 0),
            cache_write=int(r.get("cache_write_tokens") or 0),
            logged_cost=_num(r.get("logged_cost")),
        )
        if cost:
            c = table.cost(u, str(r.get("model") or ""))
            if c is not None:
                by_day[day] = by_day.get(day, 0.0) + c
        else:
            by_day[day] = by_day.get(day, 0.0) + u.total
    return [
        by_day.get((now_utc() - timedelta(days=i)).strftime("%Y-%m-%d"), 0.0)
        for i in range(6, -1, -1)
    ]


def last_known_windows(
    store: Any, organization_id: str, connector_id: str, instance: str
) -> tuple[list[UsageWindow], datetime | None]:
    """History.lastKnown 포팅 — 최신 샘플 기준 10분 이내 윈도우들."""
    since = (now_utc() - timedelta(hours=_FORECAST_SAMPLE_HOURS)).isoformat()
    rows = store.list_quota_samples(
        organization_id,
        provider_instance=instance,
        connector_id=connector_id,
        since=since,
        limit=2000,
    )
    if not rows:
        return [], None
    by_window: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_window.setdefault(str(r.get("window_label") or ""), []).append(r)
    newest = max(
        (_dt(r.get("sampled_at")) for rs in by_window.values() for r in rs),
        key=lambda d: d.timestamp() if d else 0,
        default=None,
    )
    if newest is None:
        return [], None
    newest_ts = newest.timestamp()
    windows: list[UsageWindow] = []
    for label, rs in by_window.items():
        latest = max(rs, key=lambda r: str(r.get("sampled_at") or ""))
        ts = _dt(latest.get("sampled_at"))
        if ts is None or newest_ts - ts.timestamp() >= _LAST_KNOWN_WINDOW_SECONDS:
            continue
        used = float(latest.get("used_percent") or 0.0)
        resets = _dt(latest.get("resets_at"))
        wsec = latest.get("window_seconds")
        if not isinstance(wsec, (int, float)):
            wsec = (
                18000.0
                if label.startswith("5H")
                else (604800.0 if label.startswith("7D") else None)
            )
        windows.append(
            UsageWindow(
                label=label,
                used_percent=used,
                resets_at=resets,
                window_seconds=float(wsec) if wsec is not None else None,
                active_session=not (label.startswith("5H") and used == 0 and resets is None),
            )
        )
    windows.sort(key=lambda w: (len(w.label), w.label))
    return windows, newest


def token_week_day(
    store: Any, organization_id: str, connector_id: str, source: str
) -> tuple[int, float, int]:
    """오늘(KST/UTC) 토큰·비용 — claudeFallback TODAY 미터용."""
    today_key = today()
    rows = store.list_token_daily(
        organization_id, since_day=today_key, connector_id=connector_id, limit=5000
    )
    table = load_price_table(store)
    tokens = 0
    cost = 0.0
    unpriced = 0
    for r in rows:
        if str(r.get("source") or "") != source or str(r.get("day") or "") != today_key:
            continue
        u = TokenUsage(
            input=int(r.get("input_tokens") or 0),
            output=int(r.get("output_tokens") or 0),
            cache_read=int(r.get("cache_read_tokens") or 0),
            cache_write=int(r.get("cache_write_tokens") or 0),
            logged_cost=_num(r.get("logged_cost")),
        )
        tokens += u.total
        c = table.cost(u, str(r.get("model") or ""))
        if c is None:
            unpriced += u.total
        else:
            cost += c
    return tokens, cost, unpriced


def provider_sample_rows(
    store: Any, organization_id: str, connector_id: str, instance: str
) -> list[dict[str, Any]]:
    """프로바이더의 14일 샘플 — forecast(8h)와 sparkline(14d)이 같은
    행 집합을 공유하도록 프로바이더당 1회만 조회한다."""
    since = (now_utc() - timedelta(days=_SPARK_DAYS)).isoformat()
    return store.list_quota_samples(
        organization_id,
        provider_instance=instance,
        connector_id=connector_id,
        since=since,
        limit=20000,
    )


def priced_ids(
    providers: list[dict[str, Any]],
    accounts: dict[str, tuple[str, AccountInfo]],
) -> list[str]:
    """Store.pricedIDs 포팅 — 월 구독 합계 대상 instance 목록."""
    out: list[str] = []
    for p in providers:
        inst = str(p.get("instance") or "")
        acc = accounts.get(inst)
        if acc is None:
            continue
        base = cat.base_id(inst)
        fam = ProviderFamilies.family(inst)
        if fam is not None and base != fam.billing_provider:
            continue
        spec = cat.spec_for(base)
        if spec is None:
            out.append(inst)
            continue
        if cat.BILLING_SCREEN in spec.sources and (
            base in cat.NATIVE_PROVIDERS or bool(acc[1].from_screen)
        ):
            out.append(inst)
    return out


def monthly_sums(
    priced: list[str], accounts: dict[str, tuple[str, AccountInfo]]
) -> dict[str, float]:
    sums: dict[str, float] = {}
    for inst in priced:
        acc = accounts.get(inst)
        if acc is None or acc[1].monthly_price is None:
            continue
        cur = (acc[1].currency or "USD").upper()
        sums[cur] = sums.get(cur, 0.0) + acc[1].monthly_price
    return sums


def monthly_sums_for_org(store: Any, organization_id: str) -> dict[str, float]:
    """pricedIDs 로직으로 월 구독 합계 — accounts 뷰와 devstats ROI 공용."""
    accounts = accounts_by_instance(store, organization_id)
    # pricedIDs는 "providers on screen" 기준 — 스냅샷이 있는 instance만.
    rows = [
        r
        for r in store.list_usage_snapshots(organization_id)
        if not cat.is_retired(str(r.get("provider_instance") or ""))
    ]
    # prefs는 user 스코프 — 합계는 org 공통 값이라 hidden 미적용(전원 합계).
    providers = [
        {
            "instance": str(r.get("provider_instance") or ""),
            "state": str(r.get("state") or ""),
        }
        for r in rows
    ]
    priced = priced_ids(providers, accounts)
    return monthly_sums(priced, accounts)
