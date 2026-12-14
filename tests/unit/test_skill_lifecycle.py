"""Own fixtures only: no network, Git, Skill execution or external scanners."""

import os
import uuid
from pathlib import Path

import pytest
from connector import skill_backup as recovery
from connector.skill_actions import delete_skill
from connector.skill_ops import SkillOpsEngine, SkillOpsRunner


@pytest.fixture()
def world(tmp_path):
    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"fixture only")
    (skill / "empty").mkdir()
    return root, skill, SkillOpsEngine({"test": root})


def run(engine, op, *, op_id=None, **payload):
    return engine.run_op(
        {"id": op_id or uuid.uuid4().hex, "op": op, "payload": {"source_id": "test", **payload}}
    )


def test_backup_delete_restore_is_disabled_and_preserves_original(world):
    root, skill, engine = world
    before = recovery.inventory(root, skill)
    status, saved, _ = run(engine, "backup", name="demo")
    assert status == "done" and skill.exists()
    assert run(engine, "restore", backup_id=saved["backup_id"], confirmed=True)[0] == "failed"
    status, removed, _ = run(engine, "uninstall", name="demo")
    assert status == "done" and not skill.exists()
    assert (root / ".trash" / removed["trashed"]).is_dir()
    assert run(engine, "restore", backup_id=saved["backup_id"], confirmed=False)[0] == "failed"
    status, restored, _ = run(engine, "restore", backup_id=saved["backup_id"], confirmed=True)
    assert status == "done" and restored["enabled"] is False
    assert not skill.exists()
    assert recovery.inventory(root, root / ".disabled" / "demo") == before
    assert (root / ".disabled" / "demo" / "empty").is_dir()
    assert run(engine, "list_backups")[1]["backups"][0]["state"] == "ready"
    assert run(engine, "set_enabled", name="demo", enabled=True)[0] == "done"
    assert recovery.inventory(root, skill) == before


def test_tampered_backup_never_restores(world):
    root, skill, engine = world
    _, saved, _ = run(engine, "uninstall", name="demo")
    (root / ".trash" / saved["trashed"] / "SKILL.md").write_bytes(b"tampered")
    status, _, error = run(engine, "restore", backup_id=saved["backup_id"], confirmed=True)
    assert status == "failed" and "integrity" in error
    assert not skill.exists() and not (root / ".disabled" / "demo").exists()
    assert run(engine, "list_backups")[1]["backups"][0]["state"] == "invalid"


def test_result_loss_replays_receipt_without_mutating_new_skill(world):
    root, skill, engine = world
    first = run(engine, "uninstall", op_id="same-id", name="demo")
    skill.mkdir()
    (skill / "SKILL.md").write_bytes(b"new installation")
    restarted = SkillOpsEngine({"test": root})
    assert run(restarted, "uninstall", op_id="same-id", name="demo") == first
    assert (skill / "SKILL.md").read_bytes() == b"new installation"
    assert len(list((root / ".trash").iterdir())) == 1
    assert run(restarted, "backup", op_id="same-id", name="demo")[0] == "failed"


def test_interrupted_receipt_does_not_retry(world, monkeypatch):
    root, skill, engine = world
    monkeypatch.setattr(engine, "_op_uninstall", lambda _p: (_ for _ in ()).throw(OSError("stop")))
    assert run(engine, "uninstall", op_id="interrupted", name="demo")[0] == "failed"
    status, _, error = run(
        SkillOpsEngine({"test": root}), "uninstall", op_id="interrupted", name="demo"
    )
    assert status == "failed" and "outcome unknown" in error
    assert skill.exists()


def test_copy_failure_keeps_original_and_backup(world, monkeypatch):
    root, skill, engine = world
    _, saved, _ = run(engine, "uninstall", name="demo")
    monkeypatch.setattr(
        recovery, "copy_verified", lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    )
    assert run(engine, "restore", backup_id=saved["backup_id"], confirmed=True)[0] == "failed"
    assert not skill.exists() and not (root / ".disabled" / "demo").exists()
    assert (root / ".trash" / saved["trashed"] / "SKILL.md").read_bytes() == b"fixture only"


