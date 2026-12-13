"""대화 턴 임베딩 스캔 (1209-SV05-E2, 20번 계약안).

완결(complete) 턴 중 벡터가 없거나 낡은 것을 찾아 임베딩해 저장한다.
임베딩 텍스트는 서버·수집기가 이미 마스킹한 요청 + 최종 답변이다
(안내문 제외). PostgreSQL(pgvector) 전용 — SQLite·미설정이면 건너뛴다.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any

from ..llm.embed import (
    SEARCH_TEXT_VERSION,
    conversation_text_version,
    embed_texts,
    embedding_settings,
    normalize_search_text,
)

logger = logging.getLogger("agentcenter.services.conversation_embedding")

EXPECTED_DIMENSIONS = 1536  # conversation_turn_vectors.embedding vector(1536)
MAX_EMBED_CHARS = 6000  # 길이 상한 — 긴 턴은 앞부분만(D14)


@dataclass
class EmbedStats:
    selected: int = 0
    embedded: int = 0
    skipped_dim: int = 0
    failed: int = 0
    reused: int = 0
    skipped_stale: int = 0
    skipped_empty: int = 0
    deferred: int = 0
    next_cursor: tuple[str, str] | None = None


def build_embed_text(turn: dict[str, Any], *, preprocess_version: str = "legacy") -> str:
    """Build the input for an explicit, immutable preprocessing version.

    Source text/hash is never changed. Versioned storage and query wiring must
    be in place before enabling format-v1 in live embedding workers.
    """
    if preprocess_version not in {"legacy", SEARCH_TEXT_VERSION}:
        raise ValueError("unsupported search-text preprocessing version")
    user = str(turn.get("user_text") or "")
    answer = str(turn.get("final_answer_text") or "")
    if preprocess_version == SEARCH_TEXT_VERSION:
        user, answer = normalize_search_text(user), normalize_search_text(answer)
    else:
        user, answer = user.strip(), answer.strip()
    return "\n\n".join(p for p in (user, answer) if p)[:MAX_EMBED_CHARS]


def embed_pending_turns(
    store: Any,
    settings: Any,
    *,
    limit: int = 256,
    turn_ids: list[str] | None = None,
    after: tuple[str, str] | None = None,
) -> EmbedStats:
    stats = EmbedStats()
    version = conversation_text_version(settings)
    reuse_only = bool(getattr(settings, "conversation_embedding_reuse_only", False))
    if reuse_only and (
        version != SEARCH_TEXT_VERSION
        or not getattr(settings, "conversation_reuse_legacy_vectors", False)
    ):
        raise ValueError("reuse-only requires format-v1 and legacy vector reuse")
    if after is not None and not reuse_only:
        raise ValueError("embedding cursor requires reuse-only mode")
    cfg = None
    if reuse_only:
        # Local vector copying does not require API credentials or an endpoint.
        model = str(getattr(settings, "llm_embedding_model", "") or "").strip()
        if not model:
            return stats
    else:
        cfg = embedding_settings(settings)
        if cfg is None:
            return stats
        base_url, api_key, model = cfg
    if version == "legacy":
        if turn_ids is not None:
            raise ValueError("bounded backfill requires a new preprocessing version")
        turns = store.list_turns_pending_embedding(model, limit)
    else:
        cursor_args = {"after": after} if reuse_only else {}
        turns = store.list_turns_pending_embedding(
            model,
            limit,
            preprocess_version=version,
            turn_ids=turn_ids,
            **cursor_args,
        )
    stats.selected = len(turns)
    if not turns:
        return stats
    if reuse_only and len(turns) == limit:
        last = turns[-1]
        stats.next_cursor = (str(last["updated_at"]), str(last["id"]))
    if version != "legacy":
        pending, texts = [], []
        for turn in turns:
            text = build_embed_text(turn, preprocess_version=version)
            if not text:
                stats.skipped_empty += 1
                continue
            if getattr(settings, "conversation_reuse_legacy_vectors", False) and (
                text == build_embed_text(turn)
            ):
                try:
                    if store.reuse_legacy_conversation_vector(
                        str(turn["id"]),
                        model,
                        str(turn["content_hash"]),
                        preprocess_version=version,
                        input_hash=hashlib.sha256(text.encode()).hexdigest(),
                    ):
                        stats.reused += 1
                        continue
                except Exception:
                    # Storage failure must not trigger a paid re-embedding.
                    stats.failed += 1
                    continue
            if reuse_only:
                stats.deferred += 1
                continue
            pending.append(turn)
            texts.append(text)
        turns = pending
        if not turns:
            return stats
    else:
        texts = [build_embed_text(t) for t in turns]
    # Final guard: this mode may copy locally, but must never enter the API path.
    if reuse_only:
        return stats
    assert cfg is not None
    base_url, api_key, model = cfg
    vectors = embed_texts(base_url=base_url, api_key=api_key, model=model, texts=texts)
    if vectors is None or len(vectors) != len(turns):
        stats.failed += len(turns)
        return stats
    for turn, vec, text in zip(turns, vectors, texts, strict=True):
        if len(vec) != EXPECTED_DIMENSIONS:
            stats.skipped_dim += 1
            logger.error(
                "conversation embedding dimension mismatch turn=%s dims=%d",
                turn["id"],
                len(vec),
            )
            continue
        try:
            if version == "legacy":
                store.upsert_conversation_vector(
                    str(turn["id"]), model, vec, str(turn["content_hash"])
                )
            elif not store.upsert_conversation_vector_version(
                str(turn["id"]),
                model,
                vec,
                str(turn["content_hash"]),
                preprocess_version=version,
                input_hash=hashlib.sha256(text.encode()).hexdigest(),
            ):
                stats.skipped_stale += 1
                continue
            stats.embedded += 1
        except Exception:
            stats.failed += 1
            logger.warning("conversation vector upsert failed turn=%s", turn["id"], exc_info=True)
    return stats
