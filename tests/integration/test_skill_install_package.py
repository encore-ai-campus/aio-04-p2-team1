"""Approved Skill package delivery to the claiming connector, and the opt-in runner path.

Own fixtures only: no Skill execution, external collection or live install.
"""

from __future__ import annotations

import base64
import io
import zipfile

import pytest
from connector.skill_install_commands import (
    InstallCommandError,
    ServerPackageStager,
    SkillInstallCommandRunner,
)
from fastapi.testclient import TestClient
from helpers_ops import _approve, _bind_targets, _conn_headers, _headers
from test_skill_install_gate import _apply, _approved_skill_world, _evidence, _to_awaiting
from test_skill_install_gate import env as env

from agentcenter.artifacts.local import LocalArtifactStore
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.skill_content_store import ensure_content

FIXTURE_BYTES = b"own install-gate fixture"  # same bytes as _approved_skill_world


class HTTP:
    """CollectorHTTP surface over TestClient (get_json / post_json)."""

    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self._client, self._headers = client, headers

    def get_json(self, path: str):
        response = self._client.get(path, headers=self._headers)
        try:
            return response.json()
        except ValueError:
            return None

    def post_json(self, path: str, payload: dict, *, idempotency_key: str | None = None):
        headers = dict(self._headers)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        response = self._client.post(path, json=payload, headers=headers)
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None


def _materialize(store, settings, w) -> None:
    files = [ExtractedFile("SKILL.md", FIXTURE_BYTES)]
    ref = ensure_content(
        store, LocalArtifactStore(settings.artifact_root), w["org_id"], files, w["package"]
    )
    store.attach_skill_content(
        w["org_id"], w["version_id"], package=w["package"], artifact_ref_id=ref["id"]
    )


def _applied(c, store, settings, w, key) -> str:
    op_id = _to_awaiting(c, store, settings, w, key)
    approval = _approve(c, op_id, key)
    assert _apply(c, op_id, approval, key).status_code == 202
    _bind_targets(store, w, op_id)
    return op_id


def test_claimed_connector_receives_exact_approved_package(env) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    _materialize(store, settings, w)
    with TestClient(app) as c:
        _applied(c, store, settings, w, "pkg-ok")
        cmd_id = w["targets_by_machine"][0]["command_id"]
        headers = _conn_headers(w, 0)
        before_claim = c.get(f"/api/v1/commands/{cmd_id}/package", headers=headers)
        assert before_claim.status_code == 409  # queued, not claimed
        claim = c.post(f"/api/v1/commands/{cmd_id}/claim", json={}, headers=headers)
        assert claim.status_code == 200, claim.text
        r = c.get(f"/api/v1/commands/{cmd_id}/package", headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["package_sha256"] == w["package"]["package_sha256"]
        assert body["name"] == "gated"
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(body["archive_b64"]))) as archive:
            assert archive.read("SKILL.md") == FIXTURE_BYTES
        # Other credentials never receive the package.
        other = c.get(f"/api/v1/commands/{cmd_id}/package", headers=_headers())
        assert other.status_code in (401, 403, 404)


def test_package_refused_without_content_or_after_revocation(env) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    with TestClient(app) as c:
        _applied(c, store, settings, w, "pkg-missing")
        cmd_id = w["targets_by_machine"][0]["command_id"]
        headers = _conn_headers(w, 0)
        claim = c.post(f"/api/v1/commands/{cmd_id}/claim", json={}, headers=headers)
        assert claim.status_code == 200, claim.text
        missing = c.get(f"/api/v1/commands/{cmd_id}/package", headers=headers)
        assert missing.status_code == 409
        assert missing.json()["error"]["code"] == "package_unavailable"
        _materialize(store, settings, w)
        _evidence(store, w["org_id"], w["version"], w["package"], "approval", "rejected", {})
        revoked = c.get(f"/api/v1/commands/{cmd_id}/package", headers=headers)
        assert revoked.status_code == 403
        assert revoked.json()["error"]["code"] == "skill_registration_blocked"


def test_runner_with_server_stager_installs_via_self_connector(env, tmp_path) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    _materialize(store, settings, w)
    skills = tmp_path / "skills"
    with TestClient(app) as c:
        op_id = _applied(c, store, settings, w, "pkg-run")
        http = HTTP(c, _conn_headers(w, 0))
        stager = ServerPackageStager(http, workdir=tmp_path)
        summary = SkillInstallCommandRunner(http, "self", skills, stage=stager).poll_once()
        assert summary["done"] == 1, summary
        assert (skills / "gated" / "SKILL.md").read_bytes() == FIXTURE_BYTES
        assert not list(tmp_path.glob("skill-stage-*"))  # staging cleaned up
        detail = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert detail["status"] == "completed", detail


def _zip(entries: list[tuple[str, bytes, int]]) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            archive.writestr(info, data)
    return base64.b64encode(buffer.getvalue()).decode()


class StaticHTTP:
    def __init__(self, body):
        self.body = body

    def get_json(self, _path):
        return self.body


@pytest.mark.parametrize(
    "entries",
    [
        [("SKILL.md", b"x", 0o100644), ("../evil", b"x", 0o100644)],
        [("SKILL.md", b"x", 0o100644), ("/abs", b"x", 0o100644)],
        [("SKILL.md", b"x", 0o100644), ("link", b"SKILL.md", 0o120777)],
        [("SKILL.md", b"x", 0o100644), ("skill.md", b"y", 0o100644)],
        [("SKILL.md", b"x", 0o100644), ("c:evil", b"x", 0o100644)],
    ],
)
def test_stager_rejects_unsafe_archives(tmp_path, entries) -> None:
    stager = ServerPackageStager(
        StaticHTTP({"name": "demo", "archive_b64": _zip(entries)}), workdir=tmp_path
    )
    with pytest.raises(InstallCommandError):
        stager({"id": "cmd-1"})
    stager.cleanup()
    assert not list(tmp_path.glob("skill-stage-*"))


def test_stager_rejects_bad_encoding_and_missing_body(tmp_path) -> None:
    for body in (None, {"name": "demo"}, {"name": "demo", "archive_b64": "@@not-base64@@"}):
        with pytest.raises(InstallCommandError):
            ServerPackageStager(StaticHTTP(body), workdir=tmp_path)({"id": "cmd-1"})