def test_metadata_failure_does_not_delete_original(world, monkeypatch):
    _root, skill, engine = world
    monkeypatch.setattr(
        recovery, "atomic_json", lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    )
    assert run(engine, "uninstall", name="demo")[0] == "failed"
    assert skill.exists()


def test_metadata_bounds_and_file_type(world):
    root, _skill, _engine = world
    with pytest.raises(ValueError, match="exceeds limit"):
        recovery.atomic_json(root, root / "large.json", {"large": "x" * (1024 * 1024)})
    assert not (root / "large.json").exists()
    with pytest.raises(ValueError, match="metadata file"):
        recovery.read_json(root, root)


def test_atomic_write_does_not_modify_hardlink_victim(world, tmp_path):
    _root, skill, engine = world
    victim = tmp_path / "victim"
    victim.write_bytes(b"original")
    os.link(victim, skill / "shared")
    assert run(engine, "write_file", name="demo", path="shared", content="changed")[0] == "done"
    assert victim.read_bytes() == b"original"
    assert (skill / "shared").read_bytes() == b"changed"


def test_radar_delete_reuses_recovery_and_receipt(world, monkeypatch):
    root, skill, _engine = world
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(root))
    action = {"id": "radar-action", "repo_full_name": "owner/demo"}
    first = delete_skill(action)
    assert first["deleted"] is True and first["backup_id"]
    assert not skill.exists()
    assert delete_skill(action) == first


def test_recovery_rejects_path_escape_and_nonboolean_toggle(world):
    root, skill, engine = world
    assert run(engine, "restore", backup_id="../outside", confirmed=True)[0] == "failed"
    assert run(engine, "set_enabled", name="demo", enabled="false")[0] == "failed"
    with pytest.raises(ValueError):
        recovery.checked(root, root / ".." / "outside")
    assert skill.exists()


@pytest.mark.skipif(os.name != "nt", reason="NTFS-specific fixture")
def test_alternate_stream_backup_is_blocked(world):
    _root, skill, engine = world
    stream = Path(str(skill / "SKILL.md") + ":fixture-stream")
    stream.write_bytes(b"must not be silently discarded")
    status, _, error = run(engine, "uninstall", name="demo")
    assert status == "failed" and "alternate data stream" in error
    assert skill.exists() and stream.read_bytes() == b"must not be silently discarded"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction fixture")
def test_junction_cannot_redirect_trash(world, tmp_path):
    import _winapi

    root, skill, engine = world
    outside = tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(root / ".trash"))
    status, _, error = run(engine, "uninstall", name="demo")
    assert status == "failed" and "reparse" in error
    assert skill.exists() and list(outside.iterdir()) == []


class HTTP:
    def __init__(self, row, *, sync_code=200, lose_result=False):
        self.row, self.sync_code, self.lose_result = row, sync_code, lose_result
        self.results = []

    def get_json(self, path):
        return {"ops": [self.row] if self.row is not None else []}

    def post_json(self, path, payload):
        if path.endswith("/claim"):
            return 200, {**self.row, "status": "running", "claim_token": "fixture-token"}
        if path.endswith("/skills/sync"):
            assert payload["sources"][0]["skills"][0]["enabled"] is False
            return self.sync_code, {}
        self.results.append(payload)
        return (503 if self.lose_result else 200), {}


@pytest.mark.parametrize("sync_code,state", [(200, "synced"), (503, "pending")])
def test_runner_observation_is_separate_from_local_success(world, sync_code, state):
    _root, skill, engine = world
    row = {
        "id": "toggle",
        "op": "set_enabled",
        "payload": {"source_id": "test", "name": "demo", "enabled": False},
    }
    http = HTTP(row, sync_code=sync_code, lose_result=True)
    runner = SkillOpsRunner(http, engine=engine)
    assert runner.poll_once() == {"done": 0, "failed": 0}
    assert not skill.exists()
    http.lose_result = False
    assert runner.poll_once() == {"done": 1, "failed": 0}
    assert http.results[-1]["result"]["inventory_sync"]["state"] == state
    assert http.results[-1]["status"] == "done"


