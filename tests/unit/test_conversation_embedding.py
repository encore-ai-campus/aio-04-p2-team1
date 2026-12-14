"""SV05-E1~E3: 대화 임베딩 스캔·설정 분리·마이그레이션 19."""

from types import SimpleNamespace

import pytest

from agentcenter.config import Settings
from agentcenter.llm.embed import SEARCH_TEXT_VERSION, embedding_settings, normalize_search_text
from agentcenter.services import conversation_embedding as ce
from agentcenter.store.db import Store
from agentcenter.store.migrations import MigrationStoreMixin
from agentcenter.workers import daemon

VEC = [0.1] * ce.EXPECTED_DIMENSIONS


def test_real_chunk_input_preserves_tail_overlap_and_original():
    turn = {"user_text": "질문", "final_answer_text": "```python\n    x = 1\n" + "가나다😀" * 2200}
    original = dict(turn)
    chunks = ce.build_search_chunks(turn)
    text = "\n\n".join(
        ce.normalize_search_text(turn[k]) for k in ("user_text", "final_answer_text")
    )
    assert chunks[-1]["end_char"] == len(text) > 6000
    for index, chunk in enumerate(chunks):
        assert chunk["chunk_text"] == text[chunk["start_char"]:chunk["end_char"]]
        assert len(chunk["chunk_text"]) <= 700
        if index:
            assert chunk["start_char"] == chunks[index - 1]["end_char"] - 105
    assert turn == original


def test_chunk_ingestion_batches_turns_without_legacy_writes(monkeypatch):
    seen = []
    turns = [{"id": str(i), "content_hash": str(i) * 64,
              "user_text": "질문", "final_answer_text": "답변"} for i in [1, 2]]
    class Chunks:
        _pg = True
        def list_turns_pending_chunks(self, *args):
            return turns
        def cached_conversation_chunk_vectors(self, *args):
            return {}
        def insert_conversation_chunks(self, tid, model, version, source_hash, chunks, cache):
            assert version == ce.CHUNK_VERSION and chunks[0]["input_hash"] in cache
            seen.append(tid)
            return True
    calls = []
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: calls.append(kw["texts"]) or [VEC, VEC])
    stats = ce.embed_pending_turns(Chunks(), _settings(conversation_chunk_search_enabled=True))
    assert stats.embedded == 2 and seen == ["1", "2"]
    assert len(calls) == 1 and len(calls[0]) == 2


