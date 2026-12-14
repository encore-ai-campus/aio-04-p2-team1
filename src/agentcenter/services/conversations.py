"""대화 턴 수집 서비스 — 사용자 요청·안내문·최종 답변 저장 (1209-SV02).

수집기가 보낸 세션 메타와 턴 묶음을 검증·마스킹해 conversation_turns에 저장한다.
- 조직·기기·커넥터는 credential 바인딩에서만 도출한다(본문 주장은 라우터가 거부).
- 본문은 서버에서도 같은 규칙으로 한 번 더 마스킹한다(redaction.redact_secrets).
- content_hash는 서버가 마스킹 후 계산한다(클라이언트 값을 신뢰하지 않는다).
- 도구 실행 결과 필드는 받지 않는다(허용 필드만 읽는다).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..redaction import redact_secrets
from ..store.util import _iso, _now
from . import ingestion

# in_progress: 수집기가 아직 끝났는지 확정하지 못한 세션의 마지막 턴을 먼저 보낸 것.
# 확정되면 같은 turn_key로 원래 상태가 다시 와서 덮어쓴다. 검색·임베딩은 complete만 쓴다.
TURN_STATUSES = frozenset(
    {
        "complete",
        "aborted",
        "no_final",
        "incomplete_tool",
        "no_final_incomplete_tool",
        "in_progress",
    }
)
_ID_MAX = 256
# 에이전트/세션 라벨 상한 — client_name·surface·provider_family는 agents 행에
# 그대로 저장되고 agent 행은 purge되지 않는다. 상한이 없으면 커넥터 하나가
# 긴 이름을 계속 바꿔 DB를 고갈시킬 수 있다(스토리지 증폭).
_LABEL_MAX = 128
# turn_no 상한 — SQLite INTEGER(64비트) 넘침을 사전 차단하고 JS 안전 정수 범위에
# 머문다. 위반은 500(internal_error)이 아니라 턴 단위 validation 거부다.
_TURN_NO_MAX = 2_147_483_647


class ConversationEnvelopeError(ValueError):
    """배치 전체를 거부해야 하는 봉투 오류(422)."""


def _text(value: Any, field: str, max_chars: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if len(value) > max_chars:
        raise ValueError(f"{field} exceeds {max_chars} chars")
    return redact_secrets(value)


def _content_hash(fields: dict[str, Any]) -> str:
    raw = json.dumps(
        [
            fields["user_text"],
            fields["commentary_text"],
            fields["final_answer_text"],
            fields["status"],
            fields["parent_external_session_id"],
            fields["branch_turn_no"],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_turn(item: Any, max_chars: int) -> tuple[str, dict[str, Any]]:
    """턴 하나 검증·마스킹 → (turn_key, fields). 위반 시 ValueError."""
    if not isinstance(item, dict):
        raise ValueError("turn must be an object")
    turn_key = item.get("turn_key")
    if not isinstance(turn_key, str) or not turn_key.strip():
        raise ValueError("turn_key must be a non-empty string")
    if len(turn_key) > _ID_MAX:
        raise ValueError(f"turn_key exceeds {_ID_MAX} chars")
    turn_no = item.get("turn_no")
    if (
        isinstance(turn_no, bool)
        or not isinstance(turn_no, int)
        or not 1 <= turn_no <= _TURN_NO_MAX
    ):
        raise ValueError(f"turn_no must be an integer in 1..{_TURN_NO_MAX}")
    status = item.get("status", "complete")
    if status not in TURN_STATUSES:
        raise ValueError("status is not a known turn status")
    user_text = _text(item.get("user_text"), "user_text", max_chars)
    final_text = _text(item.get("final_answer_text"), "final_answer_text", max_chars)
    commentary = item.get("commentary_text")
    if isinstance(commentary, list):  # 안내문 여러 개를 줄바꿈으로 합쳐 받는 것도 허용
        if not all(isinstance(c, str) for c in commentary):
            raise ValueError("commentary_text must be a string")
        commentary = "\n\n".join(commentary)
    commentary_text = _text(commentary, "commentary_text", max_chars)
    if not (user_text.strip() or final_text.strip() or commentary_text.strip()):
        raise ValueError("turn has no text")
    occurred = item.get("occurred_at", "")
    if not isinstance(occurred, str) or len(occurred) > 64:
        raise ValueError("occurred_at must be a string up to 64 chars")
    branch_turn_no = item.get("branch_turn_no")
    if branch_turn_no is not None and (
        isinstance(branch_turn_no, bool)
        or not isinstance(branch_turn_no, int)
        or not 1 <= branch_turn_no <= _TURN_NO_MAX
    ):
        raise ValueError(f"branch_turn_no must be an integer in 1..{_TURN_NO_MAX}")
    version = item.get("extractor_version", "")
    if not isinstance(version, str) or len(version) > 64:
        raise ValueError("extractor_version must be a string up to 64 chars")
    parent = item.get("parent_external_session_id", "")
    if not isinstance(parent, str) or len(parent) > _ID_MAX:
        raise ValueError("parent_external_session_id must be a string")
    fields: dict[str, Any] = {
        "turn_no": turn_no,
        "user_text": user_text,
        "commentary_text": commentary_text,
        "final_answer_text": final_text,
        "status": status,
        "extractor_version": version,
        "occurred_at": occurred,
        "parent_external_session_id": parent,
        "branch_turn_no": branch_turn_no,
    }
    fields["content_hash"] = _content_hash(fields)
    return turn_key.strip(), fields


def process_turns(
    store: Any,
    *,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    payload: dict[str, Any],
    max_turns: int,
    max_chars: int,
    retention_days: int,
) -> dict[str, Any]:
    """세션 메타와 턴 묶음을 저장한다. 턴마다 inserted|unchanged|updated|rejected.

    봉투 오류는 ConversationEnvelopeError. 개별 턴 오류는 rejected로 보고하고
    나머지는 계속 저장한다(부분 수용)."""
    session_ext = payload.get("session_id")
    if not isinstance(session_ext, str) or not session_ext.strip():
        raise ConversationEnvelopeError("session_id must be a non-empty string")
    session_ext = session_ext.strip()
    if len(session_ext) > _ID_MAX:
        raise ConversationEnvelopeError(f"session_id exceeds {_ID_MAX} chars")
    client_name = payload.get("client_name")
    if not isinstance(client_name, str) or not client_name.strip():
        raise ConversationEnvelopeError("client_name must be a non-empty string")
    if len(client_name.strip()) > _LABEL_MAX:
        raise ConversationEnvelopeError(f"client_name exceeds {_LABEL_MAX} chars")
    turns = payload.get("turns")
    if not isinstance(turns, list):
        raise ConversationEnvelopeError("turns must be an array")
    if len(turns) > max_turns:
        raise ConversationEnvelopeError(f"turns exceeds batch limit of {max_turns}")
    title = payload.get("title", "")
    if not isinstance(title, str):
        raise ConversationEnvelopeError("title must be a string")

    # 이벤트 수집기가 같은 외부 세션 ID로 이미 세션을 만들었다면 그 세션의 agent를 재사용한다 —
    # client_name이 달라 같은 대화가 다른 agent로 갈라지는 것을 막는다.
    agent = None
    session = None
    known = store.find_agent_session_by_external(organization_id, session_ext)
    if known is not None and known.get("external_session_id") == session_ext:
        found = store.get_agent(str(known["agent_id"]))
        if (
            found is not None
            and found.get("organization_id") == organization_id
            and found.get("machine_id") == machine_id
        ):
            agent, session = found, known
    if agent is None:
        agent = ingestion._resolve_agent(
            store,
            organization_id=organization_id,
            machine_id=machine_id,
            connector_id=connector_id,
            event={
                "agent_id": payload.get("agent_id"),
                "_payload_dict": {
                    "client_name": client_name.strip()[:_LABEL_MAX],
                    "surface": str(payload.get("surface") or "")[:_LABEL_MAX],
                    "provider_family": str(payload.get("provider_family") or "")[:_LABEL_MAX],
                    "display_name": str(payload.get("display_name") or "")[:_LABEL_MAX],
                },
                "_received_at": _iso(_now()),
            },
        )
        if agent is None:
            raise ConversationEnvelopeError("agent could not be resolved")
        session = ingestion._resolve_session(
            store,
            organization_id=organization_id,
            agent=agent,
            external_session_id=session_ext,
            received_at=_iso(_now()) or "",
        )
    if title.strip():
        store.touch_agent_session(str(session["id"]), title=redact_secrets(title.strip())[:200])

    results: list[dict[str, Any]] = []
    summary = {"inserted": 0, "unchanged": 0, "updated": 0, "rejected": 0}
    for item in turns:
        key = item.get("turn_key") if isinstance(item, dict) else None
        try:
            turn_key, fields = _validate_turn(item, max_chars)
        except ValueError as e:
            summary["rejected"] += 1
            results.append({"turn_key": key if isinstance(key, str) else None,
                            "status": "rejected", "reason": str(e)})
            continue
        try:
            outcome = store.upsert_conversation_turn(
                organization_id=organization_id,
                agent_id=str(agent["id"]),
                agent_session_id=str(session["id"]),
                connector_id=connector_id,
                turn_key=turn_key,
                fields=fields,
                retention_days=retention_days,
            )
        except Exception:
            summary["rejected"] += 1
            results.append({"turn_key": turn_key, "status": "rejected",
                            "reason": "internal_error"})
            continue
        summary[outcome] += 1
        results.append({"turn_key": turn_key, "status": outcome})
    return {"summary": summary, "results": results,
            "agent_id": str(agent["id"]), "agent_session_id": str(session["id"])}
