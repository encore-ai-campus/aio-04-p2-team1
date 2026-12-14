"""US1/US5 단위 테스트 — 연결 상태 계산 + SSE 커서 의미 (T017, T040).

UT-025: heartbeat 경과 89/90/299/300초 → online/stale/stale/offline
(서버 수신 시각 기준, 기기 시계 무관). heartbeat는 Run 상태를 바꾸지 않는다.
UT-029: receive_cursor 순서·Last-Event-ID 매핑·만료 판정 기준.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agentcenter.services import connection as conn_svc
from agentcenter.store.db import Store


def _utc(y=2026, m=1, d=1, hh=0, mm=0, ss=0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def _connector(last_seen: datetime | None, *, revoked: bool = False) -> dict:
    return {
        "id": "c1",
        "organization_id": "o1",
        "machine_id": "m1",
        "revoked_at": "2026-01-01T00:00:00+00:00" if revoked else None,
        "last_seen_at": last_seen.isoformat() if last_seen else None,
    }


def test_ut025_connection_boundaries() -> None:
    """UT-025 — 89→online, 90→stale, 299→stale, 300→offline."""
    now = _utc()
    cases = [
        (89, "online"),
        (90, "stale"),
        (299, "stale"),
        (300, "offline"),
    ]
    for age, expected in cases:
        conn = _connector(now - timedelta(seconds=age))
        got = conn_svc.connection_state_for(conn, now=now)
        assert got == expected, f"age={age}: {got} != {expected}"


def test_connection_states_revoked_and_never_seen() -> None:
    now = _utc()
    assert conn_svc.connection_state_for(None, now=now) == "unregistered"
    assert (
        conn_svc.connection_state_for(_connector(now, revoked=True), now=now)
        == "unregistered"
    )
    # 등록됐지만 heartbeat를 한 번도 받지 않음 → offline
    assert conn_svc.connection_state_for(_connector(None), now=now) == "offline"


def test_agent_connection_state_manual_is_unregistered(tmp_path) -> None:
    """manual agent는 connector 연결이 없으므로 unregistered."""
    store = Store(tmp_path / "t.db")
    try:
        agent = {
            "registration_mode": "manual",
            "machine_id": "m1",
            "organization_id": "o1",
        }
        state = conn_svc.agent_connection_state(agent, {"m1": _connector(_utc())})
        assert state == "unregistered"
        conn_agent = dict(agent, registration_mode="connector")
        state = conn_svc.agent_connection_state(
            conn_agent, {"m1": _connector(_utc())}, now=_utc()
        )
        assert state == "online"
    finally:
        store.close()


def test_ut029_receive_cursor_monotonic_and_sse_resume(tmp_path) -> None:
    """UT-029 — receive_cursor는 수신 순서대로 단조 증가하고, SSE 재개는
    Last-Event-ID(=직전 receive_cursor) 이후만 반환한다."""
    store = Store(tmp_path / "t.db")
    try:
        cursors = [store.next_domain_counter(store._EVENTS_CURSOR_COUNTER) for _ in range(5)]
        assert cursors == sorted(cursors)
        assert len(set(cursors)) == 5

        # 이벤트 3건 삽입 후 커서 2에서 재개하면 3번 커서 이벤트만 온다.
        org = "o1"
        for i, cur in enumerate(cursors[:3], start=1):
            store.insert_event(
                organization_id=org,
                connector_id="c1",
                event_id=f"e{i}",
                type="run_state_changed",
                occurred_at="2026-01-01T00:00:00+00:00",
                received_at="2026-01-01T00:00:01+00:00",
                payload="{}",
                payload_hash=f"h{i}",
                receive_cursor=cur,
            )
        after = store.list_events(org, after_cursor=cursors[1], limit=10)
        assert [r["event_id"] for r in after] == ["e3"]
        # ASC 순서 보장
        assert [r["receive_cursor"] for r in after] == [cursors[2]]

        # 최소 커서보다 오래된 Last-Event-ID는 만료 판정 대상.
        assert store.min_receive_cursor(org) == cursors[0]
        assert store.max_receive_cursor(org) == cursors[2]
    finally:
        store.close()


def test_ut029_cursor_expiry_boundary(tmp_path) -> None:
    """보존 최소 커서 경계 — min-1은 만료, min은 재개 가능."""
    store = Store(tmp_path / "t.db")
    try:
        c1 = store.next_domain_counter(store._EVENTS_CURSOR_COUNTER)
        c2 = store.next_domain_counter(store._EVENTS_CURSOR_COUNTER)
        store.insert_event(
            organization_id="o1", connector_id="c1", event_id="e1",
            type="t", occurred_at="x", received_at="y",
            payload="{}", payload_hash="h", receive_cursor=c1,
        )
        min_c = store.min_receive_cursor("o1")
        assert min_c == c1
        # 라우터 판정 로직과 동일: cursor < min → 410
        assert (c1 - 1) < min_c  # type: ignore[operator]
        assert not (c1 < min_c)  # type: ignore[operator]
        assert c2 >= min_c  # type: ignore[operator]
    finally:
        store.close()

def test_agent_view_decays_ghost_online_at_read_time(tmp_path) -> None:
    """유령 online 회귀 — 저장 캐시(agents.connection_state)는 heartbeat
    시점에만 쓰여 감쇠하지 않지만, 읽기 경로(_agent_view)는 저장값이 아니라
    connectors.last_seen_at으로 매 요청 재계산한다.

    운영 DB 실측 재현: last_seen이 20시간 전인데 저장값은 online — API
    표현은 offline이어야 한다(머신이 꺼지면 offline)."""
    from agentcenter.api.routers.observability._common import _agent_view
    from agentcenter.config import Settings

    store = Store(tmp_path / "t.db")
    try:
        org = store.create_organization("o1")
        oid = str(org["id"])
        machine = store.create_machine(oid, "m1")
        mid = str(machine["id"])
        conn = store.create_connector(oid, mid, "cred-hash")
        cid = str(conn["id"])
        store.touch_connector_seen(cid)
        seen = str(store.get_connector(cid)["last_seen_at"])
        agent = store.create_agent(
            oid,
            machine_id=mid,
            client_name="claude-code",
            registration_mode="connector",
            evidence="observed",
            last_seen_at=seen,
            connection_state="online",
        )
        # 머신 오프 — heartbeat이 20시간 전에 멈췄다.
        old = (datetime.now(UTC) - timedelta(hours=20)).isoformat()
        with store.tx() as c:
            c.execute("UPDATE connectors SET last_seen_at=? WHERE id=?", (old, cid))
            c.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (old, agent["id"]))
        row = store.get_agent(agent["id"])
        assert row is not None
        # 저장 캐시는 여전히 online(쓰기 시점 캐시 — 감쇠 라이터가 없다)이지만
        assert row["connection_state"] == "online"
        # 읽기 표현은 connectors.last_seen_at 기준으로 감쇠해 offline이다.
        view = _agent_view(store, Settings(), row, {})
        assert view["connection_state"] == "offline"
    finally:
        store.close()