def _settings(**kw):
    base = dict(
        llm_embedding_model="emb-model",
        embedding_base_url="https://emb.test/v1",
        embedding_api_key="emb-key",
        llm_base_url="https://chat.test/v1",
        llm_api_key="chat-key",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_embedding_settings_are_separate_from_chat():
    assert embedding_settings(_settings()) == ("https://emb.test/v1", "emb-key", "emb-model")
    # 채팅 설정만 있고 임베딩 주소가 없으면 대체하지 않고 꺼진다(D24, 폴백 없음).
    assert embedding_settings(_settings(embedding_base_url="")) is None
    assert embedding_settings(_settings(llm_embedding_model="")) is None


def test_settings_fields_exist_and_default_empty(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_EMBEDDING_API_KEY", raising=False)
    s = Settings(_env_file=None, mode="debug")
    assert s.embedding_base_url == "" and s.embedding_api_key == ""


def test_build_embed_text_excludes_commentary_and_truncates():
    turn = {"user_text": "질문", "commentary_text": "안내", "final_answer_text": "답변"}
    assert ce.build_embed_text(turn) == "질문\n\n답변"
    long = {"user_text": "가" * 10000, "final_answer_text": ""}
    assert len(ce.build_embed_text(long)) == ce.MAX_EMBED_CHARS


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("alpha   beta\n\n\n\nnext\tvalue\t", "alpha beta\n\nnext value"),
        ("\n\nhello\n\n", "hello"),
        ("\r\nalpha\r\nbeta\rgamma\r\n", "alpha\nbeta\ngamma"),
        ("a   b  \nc", "a b  \nc"),
        ("a   b   \nc", "a b  \nc"),
        ("a\u00a0\u202fb\u200b\ufeff", "a b"),
        ("\x1b[31mred\x1b[0m\x00\x07\x7f", "red"),
        ("\x1b]0;window title\x07hello", "hello"),
        ("\u1100\u1161", "가"),
        ("normal\n\n\nnext", "normal\n\nnext"),
        ("# Title   text\n\nnext", "# Title text\n\nnext"),
        ("", ""),
        (" \t\n\n", ""),
    ],
)
def test_search_prose_normalization(text, expected):
    assert normalize_search_text(text) == expected
    assert normalize_search_text(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "```python\n    x = 'a   b'  \n\n\n\n\tprint(x)\n```",
        "~~~text\na   b\n\n\n\nend\n~~~",
        "````python\n```\na   b\n````",
        "```python\na   b\n\n\n",  # Unclosed fence: preserve the rest.
        "    if ready:\n        return 'a   b'  ",
        "    x = 1\n\n\n\n    y = 2",
        "\tif ready:\n\t\treturn 1",
        "Run `echo  hello`   exactly.",
        "Use ``a ` b``   literally.",
        "Use `a\n b   c\nend`   here.",
        "| name | value |\n| --- | --- |\n| a   b | c |",
        "- first   item  \n  continuation  \n    nested   text",
        "1. first   item\n   - child   item",
        "> quoted   text  \n>\n>     x = 1",
        '[ref]: https://example.test "a   b"',
        '{\n"key": "a   b",\n"nested": [1, {"brace": "}"}]\n}',
        '[\n"a   b",\n"c"\n]',
        '{\n"key": "a   b"\n\n\n',  # Incomplete structured data.
        "<pre>\na   b\n\n\n\n</pre>",
        "<div>\ntext   preserved\n</div>",
        "INFO  worker   ready\n2026-12-11  12:00:00  done",
        "PS C:\\work> echo  hello\n$ echo  hello",
        "C:\\some  folder\\file.txt",
        "&#x20;       chunk_size=500,\n&#x20;   )",
        "&#32;    value\n&nbsp;   value",
        "result  =  compute(x)\nprint(  result  )",
        "name    count    state\nworker    3    ready",
    ],
)
def test_search_structures_preserved(text):
    assert normalize_search_text(text) == text
    assert normalize_search_text(normalize_search_text(text)) == text


def test_search_text_version_is_opt_in_and_sources_are_unchanged():
    turn = {"user_text": "a   b", "final_answer_text": "```py\n    x = 1\n```"}
    original = turn.copy()
    legacy = ce.build_embed_text(turn)
    assert legacy.startswith("a   b\n\n")
    assert ce.build_embed_text(turn, preprocess_version=SEARCH_TEXT_VERSION) == (
        "a b\n\n```py\n    x = 1\n```"
    )
    assert turn == original
    assert ce.build_embed_text(turn) == legacy
    with pytest.raises(ValueError, match="unsupported"):
        ce.build_embed_text(turn, preprocess_version="unknown")


def test_mixed_formats_clean_only_prose_and_resume_after_blocks():
    text = "intro   text\n\n\n```py\n    x = 'a   b'\n```\nnext   text\n\n\nend"
    expected = "intro text\n\n```py\n    x = 'a   b'\n```\nnext text\n\nend"
    assert normalize_search_text(text) == expected
    assert normalize_search_text(expected) == expected


def test_json_escaped_quotes_and_html_resume_cleaning():
    text = '{"x": "escaped \\" and }"}\nnext   text\n<pre>\na   b\n</pre>\nlast   text'
    expected = '{"x": "escaped \\" and }"}\nnext text\n<pre>\na   b\n</pre>\nlast text'
    assert normalize_search_text(text) == expected


def test_normalizer_does_not_rewrite_legacy_worker_input(monkeypatch):
    monkeypatch.setattr(ce, "normalize_search_text", lambda _: pytest.fail("legacy normalized"))
    assert ce.build_embed_text({"user_text": "a   b"}) == "a   b"


def test_preprocess_before_limit_recovers_tail_without_changing_budget():
    turn = {"user_text": "word  " * 1001, "final_answer_text": "tail"}
    normalized = ce.build_embed_text(turn, preprocess_version=SEARCH_TEXT_VERSION)
    assert len(normalized) <= ce.MAX_EMBED_CHARS
    assert normalized.endswith("\n\ntail")
    assert not ce.build_embed_text(turn).endswith("tail")


class FakeStore:
    def __init__(self, turns):
        self.turns, self.written = turns, []

    def list_turns_pending_embedding(self, model, limit):
        return self.turns

    def upsert_conversation_vector(self, turn_id, model, vec, content_hash):
        self.written.append((turn_id, model, len(vec), content_hash))


