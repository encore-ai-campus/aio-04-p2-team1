"""source_registry — 도구 표에서 생성한 수집기·어댑터의 서버 계약(identity) 검증.

표 도입 전 전용 구현과 같은 이벤트를 내는지는 이전 구현과 직접 비교해 확인했고
(20번 문서 "도구 표 도입"), 여기서는 서버가 보는 identity와 동작을 고정한다."""

from __future__ import annotations

import importlib
import logging
import time

import pytest
from connector import source_registry as reg
from connector.collector_common import SessionSnapshot, TurnSnapshot


def test_rotating_log_handler_bounds_retention_and_appends_after_restart(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "collector.log"
    handler = reg.rotating_log_handler(path)
    assert handler.maxBytes == 5 * 1024 * 1024
    assert handler.backupCount == 3
    assert handler.encoding == "utf-8"
    handler.close()
    # 작은 상한으로 실제 파일 교체·최신 내용 보존·보관 개수를 검증한다.
    monkeypatch.setattr(reg, "COLLECTOR_LOG_MAX_BYTES", 180)
    logger = logging.getLogger("test.collector.rotation")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    handler = reg.rotating_log_handler(path)
    logger.addHandler(handler)
    try:
        for index in range(30):
            logger.info("entry %02d %s", index, "x" * 50)
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert sorted(p.name for p in path.parent.iterdir()) == [
        "collector.log", "collector.log.1", "collector.log.2", "collector.log.3",
    ]
    assert "entry 29" in path.read_text(encoding="utf-8")
    prior = path.read_text(encoding="utf-8")
    handler = reg.rotating_log_handler(path)
    logger.addHandler(handler)
    try:
        logger.info("재시작 뒤 기록")
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert path.read_text(encoding="utf-8").startswith(prior)
    assert "재시작 뒤 기록" in path.read_text(encoding="utf-8")


def test_windows_codex_uses_fixed_rotating_log(tmp_path, monkeypatch):
    if reg.os.name != "nt":
        pytest.skip("Windows demo defaults")
    monkeypatch.setattr(reg, "REPO_ROOT", tmp_path)
    defaults = reg._codex_main_defaults()
    try:
        assert len(defaults.log_handlers) == 1
        handler = defaults.log_handlers[0]
        assert handler.baseFilename.endswith("windows_codex_collector.log")
        assert handler.maxBytes == reg.COLLECTOR_LOG_MAX_BYTES
        assert handler.backupCount == 3
    finally:
        for handler in defaults.log_handlers:
            handler.close()


def test_runtime_uses_one_snapshot_and_fails_to_unknown(monkeypatch):
    import connector.process_snapshot as snap

    monkeypatch.setattr(reg.sys, "platform", "win32")
    calls = []

    def snapshot():
        calls.append(True)
        return [snap.ProcessInfo(1, 0, "claude.exe",
                                 "C:/WindowsApps/Claude_1/app/claude.exe")]

    monkeypatch.setattr(snap, "read_windows_processes", snapshot)
    states = reg.observe_runtime()
    assert len(calls) == 1
    assert states["claude-desktop"] == "running"
    assert states["claude-code"] == "stopped"

    def denied():
        raise OSError("denied")

    monkeypatch.setattr(snap, "read_windows_processes", denied)
    assert set(reg.observe_runtime().values()) == {"unknown"}
    monkeypatch.setattr(reg.sys, "platform", "darwin")
    assert set(reg.observe_runtime().values()) == {"unknown"}


def test_linux_runtime_reads_once_and_does_not_claim_windows_desktops(monkeypatch):
    import connector.process_snapshot as snap

    monkeypatch.setattr(reg.sys, "platform", "linux")
    calls = []

    def snapshot():
        calls.append(True)
        return [
            snap.ProcessInfo(1, 0, "codex",
                             "/home/u/.codex/packages/standalone/releases/v/bin/codex"),
            snap.ProcessInfo(2, 0, "claude", "/home/u/.local/share/claude/versions/v"),
            snap.ProcessInfo(3, 0, "agy", "/home/u/.local/bin/agy"),
        ], True

    monkeypatch.setattr(snap, "read_linux_processes", snapshot)
    states = reg.observe_runtime()
    assert len(calls) == 1
    assert all(states[k] == "running" for k in ("codex", "claude-code", "antigravity"))
    assert all(states[k] == "unknown" for k in (
        "codex-desktop", "claude-desktop", "antigravity-desktop",
    ))
    monkeypatch.setattr(snap, "read_linux_processes", lambda: ([], False))
    assert set(reg.observe_runtime().values()) == {"unknown"}

    def denied():
        raise PermissionError("denied")

    monkeypatch.setattr(snap, "read_linux_processes", denied)
    assert set(reg.observe_runtime().values()) == {"unknown"}


def test_linux_snapshot_reads_only_status_and_exe_and_marks_incomplete(tmp_path, monkeypatch):
    import connector.process_snapshot as snap

    for pid in (1, 2, 3, 4):
        (tmp_path / str(pid)).mkdir()
    (tmp_path / "1" / "status").write_text("Name:\tcodex\nPPid:\t0\n")
    (tmp_path / "2" / "status").write_text("Name:\tbroken\nPPid:\tnot-a-number\n")
    original = type(tmp_path).read_text

    def read_text(path, *args, **kwargs):
        assert path.name == "status"
        if path.parent.name == "3":
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "read_text", read_text)
    monkeypatch.setattr(snap.os, "readlink", lambda path: "/home/u/codex (deleted)")
    rows, complete = snap.read_linux_processes(tmp_path)
    assert complete is False
    assert rows == [snap.ProcessInfo(1, 0, "codex", "/home/u/codex")]
    with pytest.raises(FileNotFoundError):
        snap.read_linux_processes(tmp_path / "missing")

