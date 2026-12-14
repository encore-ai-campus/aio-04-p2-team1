"""migrate_collector_state의 쓰기 원자성 테스트.

실패하면 기존 대상 파일이 바이트 단위로 그대로 남아야 하고(데이터 유실 금지),
성공하면 새 내용으로 교체되면서 원본이 .bak-<시각>으로 보존돼야 한다.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate_collector_state.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("migrate_collector_state", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


module = _load_script()

ORIGINAL = b'{"sessions": {"old": {"surface": "cli"}}}\n'


@pytest.fixture()
def env(tmp_path):
    source = tmp_path / "state.json"
    source.write_text(
        json.dumps({"sessions": {"claude:abc": {"surface": "cli"}}}), encoding="utf-8"
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    target = dest / "claude.json"
    target.write_bytes(ORIGINAL)
    return source, dest, target


def _argv(source: Path, dest: Path) -> list[str]:
    return ["--local-agent", str(source), "--dest", str(dest), "--apply", "--force"]


def _run(argv: list[str]) -> int:
    try:
        return module.main(argv)
    except OSError:
        return 1


def test_replace_failure_keeps_original_intact(env, monkeypatch):
    source, dest, target = env

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    # os.replace는 새 구현의 교체 지점이고 구 구현의 Path.replace도 여기로 온다.
    monkeypatch.setattr("os.replace", boom)
    assert _run(_argv(source, dest)) == 1
    assert target.read_bytes() == ORIGINAL
    assert not list(dest.glob("*.tmp"))


def test_write_failure_keeps_original_intact(env, monkeypatch):
    source, dest, target = env

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(module.Path, "write_text", boom)
    assert _run(_argv(source, dest)) == 1
    assert target.read_bytes() == ORIGINAL
    assert not list(dest.glob("*.tmp"))


def test_failure_after_first_swap_restores_every_target(env, monkeypatch):
    source, dest, claude_target = env
    gemini_original = b'{"sessions": {"g": {}}}\n'
    gemini_target = dest / "gemini.json"
    gemini_target.write_bytes(gemini_original)
    real_replace = module.os.replace

    def boom(src, dst, *args, **kwargs):
        if Path(dst).name == "gemini.json":
            raise OSError("disk full")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr("os.replace", boom)
    assert _run(_argv(source, dest)) == 1
    assert claude_target.read_bytes() == ORIGINAL
    assert gemini_target.read_bytes() == gemini_original
    assert not list(dest.glob("*.tmp"))


def test_success_replaces_content_and_keeps_backup(env):
    source, dest, target = env
    assert module.main(_argv(source, dest)) == 0

    migrated = json.loads(target.read_text(encoding="utf-8"))
    assert migrated["sessions"] == {"abc": {"surface": "cli"}}
    backups = list(dest.glob("claude.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == ORIGINAL
    assert (dest / "gemini.json").is_file()
    assert (dest / "local_agent.json").is_file()
    assert not list(dest.glob("*.tmp"))


def test_tmp_path_collision_with_input_is_avoided(tmp_path):
    """입력 경로가 계산된 tmp 경로와 같아도 원본을 덮어쓰면 안 된다(HIGH)."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source = dest / "claude.json.tmp"  # == old tmp path of claude.json
    source.write_text(
        json.dumps({"sessions": {"claude:abc": {"surface": "cli"}}}), encoding="utf-8"
    )
    before = source.read_bytes()

    rc = module.main(["--local-agent", str(source), "--dest", str(dest), "--apply", "--force"])

    assert rc == 0
    assert source.read_bytes() == before          # 입력(소스) 미덮어쓰기
    assert (dest / "claude.json").is_file()        # 대상 생성