def _turns():
    return [
        {"id": "t1", "content_hash": "h1", "user_text": "q1", "final_answer_text": "a1"},
        {"id": "t2", "content_hash": "h2", "user_text": "q2", "final_answer_text": ""},
    ]


def test_embed_pending_success_uses_embedding_config(monkeypatch):
    seen = {}

    def fake_embed(**kw):
        seen.update(kw)
        return [VEC, VEC]

    monkeypatch.setattr(ce, "embed_texts", fake_embed)
    store = FakeStore(_turns())
    stats = ce.embed_pending_turns(store, _settings())
    assert stats.embedded == 2 and stats.failed == 0
    assert seen["base_url"] == "https://emb.test/v1" and seen["api_key"] == "emb-key"
    assert store.written[0] == ("t1", "emb-model", 1536, "h1")


def test_embed_pending_failure_writes_nothing(monkeypatch):
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: None)
    store = FakeStore(_turns())
    stats = ce.embed_pending_turns(store, _settings())
    assert stats.failed == 2 and store.written == []


def test_embed_pending_wrong_dimension_is_skipped(monkeypatch):
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: [[0.1] * 10, VEC])
    store = FakeStore(_turns())
    stats = ce.embed_pending_turns(store, _settings())
    assert stats.skipped_dim == 1 and stats.embedded == 1
    assert [w[0] for w in store.written] == ["t2"]


def test_embed_pending_disabled_without_config():
    store = FakeStore(_turns())
    assert ce.embed_pending_turns(store, _settings(embedding_base_url="")).selected == 0
    assert store.written == []


def test_sqlite_store_skips_vectors_and_applies_migration_19(tmp_path):
    db = Store(tmp_path / "e.db")
    try:
        assert db.list_turns_pending_embedding("m") == []
        versions = {r["version"] for r in db._conn.execute("SELECT version FROM schema_migrations")}
        assert 19 in versions
        assert 28 in versions
        assert "conversation_turn_vector_versions" not in db._existing_tables()
    finally:
        db.close()


class VersionStore(FakeStore):
    def __init__(self, turns, reusable=()):
        super().__init__(turns)
        self.reusable = set(reusable)
        self.reuse_calls = []
        self.version_calls = []
        self.pending_version = None
        self.stale = False

    def list_turns_pending_embedding(
        self,
        model,
        limit,
        *,
        preprocess_version="legacy",
        turn_ids=None,
        after=None,
    ):
        self.pending_version = preprocess_version
        rows = [t for t in self.turns if turn_ids is None or t["id"] in turn_ids]
        if after is not None:
            rows = [t for t in rows if (t["updated_at"], t["id"]) > after]
        return rows[:limit]

    def reuse_legacy_conversation_vector(self, turn_id, model, content_hash, **kw):
        self.reuse_calls.append((turn_id, model, content_hash, kw))
        return turn_id in self.reusable

    def upsert_conversation_vector_version(self, turn_id, model, vec, content_hash, **kw):
        self.version_calls.append((turn_id, model, content_hash, kw))
        return not self.stale


def version_settings(**kw):
    return _settings(conversation_embedding_preprocess_version=SEARCH_TEXT_VERSION, **kw)


def test_version_build_reuses_equal_input_and_embeds_only_changed(monkeypatch):
    turns = _turns()
    turns[1]["user_text"] = "q2   words"
    store = VersionStore(turns, reusable={"t1"})
    seen = []
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: seen.append(kw["texts"]) or [VEC])
    stats = ce.embed_pending_turns(store, version_settings(conversation_reuse_legacy_vectors=True))
    assert stats.reused == 1 and stats.embedded == 1 and stats.failed == 0
    assert seen == [["q2 words"]]
    assert [x[0] for x in store.reuse_calls] == ["t1"]
    assert store.pending_version == SEARCH_TEXT_VERSION
    assert store.version_calls[0][0] == "t2" and store.written == []
    assert len(store.version_calls[0][-1]["input_hash"]) == 64
    assert store.version_calls[0][-1]["preprocess_version"] == SEARCH_TEXT_VERSION
    assert turns[1]["user_text"] == "q2   words"