# 서버가 보는 기본값 계약. T04: 출처 없는 Claude는 CLI로 추정하지 않는다.
GOLDEN = {
    "claude": ("claude-unknown", "anthropic", "unknown", "claude-local", "ClaudeCodeCollector"),
    "codex": ("codex", "openai", "codex-cli", "codex-cli", "CodexCollector"),
    "gemini": ("antigravity", "google", "antigravity-cli", "antigravity-cli", "GeminiCollector"),
    "devin": ("devin", "cognition", "devin-cli", "devin-cli", "DevinCollector"),
}
ALLOWED = {
    "claude": {"claude-code", "claude-desktop", "claude-unknown", "claude-conflict"},
    "codex": {"codex", "codex-desktop", "codex-unknown"},
    "gemini": {"antigravity", "antigravity-desktop"},
    "devin": set(),
}
MODULES = {
    "claude": "connector.claude_code_collector",
    "codex": "connector.codex_collector",
    "gemini": "connector.gemini_collector",
    "devin": "connector.devin_collector",
}


class _Fake:
    def __init__(self) -> None:
        self.batches: list[list[dict]] = []

    def post_batch(self, events):
        self.batches.append(events)
        return {
            "summary": {"accepted": len(events)},
            "results": [{"event_id": e["id"], "status": "accepted"} for e in events],
        }

    def post_heartbeat(self):
        return True


@pytest.mark.parametrize("name", list(GOLDEN))
def test_identity_is_fixed(name):
    client, provider, surface, evidence, cls_name = GOLDEN[name]
    spec = reg.TOOL_SPECS[name]
    gen = reg.collector_class(spec)
    assert (gen.client_name, gen.provider_family, gen.surface, gen.evidence) == (
        client, provider, surface, evidence)
    assert gen.tool == name and gen.event_prefix == f"{name}-"
    assert gen.__name__ == cls_name
    # 기존 모듈 경로(pc_collector·테스트·문서가 쓰는 이름)는 같은 클래스를 가리킨다.
    assert getattr(importlib.import_module(MODULES[name]), cls_name) is gen


