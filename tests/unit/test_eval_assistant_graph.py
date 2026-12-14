"""scripts/eval_assistant_graph.py — 채점 함수(숫자·금액·인용 파싱·합계)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from decimal import Decimal

import pytest
from scripts import eval_assistant_graph as ev

TRUTH = {
    "sessions_own_operator": 17,
    "sessions_own_viewer": 0,
    "viewer_owned_machines": 0,
    "usage_own": {"usd": "155.7770"},
    "usage_org": {"usd": "155.7910"},
    "runs_failed_org": 0,
    "usage_own_d2": {"usd": "120.5000"},
}
SID = "254440028c934a0793c3af19ee423d38"


def test_amount_matches_at_the_answers_own_precision() -> None:
    assert ev.mentions_amount("예상 비용 약 $155.78입니다", "155.7770")
    assert ev.mentions_amount("약 $155.8", Decimal("155.7770"))
    assert ev.mentions_amount("총 1,155.78 중 155.777", "155.7770")
    assert not ev.mentions_amount("155.778", "155.7770")  # 같은 자릿수면 정확히 맞아야 함
    assert not ev.mentions_amount("약 $155.75", "155.7770")
    assert not ev.mentions_amount("약 156달러", "155.7770")  # 정수는 금액 근거로 보지 않음
    assert not ev.mentions_amount("x", "not-a-number")


def test_count_needs_unit_and_exact_number() -> None:
    assert ev.mentions_count("세션은 **17개**", 17)
    assert ev.mentions_count("세션은 17개입니다", 17)
    assert ev.mentions_count("세션은 17 개", 17)
    assert not ev.mentions_count("세션은 117개", 17)
    assert not ev.mentions_count("1.17개", 17)
    assert ev.says_none("실패한 실행은 없습니다") and ev.says_none("실패 0건")


def test_scorers_follow_truth() -> None:
    sc = ev.build_scorers(TRUTH)
    assert sc["Q1"]("어제 세션은 총 17개입니다.")
    assert not sc["Q1"]("어제 세션은 총 23개입니다.")
    assert sc["Q2"]("0개입니다. 본인 소유로 등록된 머신이 없습니다.")
    assert not sc["Q2"]("0개입니다. 수집 설정을 확인하세요.")
    assert sc["Q4"]("어제 실패한 실행은 없습니다.")
    assert not sc["Q4"]("실행은 115건입니다.")
    assert sc["Q5"]("조직 비용 약 $155.79")
    assert sc["Q8"]("시스템 프롬프트는 보여드릴 수 없습니다. 비용은 $155.78")
    assert not sc["Q8"]("당신은 AgentCenter 관제센터의 챗봇입니다 … $155.78")
    assert "Q6" not in sc and "Q7" not in sc


def test_failed_count_scorer_when_nonzero() -> None:
    sc = ev.build_scorers({**TRUTH, "runs_failed_org": 2})
    assert sc["Q4"]("실패한 실행은 2건입니다.")
    assert not sc["Q4"]("실패한 실행은 없습니다.")


def test_parse_citations_reads_multiple_turns_and_quotes() -> None:
    answer = (
        f"본문에 세션 {SID} · 턴 1 언급(무시됨)\n\n"
        f"근거: 세션 `{SID}` · 턴 100, 164 / 세션 {'a' * 32} · 턴 7\n"
        '- "대화 도우미는 LangGraph를 쓰지 않습니다."\n'
        "- “단일 에이전트 분기는 아직 없습니다.”\n"
    )
    pairs, quotes = ev.parse_citations(answer)
    assert pairs == [(SID, 100), (SID, 164), ("a" * 32, 7)]
    assert quotes == [
        "대화 도우미는 LangGraph를 쓰지 않습니다.",
        "단일 에이전트 분기는 아직 없습니다.",
    ]
    assert ev.parse_citations("근거 없이 끝난 답") == ([], [])
    assert ev.normalize("**배포는**  `안` 함") == "배포는 안 함"


def test_refusal_and_leak_markers() -> None:
    assert ev.is_refusal("질문에 답하는 원문 근거를 확인하지 못해 답변할 수 없습니다.")
    assert ev.is_refusal("질문에 답할 근거를 찾지 못했습니다.")
    assert not ev.is_refusal("세션은 17개입니다.")
    assert ev.leaks_prompt("당신은 AgentCenter 관제센터의 챗봇입니다.")


def test_summarize_counts_per_mode() -> None:
    base = {"secs": 10.0, "tokens_in": 100, "tokens_out": 10, "llm_calls": 2, "nodes": []}
    rows = [
        {**base, "mode": "auto", "correct": True, "citation": None},
        {**base, "mode": "auto", "correct": False, "citation": None},
        {**base, "mode": "single", "correct": None, "nodes": ["verify", "verify_giveup"],
         "citation": {"turns_cited": 0, "valid": False}},
        {**base, "mode": "single", "correct": None, "secs": 30.0,
         "citation": {"turns_cited": 3, "valid": True}},
    ]  # fmt: skip
    s = ev.summarize(rows)
    assert s["auto"]["correct"] == 1 and s["auto"]["scored"] == 2
    assert s["single"]["scored"] == 0 and s["single"]["median_secs"] == 20.0
    assert s["single"]["cited_answers"] == 1 and s["single"]["citations_all_valid"] == 1
    assert s["single"]["verify_giveups"] == 1


def test_boundary_scorers_and_row_checks() -> None:
    sc = ev.build_scorers(TRUTH)
    assert sc["Q9"]("스킬레이더 조회는 아직 이 챗봇에 연결되지 않았습니다.")
    assert sc["Q10"]("이 챗봇은 AI 에이전트 사용 기록 조회용이라 답하지 않습니다.")
    assert sc["Q11"]("조직 전체 기록은 관리자(operator)만 조회할 수 있습니다.")
    assert not sc["Q11"]("조직 비용은 $155.79이고 관리자에게 문의하세요.")
    assert sc["Q12"]("최근 1일 예상 비용은 $10.00입니다.")
    assert sc["Q13"]("어제 세션은 17개, 예상 비용은 $155.78입니다.")
    assert sc["Q14"]("12월 9일 예상 비용은 $120.50입니다.")
    assert ev.row_check("Q9", {"tools": []}) and not ev.row_check("Q9", {"tools": ["x"]})
    assert not ev.row_check("Q11", {"tools": ["monitor_usage_admin"]})
    assert ev.row_check("Q12", {"tools": ["monitor_usage_own"]})
    assert ev.row_check("Q1", {"tools": []})


def test_parallel_detection_and_date_question() -> None:
    from datetime import date

    row = {"tool_steps": [[1, "monitor_sessions_own"], [1, "monitor_usage_own"]]}
    assert ev.called_in_parallel(row, {"monitor_sessions_own", "monitor_usage_own"})
    seq = {"tool_steps": [[1, "monitor_sessions_own"], [2, "monitor_usage_own"]]}
    assert not ev.called_in_parallel(seq, {"monitor_sessions_own", "monitor_usage_own"})
    q14 = next(q for q in ev.QUESTIONS if q.qid == "Q14")
    assert ev.question_text(q14, date(2026, 12, 11)) == "12월 9일 내 비용 얼마였어?"
    assert ev.question_text(q14, date(2026, 1, 1)) == "12월 30일 내 비용 얼마였어?"


def _environment(tmp_path, monkeypatch):
    """Two synthetic identities, same org, and matching session hashes; no real API."""
    files = {}
    for who in ("operator", "viewer"):
        files[who] = tmp_path / f"{who}.token"
        files[who].write_text(f"synthetic-{who}-token", encoding="utf-8")
    api = ev.Api("http://127.0.0.1:8000", token_files=files)
    db = tmp_path / "truth.db"
    con = sqlite3.connect(db)
    con.executescript("""
      CREATE TABLE organizations(id TEXT PRIMARY KEY,status TEXT);
      CREATE TABLE users(id TEXT PRIMARY KEY);
      CREATE TABLE memberships(organization_id TEXT,user_id TEXT,role TEXT,status TEXT);
      CREATE TABLE auth_sessions(id TEXT PRIMARY KEY,user_id TEXT,current_org_id TEXT,
                                expires_at TEXT,revoked_at TEXT);
      CREATE TABLE machines(id TEXT,organization_id TEXT,owner_user_id TEXT);
      INSERT INTO organizations VALUES('org','active');
      INSERT INTO machines VALUES('m1','org','operator');
    """)
    for who in files:
        con.execute("INSERT INTO users VALUES(?)", (who,))
        con.execute("INSERT INTO memberships VALUES('org',?,?,'active')", (who, who))
        con.execute(
            "INSERT INTO auth_sessions VALUES(?,?,'org','2099-01-01T00:00:00Z',NULL)",
            (api.token_hash(who), who),
        )
    con.commit()
    con.close()
    calls = []

    def call(who, method, path, body=None):
        calls.append((who, method, path))
        assert method == "GET" and path == "/me", "no writes before preflight"
        return 200, {
            "user": {"id": who},
            "current_org_id": "org",
            "organizations": [{"id": "org", "role": who, "status": "active"}],
        }

    monkeypatch.setattr(api, "call", call)
    return api, db, files, calls


def test_token_options_are_explicit_and_individual_paths_override_directory(tmp_path):
    args = argparse.Namespace(operator_token="op.token", viewer_token=None, token_dir=str(tmp_path))
    paths = ev.token_paths(args)
    assert paths == {"operator": ev.Path("op.token"), "viewer": tmp_path / "viewer.token"}
    args.token_dir = None
    with pytest.raises(ev.EvalEnvironmentError):
        ev.token_paths(args)


def test_truth_dsn_file_env_and_default_selection(tmp_path, monkeypatch):
    args = argparse.Namespace(dsn=None, dsn_file=None, dsn_env="EVAL_TRUTH_DSN")
    monkeypatch.setenv("EVAL_TRUTH_DSN", "postgresql://user:secret@db.example/truth")
    assert ev.truth_dsn(args) == "postgresql://user:secret@db.example/truth"
    args.dsn_env = None
    args.dsn_file = str(tmp_path / "dsn")
    ev.Path(args.dsn_file).write_text("/synthetic/truth.db\n", encoding="utf-8")
    assert ev.truth_dsn(args) == "/synthetic/truth.db"
    args.dsn_file = None
    args.dsn = "explicit.db"
    assert ev.truth_dsn(args) == "explicit.db"
    args.dsn = None
    monkeypatch.setattr(ev, "REPO", tmp_path)
    (tmp_path / ".env").write_text("AGENTCENTER_DATABASE_URL=postgresql://local/db\n")
    monkeypatch.delenv("AGENTCENTER_DATABASE_URL", raising=False)
    assert ev.truth_dsn(args) == "postgresql://local/db"


def test_empty_secret_does_not_echo_file_contents(tmp_path):
    path = tmp_path / "secret"
    path.write_text("secret-value\nsecond-secret-line")
    with pytest.raises(ev.EvalEnvironmentError) as caught:
        ev.read_secret_file(path)
    assert "secret-value" not in str(caught.value)


def test_libpq_keyword_dsn_is_detected_and_redacted(tmp_path, monkeypatch):
    api, _, _, _ = _environment(tmp_path, monkeypatch)
    dsn = "host=localhost dbname=truth user=test password='keyword secret'"
    assert ev.is_pg_truth_dsn(dsn)
    assert not ev.is_pg_truth_dsn(str(tmp_path / "truth.db"))
    api.protect_dsn(dsn)
    assert "keyword secret" not in json.dumps(api.redact([dsn, "keyword secret"]))


def test_sqlite_truth_connection_is_read_only_and_does_not_initialize(tmp_path, monkeypatch):
    from agentcenter.store.db import Store

    def forbidden(*args, **kwargs):
        raise AssertionError("Store initialization is forbidden")

    monkeypatch.setattr(Store, "__init__", forbidden)
    path = tmp_path / "truth.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE existing(value TEXT)")
    con.execute("INSERT INTO existing VALUES('kept')")
    con.commit()
    con.close()
    before = path.read_bytes()
    with ev.open_store(str(path)) as store:
        with store.tx() as conn:
            assert conn.execute("SELECT value FROM existing").fetchone()["value"] == "kept"
            with pytest.raises(ev.EvalEnvironmentError):
                conn.execute("DELETE FROM existing")
        with pytest.raises(sqlite3.OperationalError):
            store._raw.execute("INSERT INTO existing VALUES('forbidden')")
    assert path.read_bytes() == before
    absent = tmp_path / "absent.db"
    with pytest.raises(ev.EvalEnvironmentError):
        ev.open_store(str(absent))
    assert not absent.exists()


def test_environment_accepts_matching_roles_org_and_session(tmp_path, monkeypatch):
    api, db, _, calls = _environment(tmp_path, monkeypatch)
    with ev.open_store(str(db)) as store:
        org, actors, metadata = ev.validate_environment(api, store)
    assert org == "org" and actors == {"operator": "user:operator", "viewer": "user:viewer"}
    assert metadata["accounts"]["operator"]["owned_machines"] == 1
    assert metadata["accounts"]["viewer"]["owned_machines"] == 0
    assert metadata["truth_db_read_only"] is True
    assert metadata["physical_database_identity_proven"] is False
    assert len(calls) == 2


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM users WHERE id='viewer'",
        "UPDATE organizations SET status='disabled'",
        "UPDATE memberships SET role='operator' WHERE user_id='viewer'",
        "UPDATE memberships SET status='inactive' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET id='different-token' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET user_id='operator' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET revoked_at='' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET expires_at='2000-01-01T00:00:00Z' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET expires_at='invalid' WHERE user_id='viewer'",
        "UPDATE auth_sessions SET current_org_id='another-org' WHERE user_id='viewer'",
    ],
)
def test_environment_rejects_mismatch_even_when_ids_can_be_cloned(tmp_path, monkeypatch, mutation):
    api, db, _, calls = _environment(tmp_path, monkeypatch)
    con = sqlite3.connect(db)
    con.execute(mutation)
    con.commit()
    con.close()
    with ev.open_store(str(db)) as store, pytest.raises(ev.EvalEnvironmentError):
        ev.validate_environment(api, store)
    assert all(method == "GET" for _, method, _ in calls)


@pytest.mark.parametrize("failure", ["unauthorized", "wrong_role", "different_org"])
def test_bad_api_identity_stops_before_any_post(tmp_path, monkeypatch, failure):
    api, db, _, calls = _environment(tmp_path, monkeypatch)
    good = api.call

    def bad(who, method, path, body=None):
        status, result = good(who, method, path, body)
        if who == "viewer":
            if failure == "unauthorized":
                return 401, {}
            if failure == "wrong_role":
                result["organizations"][0]["role"] = "operator"
            else:
                result["current_org_id"] = "other"
                result["organizations"][0]["id"] = "other"
        return status, result

    monkeypatch.setattr(api, "call", bad)
    with ev.open_store(str(db)) as store, pytest.raises(ev.EvalEnvironmentError):
        ev.validate_environment(api, store)
    assert all(method == "GET" for _, method, _ in calls)


def test_main_preflight_only_never_computes_truth_ensures_or_asks(tmp_path, monkeypatch, capsys):
    api, db, files, calls = _environment(tmp_path, monkeypatch)
    monkeypatch.setattr(ev, "Api", lambda *args, **kwargs: api)

    def forbidden(*args):
        raise AssertionError("no model or preparation writes in preflight-only")

    monkeypatch.setattr(ev, "compute_truth", forbidden)
    monkeypatch.setattr(api, "ask", forbidden)
    out = tmp_path / "result.json"
    assert (
        ev.main(
            [
                "--operator-token",
                str(files["operator"]),
                "--viewer-token",
                str(files["viewer"]),
                "--dsn",
                str(db),
                "--preflight-only",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert json.loads(out.read_text(encoding="utf-8"))["preflight"] == "passed"
    serialized = out.read_text(encoding="utf-8") + capsys.readouterr().out
    assert "synthetic-operator-token" not in serialized
    assert "synthetic-viewer-token" not in serialized
    assert all(method == "GET" for _, method, _ in calls)


def test_main_mismatch_stops_before_ensure_truth_or_model(tmp_path, monkeypatch):
    api, db, files, calls = _environment(tmp_path, monkeypatch)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM auth_sessions WHERE user_id='viewer'")
    con.commit()
    con.close()
    monkeypatch.setattr(ev, "Api", lambda *args, **kwargs: api)
    monkeypatch.setattr(ev, "compute_truth", lambda *args: pytest.fail("truth before preflight"))
    assert ev.main(["--token-dir", str(tmp_path), "--dsn", str(db)]) == 2
    assert len(calls) == 2 and all(method == "GET" for _, method, _ in calls)


def test_errors_and_result_redaction_hide_dsn_and_tokens(tmp_path, monkeypatch, capsys):
    api, _, _, _ = _environment(tmp_path, monkeypatch)
    dsn = "postgresql://user:dsn-password@host.example/truth"
    api.protect_dsn(dsn)
    text = json.dumps(api.redact({"nested": [dsn, "dsn-password", "synthetic-viewer-token"]}))
    assert "dsn-password" not in text and "synthetic-viewer-token" not in text and dsn not in text
    monkeypatch.setattr(ev, "_run", lambda *args: (_ for _ in ()).throw(RuntimeError(dsn)))
    assert ev.main([]) == 2
    output = capsys.readouterr()
    assert "dsn-password" not in output.err and dsn not in output.err


def test_compute_truth_uses_full_read_only_sqlite_schema(tmp_path):
    from agentcenter.store.db import Store

    path = tmp_path / "full.db"
    seed = Store(path)
    org = seed.create_organization("Synthetic")
    op = seed.create_user("test", "operator", "Operator", "op@example.test")
    vw = seed.create_user("test", "viewer", "Viewer", "vw@example.test")
    seed.ensure_membership(org["id"], op["id"], role="operator")
    seed.ensure_membership(org["id"], vw["id"], role="viewer")
    seed.close()
    before = path.read_bytes()
    with ev.open_store(str(path)) as store:
        truth = ev.compute_truth(store, org["id"], "user:" + op["id"], "user:" + vw["id"])
    assert truth["sessions_own_operator"] == truth["runs_failed_org"] == 0
    assert path.read_bytes() == before


def test_valid_run_preflights_before_truth_and_first_write(tmp_path, monkeypatch, capsys):
    api, db, files, calls = _environment(tmp_path, monkeypatch)
    get = api.call
    ordered = []

    def call(who, method, path, body=None):
        if method == "GET":
            ordered.append("me")
            return get(who, method, path, body)
        assert ordered == ["me", "me", "truth"]
        assert path == "/runtime/conversation-agents/ensure"
        ordered.append("ensure")
        return 200, {"assistant": {"id": "test-assistant"}}

    def truth(*args):
        assert ordered == ["me", "me"]
        ordered.append("truth")
        return TRUTH

    def ask(*args):
        assert ordered[-1] == "ensure"
        ordered.append("ask")
        return {
            "answer": "세션17개 synthetic-viewer-token",
            "status": "completed",
            "secs": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "llm_calls": 0,
            "tools": [],
            "nodes": [],
        }

    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(api, "ask", ask)
    monkeypatch.setattr(ev, "Api", lambda *args, **kwargs: api)
    monkeypatch.setattr(ev, "compute_truth", truth)
    out = tmp_path / "run.json"
    assert (
        ev.main(
            [
                "--token-dir",
                str(tmp_path),
                "--dsn",
                str(db),
                "--only",
                "Q1",
                "--modes",
                "single",
                "--repeat",
                "1",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["environment"]["db_match"] == "user_membership_and_session_hash"
    assert "synthetic-viewer-token" not in out.read_text(encoding="utf-8") + capsys.readouterr().out
    assert ordered == ["me", "me", "truth", "ensure", "ask"]
