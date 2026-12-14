# mypy: disable-error-code="attr-defined"
"""RuntimeCorpusStoreMixin — corpus_documents·corpus_chunks.

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
corpus_documents / corpus_chunks 섹션."""

from __future__ import annotations

from typing import Any

from ._common import _clamp_limit, _iso, _j, _new_id, _now


class RuntimeCorpusStoreMixin:
    # ---- corpus_documents / corpus_chunks ----

    def upsert_corpus_document(
        self,
        organization_id: str,
        *,
        title: str,
        content_hash: str,
        source_ref: str = "",
    ) -> dict[str, Any]:
        """문서 upsert — source_ref가 있으면 (org,source_ref)로 dedupe한다.

        - 같은 source_ref + 같은 content_hash → 제목만 갱신하고 기존
          청크를 보존한다(재임베딩 불필요).
        - 같은 source_ref + 다른 content_hash → content_hash·chunk_count=0
          갱신 + 기존 청크 삭제(드리프트 재수집 — 호출부가 insert_corpus_
          chunks로 새 청크를 넣는다).
        - source_ref='' → 매번 새 문서(UNIQUE 대상 아님).
        """
        now = _iso(_now())
        existing: dict[str, Any] | None = None
        if source_ref:
            r = self._conn.execute(
                "SELECT * FROM corpus_documents WHERE organization_id=? AND source_ref=?",
                (organization_id, source_ref),
            ).fetchone()
            existing = dict(r) if r else None
        with self.tx() as c:
            if existing is not None:
                if existing["content_hash"] == content_hash:
                    c.execute(
                        "UPDATE corpus_documents SET title=?, updated_at=? WHERE id=?",
                        (title, now, existing["id"]),
                    )
                else:
                    c.execute(
                        "UPDATE corpus_documents SET title=?, content_hash=?,"
                        " chunk_count=0, updated_at=? WHERE id=?",
                        (title, content_hash, now, existing["id"]),
                    )
                    c.execute(
                        "DELETE FROM corpus_chunks WHERE document_id=?",
                        (existing["id"],),
                    )
                doc_id = str(existing["id"])
            else:
                doc_id = _new_id()
                c.execute(
                    "INSERT INTO corpus_documents(id,organization_id,title,"
                    "source_ref,content_hash,chunk_count,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,0,?,?)",
                    (
                        doc_id,
                        organization_id,
                        title,
                        source_ref,
                        content_hash,
                        now,
                        now,
                    ),
                )
        row = self._conn.execute("SELECT * FROM corpus_documents WHERE id=?", (doc_id,)).fetchone()
        assert row is not None
        return dict(row)

    def list_corpus_documents(
        self,
        organization_id: str,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """문서 목록 — created_at,id ASC (서비스 계층 keyset 커서와 정합)."""
        n = _clamp_limit(limit, default=200, maximum=1000)
        rows = self._conn.execute(
            "SELECT * FROM corpus_documents WHERE organization_id=?"
            " ORDER BY created_at ASC, id ASC LIMIT ?",
            (organization_id, n),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_corpus_document(self, document_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM corpus_documents WHERE id=?", (document_id,)
        ).fetchone()
        return dict(r) if r else None

    def find_corpus_document_by_source(
        self, organization_id: str, source_ref: str
    ) -> dict[str, Any] | None:
        if not source_ref:
            return None
        r = self._conn.execute(
            "SELECT * FROM corpus_documents WHERE organization_id=? AND source_ref=?",
            (organization_id, source_ref),
        ).fetchone()
        return dict(r) if r else None

    def delete_corpus_document(self, document_id: str) -> bool:
        """문서 삭제 — FK가 없으므로 청크를 같은 tx에서 수동 cascade한다."""
        with self.tx() as c:
            c.execute("DELETE FROM corpus_chunks WHERE document_id=?", (document_id,))
            cur = c.execute("DELETE FROM corpus_documents WHERE id=?", (document_id,))
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    def insert_corpus_chunks(
        self,
        document_id: str,
        organization_id: str,
        chunks: list[dict[str, Any]],
    ) -> int:
        """청크 일괄 삽입 — 각 항목 {chunk_index, content, embedding?}.
        삽입 후 문서의 chunk_count를 실제 행 수로 맞춘다. 삽입 행 수 반환."""
        now = _iso(_now())
        vec_ready = self._corpus_vec_ready()
        with self.tx() as c:
            for ch in chunks:
                chunk_id = _new_id()
                c.execute(
                    "INSERT INTO corpus_chunks(id,document_id,organization_id,"
                    "chunk_index,content,embedding,created_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        chunk_id,
                        document_id,
                        organization_id,
                        int(ch.get("chunk_index", 0)),
                        str(ch.get("content") or ""),
                        _j(ch.get("embedding"), "") if ch.get("embedding") else "",
                        now,
                    ),
                )
                emb = ch.get("embedding")
                if vec_ready and isinstance(emb, dict):
                    vector = emb.get("vector")
                    if isinstance(vector, list) and len(vector) == 1536:
                        c.execute(
                            "UPDATE corpus_chunks SET embedding_vec=?::vector,"
                            "embedding_model=? WHERE id=?",
                            (
                                "[" + ",".join(repr(float(x)) for x in vector) + "]",
                                str(emb.get("model") or "unknown"),
                                chunk_id,
                            ),
                        )
            c.execute(
                "UPDATE corpus_documents SET chunk_count="
                "(SELECT COUNT(*) FROM corpus_chunks WHERE document_id=?)"
                ", updated_at=? WHERE id=?",
                (document_id, now, document_id),
            )
        return len(chunks)

    def _corpus_vec_ready(self) -> bool:
        """PostgreSQL이고 corpus_chunks.embedding_vec 컬럼이 있으면 True(결과 캐시)."""
        cached = getattr(self, "_corpus_vec_cache", None)
        if cached is not None:
            return bool(cached)
        ready = False
        if getattr(self, "_pg", False):
            try:
                row = self._conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_name='corpus_chunks'"
                    " AND column_name='embedding_vec' AND table_schema=current_schema()"
                ).fetchone()
                ready = row is not None
            except Exception:
                ready = False
        if ready:  # 없으면 마이그레이션 직후 다시 확인할 수 있게 캐시하지 않는다.
            self._corpus_vec_cache = True
        return ready

    def search_corpus_vectors(
        self, organization_id: str, vector: list[float], model: str, *, top_k: int = 5
    ) -> list[dict[str, Any]] | None:
        """pgvector 코사인 검색(조직·모델 조건을 SQL에 둔다). 사용 불가면 None.

        score = 1 − 코사인 거리(D18). None이면 호출부가 Python 검색으로 폴백한다."""
        if len(vector) != 1536 or not model or not self._corpus_vec_ready():
            return None
        literal = "[" + ",".join(repr(float(x)) for x in vector) + "]"
        try:
            with self.tx() as c:
                c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                rows = c.execute(
                    "SELECT id,document_id,organization_id,chunk_index,content,"
                    " 1-(embedding_vec <=> ?::vector) AS score FROM corpus_chunks"
                    " WHERE organization_id=? AND embedding_model=?"
                    " AND embedding_vec IS NOT NULL"
                    " ORDER BY embedding_vec <=> ?::vector LIMIT ?",
                    (literal, organization_id, model, literal, max(1, int(top_k))),
                ).fetchall()
        except Exception:
            return None
        return [dict(r) for r in rows]

    def list_corpus_chunks(
        self, document_id: str, *, organization_id: str = ""
    ) -> list[dict[str, Any]]:
        """문서의 청크 — chunk_index ASC 순."""
        sql = "SELECT * FROM corpus_chunks WHERE document_id=?"
        params: list[Any] = [document_id]
        if organization_id:
            sql += " AND organization_id=?"
            params.append(organization_id)
        sql += " ORDER BY chunk_index ASC, id ASC"
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_corpus_chunks_with_embeddings(
        self, organization_id: str, *, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """임베딩이 있는 청크 전체 — retrieval 스캔용(org 범위)."""
        n = _clamp_limit(limit, default=1000, maximum=10000)
        rows = self._conn.execute(
            "SELECT * FROM corpus_chunks WHERE organization_id=?"
            " AND embedding<>'' ORDER BY document_id, chunk_index LIMIT ?",
            (organization_id, n),
        ).fetchall()
        return [dict(r) for r in rows]

    def iter_corpus_chunks_with_embeddings(
        self, organization_id: str, *, limit: int = 1000, batch: int = 500
    ) -> Any:
        """임베딩 청크 스캔 제너레이터 — LIMIT/OFFSET 배치 fetch로
        피크 메모리를 batch 행 분량으로 제한한다(rag 검색용).

        embedding JSON이 청크당 수 KB라 전체를 한 번에 fetchall하면
        org당 최대 ~10k행×수KB가 메모리에 올라간다. 각 배치는 독립
        execute라 PG/SQLite 모두 배치 경계에서 커넥션을 놓는다."""
        n = _clamp_limit(limit, default=1000, maximum=10000)
        size = max(1, int(batch))
        offset = 0
        while offset < n:
            take = min(size, n - offset)
            rows = self._conn.execute(
                "SELECT * FROM corpus_chunks WHERE organization_id=?"
                " AND embedding<>'' ORDER BY document_id, chunk_index"
                " LIMIT ? OFFSET ?",
                (organization_id, take, offset),
            ).fetchall()
            if not rows:
                return
            for r in rows:
                yield dict(r)
            if len(rows) < take:
                return
            offset += len(rows)
