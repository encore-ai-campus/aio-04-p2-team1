"""수집기 → 서버 end-to-end (1209-SV03): 실제 ConversationSync가 실제 API로 보낸다."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from connector import conversation_sync as cs
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import hash_token
from agentcenter.store.db import Store

CRED = "conn-cred-e2e"
SAMPLES = Path(__file__).resolve().parents[2] / "data" / "ss01-samples"


class ClientHTTP:
    """CollectorHTTP 대역 — 같은 post_json 계약을 TestClient로 실행한다."""

    def __init__(self, client: TestClient) -> None:
        self.c = client

    def post_json(self, path, payload, *, idempotency_key=None):
        h = {"Authorization": f"Bearer {CRED}"}
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        r = self.c.post(path, json=payload, headers=h)
        return r.status_code, (r.json() if r.content else None)


@pytest.fixture()
def env(tmp_path):
    settings = Settings(mode="debug", db_path=tmp_path / "a.db", artifact_root=tmp_path / "art")
    store = Store(tmp_path / "a.db")
    app = create_app(settings=settings, store=store)
    org = store.create_organization("E2E")
    machine = store.create_machine(str(org["id"]), "box", os="linux")
    store.create_connector(str(org["id"]), str(machine["id"]), hash_token(CRED))
    with TestClient(app) as client:
        yield store, client, tmp_path, str(org["id"])
    store.close()


def _write_claude(root: Path, sid: str, n: int) -> Path:
    d = root / "proj"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    rows = []
    for i in range(1, n + 1):
        rows.append({"type": "user", "sessionId": sid, "message": {"content": f"요청 {i}"}})
        rows.append({"type": "assistant", "sessionId": sid,
                     "message": {"content": [{"type": "text", "text": f"안내 {i}"}]}})
        rows.append({"type": "assistant", "sessionId": sid,
                     "message": {"content": [{"type": "text", "text": f"답변 {i}"}]}})
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return p


def _sync(env, roots, clock_t):
    store, client, tmp, _ = env
    return cs.ConversationSync(ClientHTTP(client), tmp / "state", roots=roots,
                               clock=lambda: clock_t, settle_seconds=0)


def test_collector_to_server_no_duplicates(env):
    store, client, tmp, org = env
    root = tmp / "claude"
    p = _write_claude(root, "sess-aaa", 3)
    roots = {"claude": root, "codex": tmp / "x", "antigravity": []}
    t = p.stat().st_mtime + 10
    sync = _sync(env, roots, t)
    assert sync.cycle()["sent"] == 3
    sess = store.find_agent_session_by_external(org, "sess-aaa")
    rows = store.list_conversation_turns(str(sess["id"]))
    assert [r["user_text"] for r in rows] == ["요청 1", "요청 2", "요청 3"]
    assert rows[0]["commentary_text"] == "안내 1" and rows[0]["final_answer_text"] == "답변 1"
    # 상태 파일을 지운 새 수집기(재설치 상황)가 다시 보내도 서버에는 중복이 없다
    (tmp / "state" / cs.STATE_FILENAME).unlink()
    again = _sync(env, roots, t).cycle()
    assert again["sent"] + again["unchanged"] == 3  # 같은 멱등키라 첫 응답이 재생될 수 있다
    assert len(store.list_conversation_turns(str(sess["id"]))) == 3


def test_reuses_agent_created_by_event_collector(env):
    store, client, tmp, org = env
    h = {"Authorization": f"Bearer {CRED}", "Idempotency-Key": "ev-1"}
    ev = {"id": "ev-x", "occurred_at": "2026-12-09T01:00:00Z", "session_id": "sess-bbb",
          "run_id": "r1", "type": "run_state_changed", "source_epoch": "p", "source_sequence": 1,
          "payload": {"status": "running", "client_name": "claude-code"}}
    assert client.post("/api/v1/events/batch", json={"events": [ev]}, headers=h).status_code == 200
    agents_before = store._conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
    root = tmp / "claude"
    p = _write_claude(root, "sess-bbb", 1)
    sync = _sync(env, {"claude": root, "codex": tmp / "x", "antigravity": []},
                 p.stat().st_mtime + 10)
    assert sync.cycle()["sent"] == 1
    assert store._conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == agents_before
    sess = store.find_agent_session_by_external(org, "sess-bbb")
    agent = store.get_agent(str(sess["agent_id"]))
    assert agent["client_name"] == "claude-code"  # 이벤트 수집기가 분류한 agent 그대로


@pytest.mark.skipif(not (SAMPLES / "claude").is_dir(), reason="SS01 복사본 없음")
def test_real_sample_sessions_upload(env):
    store, client, tmp, org = env
    claude = tmp / "claude" / "proj"
    claude.mkdir(parents=True)
    src = next((SAMPLES / "claude").glob("e39b0575*.jsonl"))
    shutil.copy(src, claude / src.name)
    roots = {"claude": tmp / "claude", "codex": tmp / "x", "antigravity": []}
    sync = _sync(env, roots, (claude / src.name).stat().st_mtime + 10)
    stats = sync.cycle()
    assert stats["sent"] == 13 and stats["rejected"] == 0
    sess = store.find_agent_session_by_external(org, src.stem)
    rows = store.list_conversation_turns(str(sess["id"]))
    assert len(rows) == 13 and all(r["user_text"] for r in rows)
