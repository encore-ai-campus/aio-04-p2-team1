"""US3/T042 — Windows Skill 어댑터 계약 테스트 (fake-first).

- argv는 list[str]만 — 셸 문자열 보간·미허용 바이너리·미허용 작업 거부.
- 경로/링크 우회 거부(``..``, 허용 루트 밖, 심볼릭 링크 탈출).
- 적용 전 백업·현재 해시 비교 — drift 시 쓰기 없이 blocked.
- 완료 판정은 클라이언트 재조회 일치 — exit 0만으로 completed 불가.
"""

from __future__ import annotations

import os

import pytest

from agentcenter.adapters.windows_skill import (
    AdapterReject,
    ConfigurationDrift,
    FakeSkillAdapter,
    assert_allowed_path,
    configuration_hash,
)


@pytest.fixture()
def adapter() -> FakeSkillAdapter:
    return FakeSkillAdapter(allowed_roots=("/",))


# ---------- argv 구성 ----------


def test_build_argv_rejects_unknown_action(adapter):
    with pytest.raises(AdapterReject):
        adapter.build_argv("rm_rf", binary="fake-skill")


def test_build_argv_rejects_unlisted_binary(adapter):
    with pytest.raises(AdapterReject):
        adapter.build_argv("install", binary="curl")


def test_build_argv_rejects_shell_string_args(adapter):
    with pytest.raises(AdapterReject):
        adapter.build_argv("install", binary="fake-skill", args="install foo; rm -rf /")


def test_build_argv_produces_list_only(adapter):
    cmd = adapter.build_argv("install", binary="fake-skill", args=["--name", "skill-a"])
    assert isinstance(cmd.argv, tuple)
    assert cmd.as_list() == ["fake-skill", "install", "--name", "skill-a"]
    assert all(isinstance(a, str) for a in cmd.argv)


def test_build_argv_rejects_control_chars(adapter):
    with pytest.raises(AdapterReject):
        adapter.build_argv("install", binary="fake-skill", args=["bad\x00arg"])


# ---------- 경로/링크 우회 거부 ----------


def test_assert_allowed_path_rejects_dotdot(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    with pytest.raises(AdapterReject):
        assert_allowed_path(str(root / ".." / "escape"), [str(root)])


def test_assert_allowed_path_rejects_outside_root(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(AdapterReject):
        assert_allowed_path(str(outside / "x"), [str(root)])


def test_assert_allowed_path_accepts_inside(tmp_path):
    root = tmp_path / "allowed"
    target = root / "sub" / "file.txt"
    target.parent.mkdir(parents=True)
    target.write_text("x")
    resolved = assert_allowed_path(str(target), [str(root)])
    assert os.path.realpath(resolved) == os.path.realpath(str(target))


def test_assert_allowed_path_rejects_symlink_escape(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "link"
    try:
        os.symlink(str(outside), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("symlink 생성 불가 환경")
    with pytest.raises(AdapterReject):
        assert_allowed_path(str(link / "loot.txt"), [str(root)])


def test_assert_allowed_path_denies_empty_roots(tmp_path):
    with pytest.raises(AdapterReject):
        assert_allowed_path(str(tmp_path / "x"), [])


# ---------- apply 계약: 백업·drift·재조회 ----------


def test_apply_install_completed_only_after_requery(adapter):
    ctx = adapter.context("skill-a", expect_present=True)
    result = adapter.apply(
        ctx,
        action="install",
        binary="fake-skill",
        args=["skill-a"],
        runner=adapter.runner(),
    )
    assert result.status == "completed"
    assert result.requery_matched is True
    assert result.exit_code == 0
    assert result.backup is not None and result.backup.configuration_hash
    # 쓰기 전 백업이 상태를 반영한다
    assert "skill-a" not in result.backup.state.get("skills", {})
    # 재조회 증거가 결과에 포함된다
    assert result.evidence["requery"]["asset_id"] == "skill-a"
    assert adapter.executed == [["fake-skill", "install", "skill-a"]]


def test_apply_remove_completed_after_requery(adapter):
    adapter.install_asset("skill-a")
    ctx = adapter.context("skill-a", expect_present=False)
    result = adapter.apply(
        ctx,
        action="remove",
        binary="fake-skill",
        args=["skill-a"],
        runner=adapter.runner(),
    )
    assert result.status == "completed"
    assert result.requery_matched is True
    assert "skill-a" not in adapter.client_state["skills"]


def test_apply_exit_zero_without_state_change_is_partial(adapter):
    """exit 0이어도 재조회가 기대 상태와 다르면 completed가 아니다."""

    class NoopRunner:
        def run(self, argv, *, timeout_s):
            from agentcenter.adapters.windows_skill import CommandResult

            return CommandResult(argv=tuple(argv), exit_code=0)

    ctx = adapter.context("ghost-skill", expect_present=True)
    result = adapter.apply(
        ctx,
        action="install",
        binary="fake-skill",
        args=["ghost-skill"],
        runner=NoopRunner(),
    )
    assert result.status == "partial"
    assert result.requery_matched is False
    assert "requery_mismatch" in result.reasons


def test_apply_nonzero_exit_is_failed(adapter):
    class BadRunner:
        def run(self, argv, *, timeout_s):
            from agentcenter.adapters.windows_skill import CommandResult

            return CommandResult(argv=tuple(argv), exit_code=1, stderr="boom")

    ctx = adapter.context("skill-a")
    result = adapter.apply(
        ctx,
        action="install",
        binary="fake-skill",
        args=["skill-a"],
        runner=BadRunner(),
    )
    assert result.status == "failed"
    assert result.exit_code == 1


def test_apply_configuration_drift_blocks_before_write(adapter):
    ctx = adapter.context("skill-a")
    expected = configuration_hash({"skills": {"other": {}}})
    result = adapter.apply(
        ctx,
        action="install",
        binary="fake-skill",
        args=["skill-a"],
        runner=adapter.runner(),
        expected_configuration_hash=expected,
    )
    assert result.status == "blocked"
    assert "configuration_drift" in result.reasons
    assert adapter.executed == []  # 쓰기 명령 미발행


def test_apply_matching_hash_proceeds(adapter):
    ctx = adapter.context("skill-a")
    current = configuration_hash(adapter.client_state)
    result = adapter.apply(
        ctx,
        action="install",
        binary="fake-skill",
        args=["skill-a"],
        runner=adapter.runner(),
        expected_configuration_hash=current,
    )
    assert result.status == "completed"


def test_apply_rejects_non_write_action(adapter):
    ctx = adapter.context("skill-a")
    with pytest.raises(AdapterReject):
        adapter.apply(
            ctx,
            action="requery",
            binary="fake-skill",
            args=["skill-a"],
            runner=adapter.runner(),
        )


def test_verify_current_raises_drift(adapter):
    ctx = adapter.context("skill-a")
    with pytest.raises(ConfigurationDrift):
        adapter.verify_current(ctx, "deadbeef" * 8)
