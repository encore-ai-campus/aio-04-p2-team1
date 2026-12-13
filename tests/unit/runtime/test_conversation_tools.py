"""SV04: 대화 조회는 실행 시점의 역할·소유자·조직으로 제한한다."""

import json
import sqlite3
from datetime import timedelta

import pytest

from agentcenter.runtime.conversation.queries import read_conversation
from agentcenter.runtime.conversation.setup import ensure_conversation_agents
from agentcenter.runtime.tools import ToolRegistry
from agentcenter.store.db import Store as DatabaseStore
from agentcenter.store.util import _iso, _now


class Store:
    def __init__(self):
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            "CREATE TABLE connectors(id TEXT,organization_id TEXT,machine_id TEXT);"
            "CREATE TABLE machines(id TEXT,organization_id TEXT,owner_user_id TEXT);"
            "CREATE TABLE conversation_turns(id TEXT,organization_id TEXT,agent_session_id TEXT,"
            "connector_id TEXT,turn_no INTEGER,user_text TEXT,commentary_text TEXT,"
            "final_answer_text TEXT,status TEXT,expires_at TEXT);"
        )
        self.users = {"a", "b"}
        self.roles = {"a": "viewer", "b": "operator"}
        self.audit_rows = []

    def get_membership(self, org, user):
        if org == "org" and user in self.roles:
            return {"role": self.roles[user], "status": "active"}
        return None

    def get_user_by_id(self, user):
        return {"id": user} if user in self.users else None

    def audit(self, org, actor_type, actor_id, action, details, **kwargs):
        self.audit_rows.append((org, actor_type, actor_id, action, details))
        return "audit-id"


def populated_store(owner="a"):
    store = Store()
    expiry = _iso(_now() + timedelta(days=1))
    store._conn.execute("INSERT INTO machines VALUES(?,?,?)", ("machine", "org", owner))
    store._conn.execute("INSERT INTO connectors VALUES(?,?,?)", ("connector", "org", "machine"))
    store._conn.execute(
        "INSERT INTO conversation_turns VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("turn", "org", "session", "connector", 1, "private", "", "answer", "complete", expiry),
    )
    return store


def test_read_quote_refs_round_trip_exact_raw_and_reject_forgery():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    raw = "**2단계 수집 오류 수정을 마쳤습니다.**\n\n`상태`  갱신을 완료했습니다."
    store._conn.execute("UPDATE conversation_turns SET final_answer_text=?", (raw,))
    result = registry._dispatch("builtin:conversation_read_own", {"session_id": "session"},
                                {}, {"actor": "user:a"})
    q = result["turns"][0]["quote_refs"][0]
    assert q["quote"] == raw[q["start"]:q["end"]]
    claims, problems = registry.resolve_quote_claims([
        {"kind": "quote", "quote_ref": q["quote_ref"]}])
    assert not problems and claims[0]["quote"] == raw
    from agentcenter.runtime.answer_format import quote_payload
    payload = quote_payload("수집 오류를 수정했습니다.", claims)
    assert raw in registry.ground_conversation_answer(payload)
    assert registry.grounding_diagnostics()["valid"]
    _, problems = registry.resolve_quote_claims([
        {"kind": "quote", "quote_ref": "q:invented"}])
    assert problems
    _, problems = registry.resolve_quote_claims([
        {"kind": "quote", "quote_ref": q["quote_ref"], "turn_no": 99}])
    assert problems
    restored = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    restored.load_conversation_state(registry.export_conversation_state())
    assert restored.resolve_quote_claims([{"quote_ref": q["quote_ref"]}])[1] == []


def test_long_read_model_message_preserves_all_shown_handles_in_valid_json():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    result = {"session_id": "session", "turns": [
        {"id": f"t{i}", "turn_no": i, "user_text": "질문" * 10000,
         "final_answer_text": "정확한 완료 원문입니다.\n" * 10000}
        for i in range(5)]}
    registry._attach_quote_refs(result)
    text = registry.model_message_content(json.dumps(result, ensure_ascii=False))
    compact = json.loads(text)
    assert len(text) < 8000 and compact["has_more"]
    assert len(compact["turns"]) == 3
    assert all(t["quote_refs"] and t["text_truncated"] for t in compact["turns"])


