"""연결 상태 계산 — 서버 수신 heartbeat 시각 기준 (spec 005 US1, FR-OBS-005).

상태: online / stale / offline / unregistered.

판정 규칙 (16 §8, 02 §6, UT-025):
- unregistered: connector가 철회됐거나(revoked_at) 유효 credential이 없다.
  수동 등록(manual) agent는 connector 연결이 없으므로 이 상태가 기본값이다.
- online: 마지막 유효 heartbeat 수신 후 경과 < conn_stale_after_seconds(기본 90).
- stale: 경과 >= stale_after 이고 < conn_offline_after_seconds(기본 300).
- offline: 경과 >= offline_after, 또는 등록됐으나 아직 한 번도 heartbeat를
  받지 않은 경우(last_seen_at 없음).

30초(observed_heartbeat_seconds)는 커넥터가 따라야 할 권장 heartbeat 주기이며
상태 경계가 아니다 — 경계는 stale/offline 두 값뿐이다. UT-025의 기대
(89→online, 90→late/stale, 299→stale, 300→offline)와 정합한다.

heartbeat·연결 상태는 Run 상태를 절대 변경하지 않는다 — 이 모듈은 읽기
전용 계산만 제공한다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..store.util import _dt, _now

CONNECTION_STATES = ("online", "stale", "offline", "unregistered")


def connection_state_for(
    connector: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    stale_after_seconds: float = 90.0,
    offline_after_seconds: float = 300.0,
) -> str:
    """connector 행 → 연결 상태. connector=None이면 unregistered.

    now를 주입할 수 있어 fake clock 테스트가 가능하다(기기 시계가 아니라
    서버 수신 시각만 쓴다 — 원본 occurred_at과 무관)."""
    if connector is None:
        return "unregistered"
    if connector.get("revoked_at"):
        return "unregistered"
    last_seen = _dt(connector.get("last_seen_at"))
    if last_seen is None:
        return "offline"
    ref = now or _now()
    age = (ref - last_seen).total_seconds()
    # 서버 시계와 저장 시각의 미세 역행은 온라인으로 간주(fail-open 방향은
    # 아니며, 미래 시각은 방금 수신한 heartbeat와 동등하게 취급).
    if age < 0:
        return "online"
    if age < stale_after_seconds:
        return "online"
    if age < offline_after_seconds:
        return "stale"
    return "offline"


def agent_connection_state(
    agent: dict[str, Any],
    connector_by_machine: dict[str, dict[str, Any] | None],
    *,
    now: datetime | None = None,
    stale_after_seconds: float = 90.0,
    offline_after_seconds: float = 300.0,
) -> str:
    """agent 행 → 연결 상태.

    - registration_mode='manual': connector 연결이 없으므로 'unregistered'
      (미등록 — 수동 등록은 연결 상태를 만들지 않는다).
    - connector-mode: machine_id에 대응하는 connector 행으로 계산.
      connector가 없거나 철회됐으면 'unregistered'."""
    if str(agent.get("registration_mode") or "") == "manual":
        return "unregistered"
    machine_id = str(agent.get("machine_id") or "")
    connector = connector_by_machine.get(machine_id)
    return connection_state_for(
        connector,
        now=now,
        stale_after_seconds=stale_after_seconds,
        offline_after_seconds=offline_after_seconds,
    )
