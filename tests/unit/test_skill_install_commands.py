"""connector Skill install executor — hash parity, grant request, no write on refusal."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from connector.skill_install_commands import (
    InstallCommandError,
    SkillInstallCommandRunner,
    package_inventory,
    tree_hash,
)

from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.skill_package import package_snapshot

FILES = {
    "SKILL.md": b"# demo skill\n",
    "scripts/run.sh": b"echo hi\n",
}


def _stage(tmp_path: Path, name: str = "demo") -> Path:
    root = tmp_path / "staged" / name
    for rel, data in FILES.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


class FakeHTTP:
    def __init__(self, *, authorize=(200, {"grant_id": "g-1", "write_grant": "wg"})):
        self.calls: list[tuple[str, str, dict]] = []
        self.authorize = authorize
        self.results: list[dict] = []
        self.idempotency_keys: list[str | None] = []

    def get_json(self, path: str):
        self.calls.append(("GET", path, {}))
        return {"items": [{"id": "cmd-1", "action": "install", "status": "queued",
                           "payload_hash": "plan-1", "operation_target_id": "t-1"}]}

    def post_json(self, path: str, payload: dict, *, idempotency_key: str | None = None):
        self.calls.append(("POST", path, dict(payload)))
        self.idempotency_keys.append(idempotency_key)
        if path.endswith("/claim"):
            return 200, {
                "command_id": "cmd-1",
                "status": "running",
                "fencing_token": 3,
                "payload_hash": "plan-1",
                "operation_target_id": "t-1",
                "expected_configuration_hash": "cfg-1",
                "recovery_epoch": 1,
            }
        if path.endswith("/authorize-write"):
            return self.authorize
        if path.endswith("/results"):
            self.results.append(payload)
            return 200, {"status": "completed"}
        return 404, {"error": {"code": "not_found"}}


def test_package_hash_matches_server_policy(tmp_path: Path) -> None:
    root = _stage(tmp_path)
    connector_hash, inventory = package_inventory(root)
    server = package_snapshot([ExtractedFile(path, data) for path, data in sorted(FILES.items())])
    assert connector_hash == server["package_sha256"]
    assert inventory == server["files"]


def test_runner_sends_staged_hash_and_installs(tmp_path: Path) -> None:
    staged = _stage(tmp_path)
    http = FakeHTTP()
    skills = tmp_path / "skills"
    runner = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    )
    summary = runner.poll_once()
    assert summary["done"] == 1 and summary["blocked"] == 0

    authorize = [c for c in http.calls if c[1].endswith("/authorize-write")][0]
    expected, _ = package_inventory(staged)
    assert authorize[2]["package_sha256"] == expected
    assert authorize[2]["fencing_token"] == 3
    assert authorize[2]["expected_configuration_hash"] == "cfg-1"
    assert authorize[2]["plan_hash"] == "plan-1"
    assert authorize[2]["step_key"] == "install"

    assert (skills / "demo" / "SKILL.md").read_bytes() == FILES["SKILL.md"]
    assert http.results and http.results[0]["requery"]["verified"] is True
    # 결과 제출 멱등 키는 실제 어댑터 키워드로 전달된다.
    assert http.idempotency_keys[-1] == "skill-install-cmd-1"
    assert http.results[0]["after"]["configuration_hash"] == tree_hash(skills / "demo")


def test_runner_does_not_write_when_grant_is_refused(tmp_path: Path) -> None:
    staged = _stage(tmp_path)
    http = FakeHTTP(authorize=(409, {"error": {"code": "package_hash_mismatch"}}))
    skills = tmp_path / "skills"
    runner = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    )
    summary = runner.poll_once()
    assert summary["failed"] == 1
    outcome = summary["results"][0]
    assert outcome["reason"] == "package_hash_mismatch"
    assert outcome["reported"] is True
    assert not (skills / "demo").exists()
    # grant가 없으므로 skipped 단계로 실패를 보고한다 — running에 남기지 않는다.
    assert len(http.results) == 1
    assert http.results[0]["steps"][0]["status"] == "skipped"
    assert "package_hash_mismatch" in http.results[0]["steps"][0]["detail"]
    assert http.results[0]["requery"]["verified"] is False


def test_refusal_keeps_before_hash_of_untouched_target(tmp_path: Path) -> None:
    staged = _stage(tmp_path, name="demo")
    (staged / "SKILL.md").write_bytes(b"# changed\n")  # 승인 해시와 다름
    skills = tmp_path / "skills"
    existing = skills / "demo"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_bytes(b"# installed before\n")
    before = tree_hash(existing)
    http = FakeHTTP(authorize=(409, {"error": {"code": "package_hash_mismatch"}}))
    runner = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    )
    runner.poll_once()
    body = http.results[-1]
    # 거절은 쓰기 0건 — before는 설치 전 값이고 after도 같은 값이다.
    assert body["before"]["configuration_hash"] == before
    assert body["after"]["configuration_hash"] == before
    assert (existing / "SKILL.md").read_bytes() == b"# installed before\n"


def test_write_failure_keeps_before_hash(tmp_path: Path, monkeypatch) -> None:
    # Review 2026-12-10 (Claude Code): an existing target is now refused before any grant,
    # so the write-failure path starts from an absent target. The assertions are unchanged:
    # before is measured pre-write and after reflects the failed write.
    staged = _stage(tmp_path)
    skills = tmp_path / "skills"
    target = skills / "demo"
    before = tree_hash(target)

    def boom(_staging: Path, dest: Path, _sha: str) -> None:
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_bytes(b"# partial\n")
        raise OSError("disk full")

    monkeypatch.setattr(
        SkillInstallCommandRunner, "_install", staticmethod(boom)
    )
    http = FakeHTTP()
    runner = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    )
    summary = runner.poll_once()
    assert summary["results"][0]["reason"] == "install_failed"
    body = http.results[-1]
    # before는 쓰기 전, after는 실패 후 값 — 덮어쓰지 않는다.
    assert body["before"]["configuration_hash"] == before
    assert body["after"]["configuration_hash"] == tree_hash(target)
    assert body["after"]["configuration_hash"] != before


def test_runner_reports_failure_without_stager_or_skill_md(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    http = FakeHTTP()
    no_stager = SkillInstallCommandRunner(http, "conn-1", skills)
    outcome = no_stager.run_command({"id": "cmd-1"})
    assert outcome["reason"] == "no_stager"
    assert outcome["reported"] is True
    assert http.results and http.results[-1]["steps"][0]["status"] == "skipped"

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "README.md").write_text("no skill", encoding="utf-8")
    http2 = FakeHTTP()
    runner = SkillInstallCommandRunner(
        http2, "conn-1", skills, stage=lambda _cmd: (empty, "demo")
    )
    outcome2 = runner.run_command({"id": "cmd-1"})
    assert outcome2["reason"] == "stage_failed"
    assert "SKILL.md" in outcome2["detail"]
    assert outcome2["reported"] is True
    assert http2.results and "SKILL.md" in http2.results[-1]["steps"][0]["detail"]
    assert not (skills / "demo").exists()


def test_runner_reports_failed_step_when_write_fails(tmp_path: Path) -> None:
    staged = _stage(tmp_path)
    # skills 경로가 파일이면 설치 중 OSError — grant는 발급된 상태다.
    skills = tmp_path / "skills"
    skills.write_text("not a directory", encoding="utf-8")
    http = FakeHTTP()
    runner = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    )
    summary = runner.poll_once()
    assert summary["failed"] == 1
    outcome = summary["results"][0]
    assert outcome["reason"] == "install_failed"
    assert outcome["reported"] is True
    assert outcome["grant_id"] == "g-1"
    assert http.results[-1]["steps"][0]["status"] == "failed"
    assert http.results[-1]["steps"][0]["grant_id"] == "g-1"


def test_walk_rejects_symlinks(tmp_path: Path) -> None:
    root = _stage(tmp_path)
    try:
        (root / "link").symlink_to(root / "SKILL.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlink 생성 권한 없음")
    with pytest.raises(InstallCommandError):
        package_inventory(root)


def test_install_is_atomic_and_keeps_name(tmp_path: Path) -> None:
    # Review 2026-12-10 (Claude Code): the old pre-existing target + "old.txt removed"
    # assertion encoded silent overwrite; that case now lives in
    # test_existing_skill_is_never_overwritten.
    staged = _stage(tmp_path)
    skills = tmp_path / "skills"
    SkillInstallCommandRunner(
        FakeHTTP(), "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    ).poll_once()
    assert (skills / "demo" / "SKILL.md").exists()
    assert not list(skills.glob(".skill-install-*"))
    assert hashlib.sha256((skills / "demo" / "SKILL.md").read_bytes()).hexdigest() == (
        hashlib.sha256(FILES["SKILL.md"]).hexdigest()
    )


@pytest.mark.parametrize("location", ["demo", ".disabled/demo"])
def test_existing_skill_is_never_overwritten(tmp_path: Path, location: str) -> None:
    # Review 2026-12-10 (Claude Code): installed Skills (active or disabled) must not be
    # deleted or replaced without user approval; refusal happens before any grant.
    staged = _stage(tmp_path)
    skills = tmp_path / "skills"
    existing = skills / location
    existing.mkdir(parents=True)
    (existing / "old.txt").write_text("old", encoding="utf-8")
    before = tree_hash(skills / "demo")
    http = FakeHTTP()
    summary = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    ).poll_once()
    outcome = summary["results"][0]
    assert outcome["reason"] == "target_exists" and outcome["reported"] is True
    assert not [c for c in http.calls if c[1].endswith("/authorize-write")]
    assert (existing / "old.txt").read_text(encoding="utf-8") == "old"
    assert http.results[-1]["steps"][0]["status"] == "skipped"
    assert http.results[-1]["before"]["configuration_hash"] == before
    assert not list(skills.glob(".skill-install-*"))


def test_package_changed_after_authorization_is_not_installed(tmp_path: Path) -> None:
    staged = _stage(tmp_path)

    class TamperAfterGrant(FakeHTTP):
        def post_json(self, path, payload, *, idempotency_key=None):
            if path.endswith("/authorize-write"):
                (staged / "scripts" / "run.sh").write_bytes(b"echo swapped\n")
            return super().post_json(path, payload, idempotency_key=idempotency_key)

    http = TamperAfterGrant()
    skills = tmp_path / "skills"
    summary = SkillInstallCommandRunner(
        http, "conn-1", skills, stage=lambda _cmd: (staged, "demo")
    ).poll_once()
    outcome = summary["results"][0]
    assert outcome["reason"] == "install_failed"
    assert "changed after authorization" in outcome["detail"]
    assert not (skills / "demo").exists()
    assert not list(skills.glob(".skill-install-*"))
    assert http.results[-1]["steps"][0]["status"] == "failed"


@pytest.mark.parametrize(
    "name", ["", ".hidden", "a/b", "a\b", "..", "con:x", "trail.", "x" * 129]
)
def test_invalid_skill_names_are_rejected_before_grant(tmp_path: Path, name: str) -> None:
    staged = _stage(tmp_path)
    http = FakeHTTP()
    outcome = SkillInstallCommandRunner(
        http, "conn-1", tmp_path / "skills", stage=lambda _cmd: (staged, name)
    ).run_command({"id": "cmd-1"})
    assert outcome["reason"] == "stage_failed"
    assert not [c for c in http.calls if c[1].endswith("/authorize-write")]