@pytest.mark.parametrize(("user", "answer", "kind"), [
    ("확인할 질문만 줘봐", "쿠버네티스 장애를 해결한 기록을 찾아줘.", "question_example"),
    ("질문 예시 몇개 줘봐", "배포 장애 해결 기록을 찾아줘.", "question_example"),
    ("정답 순위와 유사도 보여줘", "검색 평가를 완료했습니다.", "evaluation_discussion"),
    ("진행해", "**2단계 수집 오류 수정을 마쳤습니다.** 다음 계획도 있습니다.",
     "completion_statement"),
    ("수정 방향을 정리해줘", "아직 수정은 시작하지 않았습니다.", "plan"),
    ("배경 " * 200 + "그때의 수정 방향은 어떻게 되는데?",
     "통합 수집기가 완성되면 읽는 부분은 남겨야 합니다.", "plan"),
    ("남은 일 정리해줘", "# 남은 일\n\n## 끝난 것\n전환과 재부팅 시험 통과",
     "completion_statement"),
])
def test_record_hints_distinguish_examples_evaluation_plans_and_completion(user, answer, kind):
    assert ToolRegistry._record_kind({"user_text": user, "final_answer_text": answer}) == kind


def test_example_reference_can_prove_mention_but_not_completed_incident():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    result = {"session_id": "session", "turns": [{"id": "t1", "turn_no": 1,
               "user_text": "확인할 질문만 줘봐",
               "final_answer_text": "쿠버네티스 배포 장애를 해결한 기록을 찾아줘."}]}
    registry._attach_quote_refs(result)
    registry._conversation_sources = [{**result["turns"][0], "session_id": "session"}]
    ref = result["turns"][0]["quote_refs"][0]["quote_ref"]
    _, problems = registry.resolve_quote_claims([
        {"kind": "quote", "quote_ref": ref, "evidence_use": "completion"}])
    assert problems == ["example_or_plan_does_not_prove_completion"]
    claims, problems = registry.resolve_quote_claims([
        {"kind": "quote", "quote_ref": ref, "evidence_use": "mention"}])
    assert not problems and claims[0]["quote_ref"] == ref
    shown = json.loads(registry.model_message_content(json.dumps(result, ensure_ascii=False)))
    assert shown["turns"][0]["record_kind"] == "question_example"


def test_exact_legacy_quote_gets_server_reference_but_paraphrase_does_not():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    registry._conversation_sources = [{"session_id": "s", "turn_no": 1,
                                       "final_answer_text": "수집 오류 수정을 마쳤습니다."}]
    claims, problems = registry.resolve_quote_claims([{"kind": "quote", "session_id": "s",
        "turn_no": 1, "quote": "수집 오류 수정을 마쳤습니다."}])
    assert not problems and claims[0]["quote_ref"] in registry.quote_options()
    bad, _ = registry.resolve_quote_claims([{"kind": "quote", "session_id": "s",
        "turn_no": 1, "quote": "모든 수집 오류를 완벽히 해결했습니다."}])
    assert not bad[0].get("quote_ref")


def test_owner_only_and_minimal_audit():
    store = populated_store()
    result = read_conversation(store, "org", "user:a", "session", admin=False)
    assert result["turns"][0]["user_text"] == "private"
    assert read_conversation(store, "org", "user:b", "session", admin=False)["turns"] == []
    assert len(store.audit_rows) == 2
    assert store.audit_rows[0][-1] == {"session_id": "session"}


def test_operator_can_read_but_viewer_cannot_use_admin_tool():
    store = populated_store()
    assert read_conversation(store, "org", "user:b", "session", admin=True)["turns"]
    with pytest.raises(PermissionError):
        read_conversation(store, "org", "user:a", "session", admin=True)