def test_version_all_reused_never_calls_embedding_api(monkeypatch):
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    store = VersionStore(_turns(), reusable={"t1", "t2"})
    stats = ce.embed_pending_turns(store, version_settings(conversation_reuse_legacy_vectors=True))
    assert stats.reused == 2 and stats.embedded == 0 and not store.written


def test_reuse_only_copies_without_api_credentials_and_defers_other_inputs(monkeypatch):
    turns = _turns() + [dict(_turns()[0], id="changed", user_text="two   spaces")]
    store = VersionStore(turns, reusable={"t1", "changed"})
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("paid call forbidden"))
    stats = ce.embed_pending_turns(
        store,
        version_settings(
            conversation_reuse_legacy_vectors=True,
            conversation_embedding_reuse_only=True,
            embedding_base_url="",
            embedding_api_key="",
            llm_api_key="",
        ),
    )
    assert (stats.reused, stats.deferred, stats.embedded, stats.failed) == (1, 2, 0, 0)
    assert [c[0] for c in store.reuse_calls] == ["t1", "t2"]
    assert not store.written and not store.version_calls
    assert turns[2]["user_text"] == "two   spaces"


@pytest.mark.parametrize("version,reuse", [("legacy", True), ("format-v1", False)])
def test_reuse_only_invalid_combination_rejected_before_store_or_api(monkeypatch, version, reuse):
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("paid call forbidden"))
    options = dict(
        conversation_embedding_preprocess_version=version,
        conversation_reuse_legacy_vectors=reuse,
        conversation_embedding_reuse_only=True,
    )
    with pytest.raises(ValueError, match="reuse-only"):
        Settings(_env_file=None, mode="debug", **options)
    with pytest.raises(ValueError, match="reuse-only"):
        ce.embed_pending_turns(None, _settings(**options))


def test_reuse_only_storage_failure_never_falls_back_to_api(monkeypatch):
    store = VersionStore(_turns())

    def fail(*a, **kw):
        raise RuntimeError("copy rejected")

    monkeypatch.setattr(store, "reuse_legacy_conversation_vector", fail)
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("paid call forbidden"))
    stats = ce.embed_pending_turns(
        store,
        version_settings(
            conversation_reuse_legacy_vectors=True, conversation_embedding_reuse_only=True
        ),
    )
    assert stats.failed == 2 and stats.embedded == stats.deferred == 0
    assert not store.written and not store.version_calls


def test_reuse_only_pages_past_old_deferred_inputs(monkeypatch):
    turns = [dict(t, updated_at="2026-12-13") for t in _turns()]
    store = VersionStore(turns, reusable={"t2"})
    settings = version_settings(
        conversation_reuse_legacy_vectors=True, conversation_embedding_reuse_only=True
    )
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("paid call forbidden"))
    first = ce.embed_pending_turns(store, settings, limit=1)
    assert first.deferred == 1 and first.next_cursor == ("2026-12-13", "t1")
    second = ce.embed_pending_turns(store, settings, limit=1, after=first.next_cursor)
    assert second.reused == 1 and second.next_cursor == ("2026-12-13", "t2")
    end = ce.embed_pending_turns(store, settings, limit=1, after=second.next_cursor)
    assert end.selected == 0 and end.next_cursor is None


def test_reuse_only_daemon_waits_then_advances_cursor_and_wraps(monkeypatch, caplog):
    settings = version_settings(
        conversation_reuse_legacy_vectors=True, conversation_embedding_reuse_only=True
    )
    calls = []
    results = [
        ce.EmbedStats(deferred=1, next_cursor=("time", "t1")),
        ce.EmbedStats(reused=1),
    ]

    def fake(*a, **kw):
        calls.append(kw.get("after"))
        return results.pop(0)

    monkeypatch.setattr(ce, "embed_pending_turns", fake)
    clock = [100.0]
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock[0])
    state = {}
    with caplog.at_level("INFO", logger="agentcenter.workers.daemon"):
        daemon._maybe_embed_conversations(None, settings, state)
        daemon._maybe_embed_conversations(None, settings, state)
        assert calls == [None]
        assert state["conv_embed_next"] == 130.0 and state["conv_embed_fails"] == 0
        clock[0] = 131.0
        daemon._maybe_embed_conversations(None, settings, state)
    assert calls == [None, ("time", "t1")] and state["conv_embed_cursor"] is None
    assert "deferred=1" in caplog.text and "reused=1" in caplog.text