@pytest.mark.parametrize("name", list(GOLDEN))
def test_adapter_keeps_only_allowed_client_names(name):
    spec = reg.TOOL_SPECS[name]
    adapter = reg.adapter_class(spec)(client_name=spec.client_name)
    for client in ("claude-desktop", "codex-desktop", "antigravity-desktop", "evil", "", None, 7):
        rec = {
            "id": "e1", "kind": "run_state_changed", "status": "running",
            "occurred_at": "2026-12-07T00:00:00Z", "session_id": "s", "run_id": "s",
            "source_sequence": 1, "title": "t", "client_name": client,
            "provider_family": spec.provider_family, "surface": spec.surface,
            "evidence": spec.evidence,
        }
        got = adapter.normalize(rec)["payload"]["client_name"]
        allowed = isinstance(client, str) and client in ALLOWED[name]
        expected = client if allowed else spec.client_name
        assert got == expected, (name, client)


@pytest.mark.parametrize("name", list(GOLDEN))
def test_generated_collector_emits_session_usage_turn_and_step(name, tmp_path, monkeypatch):
    spec = reg.TOOL_SPECS[name]
    module, _, func = spec.scanner_ref.partition(":")
    step = {
        "step_key": "c1", "name": "Bash", "kind": "tool", "status": "completed",
        "started_at": "2026-12-07T00:00:00Z", "ended_at": "2026-12-07T00:00:01Z",
        "duration_ms": 1000, "attempt": 0, "error": None, "result_summary": "ok",
    }

    def scan(root, now, *, max_sessions=50):
        snap = SessionSnapshot(
            session_key="s1", title="제목", status="working", doing="d", model="m",
            requested_model="rm", tokens_in=100, tokens_out=20, tokens_cached=60,
            requests=2, tool_calls=3, event_at="2026-12-07T00:00:02Z", project="p",
            client_name=spec.client_name, surface=spec.surface, evidence=spec.evidence,
            turns=[TurnSnapshot(turn_id="t1", status="completed",
                                event_at="2026-12-07T00:00:02Z", tokens_in=100,
                                tokens_out=20, tokens_cached=60)],
        )
        snap.steps = [step]
        return [snap]

    monkeypatch.setattr(importlib.import_module(module), func, scan)
    http = _Fake()
    now = time.time()
    c = reg.collector_class(spec)(
        base_url="http://x", token="dummy", data_dir=tmp_path,  # noqa: S106
        state_path=tmp_path / "s.json", http=http, clock=lambda: now)
    c.cycle()
    events = [e for b in http.batches for e in b]
    types = {e["type"] for e in events}
    assert {"session_started", "run_state_changed", "usage_reported", "run_step"} <= types
    assert any(e["run_id"] == "t1" for e in events), "턴 Run이 emit돼야 한다"
    assert {e["payload"]["client_name"] for e in events} == {spec.client_name}


def test_run_main_requires_credentials(monkeypatch, tmp_path):
    # Windows Codex 기본 env 파일(실제 자격증명)을 읽지 않도록 저장소 경로를 격리한다.
    monkeypatch.setattr(reg, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("AGENTCENTER_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    for name in GOLDEN:
        monkeypatch.delenv(reg.TOOL_SPECS[name].connector_env, raising=False)
        assert reg.run_main(name) == 2


def test_local_agent_table_uses_the_registry():
    """local_agent 소스 표의 도구 4개는 이 표에서 만든다 — identity가 갈라지지 않는다."""
    from connector import local_agent_collector as lac

    for spec in lac._SOURCE_SPECS:
        mine = reg.TOOL_SPECS.get(spec.name)
        if mine is None:
            continue
        assert (spec.client_name, spec.provider_family, spec.surface, spec.evidence) == (
            mine.client_name, mine.provider_family, mine.surface, mine.evidence)
        assert spec.env_dir == mine.env_dir


def test_infer_model_provider():
    assert reg.infer_model_provider("claude-sonnet-5-5") == "anthropic"
    assert reg.infer_model_provider("gpt-6.2-sol") == "openai"
    assert reg.infer_model_provider("o3-mini") == "openai"
    assert reg.infer_model_provider("gemini-4-hydrogen") == "google"
    assert reg.infer_model_provider("devin-2") == "cognition"
    assert reg.infer_model_provider("unknown-model") is None
    assert reg.infer_model_provider(None) is None