def test_search_answer_requires_source_read_and_literal_citation(monkeypatch):
    from agentcenter.runtime.conversation import search

    store = populated_store()
    store._conn.execute(
        "INSERT INTO conversation_turns SELECT 'unrelated',organization_id,agent_session_id,"
        "connector_id,2,'unrelated private content','',final_answer_text,status,expires_at "
        "FROM conversation_turns LIMIT 1"
    )
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    monkeypatch.setattr(search, "search_conversations", lambda *args, **kwargs: {
        "results": [{"session_id": "session", "turn_id": "turn", "score": 0.5}],
        "has_more": False,
    })
    registry._dispatch("builtin:conversation_search_own", {"query": "q"}, {}, {"actor": "user:a"})
    answer = '답변입니다. 근거: 세션 session · 턴 1 · "answer"'
    assert registry.ground_conversation_answer(answer) != answer
    selected = registry._dispatch("builtin:conversation_read_own", {"session_id": "session"}, {},
                                 {"actor": "user:a"})
    assert [t["id"] for t in selected["turns"]] == ["turn"]
    assert registry.ground_conversation_answer(answer) == answer
    invented = '답변입니다. 근거: 세션 session · 턴 1 · "invented quote"'
    assert registry.ground_conversation_answer(invented) != invented
    wrong_turn = answer.replace("턴 1", "턴 11")
    assert registry.ground_conversation_answer(wrong_turn) != wrong_turn
    extra = answer + '\n근거: 세션 session · 턴 1 · "invented second quotation"'
    assert "원문 근거를 확인하지 못해" in registry.ground_conversation_answer(extra)


def test_citation_restores_only_original_markdown_backticks():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    registry._conversation_sources = [{"session_id": "session", "turn_no": 1,
                                       "final_answer_text": "`src/db.py`에서 번호가 충돌했습니다."}]
    answer = '근거: 세션 session · 턴 1 · "src/db.py에서 번호가 충돌했습니다."'
    fixed = registry.ground_conversation_answer(answer)
    assert '"`src/db.py`에서 번호가 충돌했습니다."' in fixed
    invented = answer.replace("충돌했습니다", "해결했습니다")
    assert "원문 근거를 확인하지 못해" in registry.ground_conversation_answer(invented)


def test_source_citations_ignore_layout_but_not_identity_or_words():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    registry._conversation_sources = [{"session_id": "session", "turn_no": 1,
                                       "final_answer_text": "정확한 원문 문장입니다."}]
    for answer in [
        '근거: **세션** `session` · **턴** `1` · "정확한 원문 문장입니다."',
        '근거: 세션 session · 턴 1\n"정확한 원문 문장입니다."',
    ]:
        assert registry.ground_conversation_answer(answer) == answer
        assert registry.grounding_diagnostics()["reason"] == "ok"
    structured = {"answer": "확인했습니다.", "citations": [
        {"session_id": "session", "turn_no": 1, "quote": "정확한 원문 문장입니다."}
    ]}
    rendered = registry.ground_conversation_answer(json.dumps(structured))
    assert '근거: 세션 session · 턴 1' in rendered
    structured["citations"][0]["quote"] = "만들어낸 원문 문장입니다."
    registry.ground_conversation_answer(json.dumps(structured))
    diagnostic = registry.grounding_diagnostics()
    assert diagnostic["reason"] == "quote_mismatch"
    assert "만들어낸" not in str(diagnostic)


def test_prior_search_candidates_remain_readable_with_owner_check(monkeypatch):
    from agentcenter.runtime.conversation import search

    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    replies = iter([
        {"results": [], "candidate_pool": [
            {"session_id": "session", "turn_id": "turn", "score": 0.45}]},
        {"results": [{"session_id": "other-session", "turn_id": "other", "score": 0.5}]},
    ])
    monkeypatch.setattr(search, "search_conversations", lambda *a, **kw: next(replies))
    for _ in range(2):
        registry._dispatch("builtin:conversation_search_own", {"query": "q"}, {},
                           {"actor": "user:a"})
    assert len(registry.unread_conversation_candidates()) == 2
    args = {"session_id": "session", "turn_ids": ["turn"]}
    out = registry._dispatch("builtin:conversation_read_own", args, {}, {"actor": "user:a"})
    assert [t["id"] for t in out["turns"]] == ["turn"]
    hidden = registry._dispatch("builtin:conversation_read_own", args, {}, {"actor": "user:b"})
    assert hidden["turns"] == []