def test_paid_mode_does_not_accept_reuse_scan_cursor():
    with pytest.raises(ValueError, match="cursor"):
        ce.embed_pending_turns(None, version_settings(), after=("time", "id"))


def test_legacy_reuse_requires_explicit_provenance_opt_in(monkeypatch):
    store = VersionStore(_turns(), reusable={"t1", "t2"})
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: [VEC, VEC])
    stats = ce.embed_pending_turns(store, version_settings())
    assert stats.embedded == 2 and stats.reused == 0 and store.reuse_calls == []
    assert not store.written


def test_reuse_storage_error_does_not_spend_model_tokens(monkeypatch):
    store = VersionStore(_turns())

    def fail(*a, **kw):
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(store, "reuse_legacy_conversation_vector", fail)
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    stats = ce.embed_pending_turns(store, version_settings(conversation_reuse_legacy_vectors=True))
    assert stats.failed == 2 and not store.version_calls


def test_version_changed_source_is_not_saved(monkeypatch):
    store = VersionStore(_turns())
    store.stale = True
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: [VEC, VEC])
    stats = ce.embed_pending_turns(store, version_settings())
    assert stats.skipped_stale == 2 and stats.embedded == 0 and not store.written


def test_invalid_version_is_rejected_before_embedding(monkeypatch):
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    with pytest.raises(ValueError, match="unsupported"):
        ce.embed_pending_turns(
            FakeStore(_turns()),
            _settings(
                conversation_embedding_preprocess_version="unknown",
            ),
        )


def test_empty_normalized_input_never_calls_embedding_api(monkeypatch):
    store = VersionStore([dict(_turns()[0], user_text="\x00", final_answer_text="")])
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    stats = ce.embed_pending_turns(store, version_settings())
    assert stats.skipped_empty == 1 and not store.version_calls


def test_bounded_backfill_only_processes_approved_ids(monkeypatch):
    store = VersionStore(_turns())
    seen = []
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: seen.append(kw["texts"]) or [VEC])
    stats = ce.embed_pending_turns(store, version_settings(), turn_ids=["t2"])
    assert stats.selected == 1 and stats.embedded == 1 and seen == [["q2"]]
    monkeypatch.setattr(ce, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    assert ce.embed_pending_turns(store, version_settings(), turn_ids=[]).selected == 0
    with pytest.raises(ValueError, match="bounded backfill"):
        ce.embed_pending_turns(store, _settings(), turn_ids=["t2"])


def test_version_settings_default_legacy_and_validate():
    s = Settings(_env_file=None, mode="debug")
    assert s.conversation_embedding_preprocess_version == "legacy"
    assert s.conversation_search_preprocess_version == "legacy"
    assert not s.conversation_reuse_legacy_vectors
    assert not s.conversation_embedding_reuse_only
    with pytest.raises(ValueError):
        Settings(_env_file=None, mode="debug", conversation_search_preprocess_version="unknown")


def test_version_migration_only_creates_new_table_and_indexes():
    class DDLStore(MigrationStoreMixin):
        _pg = True

        def __init__(self):
            self.sql = []

        def tx(self):
            from contextlib import nullcontext

            return nullcontext(self)

        def execute(self, sql):
            self.sql.append(sql)

    store = DDLStore()
    assert store._migrate_conversation_vector_versions()
    assert len(store.sql) == 3
    assert all(sql.startswith("CREATE ") for sql in store.sql)
    assert all("conversation_turn_vectors " not in sql for sql in store.sql)
    assert "ON DELETE CASCADE" in store.sql[0]


def test_daemon_backoff_doubles_and_resets(monkeypatch):
    results = [ce.EmbedStats(failed=1), ce.EmbedStats(failed=1), ce.EmbedStats(embedded=1)]
    monkeypatch.setattr(ce, "embed_pending_turns", lambda *a, **k: results.pop(0))
    clock = {"t": 1000.0}
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock["t"])
    state: dict = {}
    daemon._maybe_embed_conversations(None, None, state)
    assert state["conv_embed_next"] == pytest.approx(1000.0 + 10.0)  # 5s * 2^1
    # 대기 중에는 호출하지 않는다.
    daemon._maybe_embed_conversations(None, None, state)
    assert len(results) == 2
    clock["t"] = 1011.0
    daemon._maybe_embed_conversations(None, None, state)
    assert state["conv_embed_next"] == pytest.approx(1011.0 + 20.0)  # 5s * 2^2
    clock["t"] = 1040.0
    daemon._maybe_embed_conversations(None, None, state)
    assert state["conv_embed_fails"] == 0


