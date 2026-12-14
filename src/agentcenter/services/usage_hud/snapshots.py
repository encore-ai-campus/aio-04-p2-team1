"""snapshot 행 ↔ DTO 코덱 — windows_json 래퍼와 state/effective used% 계산."""

from __future__ import annotations

from typing import Any

from . import catalog as cat
from .models import (
    ProviderInfo,
    ProviderSnapshot,
    ProviderState,
    UsageWindow,
    _dt,
    _loads,
)


def encode_windows(windows: list[UsageWindow], stale_note: str | None = None) -> dict[str, Any]:
    return {
        "windows": [w.to_dict() for w in windows],
        "stale_note": stale_note,
    }


def decode_snapshot(row: dict[str, Any]) -> tuple[list[UsageWindow], str | None]:
    """snapshot 행 → (UsageWindow 목록, stale_note)."""
    raw = _loads(row.get("windows_json"), [])
    stale: str | None = None
    if isinstance(raw, dict):
        stale = raw.get("stale_note") if isinstance(raw.get("stale_note"), str) else None
        raw = raw.get("windows") or []
    if not isinstance(raw, list):
        return [], stale
    windows = [w for w in (UsageWindow.from_dict(x) for x in raw) if w is not None]
    return windows, stale


def snapshot_state(row: dict[str, Any]) -> ProviderState:
    kind = str(row.get("state") or "loading")
    message = str(row.get("state_message") or "")
    plan = row.get("plan") if isinstance(row.get("plan"), str) else None
    windows, _stale = decode_snapshot(row)
    if kind == "ok":
        return ProviderState.ok(windows, plan)
    if kind == "idle":
        return ProviderState.idle(message, plan)
    if kind == "unavailable":
        return ProviderState.unavailable(message)
    if kind == "error":
        return ProviderState.error(message)
    return ProviderState.loading()


def snapshot_obj(row: dict[str, Any]) -> ProviderSnapshot:
    """snapshot 행 → ProviderSnapshot (info는 instance로 lookup)."""
    instance = str(row.get("provider_instance") or "")
    cinfo = cat.provider_info(instance)
    info = ProviderInfo(
        id=cinfo.id, name=cinfo.name, monogram=cinfo.monogram, color_hex=cinfo.color_hex
    )
    snap = ProviderSnapshot(
        info=info,
        state=snapshot_state(row),
        updated_at=_dt(row.get("updated_at")),
        stale_note=None,
    )
    _windows, stale = decode_snapshot(row)
    snap.stale_note = stale
    return snap


def effective_used(w: UsageWindow) -> float:
    """윈도우 표시용 used% — balance/meter는 measure에서 재계산."""
    m = w.measure
    if m.kind == "balance" and m.total is not None and m.total > 0:
        left = m.left or 0.0
        return min(100.0, max(0.0, (m.total - left) / m.total * 100))
    if m.kind == "meter":
        return 0.0
    return w.used_percent