def test_model_pool_keeps_twenty_identities_in_valid_bounded_json():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    rows = [{"turn_id": f"t{i}", "session_id": "s" * 32, "turn_no": i, "score": .5,
             "snippet_user": "질문" * 200, "snippet_answer": "원문" * 200} for i in range(20)]
    text = registry.model_message_content(json.dumps({"results": rows[:3],
                                                     "candidate_pool": rows}))
    assert len(text) < 8000
    assert len(json.loads(text)["candidates"]) == 20


def test_model_message_keeps_candidate_session_metadata_and_verified_span():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    rows = [{"turn_id": f"t{i}", "session_id": "s" * 32, "turn_no": i, "score": .5,
             "session_title": f"Session {i}", "session_started_at": "2026-12-13T00:00:00Z",
             "agent": "claude-code", "snippet_user": "질문" * 200,
             "snippet_answer": "원문" * 200} for i in range(20)]
    hit = dict(rows[0], evidence_quote="원문", evidence_field="answer", evidence_start=0,
               evidence_end=2, evidence_verified=True, source_verification_required=False,
               score_scope="turn", rerank_score=.9)
    data = {"results": [hit], "candidate_pool": rows, "score_scope": "turn",
            "preprocess_version": "legacy"}
    original = json.dumps(data, ensure_ascii=False)
    text = registry.model_message_content(original)
    out = json.loads(text)
    assert len(text) < 8000 and len(out["candidates"]) == 20
    columns = out["candidate_columns"]
    assert columns[:6] == ["turn_id", "session_id", "turn_no", "cosine", "user", "answer"]
    assert out["candidates"][0][columns.index("session_title")] == "Session 0"
    assert out["candidates"][0][columns.index("agent")] == "claude-code"
    assert (
        out["candidates"][0][columns.index("session_started_at")] == rows[0]["session_started_at"]
    )
    assert out["results"][0]["evidence_verified"] is True
    assert out["results"][0]["evidence_end"] == 2
    assert out["results"][0]["score"] == .5 and out["results"][0]["rerank_score"] == .9
    assert out["preprocess_version"] == "legacy" and out["score_scope"] == "turn"
    assert json.dumps(data, ensure_ascii=False) == original


def test_model_message_marks_long_titles_truncated_without_losing_candidate_ids():
    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    rows = [{"turn_id": f"t{i}", "session_id": "s" * 32, "turn_no": i, "score": .5,
             "session_title": "긴 제목" * 1000, "agent": "claude-code",
             "session_started_at": "2026-12-13T00:00:00Z",
             "snippet_user": "질문" * 1000, "snippet_answer": "원문" * 1000}
            for i in range(20)]
    text = registry.model_message_content(json.dumps({"results": rows[:3], "candidate_pool": rows}))
    out = json.loads(text)
    assert len(text) < 8000 and [r[0] for r in out["candidates"]] == [f"t{i}" for i in range(20)]
    pos = out["candidate_columns"].index("session_title_truncated")
    assert all(r[pos] for r in out["candidates"])


def test_selected_turns_do_not_bypass_session_owner_boundary():
    store = populated_store()
    assert read_conversation(store, "org", "user:a", "session", admin=False,
                             turn_ids=["turn"])["turns"]
    assert read_conversation(store, "org", "user:b", "session", admin=False,
                             turn_ids=["turn"])["turns"] == []
    assert read_conversation(store, "org", "user:a", "another-session", admin=False,
                             turn_ids=["turn"])["turns"] == []
    with pytest.raises(ValueError):
        read_conversation(store, "org", "user:a", "session", admin=False, turn_ids=[])


@pytest.mark.parametrize("owner", ["", "deleted"])
def test_missing_owner_is_hidden_from_viewer(owner):
    store = populated_store(owner)
    assert read_conversation(store, "org", "user:a", "session", admin=False)["turns"] == []


