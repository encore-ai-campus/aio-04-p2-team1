"""기록용 어시스턴트 체크포인트 — 저장 실패 무시, 보관 기한 정리, 조회 API 권한."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.runtime.assistant_graph import checkpoint_thread
from agentcenter.runtime.checkpoint import RecordingCheckpointSaver
from agentcenter.store.db import Store
from agentcenter.store.util import _iso


def _seed(store: Store) -> tuple[str, str, str]:
    """조직 + operator·viewer 세션(api/runtime/_helpers._seed와 같은 모양)."""
    import secrets

    from agentcenter.security import hash_token

    oid = str(store.create_organization("CkptOrg")["id"])
    tokens = []
    for subject, role in (("ck-op", "operator"), ("ck-vw", "viewer")):
        user = store.upsert_oidc_user("https://idp.test", subject, display_name=subject)
        store.ensure_membership(oid, str(user["id"]), role=role)
        token = "sess_" + secrets.token_urlsafe(24)
        store.create_session(user["id"], hash_token(token), org_id=oid)
        tokens.append(token)
    return oid, tokens[0], tokens[1]


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"agentcenter_session={token}"}


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "ckpt.db")
    yield s
    s.close()


def _checkpoint(cid: str, values: dict) -> dict:
    return {"v": 1, "id": cid, "ts": "2026-12-14T00:00:00+00:00", "channel_values": values,
            "channel_versions": {}, "versions_seen": {}}  # fmt: skip


def _put(saver, thread: str, cid: str, values: dict, run_id: str = "r1", org: str = "o1"):
    cfg = {"configurable": {"thread_id": thread, "run_id": run_id, "organization_id": org}}
    return saver.put(cfg, _checkpoint(cid, values), {"source": "loop", "step": 1}, {})


def test_recording_saver_never_breaks_the_run(store: Store, monkeypatch) -> None:
    saver = RecordingCheckpointSaver(store)

    def boom(**_):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "put_runtime_checkpoint", boom)
    cfg = {"configurable": {"thread_id": "assistant:r1"}}
    assert saver.put(cfg, _checkpoint("c1", {}), {"step": 0}, {}) is cfg
    monkeypatch.setattr(store, "put_runtime_checkpoint_write", boom)
    saver.put_writes(cfg | {"configurable": {"thread_id": "assistant:r1", "checkpoint_id": "c1"}},
                     [("answer", "x")], "task-1")  # fmt: skip


def test_purge_removes_only_old_assistant_threads(store: Store) -> None:
    saver = RecordingCheckpointSaver(store)
    _put(saver, "assistant:old", "c1", {"answer": "a"})
    _put(saver, "other:keep", "c2", {"answer": "b"})
    future = _iso(datetime.now(UTC) + timedelta(days=1)) or ""
    past = _iso(datetime.now(UTC) - timedelta(days=1)) or ""
    assert store.purge_runtime_checkpoints(thread_prefix="assistant:", before_iso=past) == 0
    assert store.purge_runtime_checkpoints(thread_prefix="assistant:", before_iso=future) == 1
    assert store.list_runtime_checkpoints(thread_id="assistant:old") == []
    assert len(store.list_runtime_checkpoints(thread_id="other:keep")) == 1


def test_checkpoint_api_is_limited_to_the_run_owner_or_operator(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    try:
        oid, op, vw = _seed(store)
        agent = store.create_agent(oid, client_name="rt", registration_mode="manual")
        sess = store.create_agent_session(oid, agent_id=str(agent["id"]), external_session_id="e")
        run = store.create_run(
            oid, session_id=str(sess["id"]), external_run_id="x", status="completed"
        )
        rid = str(run["id"])  # created_by 없음 → viewer 본인 실행이 아니다
        saver = RecordingCheckpointSaver(store)
        values = {"answer": "초안", "last_category": "ok",
                  "final": {"answer": "최종", "claims": [{"kind": "value"}]}}  # fmt: skip
        _put(saver, checkpoint_thread(rid), "c1", values, run_id=rid, org=oid)
        settings = Settings(mode="debug", db_path=tmp_path / "api.db")
        app = create_app(settings=settings, store=store)
        url = f"/api/v1/runtime/runs/{rid}/checkpoints"
        with TestClient(app) as c:
            body = c.get(url, headers=_cookie(op)).json()
            assert body["items"][0]["answer"] == "초안"
            assert body["items"][0]["final_answer"] == "최종"
            assert "messages" not in body["items"][0]
            assert c.get(url, headers=_cookie(vw)).status_code == 404
    finally:
        store.close()
