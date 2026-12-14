"""SV04 대화 조회: 실행 시점의 사용자·조직·머신 소유자를 다시 검사한다."""

from __future__ import annotations

from typing import Any

from ...store.util import _iso, _now
from .. import storeio


def authorize_user(store: Any, organization_id: str, actor: str, *, admin: bool) -> str:
    """실행 시점 재검사 — 로그인 사용자·활성 멤버십·(admin이면) operator. user_id를 반환한다."""
    if not actor.startswith("user:") or not actor[5:]:
        raise PermissionError("authenticated user required")
    user_id = actor[5:]
    membership = store.get_membership(organization_id, user_id)
    if not membership or membership.get("status") != "active":
        raise PermissionError("active membership required")
    if not store.get_user_by_id(user_id):
        raise PermissionError("user not found")
    if admin and membership.get("role") != "operator":
        raise PermissionError("operator required")
    return user_id


def read_conversation(
    store: Any, organization_id: str, actor: str, session_id: str, *, admin: bool,
    turn_ids: list[str] | None = None,
) -> dict[str, Any]:
    if not session_id:
        raise PermissionError("authenticated user and session_id required")
    user_id = authorize_user(store, organization_id, actor, admin=admin)
    if turn_ids is not None and (
        not isinstance(turn_ids, list) or not 1 <= len(turn_ids) <= 5
        or any(not isinstance(t, str) or not t for t in turn_ids)
    ):
        raise ValueError("turn_ids must contain 1 to 5 turn IDs")

    # 허용된 조회 시도는 결과가 비어 있어도 기록한다. 내용은 남기지 않는다.
    storeio.record_audit(
        store,
        "conversation_session_read",
        organization_id=organization_id,
        actor_id=actor,
        details={"session_id": session_id},
    )

    if not admin:
        foreign = store._conn.execute(
            "SELECT 1 FROM conversation_turns t "
            "LEFT JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id "
            "LEFT JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id "
            "WHERE t.organization_id=? AND t.agent_session_id=? AND t.expires_at>? "
            "AND COALESCE(m.owner_user_id,'')<>? LIMIT 1",
            (organization_id, session_id, _iso(_now()), user_id),
        ).fetchone()
        if foreign:
            return {"session_id": session_id, "turns": []}

    # 같은 세션의 여러 턴은 같은 커넥터가 보낸다. 조직·세션 조건을 SQL에 둔다.
    selected = " AND t.id IN (" + ",".join("?" for _ in turn_ids) + ")" if turn_ids else ""
    rows = store._conn.execute(
        "SELECT t.id,t.turn_no,t.user_text,t.commentary_text,t.final_answer_text,"
        "t.status,t.connector_id,m.owner_user_id "
        "FROM conversation_turns t "
        "LEFT JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id "
        "LEFT JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id "
        "WHERE t.organization_id=? AND t.agent_session_id=? "
        "AND t.expires_at>? "
        + selected + " ORDER BY t.turn_no,t.id LIMIT 201",
        (organization_id, session_id, _iso(_now()), *(turn_ids or [])),
    ).fetchall()
    if not rows:
        return {"session_id": session_id, "turns": []}
    return {
        "session_id": session_id,
        "turns": [
            {
                k: r[k]
                for k in (
                    "id",
                    "turn_no",
                    "user_text",
                    "commentary_text",
                    "final_answer_text",
                    "status",
                )
            }
            for r in rows[:200]
        ],
        "has_more": len(rows) > 200,
    }