def test_cross_org_is_hidden():
    store = populated_store()
    with pytest.raises(PermissionError):
        read_conversation(store, "other", "user:a", "session", admin=False)


def test_orphan_connector_is_admin_only():
    store = populated_store()
    store._conn.execute("DELETE FROM connectors")
    assert read_conversation(store, "org", "user:a", "session", admin=False)["turns"] == []
    assert read_conversation(store, "org", "user:b", "session", admin=True)["turns"]


def test_mixed_owner_session_is_hidden_entirely():
    store = populated_store()
    store._conn.execute("INSERT INTO machines VALUES(?,?,?)", ("other-machine", "org", "b"))
    store._conn.execute(
        "INSERT INTO connectors VALUES(?,?,?)", ("other-connector", "org", "other-machine")
    )
    expiry = _iso(_now() + timedelta(days=1))
    store._conn.execute(
        "INSERT INTO conversation_turns VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            "other-turn",
            "org",
            "session",
            "other-connector",
            2,
            "other secret",
            "",
            "",
            "complete",
            expiry,
        ),
    )
    assert read_conversation(store, "org", "user:a", "session", admin=False)["turns"] == []


def test_agent_definitions_have_separate_read_only_tools(tmp_path):
    db = DatabaseStore(tmp_path / "agents.db")
    try:
        org = db.create_organization("ConversationOrg")
        oid = str(org["id"])
        created = ensure_conversation_agents(db, oid, "test-model")
        assert ensure_conversation_agents(db, oid, "test-model") == created
        personal = db.get_agent_definition(created["agent_own"])
        admin = db.get_agent_definition(created["agent_admin"])
        assert personal is not None
        assert personal["tools"] == '["conversation_read_own", "conversation_search_own"]'
        assert admin is not None
        assert admin["tools"] == '["conversation_read_admin", "conversation_search_admin"]'
        assert all(tool["side_effect"] == "read" for tool in db.list_runtime_tools(oid))
        personal_registry = ToolRegistry(db, organization_id=oid, agent_def=personal)
        assert personal_registry.names() == ["conversation_read_own", "conversation_search_own"]
        assert personal_registry.get("conversation_read_admin") is None
        assert personal_registry.get("conversation_search_admin") is None
        denied = personal_registry.execute(
            "conversation_read_admin",
            {"session_id": "other"},
            run_ctx={"actor": "user:viewer"},
        )
        assert not denied.ok and "not allowed" in denied.error
        assert all("write" not in name for name in personal_registry.names())
    finally:
        db.close()


def test_real_store_owner_mapping_and_deleted_owner(tmp_path):
    db = DatabaseStore(tmp_path / "conversation.db")
    try:
        org = db.create_organization("ConversationOwners")
        oid = str(org["id"])
        viewer = db.upsert_oidc_user("https://idp.test", "viewer-a", email="old@example.com")
        admin = db.upsert_oidc_user("https://idp.test", "admin-b")
        db.ensure_membership(oid, str(viewer["id"]), role="viewer")
        db.ensure_membership(oid, str(admin["id"]), role="operator")
        machine = db.create_machine(oid, "pc", owner_user_id=str(viewer["id"]))
        connector = db.create_connector(oid, str(machine["id"]), "credential-hash")
        db.upsert_conversation_turn(
            organization_id=oid,
            agent_id="agent",
            agent_session_id="private-session",
            connector_id=str(connector["id"]),
            turn_key="turn-1",
            retention_days=30,
            fields={
                "turn_no": 1,
                "user_text": "private question",
                "commentary_text": "",
                "final_answer_text": "private answer",
                "status": "complete",
                "content_hash": "hash-1",
                "extractor_version": "test",
                "occurred_at": "",
                "parent_external_session_id": "",
                "branch_turn_no": None,
            },
        )
        assert read_conversation(db, oid, f"user:{viewer['id']}", "private-session", admin=False)[
            "turns"
        ]
        assert read_conversation(db, oid, f"user:{admin['id']}", "private-session", admin=True)[
            "turns"
        ]
        db.upsert_oidc_user("https://idp.test", "viewer-a", email="new@example.com")
        assert read_conversation(db, oid, f"user:{viewer['id']}", "private-session", admin=False)[
            "turns"
        ]
        with db.tx() as conn:
            conn.execute(
                "UPDATE machines SET owner_user_id='deleted-user' WHERE id=?", (machine["id"],)
            )
        assert (
            read_conversation(db, oid, f"user:{viewer['id']}", "private-session", admin=False)[
                "turns"
            ]
            == []
        )
        assert read_conversation(db, oid, f"user:{admin['id']}", "private-session", admin=True)[
            "turns"
        ]
        audits = db._conn.execute(
            "SELECT redacted_details FROM audit_logs WHERE action='conversation_session_read'"
        ).fetchall()
        assert audits and all("private question" not in row[0] for row in audits)
    finally:
        db.close()


