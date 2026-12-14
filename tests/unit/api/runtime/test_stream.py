"""SV06-S1-a — GET /runtime/runs/{id}/stream 진행 안내 SSE 계약 시험."""

from __future__ import annotations

import json
import secrets

from fastapi.testclient import TestClient

from agentcenter.api.routers.runtime import stream as stream_mod
from agentcenter.runtime.progress import progress_for_event
from agentcenter.security import hash_token

from ._helpers import RUNS_URL, _cookie, _seed


def _user(store, oid, sub, role="viewer"):
    user = store.upsert_oidc_user("https://idp.test", sub)
    store.ensure_membership(oid, str(user["id"]), role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    return f"user:{user['id']}", token


def _run(store, oid, owner, status="running"):
    agent = store.create_agent(oid, client_name="personal", registration_mode="manual")
    session = store.create_agent_session(
        oid, agent_id=str(agent["id"]), external_session_id=f"s-{secrets.token_hex(4)}"
    )
    run = store.create_run(
        oid, session_id=str(session["id"]), external_run_id=f"r-{secrets.token_hex(4)}"
    )
    with store.tx() as db:
        db.execute("UPDATE runs SET created_by=?, status=? WHERE id=?", (owner, status, run["id"]))
    return str(run["id"])


def _event(store, oid, run_id, etype, payload, n):
    store.insert_event(
        organization_id=oid,
        connector_id="runtime",
        event_id=f"{run_id}:{n}",
        resolved_run_id=run_id,
        type=etype,
        occurred_at="2026-01-01T00:00:00+00:00",
        received_at="2026-01-01T00:00:00+00:00",
        payload=json.dumps(payload),
    )


def _frames(text):
    out = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            out.append((fields["event"], json.loads(fields["data"]), fields.get("id")))
    return out


def test_progress_labels_use_fixed_text_and_hide_arguments():
    call = progress_for_event("runtime.tool_call", {"step": 1, "tool": "conversation_search_own"})
    assert call == {"code": "tool_call", "label": "대화를 검색하는 중", "step": 1}
    read = progress_for_event("runtime.tool_call", {"tool": "conversation_read_admin", "args": "x"})
    assert read["label"] == "대화 원문을 확인하는 중" and "args" not in read
    assert (
        progress_for_event("runtime.tool_call", {"tool": "other"})["label"] == "도구를 실행하는 중"
    )
    assert progress_for_event("runtime.tool_result", {"step": 1})["code"] == "writing"
    assert progress_for_event("runtime.llm_call", {"tokens_in": 1}) is None
    assert progress_for_event("runtime.state_transition", {"to": "completed"}) is None
    assert progress_for_event("runtime.state_transition", {"to": "running"})["code"] == "running"


def test_stream_order_done_answer_and_no_leak(api_env, monkeypatch) -> None:
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    owner, token = _user(store, oid, "stream-a")
    _other, other_token = _user(store, oid, "stream-b")
    run_id = _run(store, oid, owner, status="completed")
    _event(store, oid, run_id, "runtime.state_transition", {"to": "running"}, 1)
    _event(
        store, oid, run_id, "runtime.tool_call", {"step": 1, "tool": "conversation_search_own"}, 2
    )
    _event(store, oid, run_id, "runtime.tool_result", {"step": 1}, 3)
    monkeypatch.setattr(stream_mod, "_final_answer", lambda *a: "답변 본문입니다")
    url = f"{RUNS_URL}/{run_id}/stream"
    with TestClient(app) as c:
        r = c.get(url, headers=_cookie(token))
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        frames = _frames(r.text)
        codes = [d["code"] for e, d, _ in frames if e == "progress"]
        assert codes == ["queued", "running", "tool_call", "writing"]
        assert frames[-1][0] == "done"
        assert frames[-1][1] == {
            "run_id": run_id, "status": "completed", "answer": "답변 본문입니다", "error_code": "",
            "citations": [],  # 근거 줄 없는 답 — 빈 목록(2026-12-11 원문 근거 설명 추가)
            # 2026-12-13 assistant-skill-cards-v1 — 카드 이벤트 없는 답은 null
            "skill_cards": None, "structured_contracts": ["assistant-skill-cards-v1"],
        }  # fmt: skip
        # 진행 프레임에는 답변·도구 인자가 없다
        assert "답변 본문" not in "".join(json.dumps(d) for e, d, _ in frames if e == "progress")
        # 같은 조직의 다른 viewer·존재하지 않는 run은 404, operator는 허용
        assert c.get(url, headers=_cookie(other_token)).status_code == 404
        assert c.get(f"{RUNS_URL}/nope/stream", headers=_cookie(token)).status_code == 404
        assert c.get(url, headers=_cookie(op)).status_code == 200
        assert c.get(url).status_code in (401, 403)


def test_resume_with_last_event_id_skips_earlier_progress(api_env, monkeypatch) -> None:
    store, app, _svc = api_env
    oid, _op, _vw = _seed(store)
    owner, token = _user(store, oid, "stream-r")
    run_id = _run(store, oid, owner, status="completed")
    _event(store, oid, run_id, "runtime.tool_call", {"tool": "conversation_search_own"}, 1)
    _event(store, oid, run_id, "runtime.tool_result", {"step": 1}, 2)
    monkeypatch.setattr(stream_mod, "_final_answer", lambda *a: "끝")
    url = f"{RUNS_URL}/{run_id}/stream"
    with TestClient(app) as c:
        first = _frames(c.get(url, headers=_cookie(token)).text)
        first_cursor = next(i for e, d, i in first if d.get("code") == "tool_call")
        again = _frames(c.get(url, headers={**_cookie(token), "Last-Event-ID": first_cursor}).text)
        assert [d["code"] for e, d, _ in again if e == "progress"] == ["writing"]
        assert again[-1][0] == "done" and again[-1][1]["answer"] == "끝"
        assert c.get(f"{url}?cursor=abc", headers=_cookie(token)).status_code == 422


def test_failed_run_reports_error_code_without_answer(api_env, monkeypatch) -> None:
    store, app, _svc = api_env
    oid, _op, _vw = _seed(store)
    owner, token = _user(store, oid, "stream-f")
    run_id = _run(store, oid, owner, status="failed")
    _event(store, oid, run_id, "runtime.error", {"code": "provider_error", "message": "X"}, 1)
    monkeypatch.setattr(stream_mod, "_final_answer", lambda *a: "나오면 안 됨")
    with TestClient(app) as c:
        done = _frames(c.get(f"{RUNS_URL}/{run_id}/stream", headers=_cookie(token)).text)[-1]
    assert done[0] == "done" and done[1]["status"] == "failed"
    assert done[1]["answer"] == "" and done[1]["error_code"] == "provider_error"


def test_open_run_times_out_with_error_frame(api_env, monkeypatch) -> None:
    store, app, _svc = api_env
    oid, _op, _vw = _seed(store)
    owner, token = _user(store, oid, "stream-t")
    run_id = _run(store, oid, owner, status="running")
    with TestClient(app) as c:
        monkeypatch.setattr(app.state.settings, "runtime_stream_max_seconds", 0.3)
        monkeypatch.setattr(app.state.settings, "runtime_stream_poll_seconds", 0.05)
        frames = _frames(c.get(f"{RUNS_URL}/{run_id}/stream", headers=_cookie(token)).text)
    assert frames[-1] == ("error", {"code": "stream_timeout"}, None)


def test_final_answer_picks_last_assistant_message_of_this_run(monkeypatch):
    msgs = [
        {"role": "assistant", "run_id": "r1", "content": "검색 중", "tool_calls": '[{"id":"1"}]'},
        {"role": "tool", "run_id": "r1", "content": "결과"},
        {"role": "assistant", "run_id": "r2", "content": "다른 실행", "tool_calls": "[]"},
        {"role": "assistant", "run_id": "r1", "content": "최종 답변", "tool_calls": "[]"},
    ]  # fmt: skip
    monkeypatch.setattr(stream_mod.storeio, "resolve_runtime_session_id", lambda s, a: "rs")
    monkeypatch.setattr(stream_mod.storeio, "load_runtime_messages", lambda *a, **k: msgs)
    assert stream_mod._final_answer(object(), "o", "r1", {"session_id": "x"}) == "최종 답변"
    assert stream_mod._final_answer(object(), "o", "r3", {"session_id": "x"}) == ""
    monkeypatch.setattr(stream_mod.storeio, "resolve_runtime_session_id", lambda s, a: "")
    assert stream_mod._final_answer(object(), "o", "r1", {"session_id": "x"}) == ""
