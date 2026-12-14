# mypy: disable-error-code="attr-defined"
"""ConversationsMixin — 대화 턴 원문 저장소 (1209-SV02).

conversation_turns는 사용자 요청·안내문(도구 사용 중 중간 진행 문구)·최종 답변을
저장한다. 보존은 세션의 마지막 갱신 시각 기준이며 만료 시 파생 데이터(벡터)와
함께 삭제한다. 도구 실행 결과는 저장하지 않는다.
"""

from __future__ import annotations

import math
import re
from datetime import timedelta
from typing import Any

from .observability._common import _new_id
from .util import _iso, _now

_TURN_COLS = (
    "user_text",
    "commentary_text",
    "final_answer_text",
    "status",
    "content_hash",
    "extractor_version",
    "occurred_at",
    "turn_no",
    "parent_external_session_id",
    "branch_turn_no",
)


class ConversationsMixin:
    def get_conversation_turn(self, agent_session_id: str, turn_key: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM conversation_turns WHERE agent_session_id=? AND turn_key=?",
            (agent_session_id, turn_key),
        ).fetchone()
        return dict(r) if r else None

    def list_conversation_turns(self, agent_session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM conversation_turns WHERE agent_session_id=?"
            " ORDER BY turn_no ASC, id ASC",
            (agent_session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_conversation_turns_page(
        self,
        organization_id: str,
        *,
        session_id: str = "",
        owner_user_id: str | None = None,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """조회 API용 턴 페이지 (conversation-read-v1). 만료 턴은 제외한다.

        session_id가 있으면 그 세션을 (turn_no,id) ASC로, 없으면 조직 최근 턴을
        (updated_at,id) DESC로 돌려준다. owner_user_id가 주어지면 그 사용자가
        소유한 기기의 턴만 남긴다. 값은 전부 바인딩한다."""
        where = ["t.organization_id=?", "t.expires_at>?"]
        params: list[Any] = [organization_id, _iso(_now())]
        if owner_user_id is not None:
            where.append("m.owner_user_id=?")
            params.append(owner_user_id)
        if session_id:
            where.append("t.agent_session_id=?")
            params.append(session_id)
            if cursor is not None:
                where.append("(t.turn_no>? OR (t.turn_no=? AND t.id>?))")
                n = int(cursor[0])
                params.extend([n, n, cursor[1]])
            order = "t.turn_no ASC, t.id ASC"
        else:
            if cursor is not None:
                where.append("(t.updated_at<? OR (t.updated_at=? AND t.id<?))")
                params.extend([cursor[0], cursor[0], cursor[1]])
            order = "t.updated_at DESC, t.id DESC"
        rows = self._conn.execute(
            # 조건절·정렬은 고정 SQL 조각만 이어 붙인다.
            "SELECT t.id,t.agent_session_id,t.turn_no,t.user_text,t.commentary_text,"  # noqa: S608
            "t.final_answer_text,t.status,t.occurred_at,t.updated_at,"
            "s.title AS session_title,a.client_name,c.machine_id"
            " FROM conversation_turns t"
            " LEFT JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id"
            " LEFT JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id"
            " LEFT JOIN agent_sessions s ON s.id=t.agent_session_id"
            " AND s.organization_id=t.organization_id"
            " LEFT JOIN agents a ON a.id=s.agent_id AND a.organization_id=t.organization_id"
            " WHERE " + " AND ".join(where) + f" ORDER BY {order} LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_conversation_turn(
        self,
        *,
        organization_id: str,
        agent_id: str,
        agent_session_id: str,
        connector_id: str,
        turn_key: str,
        fields: dict[str, Any],
        retention_days: int,
    ) -> str:
        """턴 하나를 저장한다. 반환: inserted | unchanged | updated.

        content_hash가 같으면 unchanged(만료 시각도 연장하지 않는다).
        새 턴·내용 변경 시 같은 세션의 모든 턴 만료 시각을 갱신한다 —
        진행 중인 세션의 앞부분이 먼저 지워지지 않게 한다."""
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(days=retention_days))
        existing = self.get_conversation_turn(agent_session_id, turn_key)
        if existing is not None and existing["content_hash"] == fields["content_hash"]:
            return "unchanged"
        with self.tx() as c:
            if existing is None:
                c.execute(
                    "INSERT INTO conversation_turns(id,organization_id,agent_id,"
                    "agent_session_id,connector_id,turn_key,turn_no,user_text,"
                    "commentary_text,final_answer_text,status,content_hash,"
                    "extractor_version,occurred_at,parent_external_session_id,"
                    "branch_turn_no,created_at,updated_at,expires_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        _new_id(),
                        organization_id,
                        agent_id,
                        agent_session_id,
                        connector_id,
                        turn_key,
                        fields["turn_no"],
                        fields["user_text"],
                        fields["commentary_text"],
                        fields["final_answer_text"],
                        fields["status"],
                        fields["content_hash"],
                        fields["extractor_version"],
                        fields["occurred_at"],
                        fields["parent_external_session_id"],
                        fields["branch_turn_no"],
                        now,
                        now,
                        expires,
                    ),
                )
                outcome = "inserted"
            else:
                sets = ",".join(f"{k}=?" for k in _TURN_COLS)
                c.execute(
                    f"UPDATE conversation_turns SET {sets},updated_at=?,expires_at=?"  # noqa: S608 — 고정 컬럼명
                    " WHERE id=?",
                    (*[fields[k] for k in _TURN_COLS], now, expires, existing["id"]),
                )
                outcome = "updated"
            c.execute(
                "UPDATE conversation_turns SET expires_at=? WHERE agent_session_id=?",
                (expires, agent_session_id),
            )
        return outcome

    def purge_expired_conversation_turns(self, now_iso: str | None = None) -> int:
        """expires_at이 지난 턴과 그 파생 벡터를 같은 트랜잭션에서 삭제한다."""
        cutoff = now_iso or _iso(_now())
        tables = self._existing_tables()
        with self.tx() as c:
            if "conversation_turn_vectors" in tables:
                c.execute(
                    "DELETE FROM conversation_turn_vectors WHERE turn_id IN"
                    " (SELECT id FROM conversation_turns WHERE expires_at<?)",
                    (cutoff,),
                )
            if "conversation_turn_vector_versions" in tables:
                c.execute(
                    "DELETE FROM conversation_turn_vector_versions WHERE turn_id IN"
                    " (SELECT id FROM conversation_turns WHERE expires_at<?)",
                    (cutoff,),
                )
            cur = c.execute("DELETE FROM conversation_turns WHERE expires_at<?", (cutoff,))
        return int(getattr(cur, "rowcount", 0) or 0)

    def list_turns_pending_embedding(
        self,
        model: str,
        limit: int = 256,
        now_iso: str | None = None,
        *,
        preprocess_version: str = "legacy",
        turn_ids: list[str] | None = None,
        after: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """임베딩이 없거나 낡은(content_hash 불일치) 완결 턴 — PostgreSQL 전용.

        SQLite·벡터 테이블 없음이면 빈 목록. 오래 갱신되지 않은 턴부터 처리한다."""
        if not getattr(self, "_pg", False):
            return []
        if preprocess_version not in {"legacy", "format-v1"}:
            raise ValueError("unsupported search-text preprocessing version")
        if turn_ids is not None and (
            not isinstance(turn_ids, list) or any(not isinstance(x, str) or not x for x in turn_ids)
        ):
            raise ValueError("invalid backfill turn ids")
        if preprocess_version == "legacy" and turn_ids is not None:
            raise ValueError("bounded backfill requires a new preprocessing version")
        if after is not None and (
            preprocess_version == "legacy"
            or not isinstance(after, tuple)
            or len(after) != 2
            or any(not isinstance(x, str) or not x for x in after)
        ):
            raise ValueError("invalid versioned embedding cursor")
        tables = self._existing_tables()
        if preprocess_version != "legacy":
            if "conversation_turn_vector_versions" not in tables:
                raise RuntimeError("conversation vector versions schema unavailable")
            rows = self._conn.execute(
                "SELECT t.id,t.content_hash,t.user_text,t.final_answer_text,t.updated_at"
                " FROM conversation_turns t"
                " LEFT JOIN conversation_turn_vector_versions v"
                " ON v.turn_id=t.id AND v.model=? AND v.preprocess_version=?"
                " WHERE t.status='complete' AND t.expires_at>?"
                " AND (btrim(t.user_text)<>'' OR btrim(t.final_answer_text)<>'')"
                " AND (v.turn_id IS NULL OR v.content_hash<>t.content_hash)"
                " AND (?::text[] IS NULL OR t.id=ANY(?::text[]))"
                " AND (?::text IS NULL OR (t.updated_at,t.id)>(?::text,?::text))"
                " ORDER BY t.updated_at,t.id LIMIT ?",
                (
                    model,
                    preprocess_version,
                    now_iso or _iso(_now()),
                    turn_ids,
                    turn_ids,
                    after[0] if after else None,
                    after[0] if after else None,
                    after[1] if after else None,
                    int(limit),
                ),
            ).fetchall()
            return [dict(r) for r in rows]
        if "conversation_turn_vectors" not in tables:
            return []
        rows = self._conn.execute(
            "SELECT t.id,t.content_hash,t.user_text,t.final_answer_text"
            " FROM conversation_turns t"
            " LEFT JOIN conversation_turn_vectors v ON v.turn_id=t.id AND v.model=?"
            " WHERE t.status='complete' AND t.expires_at>?"
            " AND (btrim(t.user_text)<>'' OR btrim(t.final_answer_text)<>'')"
            " AND (v.turn_id IS NULL OR v.content_hash<>t.content_hash)"
            " ORDER BY t.updated_at LIMIT ?",
            (model, now_iso or _iso(_now()), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _validate_vector_version(preprocess_version: str, input_hash: str | None = None) -> None:
        if preprocess_version != "format-v1":
            raise ValueError("only format-v1 uses the versioned vector table")
        if input_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", input_hash):
            raise ValueError("invalid embedding input hash")

    def conversation_vector_version_ready(
        self,
        model: str,
        preprocess_version: str,
        organization_id: str,
        *,
        owner_user_id: str | None = None,
    ) -> bool:
        """Do not silently search a partly built version or fall back to legacy.

        Readiness is scoped to the same organization/owner as search, and is
        conservative across that scope (not just the query's date range).
        """
        self._validate_vector_version(preprocess_version)
        params = [
            organization_id,
            _iso(_now()),
            owner_user_id,
            owner_user_id,
            model,
            preprocess_version,
        ]
        row = self._conn.execute(
            "SELECT NOT EXISTS (SELECT 1 FROM conversation_turns t"
            " JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id"
            " JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id"
            " WHERE t.organization_id=? AND t.status='complete' AND t.expires_at>?"
            " AND (btrim(t.user_text)<>'' OR btrim(t.final_answer_text)<>'')"
            " AND (?::text IS NULL OR m.owner_user_id=?)"
            " AND NOT EXISTS (SELECT 1 FROM conversation_turn_vector_versions v"
            " WHERE v.turn_id=t.id AND v.model=? AND v.preprocess_version=?"
            " AND v.content_hash=t.content_hash AND v.dimensions=1536)) AS ready",
            params,
        ).fetchone()
        return bool(row["ready"])

    def upsert_conversation_vector_version(
        self,
        turn_id: str,
        model: str,
        vector: list[float],
        content_hash: str,
        *,
        preprocess_version: str,
        input_hash: str,
    ) -> bool:
        """Write only a new-version row if its source is still current and eligible."""
        self._validate_vector_version(preprocess_version, input_hash)
        if len(vector) != 1536 or not all(math.isfinite(x) for x in vector):
            raise ValueError("invalid conversation embedding")
        literal = "[" + ",".join(repr(float(x)) for x in vector) + "]"
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO conversation_turn_vector_versions"
                " (turn_id,model,preprocess_version,input_hash,content_hash,dimensions,"
                " embedding,created_at)"
                " SELECT t.id,?,?,?,?,1536,?::vector,? FROM conversation_turns t"
                " WHERE t.id=? AND t.content_hash=? AND t.status='complete' AND t.expires_at>?"
                " ON CONFLICT (turn_id,model,preprocess_version) DO UPDATE SET"
                " input_hash=EXCLUDED.input_hash,content_hash=EXCLUDED.content_hash,"
                " dimensions=EXCLUDED.dimensions,embedding=EXCLUDED.embedding,"
                " created_at=EXCLUDED.created_at",
                (
                    model,
                    preprocess_version,
                    input_hash,
                    content_hash,
                    literal,
                    _iso(_now()),
                    turn_id,
                    content_hash,
                    _iso(_now()),
                ),
            )
        return int(cur.rowcount) > 0

    def reuse_legacy_conversation_vector(
        self,
        turn_id: str,
        model: str,
        content_hash: str,
        *,
        preprocess_version: str,
        input_hash: str,
    ) -> bool:
        """Copy a same-turn/model/hash vector after the caller proves equal input.

        No global content lookup: an unrelated owner/organization is never a
        source. The legacy vector and the original text are never modified.
        """
        self._validate_vector_version(preprocess_version, input_hash)
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO conversation_turn_vector_versions"
                " (turn_id,model,preprocess_version,input_hash,content_hash,dimensions,"
                " embedding,created_at)"
                " SELECT v.turn_id,v.model,?,?,v.content_hash,v.dimensions,v.embedding,?"
                " FROM conversation_turn_vectors v JOIN conversation_turns t ON t.id=v.turn_id"
                " WHERE v.turn_id=? AND v.model=? AND v.content_hash=?"
                " AND v.content_hash=t.content_hash AND v.dimensions=1536"
                " AND t.status='complete' AND t.expires_at>?"
                " ON CONFLICT (turn_id,model,preprocess_version) DO UPDATE SET"
                " input_hash=EXCLUDED.input_hash,content_hash=EXCLUDED.content_hash,"
                " dimensions=EXCLUDED.dimensions,embedding=EXCLUDED.embedding,"
                " created_at=EXCLUDED.created_at",
                (
                    preprocess_version,
                    input_hash,
                    _iso(_now()),
                    turn_id,
                    model,
                    content_hash,
                    _iso(_now()),
                ),
            )
        return int(cur.rowcount) > 0

    def upsert_conversation_vector(
        self,
        turn_id: str,
        model: str,
        vector: list[float],
        content_hash: str,
    ) -> None:
        """(turn_id, model) 벡터를 쓴다 — PostgreSQL 전용. 차원 검증은 호출부 책임."""
        literal = "[" + ",".join(repr(float(x)) for x in vector) + "]"
        with self.tx() as c:
            c.execute(
                "INSERT INTO conversation_turn_vectors"
                "(turn_id,model,dimensions,embedding,content_hash,created_at)"
                " VALUES(?,?,?,?::vector,?,?)"
                " ON CONFLICT (turn_id,model) DO UPDATE SET"
                " dimensions=EXCLUDED.dimensions,embedding=EXCLUDED.embedding,"
                " content_hash=EXCLUDED.content_hash,created_at=EXCLUDED.created_at",
                (turn_id, model, len(vector), literal, content_hash, _iso(_now())),
            )

    def list_turns_pending_chunks(
        self, model: str, version: str, limit: int = 64
    ) -> list[dict[str, Any]]:
        if not self._pg:
            return []
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT t.id,t.content_hash,t.user_text,t.final_answer_text,t.updated_at"
                " FROM conversation_turns t WHERE t.status='complete' AND t.expires_at>?"
                " AND (btrim(t.user_text)<>'' OR btrim(t.final_answer_text)<>'')"
                " AND NOT EXISTS (SELECT 1 FROM conversation_search_chunks k"
                " WHERE k.turn_id=t.id AND k.model=? AND k.chunk_version=?"
                " AND k.content_hash=t.content_hash GROUP BY k.turn_id"
                " HAVING count(*)=max(k.chunk_count)) ORDER BY t.updated_at,t.id LIMIT ?",
                (_iso(_now()), model, version, int(limit)),
            ).fetchall()
        ]

    def cached_conversation_chunk_vectors(
        self,
        turn_id: str,
        model: str,
        content_hash: str,
        legacy_input_hash: str,
    ) -> dict[str, list[float]]:
        # Exact input reuse stays within the same turn/model; stale legacy has no input hash.
        import json

        rows = self._conn.execute(
            "SELECT input_hash,embedding::text AS vector FROM conversation_search_chunks"
            " WHERE turn_id=? AND model=? UNION ALL"
            " SELECT input_hash,embedding::text FROM conversation_turn_vector_versions"
            " WHERE turn_id=? AND model=? AND content_hash=? UNION ALL"
            " SELECT ?,embedding::text FROM conversation_turn_vectors"
            " WHERE turn_id=? AND model=? AND content_hash=?",
            (
                turn_id,
                model,
                turn_id,
                model,
                content_hash,
                legacy_input_hash,
                turn_id,
                model,
                content_hash,
            ),
        ).fetchall()
        return {r["input_hash"]: json.loads(r["vector"]) for r in rows}

    def insert_conversation_chunks(
        self,
        turn_id: str,
        model: str,
        version: str,
        content_hash: str,
        chunks: list[dict[str, Any]],
        vectors: dict[str, list[float]],
    ) -> bool:
        # Lock and recheck the source after the external API; no source/vector replacement.
        with self.tx() as c:
            source = c.execute(
                "SELECT id FROM conversation_turns WHERE id=? AND content_hash=?"
                " AND status='complete' AND expires_at>? FOR SHARE",
                (turn_id, content_hash, _iso(_now())),
            ).fetchone()
            if not source:
                return False
            values: list[Any] = []
            for item in chunks:
                v = vectors[item["input_hash"]]
                literal = "[" + ",".join(repr(float(x)) for x in v) + "]"
                values.extend(
                    (
                        turn_id,
                        model,
                        version,
                        content_hash,
                        item["chunk_index"],
                        len(chunks),
                        item["start_char"],
                        item["end_char"],
                        item["chunk_text"],
                        item["input_hash"],
                        literal,
                        _iso(_now()),
                    )
                )
            if chunks:
                c.execute(
                    "INSERT INTO conversation_search_chunks"  # noqa: S608 -- fixed placeholders only
                    " (turn_id,model,chunk_version,content_hash,chunk_index,chunk_count,"
                    " start_char,end_char,chunk_text,input_hash,embedding,created_at) VALUES "
                    + ",".join("(?,?,?,?,?,?,?,?,?,?,?::vector,?)" for _ in chunks)
                    + " ON CONFLICT DO NOTHING",
                    values,
                )
        return True
