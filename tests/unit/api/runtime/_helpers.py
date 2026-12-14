"""runtime 라우터 테스트 공용 헬퍼.

agentcenter.runtime 패키지는 병렬 개발 중이므로 service 계층을 fake
모듈로 sys.modules에 주입해 라우터의 HTTP 계약(인증·멱등·검증·페이지
네이션·감사)을 검증한다. store 의존 경로(runs/events)는 실제 Store로
검증한다.
"""

from __future__ import annotations

import json
import secrets
import sys
import types
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

AGENTS_URL = "/api/v1/runtime/agents"
TOOLS_URL = "/api/v1/runtime/tools"
SESSIONS_URL = "/api/v1/runtime/sessions"
RUNS_URL = "/api/v1/runtime/runs"
CORPUS_URL = "/api/v1/runtime/corpus/documents"


class FakeRuntimeService:
    """routers/runtime.py가 가정하는 service 계약의 인메모리 구현."""

    def __init__(self) -> None:
        self.agents: dict[str, dict[str, Any]] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.docs: dict[str, dict[str, Any]] = {}
        self.runs: dict[str, dict[str, Any]] = {}

    # ---- agents ----
    def create_agent_definition(self, store, *, organization_id, actor, **fields):
        aid = uuid.uuid4().hex
        row = {
            "id": aid,
            "organization_id": organization_id,
            "version": 1,
            "enabled": True,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            **fields,
        }
        self.agents[aid] = row
        return dict(row)

    def list_agent_definitions(
        self, store, organization_id, *, enabled=None, limit=50, cursor=None
    ):
        rows = [
            r
            for r in self.agents.values()
            if r["organization_id"] == organization_id
            and (enabled is None or bool(r.get("enabled")) == enabled)
        ]
        rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""))
        return [dict(r) for r in rows[:limit]]

    def get_agent_definition(self, store, organization_id, agent_id):
        r = self.agents.get(agent_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        return dict(r)

    def update_agent_definition(self, store, organization_id, agent_id, *, actor, **fields):
        r = self.agents.get(agent_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        r.update(fields)
        r["version"] = int(r.get("version") or 1) + 1
        return dict(r)

    def delete_agent_definition(self, store, organization_id, agent_id, *, actor):
        r = self.agents.get(agent_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        r["enabled"] = False
        return dict(r)

    # ---- tools ----
    def create_tool(self, store, *, organization_id, actor, **fields):
        tid = uuid.uuid4().hex
        row = {
            "id": tid,
            "organization_id": organization_id,
            "enabled": True,
            "created_at": "2026-01-01T00:00:00+00:00",
            **fields,
        }
        self.tools[tid] = row
        return dict(row)

    def list_tools(self, store, organization_id, *, enabled=None, limit=50, cursor=None):
        rows = [
            r
            for r in self.tools.values()
            if r["organization_id"] == organization_id
            and (enabled is None or bool(r.get("enabled")) == enabled)
        ]
        rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""))
        return [dict(r) for r in rows[:limit]]

    def get_tool(self, store, organization_id, tool_id):
        r = self.tools.get(tool_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        return dict(r)

    def update_tool(self, store, organization_id, tool_id, *, actor, **fields):
        r = self.tools.get(tool_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        r.update(fields)
        return dict(r)

    # ---- sessions ----
    def create_session(self, store, *, organization_id, agent_id, title, actor):
        sid = uuid.uuid4().hex
        row = {
            "id": sid,
            "organization_id": organization_id,
            "agent_id": agent_id,
            "title": title,
            "created_by": actor,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        self.sessions[sid] = row
        self.messages[sid] = []
        return dict(row)

    def list_sessions(
        self, store, organization_id, *, agent_id=None, created_by=None, limit=50, cursor=None
    ):
        rows = [
            r
            for r in self.sessions.values()
            if r["organization_id"] == organization_id
            and (agent_id is None or r.get("agent_id") == agent_id)
            and (created_by is None or r.get("created_by") == created_by)
        ]
        rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""))
        return [dict(r) for r in rows[:limit]]

    def get_session(self, store, organization_id, session_id):
        r = self.sessions.get(session_id)
        if r is None or r["organization_id"] != organization_id:
            return None
        return dict(r)

    def list_session_messages(self, store, organization_id, session_id, *, limit=50, cursor=None):
        msgs = self.messages.get(session_id, [])
        return [dict(m) for m in msgs[:limit]]

    # ---- runs ----
    def start_run(self, store, settings, *, org_id, agent_id, task, session_id=None, actor):
        rid = uuid.uuid4().hex
        row = {
            "run_id": rid,
            "id": rid,
            "organization_id": org_id,
            "agent_id": agent_id,
            "session_id": session_id or "",
            "task": task,
            "status": "queued",
            "created_by": actor,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        self.runs[rid] = row
        return dict(row)

    def get_run(self, store, organization_id, run_id):
        r = self.runs.get(run_id)
        if r is None or r.get("organization_id") != organization_id:
            return None
        return dict(r)

    def cancel_run(self, store, organization_id, run_id, *, actor):
        r = self.runs.get(run_id)
        if r is None or r.get("organization_id") != organization_id:
            return None
        if r.get("status") in ("completed", "failed", "cancelled"):
            raise RuntimeConflict("run is not cancellable")
        r["status"] = "cancelled"
        return dict(r)

    def resume_run(self, store, organization_id, run_id, *, actor):
        r = self.runs.get(run_id)
        if r is None or r.get("organization_id") != organization_id:
            return None
        if r.get("status") != "waiting_approval":
            raise RuntimeConflict("run is not waiting for approval")
        r["status"] = "queued"
        return dict(r)

    # ---- corpus ----
    def create_corpus_document(self, store, *, organization_id, actor, title, source_ref, content):
        did = uuid.uuid4().hex
        row = {
            "id": did,
            "organization_id": organization_id,
            "title": title,
            "source_ref": source_ref,
            "content_hash": "hash-" + did[:8],
            "chunk_count": 3,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        self.docs[did] = row
        return dict(row)

    def list_corpus_documents(self, store, organization_id, *, limit=50, cursor=None):
        rows = [r for r in self.docs.values() if r["organization_id"] == organization_id]
        rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""))
        return [dict(r) for r in rows[:limit]]

    def delete_corpus_document(self, store, organization_id, document_id, *, actor):
        r = self.docs.get(document_id)
        if r is None or r["organization_id"] != organization_id:
            return False
        del self.docs[document_id]
        return True


class RuntimeConflict(Exception):
    status = 409
    code = "conflict"


def _make_service_module() -> types.ModuleType:
    """FakeRuntimeService 인스턴스를 agentcenter.runtime.service 모듈로 감싼다."""
    svc = FakeRuntimeService()
    mod = types.ModuleType("agentcenter.runtime.service")
    for name in dir(svc):
        if name.startswith("_"):
            continue
        attr = getattr(svc, name)
        if callable(attr):
            setattr(mod, name, attr)
    pkg = types.ModuleType("agentcenter.runtime")
    pkg.service = mod  # type: ignore[attr-defined]
    mod.__package__ = "agentcenter.runtime"
    return pkg, mod, svc


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    """Store + create_app + fake runtime service 주입."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    pkg, svc_mod, svc = _make_service_module()
    monkeypatch.setitem(sys.modules, "agentcenter.runtime", pkg)
    monkeypatch.setitem(sys.modules, "agentcenter.runtime.service", svc_mod)
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app, svc
    store.close()


def _seed(store: Store):
    """org + operator/viewer 세션."""
    org = store.create_organization("RuntimeOrg")
    oid = str(org["id"])
    op_user = store.upsert_oidc_user(
        "https://idp.test", "rt-op", display_name="op", email="rt-op@example.com"
    )
    store.ensure_membership(oid, str(op_user["id"]), role="operator")
    op_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(op_user["id"], hash_token(op_token), org_id=oid)

    viewer = store.upsert_oidc_user(
        "https://idp.test", "rt-viewer", display_name="vw", email="rt-vw@example.com"
    )
    store.ensure_membership(oid, str(viewer["id"]), role="viewer")
    vw_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(viewer["id"], hash_token(vw_token), org_id=oid)
    return oid, op_token, vw_token


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


_IDEM_SEQ = 0


def _idem(key: str | None = None) -> dict[str, str]:
    global _IDEM_SEQ
    _IDEM_SEQ += 1
    return {"Idempotency-Key": key or f"auto-{_IDEM_SEQ}"}


def _agent_body(**over) -> dict:
    body = {
        "name": "support-agent",
        "description": "고객 지원",
        "system_prompt": "당신은 지원 에이전트다",
        "model": "gpt-4o-mini",
        "tools": ["search_docs"],
        "step_budget": 10,
        "memory_policy": "session",
    }
    body.update(over)
    return body


def _create_agent(c: TestClient, op: str, **over) -> dict:
    r = c.post(AGENTS_URL, json=_agent_body(**over), headers={**_cookie(op), **_idem()})
    assert r.status_code == 201, r.text
    return r.json()


def _seed_eval_run(store: Store, oid: str) -> str:
    """evaluate가 읽을 agent/session/run + final_answer 이벤트를 시드한다."""
    agent_row = store.create_agent(oid, client_name="rt", registration_mode="manual")
    sess = store.create_agent_session(
        oid, agent_id=str(agent_row["id"]), external_session_id="ext-eval"
    )
    run = store.create_run(
        oid, session_id=str(sess["id"]), external_run_id="r-eval", status="running"
    )
    rid = str(run["id"])
    now = "2026-01-01T00:00:00+00:00"
    store.insert_event(
        organization_id=oid,
        connector_id="",
        event_id=f"{rid}:answer",
        resolved_run_id=rid,
        type="runtime.final_answer",
        occurred_at=now,
        received_at=now,
        payload=json.dumps({"answer": "서울의 인구는 약 940만 명이다"}),
    )
    return rid