def test_vector_versions_ledger_number_is_moved_to_33(tmp_path):
    """운영 장부에 29번으로 기록된 conversation_vector_versions 행은 시작 시 33번으로
    옮겨져야 한다(적용 시각 유지). 29번은 connector_reported_fingerprint가 쓴다."""
    import sqlite3

    db = tmp_path / "m.db"
    Store(db).close()
    raw = sqlite3.connect(db)
    raw.execute(
        "DELETE FROM schema_migrations WHERE version IN (29,33)"
        " OR name IN ('connector_reported_fingerprint','conversation_vector_versions')"
    )
    raw.execute(
        "INSERT INTO schema_migrations(version,name,applied_at)"
        " VALUES(29,'conversation_vector_versions','2026-12-11T14:22:13+00:00')"
    )
    raw.commit()
    raw.close()

    store = Store(db)
    try:
        rows = {m["name"]: m for m in store.schema_migrations()}
    finally:
        store.close()
    assert rows["conversation_vector_versions"]["version"] == 33
    assert rows["conversation_vector_versions"]["applied_at"] == "2026-12-11T14:22:13+00:00"
    assert rows["connector_reported_fingerprint"]["version"] == 29


def test_search_chunks_ledger_number_is_moved_to_35(tmp_path):
    """운영 장부에 34번으로 적용된 conversation_search_chunks 행은 시작 시 35번으로 옮겨져야
    한다(적용 시각 유지). 34번은 develop의 skill_license_lookup이 쓴다."""
    import sqlite3

    db = tmp_path / "c.db"
    Store(db).close()
    raw = sqlite3.connect(db)
    raw.execute(
        "DELETE FROM schema_migrations WHERE version IN (34,35)"
        " OR name IN ('skill_license_lookup','conversation_search_chunks')"
    )
    raw.execute(
        "INSERT INTO schema_migrations(version,name,applied_at)"
        " VALUES(34,'conversation_search_chunks','2026-12-13T05:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    store = Store(db)
    try:
        rows = {m["name"]: m for m in store.schema_migrations()}
    finally:
        store.close()
    assert rows["conversation_search_chunks"]["version"] == 35
    assert rows["conversation_search_chunks"]["applied_at"] == "2026-12-13T05:00:00+00:00"
    assert rows["skill_license_lookup"]["version"] == 34


@pytest.mark.parametrize("problem", ["occupied", "duplicate", "unexpected"])
def test_vector_ledger_conflict_stops_startup_without_changing_ledger(tmp_path, problem):
    import sqlite3

    db = tmp_path / "conflict.db"
    Store(db).close()
    with sqlite3.connect(db) as raw:
        raw.execute("DELETE FROM schema_migrations WHERE version IN (29,33)")
        version = 99 if problem == "unexpected" else 29
        raw.execute(
            "INSERT INTO schema_migrations VALUES(?, 'conversation_vector_versions', 'old')",
            (version,),
        )
        if problem != "unexpected":
            name = "occupied" if problem == "occupied" else "conversation_vector_versions"
            raw.execute("INSERT INTO schema_migrations VALUES(33, ?, 'other')", (name,))
        before = raw.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
    with pytest.raises(RuntimeError, match="occupied|duplicate|unexpected"):
        Store(db)
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall() == before


def test_vector_ledger_move_rolls_back_on_transaction_failure(tmp_path, monkeypatch):
    from contextlib import contextmanager

    store = Store(tmp_path / "rollback.db")
    try:
        with store.tx() as c:
            c.execute("DELETE FROM schema_migrations WHERE version=29")
            c.execute("UPDATE schema_migrations SET version=29 WHERE version=33")
        before = store.schema_migrations()
        original_tx = store.tx

        @contextmanager
        def failed_tx():
            with original_tx() as c:
                yield c
                raise RuntimeError("injected transaction failure")

        monkeypatch.setattr(store, "tx", failed_tx)
        with pytest.raises(RuntimeError, match="injected"):
            store._renumber_pre_merge_runtime_migrations()
        assert store.schema_migrations() == before
    finally:
        store.close()
