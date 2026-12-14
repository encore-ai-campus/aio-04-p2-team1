"""usage_hud ingest — 검증된 보고 저장과 샘플/알림/활동 파생 처리."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from . import alerts as alerts_mod
from . import catalog as cat
from .constants import ACTIVITY_KIND
from .formatting import iso, now_utc
from .models import (
    AlertMemory,
    AlertSettings,
    ProviderSnapshot,
    QuotaReading,
    UsageWindow,
    _loads,
)
from .providers import _decorate_windows
from .queries import merged_accounts_for_connector
from .snapshots import decode_snapshot, effective_used, encode_windows, snapshot_obj

_TRANSIENT_ERROR = re.compile(r"^(HTTP 429|HTTP 5\d\d)\b")


def _is_transient_error(message: str) -> bool:
    return bool(_TRANSIENT_ERROR.match(message.strip()))


def _prev_connected(row: dict[str, Any] | None) -> bool:
    return row is not None and str(row.get("state") or "") in ("ok", "idle")


def _evidence_for(instance: str, provider: str, detected: dict[str, str]) -> str:
    return (
        detected.get(instance)
        or detected.get(provider)
        or detected.get(cat.base_id(instance))
        or ""
    )


def ingest_report(
    store: Any,
    *,
    organization_id: str,
    connector_id: str,
    machine_id: str,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """검증된 보고를 원자적으로 저장 — 어느 섹션이든 실패하면 전체 롤백."""
    with store.tx(immediate=True):
        return _ingest_report_tx(
            store,
            organization_id=organization_id,
            connector_id=connector_id,
            machine_id=machine_id,
            payload=payload,
            now=now,
        )


def _ingest_report_tx(
    store: Any,
    *,
    organization_id: str,
    connector_id: str,
    machine_id: str,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """검증된 보고를 저장하고 파생 작업(샘플/알림/활동)을 수행.

    반환: {"sections": {name: count}, "alerts": n, "activity": n,
    "kept_last_good": n}."""
    now = now or now_utc()
    now_iso = now.isoformat()
    detected = payload.get("detected") or {}
    counts: dict[str, int] = {}

    # ---- snapshots (keepLastGoodOnBlip은 upsert 전에 prev와 비교) ----
    prev_rows = store.list_usage_snapshots(organization_id, connector_id=connector_id)
    prev_map = {str(r.get("provider_instance")): r for r in prev_rows}
    new_rows: dict[str, dict[str, Any]] = {}
    kept = 0
    snaps = payload.get("snapshots") or []
    if snaps:
        n = 0
        for s in snaps:
            instance = s["instance"]
            provider = s["provider"]
            state = s["state"]
            message = s.get("state_message") or ""
            prev = prev_map.get(instance)
            # keepLastGoodOnBlip — 429/5xx 블립이면 마지막 정상 스냅샷 유지.
            if state == "error" and _is_transient_error(message) and _prev_connected(prev):
                kept += 1
                new_rows[instance] = prev  # type: ignore[assignment]
                continue
            windows = [w for w in (UsageWindow.from_dict(x) for x in s["windows"]) if w is not None]
            store.upsert_usage_snapshot(
                organization_id,
                connector_id=connector_id,
                provider_instance=instance,
                machine_id=machine_id,
                provider_id=provider,
                state=state,
                state_message=message,
                plan=s.get("plan"),
                windows=encode_windows(windows, s.get("stale_note")),
                detected_evidence=_evidence_for(instance, provider, detected),
                updated_at=s.get("updated_at") or now_iso,
            )
            row = store.get_usage_snapshot(organization_id, connector_id, instance)
            assert row is not None
            new_rows[instance] = row
            n += 1
            # 쿼터 샘플 — gauged 윈도우만, stale_note 있는 스냅샷은 기록 안 함.
            if state == "ok" and not s.get("stale_note"):
                samples = []
                for w in windows:
                    if not w.gauged:
                        continue
                    samples.append(
                        {
                            "window_label": w.label,
                            "sampled_at": now_iso,
                            "used_percent": effective_used(w),
                            "resets_at": iso(w.resets_at),
                            "window_seconds": w.window_seconds,
                        }
                    )
                if samples:
                    store.add_quota_samples(organization_id, connector_id, instance, samples)
        counts["snapshots"] = n

    # ---- token_daily ----
    td = payload.get("token_daily") or []
    if td:
        store.upsert_token_daily_rows(
            organization_id,
            connector_id,
            [
                {
                    "day": t["day"],
                    "source": t["source"],
                    "model": t["model"],
                    "input_tokens": t["input_tokens"],
                    "output_tokens": t["output_tokens"],
                    "cache_read_tokens": t["cache_read_tokens"],
                    "cache_write_tokens": t["cache_write_tokens"],
                    "logged_cost": t.get("logged_cost"),
                    "updated_at": now_iso,
                }
                for t in td
            ],
        )
        counts["token_daily"] = len(td)

    # ---- accounts ----
    accs = payload.get("accounts") or []
    if accs:
        for a in accs:
            store.upsert_usage_account(
                organization_id,
                connector_id,
                a["instance"],
                a["account"],
                updated_at=now_iso,
            )
        counts["accounts"] = len(accs)

    # ---- billing_screens ----
    screens = payload.get("billing_screens") or {}
    if screens:
        for pid, reading in screens.items():
            store.upsert_usage_billing_screen(
                organization_id, connector_id, pid, reading, updated_at=now_iso
            )
        counts["billing_screens"] = len(screens)

    # ---- devstats ----
    dev = payload.get("devstats")
    if isinstance(dev, dict):
        fx = dev.get("fx") if isinstance(dev.get("fx"), dict) else None
        problem_raw = dev.get("problem")
        problem = problem_raw if isinstance(problem_raw, str) else ""
        dev_clean = _devstats_camel({k: v for k, v in dev.items() if k not in ("fx", "problem")})
        store.upsert_usage_devstats(
            organization_id,
            connector_id,
            dev_clean,
            fx=fx,
            problem=problem[:256],
            fetched_at=now_iso,
        )
        counts["devstats"] = 1

    # ---- alerts (AlertEngine — connector 단위 메모리) ----
    alerts_fired = _evaluate_alerts(store, organization_id, connector_id, now=now)

    # ---- combat-log narrate (이전 스냅샷 대비) ----
    activity = _narrate(store, organization_id, connector_id, prev_map, new_rows, now=now)

    return {
        "sections": counts,
        "kept_last_good": kept,
        "alerts": alerts_fired,
        "activity": activity,
    }


_DEVSTATS_SNAKE_TO_CAMEL = {
    "merged_today": "mergedToday",
    "merged_7": "merged7",
    "merged_30": "merged30",
    "opened_today": "openedToday",
    "opened_7": "opened7",
    "opened_30": "opened30",
    "commits_today": "commitsToday",
    "commits_7": "commits7",
    "commits_30": "commits30",
    "merged_weeks": "mergedWeeks",
    "commit_weeks": "commitWeeks",
    "local_commits_7": "localCommits7",
    "local_commits_30": "localCommits30",
    "local_repos": "localRepos",
}


def _devstats_camel(dev: dict[str, Any]) -> dict[str, Any]:
    """계약의 snake_case devstats 키 → DevCounts.from_dict가 읽는
    camelCase 정본으로 정규화한다."""
    out: dict[str, Any] = {}
    for k, v in dev.items():
        out[_DEVSTATS_SNAKE_TO_CAMEL.get(str(k), str(k))] = v
    return out


def _evaluate_alerts(store: Any, organization_id: str, connector_id: str, *, now: datetime) -> int:
    """보고 수신 후 AlertEngine 평가 → usage_alerts insert + memory 저장."""
    rows = store.list_usage_snapshots(organization_id, connector_id=connector_id)
    by_instance = {str(r.get("provider_instance") or ""): r for r in rows}
    readings: list[QuotaReading] = []
    for instance, row in by_instance.items():
        if cat.is_retired(instance):
            continue
        _ws, stale = decode_snapshot(row)
        if stale:
            continue
        name = cat.provider_info(instance).name
        for w in _ws:
            if not w.gauged:
                continue
            readings.append(
                QuotaReading(
                    provider=instance,
                    provider_name=name,
                    window=w.label,
                    used=effective_used(w),
                    resets_at=w.resets_at,
                )
            )

    accounts = merged_accounts_for_connector(store, organization_id, connector_id)
    bills = alerts_mod.billing_readings(
        accounts, provider_name=lambda i: cat.provider_info(i).name, now=now
    )

    mem_row = store.get_usage_alert_memory(organization_id, connector_id)
    memory = AlertMemory.from_dict(_loads(mem_row.get("memory_json"), {}) if mem_row else {})
    # alert_settings는 org+user prefs — 서버 평가는 기본값 사용(편차 기록).
    fired = alerts_mod.evaluate(readings, bills, AlertSettings(), memory, now=now)
    for a in fired:
        provider_instance, window_label = _alert_subject(a, readings, bills)
        store.insert_usage_alert(
            organization_id,
            kind=alerts_mod.db_kind(a.kind),
            connector_id=connector_id,
            provider_instance=provider_instance,
            window_label=window_label,
            title=a.title,
            body=a.body,
            fired_at=now.isoformat(),
        )
    store.upsert_usage_alert_memory(
        organization_id, connector_id, memory.to_dict(), updated_at=now.isoformat()
    )
    return len(fired)


def _alert_subject(alert: Any, readings: list[QuotaReading], bills: list[Any]) -> tuple[str, str]:
    """UsageAlert.key에서 provider/window를 역추적 — key에 q.key가
    그대로 박히므로 부분 문자열 매칭으로 충분하다."""
    for q in readings:
        if q.key and q.key in alert.key:
            return q.provider, q.window
    for b in bills:
        if b.provider and f".{b.provider}." in alert.key:
            return b.provider, ""
    return "", ""


def _narrate(
    store: Any,
    organization_id: str,
    connector_id: str,
    prev_map: dict[str, dict[str, Any]],
    new_rows: dict[str, dict[str, Any]],
    *,
    now: datetime,
) -> int:
    """Store.narrate 포팅 — 스냅샷 diff → 전투 로그 활동 행.

    활동은 usage_alerts(kind='activity', body=log kind)로 저장하고
    GET /alerts에서 분리해 반환한다."""
    lines: list[tuple[str, str]] = []  # (log kind, text)

    # forecast는 읽기 시 계산값 — narrate의 runs-dry 판정에도 필요하므로
    # 양쪽 스냅샷에 동일하게 decorate한다.
    def load(row: dict[str, Any]) -> ProviderSnapshot:
        return _decorate_windows(store, organization_id, snapshot_obj(row), connector_id, now=now)

    new_snaps = [
        load(r) for i, r in new_rows.items() if r is not None and not cat.is_retired(i)
    ]
    prev_snaps = {
        i: load(r)
        for i, r in prev_map.items()
        if r is not None and not cat.is_retired(i)
    }

    online = [s for s in new_snaps if s.windows]
    name_of = lambda s: s.info.name  # noqa: E731

    if not prev_snaps:
        lines.append(("info", f"Raid assembled · {len(online)} online"))
        # 가장 먼저 마르는 예측 — warns_before_reset 중 hits_limit_at 최소.
        best = None
        for s in online:
            for w in s.windows:
                f = w.forecast
                if f and f.warns_before_reset:
                    if best is None or (
                        f.hits_limit_at is not None
                        and (
                            best[2].hits_limit_at is None or f.hits_limit_at < best[2].hits_limit_at
                        )
                    ):
                        best = (s, w, f)
        if best is not None:
            s, w, f = best
            if f.hits_limit_at is not None:
                hh = f.hits_limit_at.astimezone(UTC).strftime("%H:%M")
                lines.append(("warn", f"{name_of(s)} {w.label} runs dry at {hh}"))
    else:
        for s in new_snaps:
            prev = prev_snaps.get(s.info.id)
            if prev is None:
                continue
            name = name_of(s)
            if prev.windows and not s.windows and s.is_available:
                lines.append(("danger", f"{name} has gone offline"))
                continue
            if not prev.windows and s.windows:
                lines.append(("info", f"{name} joins the raid"))
            for w in s.windows:
                pw = next((p for p in prev.windows if p.label == w.label), None)
                if pw is None:
                    continue
                wu = effective_used(w)
                reset_moved = False
                if w.resets_at is not None:
                    if pw.resets_at is None:
                        reset_moved = True
                    else:
                        reset_moved = (w.resets_at - pw.resets_at).total_seconds() > 3600
                if pw.used_percent - w.used_percent >= 25 or (
                    reset_moved and effective_used(w) < effective_used(pw)
                ):
                    hp = round(max(0.0, 100.0 - wu))
                    lines.append(("heal", f"✚ {name} {w.label} resurrected · {hp}% HP"))
                elif pw.used_percent < 100 and w.used_percent >= 100:
                    lines.append(("danger", f"☠ {name} has been defeated ({w.label})"))
                elif pw.used_percent < 95 and w.used_percent >= 95:
                    lines.append(
                        ("danger", f"{name} is Exhausted · {w.label} at {int(w.used_percent)}%")
                    )
                elif pw.used_percent < 90 and w.used_percent >= 90:
                    lines.append(
                        ("danger", f"{name} {w.label} is at {int(w.used_percent)}% · low HP")
                    )
                elif (
                    w.forecast is not None
                    and w.forecast.warns_before_reset
                    and not (pw.forecast and pw.forecast.warns_before_reset)
                    and w.forecast.hits_limit_at is not None
                ):
                    hh = w.forecast.hits_limit_at.astimezone(UTC).strftime("%H:%M")
                    lines.append(("warn", f"{name} {w.label} runs dry at {hh}"))

    for kind, text in lines[-30:]:
        store.insert_usage_alert(
            organization_id,
            kind=ACTIVITY_KIND,
            connector_id=connector_id,
            title=text[:500],
            body=kind,
            fired_at=now.isoformat(),
        )
    return len(lines[-30:])
