"""usage_hud prefs GET/PUT — org+user 스코프 사용자 설정 저장·조회."""

from __future__ import annotations

from typing import Any

from . import alerts as alerts_mod
from .models import AlertSettings, _loads

_PREFS_DEFAULTS = {
    "row_order": [],
    "hidden": [],
    "collapsed_groups": [],
    "provider_overrides": {},
    "alert_settings": {},
    "show_unavailable": False,
    "show_devstats": False,
    "chart_cost": True,
    "claude_reset_credits": False,
}


def get_prefs(store: Any, organization_id: str, user_id: str) -> dict[str, Any]:
    """usage_prefs 행 → 웹 prefs dict (없으면 기본값)."""
    row = store.get_usage_prefs(organization_id, user_id)
    if not row:
        return dict(_PREFS_DEFAULTS)
    alert_raw = _loads(row.get("alert_settings_json"), {})
    settings = AlertSettings.from_dict(alert_raw if isinstance(alert_raw, dict) else {})
    return {
        "row_order": _loads(row.get("row_order_json"), []),
        "hidden": _loads(row.get("hidden_json"), []),
        "collapsed_groups": _loads(row.get("collapsed_groups_json"), []),
        "provider_overrides": _loads(row.get("provider_overrides_json"), {}),
        "alert_settings": alerts_mod.alert_settings_to_prefs(settings),
        "show_unavailable": bool(row.get("show_unavailable")),
        "show_devstats": bool(row.get("show_devstats")),
        "chart_cost": bool(row.get("chart_cost")),
        "claude_reset_credits": bool(row.get("claude_reset_credits")),
    }


def put_prefs(
    store: Any,
    *,
    organization_id: str,
    user_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    """PUT /usage/hud/prefs — 제공된 필드만 부분 갱신."""
    kwargs: dict[str, Any] = {}
    for key in (
        "row_order",
        "hidden",
        "collapsed_groups",
        "provider_overrides",
    ):
        if key in body:
            v = body[key]
            if v is None:
                continue
            if key in ("row_order", "hidden", "collapsed_groups"):
                if not isinstance(v, list):
                    raise ValueError(f"{key} must be an array")
                kwargs[key] = [str(x) for x in v]
            else:
                if not isinstance(v, dict):
                    raise ValueError("provider_overrides must be an object")
                kwargs[key] = {str(k): bool(x) for k, x in v.items()}

    if "alert_settings" in body:
        v = body["alert_settings"]
        if v is None:
            kwargs["alert_settings"] = {}
        elif isinstance(v, dict):
            # 기존 저장값(camelCase)에 patch를 머지 — null은 기본값 복귀.
            existing = get_prefs(store, organization_id, user_id).get("alert_settings") or {}
            merged = alerts_mod.alert_settings_from_prefs(existing).to_dict()
            for k, val in v.items():
                camel = alerts_mod._SNAKE_TO_CAMEL.get(str(k), str(k))
                if val is None:
                    merged.pop(camel, None)
                else:
                    merged[camel] = val
            kwargs["alert_settings"] = merged
        else:
            raise ValueError("alert_settings must be an object")

    for key in ("show_unavailable", "show_devstats", "chart_cost", "claude_reset_credits"):
        if key in body:
            v = body[key]
            if v is not None and not isinstance(v, bool):
                raise ValueError(f"{key} must be a boolean")
            kwargs[key] = v

    store.upsert_usage_prefs(organization_id, user_id, **kwargs)
    return get_prefs(store, organization_id, user_id)
