"""SV06: 대화 검색 도구 — 권한·질의 조립·오류 구분·감사·에이전트 갱신."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from scripts import eval_conversation_search as evaluation

from agentcenter.runtime.conversation import evidence_filter as ef
from agentcenter.runtime.conversation import search as srch
from agentcenter.runtime.conversation.setup import PERSONAL_TOOLS, ensure_conversation_agents
from agentcenter.store.db import Store as DatabaseStore

ORG = "org"


def test_yesterday_is_a_bounded_korean_calendar_day(monkeypatch):
    monkeypatch.setattr(srch, "_now", lambda: datetime(2026, 12, 11, 0, 30, tzinfo=UTC))
    store = FakeStore()
    run(store, "user:a", {"query": "어려움", "day_offset": 1})
    sql, params = store.cur.log[1]
    assert "t.occurred_at>=?" in sql and "t.occurred_at<?" in sql
    assert "2026-12-09T15:00:00+00:00" in params
    assert "2026-12-10T15:00:00+00:00" in params


@pytest.mark.parametrize("args", [
    {"day_offset": True}, {"day_offset": -1}, {"day_offset": 91},
    {"day_offset": 1, "since": "2026-12-10"},
    {"since": "2026-12-11", "until": "2026-12-10"}, {"until": "invalid"},
])
def test_invalid_or_conflicting_search_period_is_rejected(args):
    assert run(FakeStore(), "user:a", {"query": "q", **args})["error"] == "invalid_argument"
VEC = [0.1] * 1536
# 범위 사전 확인(scope probe)이 소규모 상한(128)을 넘게 돌려주면 HNSW 경로를 탄다.
SCOPE_ROWS = [{"turn_id": f"s{i}", "content_hash": "h", "chunk_index": 0} for i in range(129)]


def _is_scope(sql: str) -> bool:
    return sql.startswith("SELECT k.turn_id,k.content_hash,k.chunk_index")


def test_hybrid_both_index_branches_and_hydration_recheck_acl(monkeypatch):
    store = FakeStore()
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6, "lexical_score": .9}
    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        return [{**row(1), "content_hash": "h"}] if "SELECT DISTINCT" in sql else [chunk]
    monkeypatch.setattr(store.cur, "fetchall", fetch)
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, False))
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    out = run(store, "user:a", {"query": "수집기"}, settings=settings)
    selects = [(sql, params) for sql, params in store.cur.log
               if sql.startswith(("SELECT", "WITH")) and "pg_class" not in sql]
    assert len(selects) == 4 and _is_scope(selects[0][0])
    assert all("m.owner_user_id=?" in sql and "a" in params for sql, params in selects)
    # 1213-LG28 1단계 A: 문자 단계를 먼저 한다(의미 단계 실패 때 문자 결과로 답하기 위해).
    assert "ILIKE ?" in selects[1][0] and "ORDER BY k.embedding <=>" in selects[2][0]
    assert "k.content_hash=t.content_hash" in selects[3][0]
    assert out["results"][0]["score"] == .6
    assert out["results"][0]["lexical_score"] == .9
    assert out["search_diagnostics"]["semantic_available"]
    assert out["rerank"]["status"] == "disabled_for_latency_target"


def test_first_vector_can_take_over_900ms_within_shared_budget(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(srch.time, "monotonic", lambda: clock[0])
    store = FakeStore()
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6}

    def embed(*args):
        clock[0] += .2
        return VEC, False

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        if "SELECT DISTINCT" in sql:
            clock[0] += .08
            return [{**row(1), "content_hash": "h"}]
        clock[0] += .95 if "ORDER BY k.embedding" in sql else .2
        return [chunk]

    monkeypatch.setattr(srch, "_chunk_query_vector", embed)
    store.cur.fetchall = fetch
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_chunk_search_enabled=True))
    d = out["search_diagnostics"]
    assert d["target_met"] and d["timings_ms"]["vector_db_ms"] == 950
    b = d["statement_budgets_ms"]
    assert b["vector"] > 900 and b["lexical"] <= srch.LEXICAL_CAP_MS and b["hydrate"] > 0
    assert d["budget_excludes_embedding"] and d["timings_ms"]["db_phase_ms"] < 2000
    assert d["timings_ms"]["total_ms"] == 1430


@pytest.mark.parametrize("stage", ["vector", "lexical", "hydrate"])
def test_chunk_database_failures_keep_stage_and_never_count_as_target_met(monkeypatch, stage):
    """의미 단계 실패 → 문자 결과로 '일부 결과', 문자 단계 실패 → 의미 결과로 계속,
    본문 가져오기 실패 → 오류. 어느 경우도 목표 달성으로 세지 않는다(1213-LG28 1단계 A·C)."""
    store = FakeStore()
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6, "lexical_score": .9}

    class Cancelled(Exception):
        sqlstate = "57014"

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        actual = "hydrate" if "SELECT DISTINCT" in sql else (
            "lexical" if sql.startswith("WITH") else "vector")
        if actual == stage:
            raise Cancelled()
        return [{**row(1), "content_hash": "h"}] if actual == "hydrate" else [chunk]

    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, False))
    store.cur.fetchall = fetch
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_chunk_search_enabled=True))
    d = out["search_diagnostics"]
    assert not d["target_met"]
    if stage == "vector":
        assert "error" not in out and out["retrieval_status"] == "partial_semantic_timeout"
        assert out["results"] and d["database_error_stage"] == "vector"
        assert d["retried_after_timeout"] == "vector" and "failed_stage_elapsed_ms" in d
    elif stage == "lexical":
        assert "error" not in out and out["retrieval_status"] == "complete"
        assert d["lexical_error_code"] == "57014" and "failed_stage_elapsed_ms" in d
    else:
        assert out["error"] == "vector_search_unavailable" and out["results"] == []
        assert d["database_error_stage"] == "hydrate" and d["database_error_code"] == "57014"


def test_cold_index_timeout_retries_once_and_succeeds(monkeypatch):
    """1213-LG28 D01-C — 첫 의미 질의만 시간 초과(차가운 색인)면 재시도로 결과를 낸다."""
    store = FakeStore()
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6}
    seen = {"vector": 0}

    class Cancelled(Exception):
        sqlstate = "57014"

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        if "SELECT DISTINCT" in sql:
            return [{**row(1), "content_hash": "h"}]
        if "ORDER BY k.embedding" in sql and not sql.startswith("WITH"):
            seen["vector"] += 1
            if seen["vector"] == 1:
                raise Cancelled()
        return [chunk]

    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, False))
    store.cur.fetchall = fetch
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_chunk_search_enabled=True))
    assert "error" not in out and out["results"][0]["turn_id"] == "t1"
    assert out["search_diagnostics"]["retried_after_timeout"] == "vector"
    assert seen["vector"] == 2


def test_prewarm_is_noop_without_postgres():
    assert srch.prewarm_search_index(SimpleNamespace(_pg=False)) == 0


def test_exhausted_budget_does_not_disable_statement_timeout(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(srch.time, "monotonic", lambda: 100.0)
    with pytest.raises(TimeoutError, match="budget_exhausted"):
        srch._set_search_timeout(store.cur, 99.0)
    assert not store.cur.log


def test_query_cache_is_tenant_model_specific_and_no_extra_api(monkeypatch):
    srch._QUERY_CACHE.clear()
    count = []
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"data": [{"index": 0, "embedding": VEC}]}
    monkeypatch.setattr(srch._QUERY_HTTP, "post", lambda *a, **kw: count.append(1) or Response())
    assert srch._chunk_query_vector("https://test", "key", "m", "org1", "q")[1] is False
    assert srch._chunk_query_vector("https://test", "key", "m", "org1", "q")[1] is True
    assert srch._chunk_query_vector("https://test", "key", "m", "org2", "q")[1] is False
    assert len(count) == 2
    srch._QUERY_CACHE.clear()
SETTINGS = SimpleNamespace(
    llm_embedding_model="m", embedding_base_url="https://e.test/v1", embedding_api_key="k"
)


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=()):
        self.log.append((sql, params))
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):  # 청크 표 추정 행 수 — 기본 0이면 HNSW 경로(S1)
        return {"n": getattr(self, "reltuples", 0)}


class FakeStore:
    _pg = True

    def __init__(self, rows=()):
        self.cur = Cur(list(rows))
        self.cur.log = []
        self.audits = []
        self.roles = {"a": "viewer", "op": "operator"}

    def get_membership(self, org, user):
        return {"role": self.roles[user], "status": "active"} if user in self.roles else None

    def conversation_vector_version_ready(self, model, version, org, **kw):
        self.ready_args = (model, version, org, kw)
        return getattr(self, "version_ready", True)

    def get_user_by_id(self, user):
        return {"id": user} if user in self.roles else None

    def audit(self, org, actor_type, actor_id, action, details, **kw):
        self.audits.append((action, details))

    def tx(self):
        store = self

        class _T:
            def __enter__(self_inner):
                return store.cur

            def __exit__(self_inner, *a):
                return False

        return _T()


def row(i, owner="a", name="홍길동", email="h@x.test"):
    return {
        "id": f"t{i}", "agent_session_id": f"s{i}", "turn_no": i,
        "occurred_at": "2026-12-01T00:00:00Z",
        "agent": "claude", "score": 0.5, "user_text": "q" * 300, "final_answer_text": "a",
        "session_title": "배포 오류 해결", "session_started_at": "2026-12-01T00:00:00Z",
        "session_ended_at": "2026-12-01T01:00:00Z",
        "owner_user_id": owner, "display_name": name, "email": email,
    }  # fmt: skip


@pytest.fixture(autouse=True)
def fake_embed(monkeypatch):
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: [VEC])


def run(store, actor, args, admin=False, settings=SETTINGS):
    return srch.search_conversations(store, settings, ORG, actor, args, admin=admin)


def test_own_search_filters_owner_in_sql_and_hides_owner_field():
    store = FakeStore([row(1)])
    out = run(store, "user:a", {"query": "db 오류"})
    sql, params = store.cur.log[1]
    assert "m.owner_user_id=?" in sql and "a" in params and ORG in params
    assert out["results"][0].keys() >= {"turn_id", "session_id", "turn_no", "score"}
    assert "LEFT JOIN agent_sessions s" in sql
    assert "s.organization_id=t.organization_id" in sql
    assert out["results"][0]["session_title"] == "배포 오류 해결"
    assert out["results"][0]["session_started_at"] == "2026-12-01T00:00:00Z"
    assert "owner" not in out["results"][0]
    assert len(out["results"][0]["snippet_user"]) == 200
    assert "hnsw.iterative_scan" in store.cur.log[0][0]


def test_version_query_uses_same_normalizer_and_only_selected_table(monkeypatch):
    seen = []
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: seen.append(kw["texts"]) or [VEC])
    store = FakeStore([row(1)])
    settings = SimpleNamespace(**vars(SETTINGS), conversation_search_preprocess_version="format-v1")
    out = run(store, "user:a", {"query": "db   오류\n\n\n원인"}, settings=settings)
    assert seen == [["db 오류\n\n원인"]]
    sql, params = store.cur.log[1]
    assert "FROM conversation_turn_vector_versions v" in sql
    assert "v.preprocess_version=?" in sql and "format-v1" in params
    assert "v.content_hash=t.content_hash" in sql and "m.owner_user_id=?" in sql
    assert store.ready_args[-1] == {"owner_user_id": "a"}
    assert out["preprocess_version"] == "format-v1"


def test_version_build_setting_does_not_switch_legacy_search(monkeypatch):
    seen = []
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: seen.append(kw["texts"]) or [VEC])
    store = FakeStore([row(1)])
    out = run(store, "user:a", {"query": "a   b", "preprocess_version": "format-v1"},
              settings=SimpleNamespace(**vars(SETTINGS),
                                       conversation_embedding_preprocess_version="format-v1"))
    assert out["preprocess_version"] == "legacy" and seen == [["a   b"]]
    assert "FROM conversation_turn_vectors v" in store.cur.log[1][0]
    assert not hasattr(store, "ready_args")


def test_partial_version_does_not_fall_back_or_call_model(monkeypatch):
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    store = FakeStore([row(1)])
    store.version_ready = False
    out = run(store, "user:a", {"query": "q"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_search_preprocess_version="format-v1"))
    assert out["error"] == "vector_version_not_ready" and store.cur.log == []


def test_invalid_search_version_never_calls_model(monkeypatch):
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: pytest.fail("unexpected API call"))
    out = run(FakeStore(), "user:a", {"query": "q"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_search_preprocess_version="unknown"))
    assert out["error"] == "invalid_preprocess_version"


def test_version_readiness_is_rechecked_after_query_embedding(monkeypatch):
    store = FakeStore([row(1)])

    def source_changes(**kw):
        store.version_ready = False
        return [VEC]

    monkeypatch.setattr(srch, "embed_texts", source_changes)
    out = run(store, "user:a", {"query": "q"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_search_preprocess_version="format-v1"))
    assert out["error"] == "vector_version_not_ready"
    assert out["results"] == [] and store.audits == []


def test_version_admin_readiness_keeps_owner_scope():
    settings = SimpleNamespace(**vars(SETTINGS), conversation_search_preprocess_version="format-v1")
    store = FakeStore()
    run(store, "user:op", {"query": "q", "owner": "a"}, admin=True, settings=settings)
    assert store.ready_args[-1] == {"owner_user_id": "a"}
    assert "m.owner_user_id=?" in store.cur.log[1][0]
    run(store, "user:op", {"query": "q"}, admin=True, settings=settings)
    assert store.ready_args[-1] == {"owner_user_id": None}


def test_admin_search_shows_login_name_with_fallbacks():
    store = FakeStore([row(1), row(2, name="", email="e@x.test"), row(3, name="", email="")])
    out = run(store, "user:op", {"query": "q"}, admin=True)
    assert [r["owner"] for r in out["results"]] == ["홍길동", "e@x.test", "a"]
    assert "m.owner_user_id=?" not in store.cur.log[1][0]


def test_admin_unassigned_owner_label():
    out = run(
        FakeStore([row(1, owner="", name="", email="")]), "user:op", {"query": "q"}, admin=True
    )
    assert out["results"][0]["owner"] == "(소유자 미지정)"


def test_search_keeps_turn_when_session_metadata_is_missing():
    missing = dict(row(1), session_title=None, session_started_at=None, session_ended_at=None)
    out = run(FakeStore([missing]), "user:op", {"query": "q"}, admin=True)
    assert out["results"][0]["session_title"] == ""
    assert out["results"][0]["session_started_at"] is None


def test_rerank_inspects_twenty_and_returns_three_with_original_scores(monkeypatch):
    captured = []

    def rank(settings, query, rows, timeout):
        captured.append(rows)
        return {"ranked": [
            {"id": i, "relevance": i / 20, "field": "answer", "quote": "a"}
            for i in range(len(rows))
        ]}

    monkeypatch.setattr(srch, "_rerank_request", rank)
    rows = [dict(row(i), score=0.8 - i * 0.01) for i in range(25)]
    out = run(FakeStore(rows), "user:a", {"query": "q", "top_k": 99},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert len(captured[0]) == 20
    assert len(out["results"]) == 3
    assert len(out["candidate_pool"]) == 20
    assert out["results"][0]["turn_no"] == 19
    assert out["results"][0]["score"] == 0.61
    assert out["results"][0]["rerank_score"] == 0.95
    assert out["results"][0]["evidence_quote"] == "a"
    assert out["candidate_count"] == 20


def test_rerank_never_receives_below_point_four_and_rejects_invented_quote(monkeypatch):
    def rank(settings, query, rows, timeout):
        assert len(rows) == 1 and rows[0]["score"] == 0.4
        return {"ranked": [{"id": 0, "relevance": 1, "field": "answer", "quote": "invented"}]}

    monkeypatch.setattr(srch, "_rerank_request", rank)
    out = run(FakeStore([dict(row(1), score=0.4), dict(row(2), score=0.3999)]),
              "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert out["results"][0]["turn_id"] == "t1"
    assert out["results"][0]["score"] == 0.4
    assert out["results"][0]["evidence_verified"] is False
    assert out["results"][0]["source_verification_required"] is True
    assert "evidence_quote" not in out["results"][0]
    assert "rerank_score" not in out["results"][0]
    assert out["rerank"]["rejected_count"] == 1
    assert out["rerank"]["status"] == "no_verified_evidence"


def test_verified_quote_offsets_and_scores_survive_without_mutating_source(monkeypatch):
    import copy

    source = dict(row(1), final_answer_text="원문🙂\n```\na  b\n```\n끝")
    before = copy.deepcopy(source)
    quote = "a  b"
    monkeypatch.setattr(srch, "_rerank_request", lambda *a: {
        "ranked": [{"id": 0, "relevance": 0.9, "field": "answer", "quote": quote}],
    })
    out = run(FakeStore([source]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    hit = out["results"][0]
    assert source == before
    assert hit["evidence_verified"] is True and hit["source_verification_required"] is False
    assert source["final_answer_text"][hit["evidence_start"]:hit["evidence_end"]] == quote
    assert hit["evidence_field"] == "answer"
    assert hit["score"] == 0.5 and hit["rerank_score"] == 0.9
    assert hit["score_scope"] == out["score_scope"] == "turn"
    assert out["candidate_pool"][0]["session_title"] == source["session_title"]
    assert out["candidate_pool"][0]["session_started_at"] == source["session_started_at"]
    assert out["candidate_pool"][0]["agent"] == source["agent"]


def test_partial_bad_rerank_items_do_not_discard_verified_items(monkeypatch):
    monkeypatch.setattr(srch, "_rerank_request", lambda *a: {
        "ranked": [
            {"id": 0, "relevance": 0.8, "field": "answer", "quote": "a"},
            {"id": 1, "relevance": 0.9, "field": "answer", "quote": "invented"},
            {"id": 1, "relevance": "bad", "field": "answer", "quote": "a"},
            {"id": 1, "relevance": 0.9, "field": [], "quote": "a"},
            None,
        ],
        "usage": {"tokens_in": 12, "tokens_out": 3},
    })
    out = run(FakeStore([row(1), row(2)]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert [r["turn_id"] for r in out["results"]] == ["t1"]
    assert out["rerank"]["accepted_count"] == 1 and out["rerank"]["rejected_count"] == 4
    assert out["rerank"]["usage"] == {"tokens_in": 12, "tokens_out": 3}
    assert len(out["candidate_pool"]) == 2


def test_explicit_no_evidence_response_still_returns_no_results(monkeypatch):
    monkeypatch.setattr(srch, "_rerank_request", lambda *a: {"ranked": []})
    out = run(FakeStore([row(1)]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert out["results"] == [] and "candidate_pool" not in out
    assert out["rerank"]["status"] == "ok" and out["rerank"]["rejected_count"] == 0


def test_invalid_response_retains_reported_usage_and_read_required_candidates(monkeypatch):
    monkeypatch.setattr(srch, "_rerank_request", lambda *a: {
        "usage": {"tokens_in": 12, "tokens_out": 3},
    })
    out = run(FakeStore([row(1)]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert out["rerank"]["status"] == "invalid_response"
    assert out["rerank"]["usage"] == {"tokens_in": 12, "tokens_out": 3}
    assert out["results"][0]["source_verification_required"] is True
    assert out["results"][0]["evidence_verified"] is False
    assert "evidence_quote" not in out["results"][0]


@pytest.mark.parametrize("ranked", [
    [None], [{"id": 999, "field": "answer", "quote": "a", "relevance": 1}],
    [{"id": 0, "field": "answer", "quote": "a", "relevance": True}],
    [{"id": 0, "field": "answer", "quote": "a", "relevance": float("nan")}],
])
def test_unverifiable_response_falls_back_without_promoting_evidence(monkeypatch, ranked):
    monkeypatch.setattr(srch, "_rerank_request", lambda *a: {"ranked": ranked})
    out = run(FakeStore([row(1)]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert out["results"][0]["score"] == 0.5
    assert out["results"][0]["evidence_verified"] is False
    assert "evidence_quote" not in out["results"][0]
    assert out["rerank"]["fallback"] == "cosine"


def test_rerank_deadline_falls_back_without_waiting_for_worker(monkeypatch):
    import threading
    import time

    release = threading.Event()
    monkeypatch.setattr(srch, "_RERANK_SLOTS", threading.BoundedSemaphore(2))

    def slow(*args):
        release.wait(3)
        return {"ranked": []}

    monkeypatch.setattr(srch, "_rerank_request", slow)
    started = time.monotonic()
    try:
        out = run(FakeStore([row(1)]), "user:a", {"query": "q"}, settings=SimpleNamespace(
            **vars(SETTINGS), llm_model="test-model", conversation_rerank_timeout_seconds=0.1,
        ))
        assert time.monotonic() - started < 1
        assert out["rerank"]["status"] == "timeout"
        assert out["results"][0]["source_verification_required"] is True
    finally:
        release.set()


def test_rerank_busy_does_not_queue(monkeypatch):
    import threading

    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(srch, "_RERANK_SLOTS", slots)
    out = run(FakeStore([row(1)]), "user:a", {"query": "q"},
              settings=SimpleNamespace(**vars(SETTINGS), llm_model="test-model"))
    assert out["rerank"]["status"] == "busy"
    assert out["results"][0]["turn_id"] == "t1"


def test_search_returns_project_and_grounded_summary_metadata():
    metadata = dict(
        row(1), project_id="p1", project_name="agentcenter",
        summary_text="소유자 조회 권한을 점검했다.", topics_json='["owner_user_id"]',
    )
    store = FakeStore([metadata])
    result = run(store, "user:a", {"query": "권한"})["results"][0]
    assert result["project_id"] == "p1"
    assert result["session_topics"] == ["owner_user_id"]
    assert result["session_summary"] == "소유자 조회 권한을 점검했다."


def test_session_metadata_persists_across_store_reopen(tmp_path):
    path = tmp_path / "metadata.db"
    db = DatabaseStore(path)
    try:
        with db.tx() as c:
            c.execute(
                "INSERT INTO agent_session_metadata VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "s", ORG, "summary", '[]', '[]', '{}', "m", "v1",
                    "references_checked", "now", "now",
                ),
            )
    finally:
        db.close()
    db = DatabaseStore(path)
    try:
        assert db._conn.execute(
            "SELECT summary_text FROM agent_session_metadata WHERE session_id=?", ("s",)
        ).fetchone()["summary_text"] == "summary"
    finally:
        db.close()


def test_admin_owner_filter_and_own_ignores_owner_argument():
    admin_store = FakeStore()
    run(admin_store, "user:op", {"query": "q", "owner": "zzz"}, admin=True)
    assert "m.owner_user_id=?" in admin_store.cur.log[1][0] and "zzz" in admin_store.cur.log[1][1]
    own_store = FakeStore()
    with pytest.raises(PermissionError):
        run(own_store, "user:a", {"query": "q"}, admin=True)
    run(own_store, "user:a", {"query": "q", "owner": "zzz"})
    assert "zzz" not in own_store.cur.log[1][1]


def test_viewer_and_api_key_and_unknown_user_are_denied():
    store = FakeStore()
    for actor in ("api_key", "connector:x", "user:ghost", ""):
        with pytest.raises(PermissionError):
            run(store, actor, {"query": "q"})


def test_has_more_top_k_clamp_and_empty_result():
    store = FakeStore([row(i) for i in range(1, 4)])
    out = run(store, "user:a", {"query": "q", "top_k": 2})
    assert len(out["results"]) == 2 and out["has_more"] is True
    assert store.cur.log[1][1][-1] == srch.CANDIDATE_LIMIT
    run(store, "user:a", {"query": "q", "top_k": 99})
    assert store.cur.log[-1][1][-1] == srch.CANDIDATE_LIMIT
    assert run(FakeStore(), "user:a", {"query": "q"}) == {
        "results": [], "has_more": False, "preprocess_version": "legacy", "score_scope": "turn",
    }


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": "  "},
        {"query": "x" * 501},
        {"query": "q", "since": "어제"},
        {"query": "q", "top_k": "x"},
    ],
)
def test_invalid_arguments(args):
    out = run(FakeStore(), "user:a", args)
    assert out["error"] == "invalid_argument" and out["results"] == []


def test_errors_are_distinct_from_empty(monkeypatch):
    s = FakeStore()
    s._pg = False
    assert run(s, "user:a", {"query": "q"})["error"] == "vector_search_unavailable"
    assert (
        run(
            FakeStore(),
            "user:a",
            {"query": "q"},
            settings=SimpleNamespace(llm_embedding_model="m", embedding_base_url=""),
        )["error"]
        == "embedding_unavailable"
    )
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: None)
    assert run(FakeStore(), "user:a", {"query": "q"})["error"] == "embedding_unavailable"


def test_audit_has_session_ids_but_not_query():
    store = FakeStore([row(1), row(2)])
    run(store, "user:a", {"query": "비밀 질의어"})
    action, details = store.audits[0]
    assert action == "conversation_search" and details["session_ids"] == ["s1", "s2"]
    assert details["result_count"] == 2 and "비밀" not in str(details)


def test_optional_filters_are_bound_not_interpolated():
    store = FakeStore()
    run(store, "user:a", {"query": "q", "since": "2026-12-01", "agent": "x'; DROP TABLE t;--"})
    sql, params = store.cur.log[1]
    assert "DROP" not in sql and "x'; DROP TABLE t;--" in params
    assert "t.occurred_at>=?" in sql and "a.client_name=?" in sql


def test_setup_upgrades_legacy_agent_once(tmp_path):
    db = DatabaseStore(tmp_path / "s.db")
    try:
        oid = str(db.create_organization("O")["id"])
        legacy = db.create_agent_definition(
            oid, name="Conversation Assistant", system_prompt="old", model="m",
            tools=["conversation_read_own"],
        )  # fmt: skip
        ids = ensure_conversation_agents(db, oid, "m")
        assert ids["agent_own"] == str(legacy["id"])
        upgraded = db.get_agent_definition(ids["agent_own"])
        assert (
            "conversation_search_own" in upgraded["tools"] and "추측" in upgraded["system_prompt"]
        )
        assert ensure_conversation_agents(db, oid, "m") == ids
        assert {"conversation_read_own", "conversation_search_own"} <= PERSONAL_TOOLS
        db.update_agent_definition(ids["agent_admin"], fields={"tools": ["other"]})
        with pytest.raises(ValueError):
            ensure_conversation_agents(db, oid, "m")
    finally:
        db.close()


def test_setup_refreshes_only_previous_default_search_prompts(tmp_path):
    from agentcenter.runtime.conversation import setup

    db = DatabaseStore(tmp_path / "prompts.db")
    try:
        oid = str(db.create_organization("O")["id"])
        ids = ensure_conversation_agents(db, oid, "m")
        old_own = setup._PROMPT_PRE_D30.format(owner_rule="")
        old_admin = setup._PROMPT_PRE_D30.format(
            owner_rule=" 소유자 이름이 있으면 함께 적으세요."
        )
        db.update_agent_definition(ids["agent_own"], fields={"system_prompt": old_own})
        db.update_agent_definition(ids["agent_admin"], fields={"system_prompt": old_admin})

        assert ensure_conversation_agents(db, oid, "m") == ids
        for key in ("agent_own", "agent_admin"):
            agent = db.get_agent_definition(ids[key])
            assert "원문에서 가져온 한 문장" in agent["system_prompt"]
            assert "conversation_search_" in agent["tools"]

        db.update_agent_definition(ids["agent_own"], fields={"system_prompt": "custom"})
        assert ensure_conversation_agents(db, oid, "m") == ids
        assert db.get_agent_definition(ids["agent_own"])["system_prompt"] == "custom"
    finally:
        db.close()


def test_setup_refreshes_d30_default_prompts_to_no_retry_wording(tmp_path):
    """검색 불가 시 '잠시 후 다시'를 약속하지 않는 새 문구로, 수정 흔적 없는 D30 기본값만 바꾼다."""
    from agentcenter.runtime.conversation import setup

    db = DatabaseStore(tmp_path / "d30.db")
    try:
        oid = str(db.create_organization("O")["id"])
        ids = ensure_conversation_agents(db, oid, "m")
        d30_own = setup._PROMPT_COMMON_D30.format(owner_rule="")
        d30_admin = setup._PROMPT_D30_ADMIN_BASE + setup._RAG_RULE
        db.update_agent_definition(ids["agent_own"], fields={"system_prompt": d30_own})
        db.update_agent_definition(ids["agent_admin"], fields={"system_prompt": d30_admin})

        assert ensure_conversation_agents(db, oid, "m") == ids
        assert db.get_agent_definition(ids["agent_own"])["system_prompt"] == setup._PROMPT_OWN
        assert db.get_agent_definition(ids["agent_admin"])["system_prompt"] == setup._PROMPT_ADMIN
        assert "재시도하겠다고 말하지 마세요" in setup._PROMPT_OWN
        assert "재시도하겠다고" not in d30_own
    finally:
        db.close()


def test_sqlite_search_reports_unavailable(tmp_path):
    db = DatabaseStore(tmp_path / "q.db")
    try:
        oid = str(db.create_organization("O")["id"])
        u = db.upsert_oidc_user("https://i.test", "s1", display_name="x", email="x@i.test")
        db.ensure_membership(oid, str(u["id"]), role="viewer")
        out = srch.search_conversations(
            db, SETTINGS, oid, f"user:{u['id']}", {"query": "q"}, admin=False
        )
        assert out["error"] == "vector_search_unavailable"
    finally:
        db.close()


def test_min_score_filters_low_results_and_reports_it():
    rows = [dict(row(1), score=0.62), dict(row(2), score=0.41), dict(row(3), score=0.39)]
    out = run(FakeStore(rows), "user:a", {"query": "q"})
    assert [r["turn_no"] for r in out["results"]] == [1, 2]
    assert out["below_min_score"] == 1 and out["min_score"] == 0.4 and out["has_more"] is False


def test_all_below_min_score_is_distinguishable_from_empty():
    out = run(FakeStore([dict(row(1), score=0.2)]), "user:a", {"query": "q"})
    assert out["results"] == [] and out["below_min_score"] == 1


def test_min_score_comes_from_settings():
    S = SimpleNamespace

    rows = [dict(row(1), score=0.62), dict(row(2), score=0.55)]
    out = run(
        FakeStore(rows),
        "user:a",
        {"query": "q"},
        settings=S(**vars(SETTINGS), conversation_search_min_score=0.6),
    )
    assert [r["turn_no"] for r in out["results"]] == [1] and out["min_score"] == 0.6


def test_agent_filter_matches_tool_family_prefix() -> None:
    """agent=claude는 claude-code·claude-desktop까지 잡아야 한다."""
    import inspect

    src = inspect.getsource(srch)
    assert "a.client_name LIKE ?" in src and "-%" in src


def test_scope_probe_empty_skips_embedding_and_small_scope_uses_exact(monkeypatch):
    """범위 사전 확인: 비면 임베딩·색인 없이 완료, 128개 이하면 정확 계산 경로."""
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6}
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    embeds: list[int] = []
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: embeds.append(1) or (VEC, False))
    store = FakeStore()
    store.cur.fetchall = lambda: []
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=settings)
    assert out["results"] == [] and out["retrieval_status"] == "complete" and not embeds
    store = FakeStore()

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS[:2]
        return [{**row(1), "content_hash": "h"}] if "SELECT DISTINCT" in sql else [chunk]

    store.cur.fetchall = fetch
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=settings)
    assert out["search_diagnostics"]["vector_strategy"] == "exact_small_scope"
    assert any(sql.startswith("WITH scoped_chunks AS MATERIALIZED") for sql, _ in store.cur.log)


def test_small_corpus_ranks_whole_scope_exactly_instead_of_hnsw(monkeypatch):
    """1213-LG28 D01 S1 — 자료가 상한 이하면 범위 밖 129개 이상이어도 HNSW 대신 직접 계산."""
    chunk = {"turn_id": "t1", "content_hash": "h", "start_char": 0,
             "end_char": 4, "chunk_text": "근거원문", "score": .6}
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, False))
    store = FakeStore()
    store.cur.reltuples = 4349

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        return [{**row(1), "content_hash": "h"}] if "SELECT DISTINCT" in sql else [chunk]

    store.cur.fetchall = fetch
    out = run(store, "user:a", {"query": "수집기 결론"}, settings=SimpleNamespace(
        **vars(SETTINGS), conversation_chunk_search_enabled=True))
    assert out["search_diagnostics"]["vector_strategy"] == "exact_scope"
    sqls = [sql for sql, _ in store.cur.log]
    exact = [q for q in sqls if q.endswith("ORDER BY score DESC LIMIT 64")]
    assert exact and "MATERIALIZED" not in exact[0]  # 임시 파일 없이 top-N 정렬




def test_lg28_turn_quoting_the_question_in_full_answer_is_excluded(monkeypatch):
    """답 본문 깊숙이 지금 질문을 그대로 담은 턴(시험 질문 목록)은 검색 단계에서 뺀다."""
    store = FakeStore()
    question = "내 대화에서 수집기 문제를 어떻게 결론 냈지?"
    chunks = [{"turn_id": t, "content_hash": "h", "start_char": 0, "end_char": 4,
               "chunk_text": "근거원문", "score": .6, "lexical_score": .9} for t in ("t1", "t2")]
    meta = {**row(1), "id": "t2", "content_hash": "h",
            "final_answer_text": "시험 질문입니다.\n1. `" + question + "`\n2. 다음"}
    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        return [{**row(1), "content_hash": "h"}, meta] if "SELECT DISTINCT" in sql else chunks
    monkeypatch.setattr(store.cur, "fetchall", fetch)
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, False))
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    out = srch.search_conversations(store, settings, ORG, "user:a", {"query": "수집기 결론"},
                                    admin=False, echo_text=question)
    assert [r["turn_id"] for r in out["results"]] == ["t1"]
    assert out["search_diagnostics"]["question_echo_excluded"] == 1


def test_lg28_question_list_turn_is_dropped_only_when_other_candidates_remain(monkeypatch):
    listing = {"user_text": "테스트할 질문 다시 줘",
               "final_answer_text": "질문 목록\n1. 쿠버네티스 얘기했어?\n2. 그 얘기는 언제야?"}
    real = {"user_text": "배포", "final_answer_text": "쿠버네티스 배포를 마쳤습니다."}
    assert ef.is_question_list(listing) and not ef.is_question_list(real)
    assert not ef.is_question_list({"user_text": "설명해줘",
        "final_answer_text": "질문\n1. 왜 사용할까?\n2. 어떻게 동작할까?"})  # fmt: skip


@pytest.mark.parametrize("change", [
    {"owner_user_id": "another-owner"},
    {"occurred_at": "2026-12-02T00:00:00Z"},
    {"user_text": "another question"},
    {"final_answer_text": "another answer"},
    {"final_answer_text": "if ready:\n    run()"},
])
def test_content_dedup_preserves_distinct_owner_time_question_answer_and_indentation(change):
    original = dict(row(1), final_answer_text="if ready:\n  run()")
    distinct = {**original, "id": "other", **change}
    kept, removed = srch._deduplicate_sources([original, distinct])
    assert kept == [original, distinct] and removed == 0


def test_content_dedup_keeps_first_identity_and_only_normalizes_line_endings():
    original = dict(row(1), user_text="question\r\nline", final_answer_text="answer\r\nline")
    duplicate = dict(row(2), user_text="question\nline", final_answer_text="answer\nline")
    before = [dict(original), dict(duplicate)]
    kept, removed = srch._deduplicate_sources([original, duplicate])
    assert kept == [original] and removed == 1
    assert [original, duplicate] == before


@pytest.mark.parametrize("change", [
    {"occurred_at": None}, {"user_text": "", "final_answer_text": ""},
])
def test_content_dedup_keeps_missing_event_time_or_empty_source(change):
    items = [{**row(i), **change} for i in (1, 2)]
    assert srch._deduplicate_sources(items) == (items, 0)


def test_chunk_content_dedup_backfills_beyond_old_twenty_candidate_cutoff(monkeypatch):
    store = FakeStore()
    chunks = [{"turn_id": f"t{i}", "content_hash": "h", "start_char": 0,
               "end_char": 4, "chunk_text": "evidence", "score": .95 - i * .01}
              for i in range(1, 25)]
    sources = [dict(row(i), content_hash="h", final_answer_text="same" if i <= 21 else f"a{i}")
               for i in range(1, 25)]
    before = [dict(item) for item in sources]

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        if "SELECT DISTINCT" in sql:
            return sources
        return [] if "WITH lexical_hits" in sql else chunks

    monkeypatch.setattr(store.cur, "fetchall", fetch)
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, True))
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    out = run(store, "user:a", {"query": "q", "top_k": 3}, settings=settings)
    assert [r["turn_id"] for r in out["results"]] == ["t1", "t22", "t23"]
    assert [r["turn_id"] for r in out["candidate_pool"]] == ["t1", "t22", "t23", "t24"]
    assert out["has_more"] and out["candidate_count"] == 4
    diag = out["search_diagnostics"]
    assert diag["content_duplicates_excluded"] == 20 and diag["content_dedup_candidates"] == 24
    assert sources == before and "owner_user_id" not in out["results"][0]
    hydration = [(q, p) for q, p in store.cur.log if "SELECT DISTINCT" in q]
    assert len(hydration) == 1 and len(hydration[0][1][-1]) == 24
    assert "m.owner_user_id" in hydration[0][0]
    assert "k.content_hash=t.content_hash" in hydration[0][0]


def test_chunk_content_dedup_ignores_stale_high_score_source_before_selecting_copy(monkeypatch):
    store = FakeStore()
    chunks = [{"turn_id": f"t{i}", "content_hash": "h", "start_char": 0,
               "end_char": 4, "chunk_text": "evidence", "score": .9 - i * .1}
              for i in (1, 2)]
    sources = [dict(row(1), content_hash="changed"), dict(row(2), content_hash="h")]

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        if "SELECT DISTINCT" in sql:
            return sources
        return [] if "WITH lexical_hits" in sql else chunks

    monkeypatch.setattr(store.cur, "fetchall", fetch)
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, True))
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    out = run(store, "user:a", {"query": "q"}, settings=settings)
    assert [r["turn_id"] for r in out["results"]] == ["t2"]
    assert out["search_diagnostics"]["content_duplicates_excluded"] == 0


def test_extracted_filter_runs_once_after_hash_check_and_before_content_dedup(monkeypatch):
    store = FakeStore()
    original_question = "original question with enough letters"
    sources = [dict(row(i), content_hash="h") for i in range(1, 6)]
    sources[2].update(user_text="테스트할 질문",
                      final_answer_text="질문\n1. 무슨 얘기야?\n2. 언제야?")
    sources[3]["content_hash"] = "stale"
    sources[4]["final_answer_text"] = original_question
    chunks = [{"turn_id": f"t{i}", "content_hash": "h", "start_char": 0,
               "end_char": 4, "chunk_text": "evidence", "score": .95 - i * .05}
              for i in range(1, 6)]
    stages = []
    real_dedup = srch._deduplicate_sources

    def filter_spy(rows, question, diag):
        stages.append(("filter", [r["id"] for r in rows]))
        assert question == original_question
        return ef.filter_sources(rows, question, diag)

    def dedup_spy(rows):
        stages.append(("dedup", [r["id"] for r in rows]))
        return real_dedup(rows)

    def fetch():
        sql = store.cur.log[-1][0]
        if _is_scope(sql):
            return SCOPE_ROWS
        if "SELECT DISTINCT" in sql:
            return sources
        return [] if "WITH lexical_hits" in sql else chunks

    monkeypatch.setattr(store.cur, "fetchall", fetch)
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: (VEC, True))
    monkeypatch.setattr(srch, "filter_sources", filter_spy)
    monkeypatch.setattr(srch, "_deduplicate_sources", dedup_spy)
    settings = SimpleNamespace(**vars(SETTINGS), conversation_chunk_search_enabled=True)
    out = srch.search_conversations(store, settings, ORG, "user:a", {"query": "q"},
                                    admin=False, echo_text=original_question)
    assert stages == [("filter", ["t1", "t2", "t3", "t5"]), ("dedup", ["t1", "t2"])]
    assert [r["turn_id"] for r in out["candidate_pool"]] == ["t1"]
    diag = out["search_diagnostics"]
    assert diag["question_echo_excluded"] == diag["question_list_excluded"] == 1
    assert diag["content_duplicates_excluded"] == 1


def _offline_rubric_fixture():
    sources = [dict(row(i), content_hash="h") for i in (1, 2)]
    search = {"candidate_pool": [{"turn_id": r["id"], "score": .7 - i * .1,
                                  "lexical_score": 0} for i, r in enumerate(sources)],
              "search_diagnostics": {"scope": "own"}, "retrieval_status": "complete"}
    call = {"tool": "conversation_search_own", "arguments": {"query": "q"}}
    run = {"id": "run", "created_by": "user:a", "messages": [
        {"role": "assistant", "tool_calls": [{"function": {
            "name": call["tool"], "arguments": json.dumps(call["arguments"])}}]},
        {"role": "tool", "content": json.dumps(search)},
    ]}
    case = {"id": "case", "n": 1, "run_id": "run", "question": "q", "search_calls": [call],
            "expected_behavior": "answer", "gold": {"status": "provisional",
            "confirmed_by_user": False, "turn_ids": ["t2"], "forbidden_turn_ids": []},
            "historical_input_review": {"status": "pass"}}
    suite = {"suite_id": "unit", "policy": {"candidate_limit": 20, "strict_vector_floor": .4},
             "cases": [case]}
    return {"runs": [run], "sources": sources}, suite


def test_offline_rubric_keeps_gold_confirmation_and_alias_equivalence_separate():
    snapshot, suite = _offline_rubric_fixture()
    report = evaluation.evaluate_offline_rubric(snapshot, suite)
    assert report["summary"]["before"]["top5_duplicate_slots"] == 1
    assert report["summary"]["after"]["top5_duplicate_slots"] == 0
    assert report["searches"][0]["after"]["reference_rank"] == 1  # Equivalent source, kept ID=t1.
    assert report["searches"][0]["after_ids"] == ["t1"]
    assert report["summary"]["after"]["formal_hit5"] is None
    suite["cases"][0]["gold"].update(status="confirmed", confirmed_by_user=True)
    confirmed = evaluation.evaluate_offline_rubric(snapshot, suite)
    assert confirmed["summary"]["after"]["formal_hit5"] == 1


def test_offline_rubric_refuses_changed_search_arguments():
    snapshot, suite = _offline_rubric_fixture()
    suite["cases"][0]["search_calls"][0]["arguments"]["day_offset"] = 7
    with pytest.raises(ValueError, match="Search arguments changed"):
        evaluation.evaluate_offline_rubric(snapshot, suite)


def test_offline_rubric_dedup_cannot_hide_a_forbidden_source_by_changing_its_id():
    snapshot, suite = _offline_rubric_fixture()
    suite["cases"][0]["gold"]["forbidden_turn_ids"] = ["t2"]
    report = evaluation.evaluate_offline_rubric(snapshot, suite)
    assert report["searches"][0]["after"]["forbidden_ids"] == ["t1"]


def test_offline_rubric_reports_provisional_reference_loss_without_claiming_formal_accuracy(
    monkeypatch,
):
    snapshot, suite = _offline_rubric_fixture()
    monkeypatch.setattr(srch, "filter_sources", lambda rows, question, diag: [])
    report = evaluation.evaluate_offline_rubric(snapshot, suite)
    assert report["provisional_reference_losses"] == [
        {"case_id": "case", "search": 1, "before_rank": 1}]
    assert report["summary"]["after"]["formal_hit5"] is None


def test_offline_rubric_command_never_initializes_live_settings_or_store(tmp_path, monkeypatch):
    snapshot, suite = _offline_rubric_fixture()
    raw = json.dumps(snapshot).encode()
    suite["snapshot"] = {"path": "unused", "sha256": hashlib.sha256(raw).hexdigest()}
    snapshot_path, cases_path = tmp_path / "snapshot.json", tmp_path / "cases.json"
    snapshot_path.write_bytes(raw)
    cases_path.write_text(json.dumps(suite), encoding="utf-8")
    monkeypatch.setattr(evaluation, "Settings", lambda: pytest.fail("Live settings called"))
    monkeypatch.setattr(evaluation, "read_only_store", lambda *a: pytest.fail("Live DB called"))
    monkeypatch.setattr(srch, "_chunk_query_vector", lambda *a: pytest.fail("Embedding called"))
    args = ["--offline-rubric", "--cases", str(cases_path), "--snapshot", str(snapshot_path),
            "--out", str(tmp_path / "reports")]
    assert evaluation.main(args) == 0
    baseline = next((tmp_path / "reports").glob("retrieval_rubric_*.json"))
    assert evaluation.main([*args, "--baseline", str(baseline), "--fail-on-regression"]) == 0
    with monkeypatch.context() as patch:
        patch.setattr(srch, "_deduplicate_sources", lambda rows: (rows, 0))
        assert evaluation.main([*args, "--baseline", str(baseline), "--fail-on-regression"]) == 1
    altered = json.loads(baseline.read_text(encoding="utf-8"))
    altered["cases_sha256"] = "different-cases"
    baseline.write_text(json.dumps(altered), encoding="utf-8")
    with pytest.raises(ValueError, match="different cases/snapshot"):
        evaluation.main([*args, "--baseline", str(baseline)])


def test_query_terms_keep_short_topic_words_without_code_or_source_rewrite():
    assert srch._query_terms("alpha를 beta 결론 어떻게") == ["alpha", "beta", "결론"]


def test_topic_rank_promotes_multi_term_evidence_only_near_best_cosine():
    rows = [{"id": "generic", "score": .48, "chunk_text": "alpha restart"},
            {"id": "topic", "score": .44, "chunk_text": "alpha beta resolved"},
            {"id": "low", "score": .3, "lexical_score": 1, "chunk_text": "alpha beta"}]
    before = [dict(r) for r in rows]
    ranked = srch._rank_chunk_sources(rows, "alpha beta", .4)
    assert [r["id"] for r in ranked] == ["topic", "generic", "low"]
    assert ranked[0]["score"] == .44 and ranked[0]["cosine_rank"] == 2
    assert rows == before
    rows[0]["score"] = .9
    assert srch._rank_chunk_sources(rows, "alpha beta", .4)[0]["id"] == "generic"
    assert srch._rank_chunk_sources(rows, "alpha", .4) is rows


@pytest.mark.parametrize("offset", [7, 30])
def test_unrequested_long_day_offset_is_argument_error_not_empty_search(monkeypatch, offset):
    store = FakeStore()
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: pytest.fail("Unexpected embedding"))
    out = srch.search_conversations(store, SETTINGS, ORG, "user:a",
                                    {"query": "alpha", "day_offset": offset},
                                    admin=False, echo_text="please explain alpha")
    assert out["error"] == "invalid_argument" and out["reason"] == "period_not_in_question"
    assert store.cur.log == [] and store.audits == []


@pytest.mark.parametrize("echo", ["30일 전 alpha", "지난달 alpha", "2026-11-13 alpha", ""])
def test_explicit_or_trusted_legacy_long_period_is_not_silently_widened(echo):
    store = FakeStore()
    out = srch.search_conversations(store, SETTINGS, ORG, "user:a",
                                    {"query": "alpha", "day_offset": 30},
                                    admin=False, echo_text=echo)
    assert "error" not in out
    assert any("occurred_at>=?" in sql for sql, _ in store.cur.log)


def test_shared_v2_cases_are_compatible_with_claude_reader():
    from scripts import eval_assistant_cases as assistant_eval

    suite, _ = evaluation.load_shared_cases(evaluation.RUBRIC_CASES)
    assert len(suite["cases"]) == 15
    assert len({c["id"] for c in suite["cases"]}) == 15
    assert [c["n"] for c in assistant_eval.load_cases(
        evaluation.RUBRIC_CASES, smoke=True)] == [1, 8, 9, 11, 13]
    assert suite["cases"][7]["session"] == suite["cases"][8]["session"]
    assert suite["cases"][0]["session"] != suite["cases"][12]["session"]
    assert all(c["gold"]["status"] in {"provisional", "confirmed"} for c in suite["cases"])


def test_flat_case_gold_is_normalized_without_rewriting_human_file(tmp_path):
    _, suite = _offline_rubric_fixture()
    case = suite["cases"][0]
    case.update(gold="human outline", gold_status="confirmed", confirmed_by_user=True,
                reference_turn_ids=["t1"], forbidden_turn_ids=["t2"], expected="followup")
    p = tmp_path / "cases.json"
    raw = json.dumps(suite).encode()
    p.write_bytes(raw)
    normalized, _ = evaluation.load_shared_cases(p)
    assert normalized["cases"][0]["gold"]["turn_ids"] == ["t1"]
    assert normalized["cases"][0]["gold"]["summary"] == "human outline"
    assert normalized["cases"][0]["expected_behavior"] == "answer"
    assert p.read_bytes() == raw


def test_query_vector_cache_reuses_across_process_instances_and_separates_owner(tmp_path):
    calls = []

    def embed(*args):
        calls.append(args[-1])
        return VEC, False

    p = tmp_path / "vectors.json"
    cache = evaluation.QueryVectorCache(p, "a", embed)
    assert cache("base", "credential", "model", ORG, "alpha")[1] is False
    cache.save()
    second = evaluation.QueryVectorCache(p, "a", embed)
    assert second("base", "credential", "model", ORG, "alpha")[1] is True
    other = evaluation.QueryVectorCache(p, "b", embed)
    assert other("base", "credential", "model", ORG, "alpha")[1] is False
    assert calls == ["alpha", "alpha"]
    assert "credential" not in p.read_text(encoding="utf-8")


def test_read_only_store_preserves_dsn_search_path_and_reconnect_policy(monkeypatch):
    captured = []

    class Connection:
        def __init__(self, dsn):
            captured.append(evaluation.conninfo_to_dict(dsn))

        def execute(self, sql):
            assert sql == "SET default_transaction_read_only = on"

    monkeypatch.setattr(evaluation, "_PGConn", Connection)
    dsn = "host=example.invalid dbname=test options='-c search_path=chosen,extensions'"
    evaluation.read_only_store(dsn)
    assert "search_path=chosen,extensions" in captured[0]["options"]
    assert "default_transaction_read_only=on" in captured[0]["options"]


def test_case9_observed_period_errors_are_caught_before_search_or_embedding(monkeypatch):
    suite, _ = evaluation.load_shared_cases(evaluation.RUBRIC_CASES)
    case = next(c for c in suite["cases"] if c["n"] == 9)
    monkeypatch.setattr(srch, "embed_texts", lambda **kw: pytest.fail("Unexpected embedding"))
    assert len(case["observed_search_calls"]) == 2
    for call in case["observed_search_calls"]:
        store = FakeStore()
        out = srch.search_conversations(store, SETTINGS, ORG, "user:a", call["arguments"],
                                        admin=False, echo_text=case["question"])
        assert out["reason"] == "period_not_in_question" and out["error"] == "invalid_argument"
        assert store.cur.log == []


def test_live_search_mode_calls_search_only_and_restores_runtime_hooks(
    tmp_path, monkeypatch, capsys,
):
    snapshot, suite = _offline_rubric_fixture()
    suite["schema_version"] = 2
    case = suite["cases"][0]
    case["question"] = "a confidential unique question"
    case["search_replay"] = {"enabled": True, "query": "alpha", "args": {"top_k": 3}}
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(json.dumps(suite), encoding="utf-8")
    settings = SimpleNamespace(llm_embedding_model="model", conversation_search_target_seconds=4)

    class Config:
        def model_copy(self, update):
            assert update["conversation_chunk_rerank_enabled"] is False
            return settings

    class Cursor:
        def execute(self, sql):
            assert "transaction_read_only" in sql
            return self

        def fetchone(self):
            return {"ro": "on"}

    class Store:
        _conn = Cursor()
        closed = False

        def close(self):
            self.closed = True

    store = Store()
    monkeypatch.setattr(evaluation, "Settings", Config)
    monkeypatch.setattr(evaluation, "database_dsn", lambda s: "postgresql://unused")
    monkeypatch.setattr(evaluation, "read_only_store", lambda *a: store)
    monkeypatch.setattr(evaluation, "_corpus_marker", lambda *a: {"chunks": 2, "fingerprint": "x"})
    metadata = {r["id"]: dict(r, eligible_chunks=1) for r in snapshot["sources"]}
    monkeypatch.setattr(evaluation, "_replay_source_metadata", lambda *a: metadata)
    seen = []

    def search(*args, **kwargs):
        seen.append((args[4], kwargs))
        return {"candidate_pool": [{"turn_id": "t1", "score": .7, "lexical_score": 0}],
                "retrieval_status": "complete", "search_diagnostics": {
                    "timings_ms": {"db_phase_ms": 10, "total_ms": 10}}}

    monkeypatch.setattr(srch, "search_conversations", search)
    original = srch._chunk_query_vector
    assert evaluation.main(["--replay-search", "--cases", str(cases_path), "--org", ORG,
                            "--user", "a", "--repeat", "2", "--out", str(tmp_path / "out"),
                            "--embedding-cache", str(tmp_path / "cache.json")]) == 0
    assert len(seen) == 2 and seen[0][0] == {"query": "alpha", "top_k": 3}
    assert all(k["echo_text"] == case["question"] for _, k in seen)
    assert store.closed and srch._chunk_query_vector is original
    report = json.loads(next((tmp_path / "out").glob("search_replay_*.json")).read_text())
    assert report["agent_model_calls"] == report["embedding_attempts"] == 0
    assert case["question"] not in capsys.readouterr().out


def test_live_search_missing_positive_gold_remains_in_accuracy_denominator():
    _, suite = _offline_rubric_fixture()
    case = suite["cases"][0]
    case["gold"].update(status="confirmed", confirmed_by_user=True)
    scored = evaluation._score_live_search(case, {"candidate_pool": []}, {})
    assert scored["metrics"]["reference_hit5"] is False
    assert scored["rubric"]["R3"] == "fail"


def test_lg28_eval_report_turn_needs_five_rubric_codes_and_eval_context():
    report = {"user_text": "근거 기준을 평가해줘",
              "final_answer_text": "G2·G5·G6 실패, R3·R4 확인, X5 오염"}
    decision = {"user_text": "search.py 누가 맡지?", "final_answer_text": "G6·X5·R1~R8 평가"}
    assert ef.is_eval_report(report) and not ef.is_eval_report(decision)