def test_inventory_retry_does_not_need_another_filesystem_operation(world):
    _root, skill, engine = world
    row = {
        "id": "toggle",
        "op": "set_enabled",
        "payload": {
            "source_id": "test",
            "name": "demo",
            "enabled": False,
        },
    }
    http = HTTP(row, sync_code=503)
    runner = SkillOpsRunner(http, engine=engine)
    assert runner.poll_once()["done"] == 1
    assert not skill.exists() and runner._pending_sources == {"test"}
    http.row, http.sync_code = None, 200
    assert runner.poll_once() == {"done": 0, "failed": 0}
    assert not runner._pending_sources
    assert len(http.results) == 1


def test_atomic_json_temp_name_is_short(tmp_path, monkeypatch):
    # Windows MAX_PATH regression (QA 2026-12-10): temp must not lengthen the target path.
    root = tmp_path / "skills"
    root.mkdir()
    target = root / (uuid.uuid4().hex + ".json")
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(Path(src))
        real_replace(src, dst)

    monkeypatch.setattr(recovery.os, "replace", spy)
    recovery.atomic_json(root, target, {"ok": True})
    assert len(seen) == 1 and seen[0].parent == target.parent
    assert len(seen[0].name) <= len(target.name)
    assert recovery.read_json(root, target) == {"ok": True}
    assert sorted(p.name for p in root.iterdir()) == [target.name]


def _unresolved_receipt(root, op_id="op-maxpath"):
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_bytes(b"fixture only")
    receipt = recovery.receipt_path(root, op_id)
    receipt.parent.mkdir()
    data = {"state": "started", "fingerprint": "a" * 64, "subject": {"name": "demo"}}
    recovery.atomic_json(root, receipt, data)
    observation = recovery.observed_skill_state(root, "demo")
    payload = {
        "confirmed": True,
        "operation_id": op_id,
        "name": "demo",
        "expected_receipt_sha256": recovery.metadata_sha256(data),
        "expected_state": observation["state"],
        "expected_tree_sha256": observation["tree_sha256"],
        "note": "fixture acknowledged",
    }
    return receipt, data, payload


def test_reconcile_record_uses_short_path_next_to_receipt(tmp_path):
    # E-1 (QA 2026-12-10): reviews dir + record must stay short for deep roots on Windows.
    root = tmp_path / "skills"
    receipt, data, payload = _unresolved_receipt(root)
    out = recovery.reconcile_receipt(root, payload, actor="operator", reconcile_id="r1")
    current, legacy = recovery.review_folders(root, "op-maxpath")
    [record] = list(current.iterdir())
    assert not legacy.exists()
    assert record.name == out["reconciliation"]["id"] + ".json"
    # receipts dir + 42 chars at most (was 110: "<64hex>.reviews/<32hex>.json").
    assert len(str(record.relative_to(receipt.parent))) <= 42
    assert recovery.receipt_reconciliation(root, "op-maxpath", data)["id"] == out[
        "reconciliation"
    ]["id"]


def test_legacy_reviews_folder_is_still_read_and_counted(tmp_path):
    root = tmp_path / "skills"
    receipt, data, payload = _unresolved_receipt(root)
    out = recovery.reconcile_receipt(root, payload, actor="operator", reconcile_id="r1")
    current, legacy = recovery.review_folders(root, "op-maxpath")
    [record] = list(current.iterdir())
    legacy.mkdir()
    os.replace(record, legacy / (uuid.uuid4().hex + ".json"))
    current.rmdir()
    found = recovery.receipt_reconciliation(root, "op-maxpath", data)
    assert found is not None and found["id"] == out["reconciliation"]["id"]
    for _ in range(99):
        (legacy / (uuid.uuid4().hex + ".tmp")).write_text("x")
    with pytest.raises(ValueError, match="history limit"):
        recovery.reconcile_receipt(root, payload, actor="operator", reconcile_id="r2")
    assert not current.exists() or not list(current.iterdir())
