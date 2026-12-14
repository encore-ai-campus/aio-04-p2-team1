"""ops.recovery_epoch — 외부 제어 저장소 epoch 발급·검증 테스트 (T007)."""

from __future__ import annotations

import pytest

from agentcenter.config import Settings
from agentcenter.ops import recovery_epoch as re_


def test_epoch_file_roundtrip(tmp_path) -> None:
    p = tmp_path / "epoch"
    re_.initialize_epoch_file(p, 1)
    assert re_.read_epoch_file(p) == 1


def test_initialize_refuses_overwrite(tmp_path) -> None:
    p = tmp_path / "epoch"
    re_.initialize_epoch_file(p, 3)
    with pytest.raises(re_.RecoveryEpochError) as ei:
        re_.initialize_epoch_file(p, 1)
    assert ei.value.reason == "invalid"
    assert re_.read_epoch_file(p) == 3  # 기존 값 보존


def test_read_missing_fails_closed(tmp_path) -> None:
    with pytest.raises(re_.RecoveryEpochError) as ei:
        re_.read_epoch_file(tmp_path / "nope")
    assert ei.value.reason == "missing"


def test_read_invalid_content(tmp_path) -> None:
    p = tmp_path / "epoch"
    p.write_text("not-a-number\n")
    with pytest.raises(re_.RecoveryEpochError) as ei:
        re_.read_epoch_file(p)
    assert ei.value.reason == "invalid"
    p.write_text("0\n")
    with pytest.raises(re_.RecoveryEpochError):
        re_.read_epoch_file(p)


def test_current_epoch_prefers_file_over_settings(tmp_path) -> None:
    p = tmp_path / "epoch"
    re_.initialize_epoch_file(p, 7)
    settings = Settings(recovery_epoch=1, recovery_epoch_file=str(p))
    assert re_.current_epoch(settings) == 7
    # 파일 없는 환경은 settings 값 폴백.
    settings2 = Settings(recovery_epoch=4)
    assert re_.current_epoch(settings2) == 4


def test_bump_epoch_writes_file_and_audits(tmp_path) -> None:
    p = tmp_path / "epoch"
    re_.initialize_epoch_file(p, 1)
    settings = Settings(recovery_epoch_file=str(p))

    class _Store:
        def __init__(self) -> None:
            self.audits = []

        def audit(self, *a, **kw):
            self.audits.append((a, kw))
            return "aid"

    store = _Store()
    new = re_.bump_epoch(settings, actor="tester", reason="drill", store=store)
    assert new == 2
    assert re_.read_epoch_file(p) == 2
    assert len(store.audits) == 1
    args, kwargs = store.audits[0]
    # audit(org, actor_type, actor_id, action, details, ...)
    assert args[3] == "recovery_epoch_bump"
    assert args[4]["to_epoch"] == 2
    assert args[4]["from_epoch"] == 1


def test_bump_epoch_without_file_mutates_settings(tmp_path) -> None:
    settings = Settings(recovery_epoch=5)
    new = re_.bump_epoch(settings, actor="t")
    assert new == 6
    assert settings.recovery_epoch == 6


def test_assert_epoch_not_regressed(tmp_path) -> None:
    p = tmp_path / "epoch"
    re_.initialize_epoch_file(p, 5)
    re_.assert_epoch_not_regressed(p, 5)  # 동일은 허용
    with pytest.raises(re_.RecoveryEpochError) as ei:
        re_.assert_epoch_not_regressed(p, 4)
    assert ei.value.reason == "regression"