def test_read_accepts_candidate_turn_number_and_feedback_names_bad_citation(monkeypatch):
    """1213-LG26 — 턴 번호를 넣어도 같은 세션 후보면 읽고, 인용 실패 안내는 위치만 알린다."""
    from agentcenter.runtime.conversation import search

    store = populated_store()
    store.list_runtime_tools = lambda **kwargs: []
    registry = ToolRegistry(store, organization_id="org", agent_def={"tools": []})
    pool = {
        "results": [],
        "candidate_pool": [
            {"session_id": "session", "turn_id": "turn", "turn_no": 7, "score": 0.45}
        ],
    }
    monkeypatch.setattr(search, "search_conversations", lambda *a, **kw: pool)
    registry._dispatch("builtin:conversation_search_own", {"query": "q"}, {}, {"actor": "user:a"})
    args = {"session_id": "session", "turn_ids": ["7"]}
    out = registry._dispatch("builtin:conversation_read_own", args, {}, {"actor": "user:a"})
    assert [t["id"] for t in out["turns"]] == ["turn"]
    with pytest.raises(ValueError, match="turn_id"):
        registry._dispatch(
            "builtin:conversation_read_own",
            {"session_id": "session", "turn_ids": ["8"]},
            {},
            {"actor": "user:a"},
        )
    payload = json.dumps(
        {
            "answer": "본문",
            "citations": [
                {"session_id": "session", "turn_no": 7, "quote": "원문에 없는 긴 문장입니다"}
            ],
        }
    )
    registry.ground_conversation_answer(payload)
    text = registry.conversation_feedback(final=True)
    assert "1번째 인용(세션 session · 턴 7)" in text and "원문에 없는 긴 문장" not in text
    assert '"citations"' not in text and '"citations"' in registry.conversation_feedback()
    # 1213-LG28 F1: 원문의 줄바꿈을 띄어쓰기로 옮긴 인용도 같은 문장으로 본다.
    store._conn.execute(
        "UPDATE conversation_turns SET user_text=? WHERE id='turn'",
        ("박스가 안이쁘다.\n다른 박스처럼 바꿔줘",),
    )
    registry._dispatch("builtin:conversation_read_own", args, {}, {"actor": "user:a"})
    cite = {"session_id": "session", "turn_no": 1, "quote": "박스가 안이쁘다. 다른 박스처럼"}
    registry.ground_conversation_answer(json.dumps({"answer": "본문", "citations": [cite]}))
    assert registry.grounding_diagnostics()["valid"]
    # G1: 굵게(**)·줄 앞 목록 표시(- )를 빼고 옮긴 인용도 같은 문장으로 본다.
    store._conn.execute(
        "UPDATE conversation_turns SET user_text=? WHERE id='turn'",
        ("검사 결과 **121 통과**입니다.\n- 아직 재시작 전입니다",),
    )
    registry._dispatch("builtin:conversation_read_own", args, {}, {"actor": "user:a"})
    cite["quote"] = "검사 결과 121 통과입니다. 아직 재시작 전"
    registry.ground_conversation_answer(json.dumps({"answer": "본문", "citations": [cite]}))
    assert registry.grounding_diagnostics()["valid"]
