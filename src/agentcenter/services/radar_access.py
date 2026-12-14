"""Radar list access gate — a list is served only while the organization has a connected collector.

Contract: docs/radar-access-v2.json. Read-only and fail closed: any lookup error is
reported as ``lookup_failed`` and never treated as a connection. Inventory source
``reachable`` values are not consulted — only server-received heartbeat times
(connectors.last_seen_at) of the organization's non-revoked connectors count.

v1→v2 변경: v1은 요청자 본인 소유 머신만 인정했다(owner_user_id 일치). 팀 단위
배포에서 멤버가 공유 조직의 레이더를 보려면 각자 수집기를 공유 조직에 등록해야
하는데, 개인 조직에 머신이 있는 멤버는 구조적으로 영원히 차단됐다. v2는 조직의
머신이면 소유자 무관하게 인정한다 — 세션 멤버십 요건은 그대로다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..store.util import _dt, _iso, _now

CONTRACT_VERSION = "radar-access-v2"
REASONS = (
    "connected",
    "machine_not_registered",
    "collector_offline",
    "connection_expired",
    "permission_denied",
    "lookup_failed",
)
# Client-only state before the first answer; the server never returns it.
CLIENT_ONLY_REASONS = ("checking",)
EMPTY_REASON = "no_published_items"


def evaluate(
    store: Any, settings: Any, scope: Any, *, now: datetime | None = None
) -> dict[str, Any]:
    ttl = int(getattr(settings, "conn_stale_after_seconds", 90))
    ref = now or _now()
    out: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "allowed": False,
        "reason": "permission_denied",
        "checked_at": _iso(ref),
        "ttl_seconds": ttl,
        "required_capabilities": [],
        "qualifying_machine_ids": [],
        "machines": [],
    }
    # Only a signed-in user can own a device: API keys and connector credentials never qualify.
    user_id = str(getattr(scope, "user_id", "") or "")
    if getattr(scope, "kind", "") != "session" or not user_id:
        return out
    rows = store.list_org_machine_connectors(scope.org_id)
    machines: dict[str, dict[str, Any]] = {}
    for row in rows:  # newest connector first; only the newest one per machine decides
        mid = str(row["machine_id"])
        if mid in machines:
            continue  # re-registration supersedes older connector rows
        entry = {"machine_id": mid, "name": row["name"], "state": "no_collector"}
        machines[mid] = entry
        if not row.get("connector_id"):
            continue
        if row.get("revoked_at"):
            entry["state"] = "expired"
            continue
        seen = _dt(row.get("last_seen_at"))
        fresh = seen is not None and (ref - seen).total_seconds() < ttl
        entry["state"] = "connected" if fresh else "offline"
    out["machines"] = list(machines.values())
    states = {m["state"] for m in out["machines"]}
    out["qualifying_machine_ids"] = [
        m["machine_id"] for m in out["machines"] if m["state"] == "connected"
    ]
    if out["qualifying_machine_ids"]:
        out.update(allowed=True, reason="connected")
    elif "offline" in states:
        out["reason"] = "collector_offline"
    elif "expired" in states:
        out["reason"] = "connection_expired"
    else:
        out["reason"] = "machine_not_registered"
    return out


def safe_evaluate(store: Any, settings: Any, scope: Any) -> dict[str, Any]:
    try:
        return evaluate(store, settings, scope)
    except Exception:  # fail closed: a failed check is never a connection
        return {
            "contract_version": CONTRACT_VERSION,
            "allowed": False,
            "reason": "lookup_failed",
            "checked_at": _iso(_now()),
            "ttl_seconds": int(getattr(settings, "conn_stale_after_seconds", 90)),
            "required_capabilities": [],
            "qualifying_machine_ids": [],
            "machines": [],
        }
