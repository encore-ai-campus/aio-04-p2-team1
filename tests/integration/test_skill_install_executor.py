"""F3 — connector install executor end to end on the real command protocol.

The executor stages the reviewed package, asks for a write grant with the staged
package hash, writes only after the grant, and reports results so the operation
reaches ``completed``. No Skill code is executed and no external API is called.
"""

from __future__ import annotations

import pytest
from connector.skill_install_commands import SkillInstallCommandRunner
from fastapi.testclient import TestClient
from helpers_ops import _approve, _bind_targets, _conn_headers, _headers
from test_skill_install_gate import _apply, _approved_skill_world, _to_awaiting

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.skill_registration import PUBLICATION_ENV
from agentcenter.store.db import Store

PACKAGE_BYTES = b"own install-gate fixture"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    monkeypatch.setenv(PUBLICATION_ENV, "1")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


class HTTPOverTestClient:
    """Same surface as connector's CollectorHTTP (get_json / post_json)."""

    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self._client = client
        self._headers = headers
        self.calls: list[tuple[str, str, dict]] = []

    def get_json(self, path: str):
        self.calls.append(("GET", path, {}))
        return self._client.get(path, headers=self._headers).json()

    def post_json(self, path: str, payload: dict, *, idempotency_key: str | None = None):
        self.calls.append(("POST", path, dict(payload)))
        merged = dict(self._headers)
        if idempotency_key:
            merged["Idempotency-Key"] = idempotency_key
        r = self._client.post(path, json=payload, headers=merged)
        try:
            body = r.json()
        except ValueError:
            body = None
        return r.status_code, body


def _stage(root, data: bytes = PACKAGE_BYTES):
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_bytes(data)
    return root


def test_executor_completes_approved_install(env, tmp_path) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    staged = _stage(tmp_path / "staged")
    skills = tmp_path / "skills"
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "exec-ok")
        approval = _approve(c, op_id, "exec-ok")
        assert _apply(c, op_id, approval, "exec-ok").status_code == 202
        _bind_targets(store, w, op_id)
        http = HTTPOverTestClient(c, _conn_headers(w, 0))
        runner = SkillInstallCommandRunner(
            http, w["connector_ids"][0], skills, stage=lambda _cmd: (staged, "demo")
        )
        summary = runner.poll_once()
        assert summary["done"] == 1, summary
        assert summary["blocked"] == 0

        auth = [body for method, path, body in http.calls if path.endswith("authorize-write")]
        assert auth, "authorize-write was not called"
        assert auth[0]["package_sha256"] == w["package"]["package_sha256"]
        assert auth[0]["expected_configuration_hash"]
        assert auth[0]["plan_hash"]

        assert (skills / "demo" / "SKILL.md").read_bytes() == PACKAGE_BYTES
        detail = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert detail["status"] == "completed", detail


def test_executor_writes_nothing_when_package_differs(env, tmp_path) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    staged = _stage(tmp_path / "staged", data=b"tampered package")
    skills = tmp_path / "skills"
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "exec-bad")
        approval = _approve(c, op_id, "exec-bad")
        assert _apply(c, op_id, approval, "exec-bad").status_code == 202
        _bind_targets(store, w, op_id)
        http = HTTPOverTestClient(c, _conn_headers(w, 0))
        runner = SkillInstallCommandRunner(
            http, w["connector_ids"][0], skills, stage=lambda _cmd: (staged, "demo")
        )
        summary = runner.poll_once()
        assert summary["failed"] == 1, summary
        assert summary["results"][0]["reason"] == "package_hash_mismatch"
        assert summary["results"][0]["reported"] is True
        assert not (skills / "demo").exists()

        # 거절도 결과로 보고돼 command가 running에 남지 않는다.
        command_id = w["targets_by_machine"][0]["command_id"]
        cmd = store.get_command(command_id)
        assert cmd is not None and cmd["status"] in ("completed", "failed"), cmd
        assert cmd["status"] != "running"
        detail = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert detail["status"] == "failed", detail
        assert detail["targets"][0]["status"] == "failed"
        submitted = [body for _m, p, body in http.calls if p.endswith("/results")]
        assert submitted and submitted[0]["steps"][0]["status"] == "skipped"


def test_executor_reports_failed_step_when_write_fails(env, tmp_path) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    staged = _stage(tmp_path / "staged")
    # skills 경로가 파일이면 grant 발급 뒤 쓰기가 실패한다.
    skills = tmp_path / "skills"
    skills.write_text("not a directory", encoding="utf-8")
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "exec-io")
        approval = _approve(c, op_id, "exec-io")
        assert _apply(c, op_id, approval, "exec-io").status_code == 202
        _bind_targets(store, w, op_id)
        http = HTTPOverTestClient(c, _conn_headers(w, 0))
        runner = SkillInstallCommandRunner(
            http, w["connector_ids"][0], skills, stage=lambda _cmd: (staged, "demo")
        )
        summary = runner.poll_once()
        assert summary["failed"] == 1, summary
        assert summary["results"][0]["reason"] == "install_failed"
        assert summary["results"][0]["reported"] is True

        command_id = w["targets_by_machine"][0]["command_id"]
        cmd = store.get_command(command_id)
        assert cmd is not None and cmd["status"] in ("completed", "failed"), cmd
        assert cmd["status"] != "running"
        detail = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert detail["status"] == "failed", detail
        submitted = [body for _m, p, body in http.calls if p.endswith("/results")]
        assert submitted and submitted[0]["steps"][0]["status"] == "failed"
        assert submitted[0]["steps"][0]["grant_id"]


def test_executor_skips_non_install_and_unclaimed(env, tmp_path) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    staged = _stage(tmp_path / "staged")
    with TestClient(app) as c:
        http = HTTPOverTestClient(c, _conn_headers(w, 0))
        runner = SkillInstallCommandRunner(
            http, w["connector_ids"][0], tmp_path / "skills", stage=lambda _cmd: (staged, "demo")
        )
        assert runner.poll_once() == {"done": 0, "failed": 0, "blocked": 0, "results": []}
