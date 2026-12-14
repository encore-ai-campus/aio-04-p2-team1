"""세션 메모리 compaction — US3 (spec 012, FR-006).

runtime_messages가 임계치(메시지 수 또는 토큰 추정치)를 넘으면 오래된
비-system 메시지를 요약 1건으로 대체한다: 원본 행은 compacted=1로
표시되고(storeio.mark_messages_compacted), 요약은 새 메시지로 추가된다.
LLM provider가 있으면 complete()로 요약하고, 없거나 실패하면 결정적
발췌 요약으로 폴백한다 — 요약 실패 시 compaction을 건너뛴다
(null-honest: 내용을 지어내지 않는다).

주의: append_runtime_message는 seq를 MAX+1로 부여하므로 요약 행은
시간 순서상 최근 메시지 뒤에 놓인다 — 모델 입장에서는 최신 컨텍스트
다음에 "이전 세션 요약"이 오는 형태라 의도된 배치다.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import storeio

logger = logging.getLogger("agentcenter.runtime.memory")

DEFAULT_MAX_MESSAGES = 40
DEFAULT_MAX_TOKENS = 16000  # 문자/4 추정치 기준
DEFAULT_RECENT_MESSAGES = 8
SUMMARY_MAX_CHARS = 4000
_TRANSCRIPT_PER_MSG = 400
_TRANSCRIPT_MAX_CHARS = 12000

_SUMMARY_SYSTEM = (
    "Summarize the following conversation history for an AI agent's "
    "long-term session memory. Preserve facts, decisions, tool outcomes, "
    "and open questions. Be concise. Output plain text only."
)


def _int_setting(agent_def: dict[str, Any], key: str, default: int) -> int:
    try:
        return max(0, int(agent_def.get(key) or default))
    except (TypeError, ValueError):
        return default


def _est_tokens(rows: list[dict[str, Any]]) -> int:
    """거친 토큰 추정 — content+tool_calls 문자량 / 4."""
    total = 0
    for r in rows:
        total += len(str(r.get("content") or ""))
        tc = r.get("tool_calls")
        if tc:
            total += len(tc) if isinstance(tc, str) else len(json.dumps(tc, default=str))
    return total // 4


def _render_transcript(rows: list[dict[str, Any]]) -> str:
    lines = []
    for r in rows:
        role = str(r.get("role") or "?")
        content = str(r.get("content") or "").strip()
        tc = r.get("tool_calls")
        note = f" (tool_calls={len(tc)})" if tc else ""
        if content:
            lines.append(f"{role}: {content[:_TRANSCRIPT_PER_MSG]}{note}")
        elif note:
            lines.append(f"{role}:{note}")
    return "\n".join(lines)[:_TRANSCRIPT_MAX_CHARS]


def _deterministic_summary(rows: list[dict[str, Any]]) -> str:
    """LLM 없이 가능한 결정적 요약 — 원문 발췌만 나열(null-honest)."""
    lines = ["[excerpts of earlier turns — verbatim content compacted]"]
    for r in rows:
        role = str(r.get("role") or "?")
        content = str(r.get("content") or "").strip()
        tc = r.get("tool_calls")
        if content:
            note = f" (+{len(tc)} tool_calls)" if tc else ""
            lines.append(f"{role}: {content[:200]}{note}")
    if len(lines) == 1:
        return ""  # 요약할 내용이 없으면 compaction도 하지 않는다
    return "\n".join(lines)[:SUMMARY_MAX_CHARS]


def _summarize(
    rows: list[dict[str, Any]], *, provider: Any, model_cfg: Any
) -> str:
    """provider.complete 우선, 실패·부재 시 결정적 발췌로 폴백."""
    complete = getattr(provider, "complete", None) if provider is not None else None
    if callable(complete) and model_cfg is not None:
        try:
            text, _usage = complete(
                model=model_cfg,
                system=_SUMMARY_SYSTEM,
                user=_render_transcript(rows),
            )
            out = str(text or "").strip()
            if out:
                return out[:SUMMARY_MAX_CHARS]
        except Exception as e:
            logger.info("runtime memory llm summary failed: %s", e)
    return _deterministic_summary(rows)


def maybe_compact(
    store: Any,
    *,
    organization_id: str = "",
    session_id: str,
    run_id: str = "",
    agent_def: dict[str, Any] | None = None,
    provider: Any = None,
    model_cfg: Any = None,
) -> bool:
    """세션 메시지가 임계를 넘으면 이전 턴을 요약으로 compaction한다.

    반환: compaction을 수행했으면 True. 어떤 실패도 run을 죽이지 않는다 —
    예외는 warning 로그 후 False(요약 불가 시 원문 유지)."""
    try:
        if not session_id:
            return False
        agent_def = agent_def or {}
        max_messages = _int_setting(agent_def, "memory_max_messages", DEFAULT_MAX_MESSAGES)
        max_tokens = _int_setting(agent_def, "memory_max_tokens", DEFAULT_MAX_TOKENS)
        recent_n = _int_setting(agent_def, "memory_recent_messages", DEFAULT_RECENT_MESSAGES)

        rows = storeio.load_runtime_messages(
            store, session_id, organization_id=organization_id, limit=1000
        )
        active = [r for r in rows if not r.get("compacted")]
        if len(active) <= max_messages and _est_tokens(active) <= max_tokens:
            return False
        keep = min(recent_n, max(0, len(active) - 1))
        old = [
            r for r in active[: len(active) - keep]
            if str(r.get("role") or "") != "system"
        ]
        if not old:
            return False
        summary = _summarize(old, provider=provider, model_cfg=model_cfg)
        if not summary:
            return False
        storeio.append_runtime_message(
            store,
            organization_id=organization_id,
            session_id=session_id,
            run_id=run_id,
            role="user",
            content=(
                "[compacted session history — earlier turns summarized]\n"
                f"{summary}"
            ),
        )
        cutoff = max(int(r.get("seq") or 0) for r in old)
        marked = storeio.mark_messages_compacted(
            store, session_id, cutoff, organization_id=organization_id
        )
        logger.info(
            "runtime memory compacted session=%s run=%s marked=%d",
            session_id, run_id, marked,
        )
        return True
    except Exception as e:
        logger.warning("runtime memory compaction skipped session=%s: %s", session_id, e)
        return False
