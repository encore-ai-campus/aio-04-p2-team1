"""대화 시간순 목록(1213 P1·A6) — 유사도 없이 기간·세션·수집 도구로 턴을 시간 순서대로 돌려준다.

의미 검색(`search.py`)은 유사도 하한(0.4)이 있어 "어제 오후 10시쯤 물어본 질문", "마지막으로 한
질문"처럼 시각·순서로 찾는 질문에 답하지 못했다(1211-LG05 5회 시험 모두 실패). 이 목록은 벡터를
쓰지 않는 일반 조회이며, 권한·기간 규칙은 관제 도구와 같다(`monitoring.queries`).

결과의 앞부분(snippet)은 원문 처음 160자를 그대로 자른 글이라 인용 근거로 쓸 수 있다(2026-12-13
사용자 결정). 다만 답 전체 내용을 말하려면 `conversation_read_*`로 원문을 읽는다.
관리자 범위 조회는 대화 검색·원문 읽기처럼 감사 기록을 남긴다(내용은 남기지 않음).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ...store.util import _iso, _now
from .. import storeio

SNIPPET_CHARS = 160
MAX_LIMIT = 20
KST = ZoneInfo("Asia/Seoul")


def _time_window(args: dict[str, Any]) -> dict[str, str] | None:
    """since·until(시각 단위, [since, until)) — 시간대가 없으면 한국 시간으로 본다. 없으면 None."""
    raw_since, raw_until = args.get("since"), args.get("until")
    if raw_since in (None, "") and raw_until in (None, ""):
        return None
    if any(args.get(k) not in (None, "") for k in ("day_offset", "last_days", "date_from",
                                                   "date_to")):  # fmt: skip
        raise ValueError("since/until cannot be combined with other period arguments")
    if raw_since in (None, "") or raw_until in (None, ""):
        raise ValueError("since and until must be given together")

    def parse(value: Any, key: str) -> datetime:
        try:
            t = datetime.fromisoformat(str(value).strip())
        except ValueError as e:
            raise ValueError(f"{key} must be an ISO date-time") from e
        return t if t.tzinfo else t.replace(tzinfo=KST)

    start, end = parse(raw_since, "since"), parse(raw_until, "until")
    if not start < end or end - start > timedelta(days=31):
        raise ValueError("since must be before until, at most 31 days")
    return {
        "from": start.astimezone(KST).isoformat(),
        "to": end.astimezone(KST).isoformat(),
        "label": f"{start.astimezone(KST):%Y-%m-%d %H:%M} ~ {end.astimezone(KST):%Y-%m-%d %H:%M}",
    }


def list_turns(
    store: Any, organization_id: str, actor: str, args: dict[str, Any], *, scope: str
) -> dict[str, Any]:
    """기간 안의 대화 턴을 시각순으로 — 시각·세션(제목·시작 시각)·수집 도구·질문/답 앞부분."""
    from ..monitoring import queries as mq

    owner, admin = mq.resolve_scope(store, organization_id, actor, args, scope)
    timed = _time_window(args)
    win = timed or mq.period(args, default_days=1)
    upper = "<" if timed else mq._upper(args)
    # 저장 시각은 UTC 문자열이라 비교 값도 UTC로 맞춘다.
    lo = datetime.fromisoformat(win["from"]).astimezone(ZoneInfo("UTC")).isoformat()
    hi = datetime.fromisoformat(win["to"]).astimezone(ZoneInfo("UTC")).isoformat()
    order = str(args.get("order") or "desc").strip()
    if order not in ("asc", "desc"):
        raise ValueError("order must be asc or desc")
    session_id = str(args.get("session_id") or "").strip()[:80]
    where = [
        "t.organization_id=?",
        "t.expires_at>?",
        "t.occurred_at>=?",
        f"t.occurred_at {upper} ?",
    ]
    params: list[Any] = [organization_id, _iso(_now()), lo, hi]
    if owner is not None:
        where.append("m.owner_user_id=?")
        params.append(owner)
    if session_id:
        where.append("t.agent_session_id=?")
        params.append(session_id)
    client = mq._client_like(args)
    if client:
        where.append("LOWER(a.client_name) LIKE ?")
        params.append(client)
    frm = (
        " FROM conversation_turns t"
        " LEFT JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id"
        " LEFT JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id"
        " LEFT JOIN users u ON u.id=m.owner_user_id"
        " LEFT JOIN agent_sessions s ON s.id=t.agent_session_id"
        " AND s.organization_id=t.organization_id"
        " LEFT JOIN agents a ON a.id=s.agent_id AND a.organization_id=t.organization_id"
    )
    cond = " WHERE " + " AND ".join(where)
    limit = mq._int_arg(args, "limit", 1, MAX_LIMIT) or 10
    total = mq._rows(store, "SELECT COUNT(*) AS n" + frm + cond, params)[0]["n"]
    rows = mq._rows(
        store,
        # 조건절은 고정 SQL 조각만 이어 붙이고 값은 전부 바인딩한다.
        "SELECT t.id, t.agent_session_id, t.turn_no, t.occurred_at, t.status,"  # noqa: S608
        " t.user_text, t.final_answer_text, s.title, s.started_at, a.client_name,"
        " m.owner_user_id, u.display_name AS owner_name, u.email AS owner_email"
        + frm
        + cond
        + f" ORDER BY t.occurred_at {order.upper()}, t.turn_no {order.upper()} LIMIT ?",
        [*params, limit],
    )
    turns = [
        {
            "turn_id": r["id"],
            "session_id": r["agent_session_id"],
            "turn_no": r["turn_no"],
            "occurred_at": r["occurred_at"],
            "status": r.get("status") or "",
            "session_title": mq._title(r.get("title")),
            "session_started_at": r.get("started_at"),
            "agent": r.get("client_name") or "",
            "snippet_user": str(r.get("user_text") or "")[:SNIPPET_CHARS],
            "snippet_answer": str(r.get("final_answer_text") or "")[:SNIPPET_CHARS],
            **({"owner": mq._row_owner(r)} if admin else {}),
        }
        for r in rows
    ]
    if admin:
        storeio.record_audit(
            store,
            "conversation_list",
            organization_id=organization_id,
            actor_id=actor,
            details={
                "owner": owner or "",
                "result_count": len(turns),
                "session_ids": sorted({str(t["session_id"]) for t in turns}),
            },
        )
    return {
        "period": win,
        **mq._scope_info(store, organization_id, owner, admin=admin),
        "order": order,
        "total": int(total or 0),
        "shown": len(turns),
        "turns": turns,
        "note": "snippet은 원문 처음 160자다. 그대로 인용할 수 있지만 답 전체 내용을 말하려면 "
        "conversation_read_*로 원문을 읽는다.",
    }
