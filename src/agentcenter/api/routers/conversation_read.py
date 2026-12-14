"""conversation_read 라우터 — 대화 턴 조회 (conversation-read-v1).

GET /api/v1/conversations/turns — 세션 사용자(viewer+) 조회.
- session_id 있음: 그 세션의 턴을 turn_no ASC 커서 페이지로(본문 전체, 최대 50).
- session_id 없음: 조직 최근 턴을 updated_at DESC로(본문 미리보기 300자, 최대 50).

본문 열람 범위는 기존 대화 조회 규칙(runtime/conversation/queries.py)을 따른다:
operator(또는 API 키)는 조직 전체, 그 외 멤버는 본인 소유 기기의 턴만.
다른 조직 세션은 404(존재 비공개), 남의 세션은 200 + restricted=true.
만료(expires_at 경과) 턴은 보이지 않는다. 감사에는 건수만 남기고 본문은 남기지 않는다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ..deps import ROLE_RANK, principal_id, require_org
from ..pagination import cursor_decode, next_cursor, parse_limit
from ..pagination import query_param as _q

LIMIT_DEFAULT = 50
LIMIT_MAX = 50
RECENT_LIMIT_DEFAULT = 20
PREVIEW_CHARS = 300
_TEXT_FIELDS = ("user_text", "commentary_text", "final_answer_text")


def _preview(text: str) -> str:
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + "…"


def _view(row: dict[str, Any], *, preview: bool) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "agent_session_id": row["agent_session_id"],
        "turn_no": int(row["turn_no"]),
        "status": row.get("status") or "",
        "occurred_at": row.get("occurred_at") or "",
        "updated_at": row.get("updated_at") or "",
        "session_title": row.get("session_title") or "",
        "client_name": row.get("client_name") or "",
        "machine_id": row.get("machine_id") or "",
    }
    for f in _TEXT_FIELDS:
        text = str(row.get(f) or "")
        out[f] = _preview(text) if preview else text
    return out


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/conversations/turns")
    def list_conversation_turns(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        session_id = _q(request, "session_id", 128)
        limit, err = parse_limit(
            request,
            ctx,
            default=LIMIT_DEFAULT if session_id else RECENT_LIMIT_DEFAULT,
            max_limit=LIMIT_MAX,
        )
        if err is not None:
            return err
        cursor: tuple[str, str] | None = None
        raw_cursor = _q(request, "cursor", 4096)
        if raw_cursor:
            dec = cursor_decode(raw_cursor, parts=2)
            if dec is None or (session_id and not dec[0].isdigit()):
                return ctx.err(422, "invalid_cursor", "cursor is malformed", request)
            # turn_no는 ASCII 10진수이면서 SQLite INTEGER에 들어가야 한다 —
            # isdigit은 "²" 같은 유니코드 숫자에도 True이고, Python int는 무제한
            # 정밀도라 둘 다 그대로 두면 int()/바인딩에서 500이 된다.
            if session_id and (
                not dec[0].isascii() or int(dec[0]) > 2**63 - 1
            ):
                return ctx.err(422, "invalid_cursor", "cursor is malformed", request)
            cursor = (dec[0], dec[1])

        is_operator = ROLE_RANK.get(scope.role, -1) >= ROLE_RANK["operator"]
        owner: str | None = None if is_operator else scope.user_id
        restricted = False
        if session_id:
            sess = store.get_agent_session_by_id(session_id)
            if sess is None or str(sess.get("organization_id") or "") != scope.org_id:
                return ctx.err(404, "not_found", "session not found", request)
            if owner is not None:
                agent = store.get_agent(str(sess.get("agent_id") or "")) or {}
                machine = store.get_machine_including_retired(str(agent.get("machine_id") or ""))
                restricted = not machine or str(machine.get("owner_user_id") or "") != owner

        rows: list[dict[str, Any]] = []
        if not restricted:
            rows = store.list_conversation_turns_page(
                scope.org_id,
                session_id=session_id,
                owner_user_id=owner,
                limit=limit + 1,
                cursor=cursor,
            )
        if session_id:
            key = lambda r: (str(int(r["turn_no"])), str(r["id"]))  # noqa: E731
        else:
            key = lambda r: (str(r.get("updated_at") or ""), str(r["id"]))  # noqa: E731
        nc = next_cursor(rows, limit, key=key)
        items = [_view(r, preview=not session_id) for r in rows[:limit]]
        ctx._audit(
            request,
            "conversation_turns_read",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            decision="restricted" if restricted else "allowed",
            details={"session_id": session_id, "count": len(items)},
        )
        return {"items": items, "next_cursor": nc, "restricted": restricted}
