"""SV05-DB: corpus_chunks pgvector 전환 — 마이그레이션 장부·SQLite 무영향."""

import json

from agentcenter.store.db import Store

VEC = [0.1] * 1536
EMB = json.dumps({"model": "m", "vector": [1.0, 0.0]})


def test_sqlite_has_no_vec_columns_and_search_falls_back(tmp_path):
    db = Store(tmp_path / "c.db")
    try:
        names = {r["name"] for r in db._conn.execute("PRAGMA table_info(corpus_chunks)")}
        assert "embedding_vec" not in names  # PostgreSQL 전용
        versions = {r["name"]: r["version"] for r in db.schema_migrations()}
        assert versions["corpus_vectors"] == 22
        assert db._corpus_vec_ready() is False
        assert db.search_corpus_vectors("org", VEC, "m") is None
        db.insert_corpus_chunks(
            "d1",
            "org",
            [{"chunk_index": 0, "content": "x", "embedding": {"model": "m", "vector": VEC}}],
        )
        rows = db.list_corpus_chunks_with_embeddings("org")
        assert len(rows) == 1 and json.loads(rows[0]["embedding"])["model"] == "m"
    finally:
        db.close()


def test_mixed_ledger_numbers_are_reconciled(tmp_path):
    """Supabase에서 실제로 생긴 뒤섞인 장부(17 runtime_creator·20 skill_package 등)."""
    path = tmp_path / "mixed.db"
    db = Store(path)
    try:
        with db.tx() as c:
            c.execute("DELETE FROM schema_migrations WHERE version>=17")
            mixed = (
                (17, "runtime_creator"),
                (18, "machine_owner"),
                (20, "skill_package_identity"),
                (21, "conversation_vector_hash"),
                (22, "corpus_vectors"),
            )
            for v, n in mixed:
                c.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (v, n, "2026-12-10"))
    finally:
        db.close()
    db = Store(path)
    try:
        got = {r["name"]: r["version"] for r in db.schema_migrations()}
        assert got["skill_package_identity"] == 17 and got["user_role"] == 18
        assert got["runtime_creator"] == 19 and got["machine_owner"] == 20
        assert got["conversation_vector_hash"] == 21 and got["corpus_vectors"] == 22
    finally:
        db.close()


def test_pre_merge_ledger_numbers_are_moved_up(tmp_path):
    path = tmp_path / "old.db"
    db = Store(path)
    try:
        with db.tx() as c:
            c.execute("DELETE FROM schema_migrations WHERE version IN (17,18,19,20,21)")
            for v, n in (
                (17, "runtime_creator"),
                (18, "machine_owner"),
                (19, "conversation_vector_hash"),
            ):
                c.execute(
                    "INSERT INTO schema_migrations VALUES(?,?,?)", (v, n, "2026-12-10T00:00:00Z")
                )
    finally:
        db.close()
    db = Store(path)
    try:
        got = {r["name"]: r["version"] for r in db.schema_migrations()}
        assert [r["version"] for r in db.schema_migrations()] == sorted(got.values())
        assert got["runtime_creator"] == 19
        assert got["machine_owner"] == 20
        assert got["conversation_vector_hash"] == 21
        assert got["skill_package_identity"] == 17 and got["user_role"] == 18
    finally:
        db.close()


def test_chunk_size_500_overlap_125():
    from agentcenter.runtime import service as svc

    assert (svc._CHUNK_SIZE, svc._CHUNK_OVERLAP) == (500, 125)
    unbroken = "".join(chr(0x4E00 + i) for i in range(900))
    raw_chunks = svc._chunk_text(unbroken)
    assert len(raw_chunks) >= 2 and max(map(len, raw_chunks)) <= 500
    assert all(raw_chunks[i][-125:] == raw_chunks[i + 1][:125] for i in range(len(raw_chunks) - 1))
    text = "\n\n".join(f"문단{i}. " + "가나다라마바사아자차카타파하" * 12 for i in range(8))
    chunks = svc._chunk_text(text)
    assert len(chunks) >= 3 and max(len(c) for c in chunks) <= 500
    assert all(chunks[i][-60:] in chunks[i + 1] for i in range(len(chunks) - 1))
