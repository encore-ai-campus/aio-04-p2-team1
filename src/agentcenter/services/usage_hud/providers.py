"""usage_hud providers 뷰 — 스냅샷 decorate(forecast/sparkline/spend)와 조립."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from . import catalog as cat
from .forecast import ForecastSample, make_forecast
from .formatting import compact, iso, money, now_utc
from .models import (
    AccountInfo,
    ProviderSnapshot,
    ProviderState,
    UsageWindow,
    _dt,
)
from .ordering import ProviderFamilies, RowOrdering, SparklineSeries
from .prefs import get_prefs
from .queries import (
    _FORECAST_SAMPLE_HOURS,
    accounts_by_instance,
    daily_cost_series,
    last_known_windows,
    log_source_key,
    machine_names,
    monthly_sums,
    priced_ids,
    provider_sample_rows,
    token_week,
    token_week_day,
)
from .snapshots import effective_used, snapshot_obj
from .statusfeeds import health_for_provider

_CLAUDE_WAIT_PREFIXES = ("token-refresh-waiting", "토큰 갱신 대기")


def _is_waiting(message: str) -> bool:
    return any(message.startswith(p) for p in _CLAUDE_WAIT_PREFIXES)


def _claude_fallback(
    store: Any,
    organization_id: str,
    snap: ProviderSnapshot,
    connector_id: str,
    accounts: dict[str, tuple[str, AccountInfo]],
    *,
    now: datetime,
) -> ProviderSnapshot:
    """Store.claudeFallback 포팅 — 토큰 갱신 대기 시 마지막 라이브
    reading(cached 표시) + 로그 폴백(TODAY/7D TOK/7D EST)."""
    base = cat.base_id(snap.info.id)
    if base != "claude" or snap.state.kind != "idle" or not _is_waiting(snap.state.message):
        return snap
    plan = None
    acc = accounts.get(snap.info.id)
    if acc is not None:
        plan = acc[1].plan
    if plan is None:
        plan = snap.state.plan

    windows: list[UsageWindow] = []
    note: str | None = None
    known, at = last_known_windows(store, organization_id, connector_id, snap.info.id)
    if known:
        windows = known  # forecast는 이후 decorate에서 부여
        if at is not None:
            note = f"cached:{int(at.timestamp())}"

    if snap.info.id == "claude":
        week_tokens, week_cost, _unpriced = token_week(
            store, organization_id, connector_id, "claude"
        )
        if week_tokens > 0:
            today_tokens, _tc, _tu = token_week_day(store, organization_id, connector_id, "claude")
            windows.append(UsageWindow.meter("TODAY", float(today_tokens), "tokens"))
            if any(w.label == "7D" for w in windows):
                if week_cost > 0:
                    windows.append(UsageWindow.meter("7D EST", week_cost, "usd"))
            else:
                windows.append(UsageWindow.meter("7D TOK", float(week_tokens), "tokens"))
            note = note or "logs"
    if not windows:
        return snap
    out = ProviderSnapshot(
        info=snap.info,
        state=ProviderState.ok(windows, plan),
        updated_at=snap.updated_at,
        stale_note=note,
    )
    return out


def _attach_log_spend(
    store: Any,
    organization_id: str,
    snap: ProviderSnapshot,
    connector_id: str,
) -> ProviderSnapshot:
    """Store.attachLogSpend 포팅 — 7D EST(API 환산 $)/7D TOK 미터 행."""
    key = log_source_key(snap.info.id)
    if key is None:
        return snap
    week_tokens, week_cost, week_unpriced = token_week(
        store, organization_id, connector_id, key
    )
    if week_tokens <= 0:
        return snap

    def append_meters(windows: list[UsageWindow]) -> list[UsageWindow]:
        out = list(windows)
        labels = {w.label for w in out}
        if "7D EST" in labels or "7D API" in labels:
            return out
        if week_cost > 0:
            m = UsageWindow.meter("7D EST", week_cost, "usd")
            m.detail = "API-equivalent from local logs"
            m.sparkline = daily_cost_series(store, organization_id, connector_id, key, cost=True)
            out.append(m)
        elif "7D TOK" not in labels:
            m = UsageWindow.meter("7D TOK", float(week_tokens), "tokens")
            if week_unpriced > 0:
                m.detail = f"unpriced:{compact(week_unpriced)}"
            m.sparkline = daily_cost_series(store, organization_id, connector_id, key, cost=False)
            out.append(m)
        return out

    if snap.state.kind == "ok":
        windows = append_meters(snap.state.windows)
        return ProviderSnapshot(
            info=snap.info,
            state=ProviderState.ok(windows, snap.state.plan),
            updated_at=snap.updated_at,
            stale_note=snap.stale_note,
        )
    if snap.state.kind == "idle":
        windows = append_meters([])
        if not windows:
            return snap
        return ProviderSnapshot(
            info=snap.info,
            state=ProviderState.ok(windows, snap.state.plan),
            updated_at=snap.updated_at,
            stale_note=snap.state.message or snap.stale_note,
        )
    return snap


def _forecast_samples_from(
    rows: list[dict[str, Any]], label: str, now: datetime
) -> list[ForecastSample]:
    """공유 샘플 행 → 해당 라벨의 8h 이내 ForecastSample."""
    cutoff = (now - timedelta(hours=_FORECAST_SAMPLE_HOURS)).timestamp()
    out: list[ForecastSample] = []
    for r in rows:
        if str(r.get("window_label") or "") != label:
            continue
        t = _dt(r.get("sampled_at"))
        if t is None or t.timestamp() < cutoff:
            continue
        resets = _dt(r.get("resets_at"))
        out.append(
            ForecastSample(
                t=t.timestamp(),
                u=float(r.get("used_percent") or 0.0),
                r=resets.timestamp() if resets is not None else None,
            )
        )
    out.sort(key=lambda s: s.t)
    return out


def _sparkline_from(rows: list[dict[str, Any]], label: str) -> list[float]:
    """공유 샘플 행 → 라벨별 시간 버킷 최신값 → 28포인트 다운샘플."""
    buckets: dict[int, tuple[str, float]] = {}
    for r in rows:
        if str(r.get("window_label") or "") != label:
            continue
        t = _dt(r.get("sampled_at"))
        if t is None:
            continue
        hour = int(t.timestamp() // 3600)
        key = str(r.get("sampled_at") or "")
        cur = buckets.get(hour)
        if cur is None or key >= cur[0]:
            buckets[hour] = (key, float(r.get("used_percent") or 0.0))
    if not buckets:
        return []
    values = [v[1] for _k, v in sorted(buckets.items(), key=lambda kv: kv[0])]
    return SparklineSeries.downsample(values, 28)


def _decorate_windows(
    store: Any,
    organization_id: str,
    snap: ProviderSnapshot,
    connector_id: str,
    *,
    now: datetime,
) -> ProviderSnapshot:
    """History.annotate + decorate 포팅 — forecast/pace/is_weekly/
    amount_text/sparkline 부여."""
    if snap.state.kind != "ok":
        return snap
    sample_rows = provider_sample_rows(store, organization_id, connector_id, snap.info.id)
    out_windows: list[UsageWindow] = []
    for w in snap.state.windows:
        nw = UsageWindow(
            label=w.label,
            used_percent=effective_used(w),
            resets_at=w.resets_at,
            window_seconds=w.window_seconds,
            forecast=None,
            active_session=w.active_session,
            measure=w.measure,
            detail=w.detail,
            tags=list(w.tags),
            sparkline=list(w.sparkline),
        )
        if nw.gauged:
            samples = _forecast_samples_from(sample_rows, nw.label, now)
            nw.forecast = make_forecast(
                used_percent=nw.used_percent,
                resets_at=nw.resets_at,
                window_seconds=nw.window_seconds,
                active_session=nw.active_session,
                samples=samples,
                now=now,
            )
        if nw.is_weekly and not nw.sparkline:
            hist = _sparkline_from(sample_rows, nw.label)
            if hist:
                nw.sparkline = hist
            elif nw.gauged:
                nw.sparkline = [nw.used_percent]
        out_windows.append(nw)
    return ProviderSnapshot(
        info=snap.info,
        state=ProviderState.ok(out_windows, snap.state.plan),
        updated_at=snap.updated_at,
        stale_note=snap.stale_note,
    )


def _window_api(w: UsageWindow, *, now: datetime) -> dict[str, Any]:
    forecast = w.forecast
    fc = None
    if forecast is not None:
        fc = {
            "kind": forecast.kind,
            "hits_limit_at": iso(forecast.hits_limit_at),
            "rate_per_hour": forecast.rate_per_hour,
            "before_reset": forecast.before_reset,
            "at_reset": forecast.at_reset,
            "warns_before_reset": forecast.warns_before_reset,
        }
    pace = w.pace_percent(now)
    return {
        "label": w.label,
        "kind": w.measure.kind,
        "used_percent": effective_used(w) if w.gauged or w.measure.kind != "meter" else None,
        "resets_at": iso(w.resets_at),
        "window_seconds": w.window_seconds,
        "active_session": w.active_session,
        "detail": w.detail,
        "tags": list(w.tags),
        "forecast": fc,
        "pace_percent": pace,
        "is_weekly": w.is_weekly,
        "amount_text": w.amount_text,
        "sparkline": list(w.sparkline),
    }


def build_providers_view(
    store: Any,
    *,
    organization_id: str,
    user_id: str,
    machine_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """GET /usage/hud/providers — 스냅샷+forecast+sparkline+health+group+monthly."""
    now = now or now_utc()
    prefs = get_prefs(store, organization_id, user_id)
    rows = [
        r for r in store.list_usage_snapshots(organization_id)
        if not cat.is_retired(str(r.get("provider_instance") or ""))
    ]
    # tombstone 머신의 마지막 스냅샷은 이력으로만 남긴다 — 현재 HUD에
    # ghost 머신 카드로 다시 표시하지 않는다. hard delete 등으로 machine row가
    # 아예 없는 레거시 행은 기존 동작을 유지해 지우지 않는다.
    machine_cache: dict[str, dict[str, Any] | None] = {}
    live_rows: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row.get("machine_id") or "")
        if not mid:
            live_rows.append(row)
            continue
        if mid not in machine_cache:
            machine_cache[mid] = store.get_machine_including_retired(mid)
        machine = machine_cache[mid]
        if machine is not None and machine.get("retired_at"):
            continue
        live_rows.append(row)
    rows = live_rows
    if machine_id:
        rows = [r for r in rows if str(r.get("machine_id") or "") == machine_id]
    accounts = accounts_by_instance(store, organization_id)
    machine_names_map = machine_names(
        store, organization_id, {str(r.get("machine_id") or "") for r in rows}
    )

    # 같은 instance가 여러 connector(머신)에서 보고될 수 있다 —
    # connector_id는 instance가 아니라 행별로 보관해야 샘플·예측이
    # 올바른 머신의 시계열을 참조한다.
    pairs: list[tuple[dict[str, Any], ProviderSnapshot]] = []
    for row in rows:
        snap = snapshot_obj(row)
        pairs.append((row, snap))

    # decorate 순서: claudeFallback → forecast/sparkline → attachLogSpend.
    decorated: list[ProviderSnapshot] = []
    for _row, snap in pairs:
        cid = str(_row.get("connector_id") or "")
        s = _claude_fallback(store, organization_id, snap, cid, accounts, now=now)
        s = _decorate_windows(store, organization_id, s, cid, now=now)
        s = _attach_log_spend(store, organization_id, s, cid)
        decorated.append(s)

    # plan override — accounts의 planOverridden가 스냅샷 plan을 덮는다.
    hidden = set(prefs.get("hidden") or [])
    overrides = prefs.get("provider_overrides") or {}
    show_unavailable = bool(prefs.get("show_unavailable"))

    providers: list[dict[str, Any]] = []
    for row, snap in zip(rows, decorated, strict=True):
        inst = snap.info.id
        acc = accounts.get(inst)
        plan = snap.plan
        if acc is not None and acc[1].plan_overridden and acc[1].plan:
            plan = acc[1].plan
        ov = overrides.get(inst)
        if ov is None:
            ov = overrides.get(cat.base_id(inst))
        evidence = str(row.get("detected_evidence") or "")
        if ov is not None:
            enabled = bool(ov)
        else:
            enabled = bool(evidence) or cat.base_id(inst) in cat.NATIVE_PROVIDERS
        health = health_for_provider(store, inst)
        providers.append(
            {
                "instance": inst,
                "provider": str(row.get("provider_id") or cat.base_id(inst)),
                "machine": machine_names_map.get(str(row.get("machine_id") or "")) or None,
                # 카탈로그 info는 category까지 포함 — 계약의 info.category 대응.
                "info": cat.provider_info(inst).to_dict(),
                "state": snap.state.kind,
                "state_message": snap.state.message or None,
                "plan": plan,
                "stale_note": snap.stale_note,
                "windows": [
                    _window_api(w, now=now)
                    for w in (snap.state.windows if snap.state.kind == "ok" else [])
                ],
                "detected": evidence or None,
                "enabled": enabled,
                "health": health.to_dict() if health else None,
                "updated_at": iso(snap.updated_at),
            }
        )

    # 정렬 — RowOrdering (커스텀 순서 > 기본 > 이름).
    # 같은 instance가 여러 머신(커넥터)에서 보고될 수 있으므로 정렬 키는
    # instance 유니크 목록으로 하고, 각 instance 아래 원본 행 순서를 유지해
    # 전부 펼친다 — by_id dict로 접으면 머신별 카드가 사라진다.
    by_instance: dict[str, list[dict[str, Any]]] = {}
    for p in providers:
        by_instance.setdefault(str(p["instance"]), []).append(p)
    ids = list(by_instance)
    names = {
        i: str(by_instance[i][0]["info"].get("name") or i) for i in ids
    }
    order = RowOrdering.sort(
        ids, cat.default_order(), list(prefs.get("row_order") or []), name=lambda i: names.get(i, i)
    )
    providers = [p for i in order if i in by_instance for p in by_instance[i]]

    # groups — ProviderFamilies 멤버가 응답에 있을 때만. 같은 instance가 머신별로
    # 여러 행이어도 members는 instance 기준으로 중복 없이(순서 유지) 담는다.
    groups: list[dict[str, Any]] = []
    for fam in ProviderFamilies.all:
        members = list(
            dict.fromkeys(
                p["instance"]
                for p in providers
                if cat.base_id(str(p["instance"])) in fam.members
            )
        )
        if members:
            groups.append({"key": fam.key, "name": fam.name, "members": members})

    # monthly_total — pricedIDs는 hidden/show_unavailable 적용 후의 visible 기준.
    visible_providers = [
        p
        for p in providers
        if str(p["instance"]) not in hidden and (show_unavailable or p["state"] != "unavailable")
    ]
    # 같은 instance가 머신별로 여러 행이어도 계정·가격은 instance 단위 —
    # 중복 priced는 월 합계를 두 번 세므로 유니크화한다.
    priced = list(dict.fromkeys(priced_ids(visible_providers, accounts)))
    sums = monthly_sums(priced, accounts)
    monthly_total = None
    if priced:
        read = sum(
            1 for i in priced if accounts.get(i) and accounts[i][1].monthly_price is not None
        )
        text = " + ".join(money(sums[c], c) for c in sorted(sums)) if sums else "–"
        monthly_total = {"text": text, "read": read, "of": len(priced)}

    return {
        "providers": providers,
        "groups": groups,
        "monthly_total": monthly_total,
    }
