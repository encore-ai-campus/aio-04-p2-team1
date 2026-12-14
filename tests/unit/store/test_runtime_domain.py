"""spec 012 T-store — RuntimeDomainStoreMixin + migration 10 스키마 테스트
(SQLite backend)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agentcenter.store.db import Store

ORG = "org-1"
ORG2 = "org-2"

RUNTIME_TABLES = {
    "agent_definitions",
    "runtime_tools",
    "runtime_sessions",
    "runtime_messages",
    "corpus_documents",
    "corpus_chunks",
}


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "runtime.db")
    yield s
    s.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def test_runtime_tables_and_runs_origin_created(store: Store) -> None:
    tables = _tables(store._conn)
    assert RUNTIME_TABLES <= tables
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert "origin" in cols
    assert "created_by" in cols
    session_cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(runtime_sessions)")}
    assert "created_by" in session_cols
    mig = store.schema_migrations()
    # 버전 번호는 상류 마이그레이션이 끼어들면 밀린다 — 이름으로만 확인한다.
    assert any(m["name"] == "agent_runtime" for m in mig)


def test_agent_definition_crud_and_version_bump(store: Store) -> None:
    d = store.create_agent_definition(
        ORG,
        name="reviewer",
        system_prompt="You review code.",
        model="claude-test",
        tools=["search", "fetch"],
        step_budget=5,
    )
    assert d["version"] == 1
    assert d["enabled"] == 1
    assert d["tools"] == '["search", "fetch"]'

    got = store.get_agent_definition(d["id"])
    assert got is not None and got["name"] == "reviewer"
    assert [x["id"] for x in store.list_agent_definitions(ORG)] == [d["id"]]
    assert store.list_agent_definitions(ORG2) == []

    upd = store.update_agent_definition(d["id"], fields={"model": "claude-new", "step_budget": 3})
    assert upd is not None
    assert upd["version"] == 2
    assert upd["model"] == "claude-new"
    assert upd["step_budget"] == 3

    dis = store.set_agent_definition_enabled(d["id"], False)
    assert dis is not None
    assert dis["enabled"] == 0
    assert dis["version"] == 3
    assert store.list_agent_definitions(ORG, enabled_only=True) == []

    with pytest.raises(ValueError):
        store.update_agent_definition(d["id"], fields={"bogus": 1})


def test_runtime_tool_crud_and_unique_name(store: Store) -> None:
    t = store.create_runtime_tool(
        ORG,
        name="web_search",
        description="search the web",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        executor="http",
        executor_config={"url": "https://example.com"},
        permission_scope="net:read",
        requires_approval=True,
        side_effect="read",
    )
    assert t["requires_approval"] == 1
    assert t["input_schema"].startswith('{"type"')
    assert [x["id"] for x in store.list_runtime_tools(ORG)] == [t["id"]]

    # 같은 org+name 중복은 UNIQUE 위반
    with pytest.raises(sqlite3.IntegrityError):
        store.create_runtime_tool(
            ORG,
            name="web_search",
            description="dup",
            input_schema={},
            executor="builtin:noop",
            permission_scope="local",
        )
    # 다른 org는 같은 이름 허용
    t2 = store.create_runtime_tool(
        ORG2,
        name="web_search",
        description="other org",
        input_schema={},
        executor="builtin:noop",
        permission_scope="local",
    )
    assert t2["organization_id"] == ORG2

    upd = store.update_runtime_tool(t["id"], fields={"enabled": False, "side_effect": "write"})
    assert upd is not None
    assert upd["enabled"] == 0
    assert upd["side_effect"] == "write"

    assert store.delete_runtime_tool(t["id"]) is True
    assert store.get_runtime_tool(t["id"]) is None
    assert store.delete_runtime_tool(t["id"]) is False


def test_runtime_session_messages_seq_order(store: Store) -> None:
    d = store.create_agent_definition(ORG, name="a", system_prompt="s", model="m")
    sess = store.create_runtime_session(ORG, agent_id=d["id"], title="t1")
    assert sess["agent_id"] == d["id"]

    m1 = store.append_runtime_message(ORG, sess["id"], role="user", content="hi")
    m2 = store.append_runtime_message(
        ORG,
        sess["id"],
        role="assistant",
        content="hello",
        tool_calls=[{"id": "c1", "name": "t"}],
    )
    m3 = store.append_runtime_message(
        ORG,
        sess["id"],
        role="tool",
        content="result",
        tool_call_id="c1",
        run_id="run-x",
    )
    assert [m1["seq"], m2["seq"], m3["seq"]] == [1, 2, 3]
    assert m3["run_id"] == "run-x"

    msgs = store.list_runtime_messages(ORG, sess["id"])
    assert [m["seq"] for m in msgs] == [1, 2, 3]
    assert store.list_runtime_messages(ORG, sess["id"], after_seq=1)[0]["seq"] == 2
    # 다른 org는 세션이 안 보인다
    assert store.list_runtime_messages(ORG2, sess["id"]) == []
    with pytest.raises(ValueError):
        store.append_runtime_message(ORG2, sess["id"], role="user")

    n = store.mark_runtime_messages_compacted(ORG, sess["id"], before_seq=3)
    assert n == 2
    compacted = {m["seq"]: m["compacted"] for m in store.list_runtime_messages(ORG, sess["id"])}
    assert compacted == {1: 1, 2: 1, 3: 0}


def test_corpus_document_upsert_and_chunks(store: Store) -> None:
    doc = store.upsert_corpus_document(ORG, title="Doc A", source_ref="src:a", content_hash="h1")
    assert doc["chunk_count"] == 0

    # 같은 source_ref + 같은 hash → 같은 행, 청크 보존
    n = store.insert_corpus_chunks(
        doc["id"],
        ORG,
        [
            {"chunk_index": 0, "content": "c0", "embedding": {"model": "m", "vector": [0.1]}},
            {"chunk_index": 1, "content": "c1"},
        ],
    )
    assert n == 2
    doc = store.get_corpus_document(doc["id"])
    assert doc is not None and doc["chunk_count"] == 2

    again = store.upsert_corpus_document(ORG, title="Doc A2", source_ref="src:a", content_hash="h1")
    assert again["id"] == doc["id"]
    assert len(store.list_corpus_chunks(doc["id"])) == 2

    # 같은 source_ref + 다른 hash → 청크 cascade 삭제 후 재삽입
    changed = store.upsert_corpus_document(
        ORG, title="Doc A3", source_ref="src:a", content_hash="h2"
    )
    assert changed["id"] == doc["id"]
    assert changed["chunk_count"] == 0
    assert store.list_corpus_chunks(doc["id"]) == []
    store.insert_corpus_chunks(
        doc["id"],
        ORG,
        [{"chunk_index": 0, "content": "new", "embedding": {"model": "m", "vector": [1.0]}}],
    )
    assert store.get_corpus_document(doc["id"])["chunk_count"] == 1

    # source_ref=''는 dedupe 대상이 아니다
    e1 = store.upsert_corpus_document(ORG, title="e", content_hash="x")
    e2 = store.upsert_corpus_document(ORG, title="e", content_hash="x")
    assert e1["id"] != e2["id"]

    # 임베딩 있는 청크만 retrieval 목록에
    emb = store.list_corpus_chunks_with_embeddings(ORG)
    assert any(c["embedding"] for c in emb)
    assert all(c["organization_id"] == ORG for c in emb)
    assert store.list_corpus_chunks_with_embeddings(ORG2) == []

    # 다른 org는 같은 source_ref 허용
    other = store.upsert_corpus_document(ORG2, title="Doc A", source_ref="src:a", content_hash="h9")
    assert other["organization_id"] == ORG2

    # 삭제는 청크 cascade
    assert store.delete_corpus_document(doc["id"]) is True
    assert store.list_corpus_chunks(doc["id"]) == []


def test_iter_corpus_chunks_with_embeddings_batches(store: Store) -> None:
    """spec 013 T007 — rag 스캔용 배치 제너레이터: list_*와 동일 행·순서,
    배치 크기를 넘어도 전부 순회한다."""
    doc = store.upsert_corpus_document(ORG, title="D", content_hash="h")
    store.insert_corpus_chunks(
        doc["id"],
        ORG,
        [
            {"chunk_index": i, "content": f"c{i}", "embedding": {"vector": [float(i)]}}
            for i in range(5)
        ],
    )
    store.insert_corpus_chunks(doc["id"], ORG, [{"chunk_index": 9, "content": "noemb"}])
    rows = list(store.iter_corpus_chunks_with_embeddings(ORG, limit=100, batch=2))
    assert [r["chunk_index"] for r in rows] == [0, 1, 2, 3, 4]
    assert all(r["organization_id"] == ORG for r in rows)
    assert list(store.iter_corpus_chunks_with_embeddings(ORG2)) == []


def test_create_runtime_run_projects_to_observability(store: Store) -> None:
    d = store.create_agent_definition(ORG, name="bot", system_prompt="s", model="claude-x")
    sess = store.create_runtime_session(ORG, agent_id=d["id"])
    run = store.create_runtime_run(ORG, runtime_session_id=sess["id"])

    assert run["origin"] == "runtime"
    assert run["status"] == "queued"
    assert run["requested_model"] == "claude-x"
    assert run["external_run_id"] != ""

    # 관제 agent_sessions 미러를 통해 list_runs JOIN에 노출된다
    obs = store.get_agent_session_by_id(run["session_id"])
    assert obs is not None
    assert obs["external_session_id"] == f"runtime:{sess['id']}"
    listed = store.list_runs(ORG, session_id=run["session_id"])
    assert [r["id"] for r in listed] == [run["id"]]
    assert listed[0]["origin"] == "runtime"

    # 같은 세션의 두 번째 run — 미러 행 재사용, UNIQUE 충돌 없음
    run2 = store.create_runtime_run(ORG, runtime_session_id=sess["id"], external_run_id="ext-2")
    assert run2["session_id"] == run["session_id"]
    assert run2["id"] != run["id"]

    # 정의/세션이 다른 org 소속이면 거부
    with pytest.raises(ValueError):
        store.create_runtime_run(ORG2, runtime_session_id=sess["id"])


def test_runtime_creator_is_stored_and_filtered(store: Store) -> None:
    from agentcenter.runtime.conversation.identity import run_actor

    definition = store.create_agent_definition(ORG, name="private", system_prompt="s", model="m")
    first = store.create_runtime_session(ORG, agent_id=definition["id"], created_by="user:a")
    store.create_runtime_session(ORG, agent_id=definition["id"], created_by="user:b")
    assert [row["id"] for row in store.list_runtime_sessions(ORG, created_by="user:a")] == [
        first["id"]
    ]
    run = store.create_runtime_run(ORG, runtime_session_id=first["id"], created_by="user:a")
    assert run["created_by"] == "user:a"
    assert run_actor(store, ORG, str(run["id"])) == "user:a"
    assert run_actor(store, ORG2, str(run["id"])) == ""


def test_runtime_creator_migrates_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    old = Store(path)
    with old.tx() as db:
        db.execute("DELETE FROM schema_migrations WHERE name='runtime_creator'")
        db.execute("ALTER TABLE runs DROP COLUMN created_by")
        db.execute("ALTER TABLE runtime_sessions DROP COLUMN created_by")
    old.close()
    upgraded = Store(path)
    try:
        assert any(row["name"] == "runtime_creator" for row in upgraded.schema_migrations())
        assert "created_by" in {
            row["name"] for row in upgraded._conn.execute("PRAGMA table_info(runs)")
        }
        assert "created_by" in {
            row["name"] for row in upgraded._conn.execute("PRAGMA table_info(runtime_sessions)")
        }
    finally:
        upgraded.close()


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_runtime_messages_get_conversation_retention_expiry(store: Store) -> None:
    """새 runtime message는 conversation retention과 같은 기본 30일 수명을 가진다."""
    d = store.create_agent_definition(ORG, name="retention", system_prompt="s", model="m")
    sess = store.create_runtime_session(ORG, agent_id=d["id"])
    msg = store.append_runtime_message(ORG, sess["id"], role="user", content="private")

    assert msg["expires_at"]
    assert _ts(msg["expires_at"]) - _ts(msg["created_at"]) == timedelta(days=30)


def test_runtime_message_retention_days_is_configurable(tmp_path: Path) -> None:
    store = Store(tmp_path / "custom-retention.db", runtime_message_retention_days=7)
    try:
        d = store.create_agent_definition(ORG, name="retention", system_prompt="s", model="m")
        sess = store.create_runtime_session(ORG, agent_id=d["id"])
        msg = store.append_runtime_message(ORG, sess["id"], role="user", content="private")
        assert _ts(msg["expires_at"]) - _ts(msg["created_at"]) == timedelta(days=7)
    finally:
        store.close()


def test_purge_expired_runtime_messages(store: Store) -> None:
    """만료된 메시지는 지우고 미만료 메시지는 남긴다."""
    d = store.create_agent_definition(ORG, name="purge", system_prompt="s", model="m")
    sess = store.create_runtime_session(ORG, agent_id=d["id"])
    old = store.append_runtime_message(ORG, sess["id"], role="user", content="old")
    fresh = store.append_runtime_message(ORG, sess["id"], role="assistant", content="fresh")
    with store.tx() as db:
        db.execute(
            "UPDATE runtime_messages SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (old["id"],),
        )

    deleted = store.purge_expired_runtime_messages("2026-01-01T00:00:00+00:00")

    assert deleted == 1
    remaining = store.list_runtime_messages(ORG, sess["id"])
    assert [row["id"] for row in remaining] == [fresh["id"]]


def test_purge_expired_runtime_messages_protects_active_sessions(store: Store) -> None:
    """비종단 run이 있는 세션은 실행 중 이력을 잃지 않는다."""
    d = store.create_agent_definition(ORG, name="active", system_prompt="s", model="m")
    sess = store.create_runtime_session(ORG, agent_id=d["id"])
    run = store.create_runtime_run(ORG, runtime_session_id=sess["id"])
    msg = store.append_runtime_message(
        ORG, sess["id"], role="user", content="still needed", run_id=run["id"]
    )
    with store.tx() as db:
        db.execute(
            "UPDATE runtime_messages SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (msg["id"],),
        )

    assert store.purge_expired_runtime_messages("2026-01-01T00:00:00+00:00") == 0
    assert [row["id"] for row in store.list_runtime_messages(ORG, sess["id"])] == [msg["id"]]

    store.update_run_projection(run["id"], status="waiting_input")
    assert store.purge_expired_runtime_messages("2026-01-01T00:00:00+00:00") == 0

    store.update_run_projection(run["id"], status="completed")
    assert store.purge_expired_runtime_messages("2026-01-01T00:00:00+00:00") == 1
    assert store.list_runtime_messages(ORG, sess["id"]) == []


def test_runtime_message_retention_migrates_existing_database(tmp_path: Path) -> None:
    """기존 runtime_messages는 created_at + 현재 retention으로 expires_at을 백필한다."""
    path = tmp_path / "legacy-runtime-retention.db"
    old = Store(path)
    d = old.create_agent_definition(ORG, name="legacy", system_prompt="s", model="m")
    sess = old.create_runtime_session(ORG, agent_id=d["id"])
    with old.tx() as db:
        db.execute("DELETE FROM schema_migrations WHERE name='runtime_message_retention'")
        db.execute("DROP INDEX idx_runtime_messages_expires")
        db.execute("ALTER TABLE runtime_messages DROP COLUMN expires_at")
        db.execute(
            "INSERT INTO runtime_messages(id,session_id,run_id,seq,role,content,"
            "tool_calls,tool_call_id,compacted,created_at)"
            " VALUES('legacy-msg',?,?,0,'user','legacy private','[]','',0,?)",
            (sess["id"], "", "2026-01-01T00:00:00+00:00"),
        )
    old.close()

    upgraded = Store(path, runtime_message_retention_days=7)
    try:
        row = upgraded._conn.execute(
            "SELECT expires_at FROM runtime_messages WHERE id='legacy-msg'"
        ).fetchone()
        assert row is not None
        assert row["expires_at"] == "2026-01-08T00:00:00+00:00"
        assert any(m["name"] == "runtime_message_retention" for m in upgraded.schema_migrations())
    finally:
        upgraded.close()


def test_worker_conversation_purge_also_purges_runtime_messages(store: Store) -> None:
    """워커의 시간제 대화 purge가 runtime_messages retention도 함께 집행한다."""
    from agentcenter.workers.daemon import _maybe_purge_conversations

    d = store.create_agent_definition(ORG, name="worker-purge", system_prompt="s", model="m")
    sess = store.create_runtime_session(ORG, agent_id=d["id"])
    msg = store.append_runtime_message(ORG, sess["id"], role="user", content="expired")
    with store.tx() as db:
        db.execute(
            "UPDATE runtime_messages SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (msg["id"],),
        )

    _maybe_purge_conversations(store, {})

    assert store.list_runtime_messages(ORG, sess["id"]) == []
