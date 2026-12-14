"""pc_collector 골격 단위 테스트 — spec 009 US2.

- import 스모크(직접 실행 경로 포함)
- --help/--status CLI (env 없이 동작, 토큰 비노출)
- SourceManager: fake ENGINE_REGISTRY 주입으로 enable/disable·stop_event
  기반 스레드 시작/정지 검증 (US4가 실제 엔진을 등록할 확장 지점)
- SkillActionLoop: enabled 토글 시 poll_once 게이트
- PcCollector._on_config_change: config 변경 → sources/skill 반영
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from typing import Any

import connector.pc_collector as pc_col
import connector.pc_config as pc_cfg
import pytest

# ---------------------------------------------------------------------------
# import 스모크
# ---------------------------------------------------------------------------


def test_modules_import():
    assert pc_col.PcCollector is not None
    assert pc_col.SourceManager is not None
    assert pc_col.SkillActionLoop is not None
    assert isinstance(pc_col.ENGINE_REGISTRY, list)


def test_help_flag(capsys):
    assert pc_col.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "--status" in out and "--once" in out


def test_status_without_env(tmp_path, monkeypatch, capsys):
    """--status는 env 없이 동작하고 토큰을 출력하지 않는다."""
    monkeypatch.delenv("AGENTCENTER_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCENTER_PC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGENTCENTER_PC_CONFIG_DIR", str(tmp_path / "cfg"))
    assert pc_col.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "pc-collector status" in out
    assert "not set" in out
    # 토큰·credential 원문이 절대 출력되지 않는다
    assert "conn-tok" not in out and "Bearer" not in out


def test_status_shows_persisted_config(tmp_path, monkeypatch, capsys):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    doc = {
        "version": 4,
        "config": {
            **pc_cfg.default_config(),
            "poll_seconds": 45,
            "sources": {"claude": False},
        },
        "updated_at": "2026-12-04T07:00:00Z",
    }
    (cfg_dir / pc_cfg.CONFIG_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setenv("AGENTCENTER_PC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AGENTCENTER_PC_STATE_DIR", str(tmp_path / "state"))
    assert pc_col.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "config_version:4" in out or "config_version: 4" in out
    assert "claude=off" in out


# ---------------------------------------------------------------------------
# Fake engine / ENGINE_REGISTRY 주입
# ---------------------------------------------------------------------------


class FakeEngine:
    """run(stop_event)을 지원하는 최소 엔진 — CollectorEngine 계약 모사."""

    def __init__(self, *, poll_seconds=30.0, heartbeat_seconds=60.0, **_kw):
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.runs: list[threading.Event] = []
        self.stopped = threading.Event()

    def run(self, stop_event=None):
        ev = stop_event or threading.Event()
        self.runs.append(ev)
        # stop_event가 설정될 때까지 대기 — 데몬 스레드 종료 조건.
        while not ev.is_set():
            ev.wait(0.01)
        self.stopped.set()


def _fake_factory(**kwargs):
    return FakeEngine(**kwargs)


@pytest.fixture()
def fake_registry(monkeypatch):
    specs = [
        pc_col.EngineSpec(name="claude", factory=_fake_factory),
        pc_col.EngineSpec(name="codex", factory=_fake_factory),
    ]
    monkeypatch.setattr(pc_col, "ENGINE_REGISTRY", specs)
    return specs


def _doc(sources: dict[str, bool], **over) -> dict:
    cfg = pc_cfg.default_config()
    cfg["sources"].update(sources)
    cfg.update(over)
    return {"version": 1, "config": cfg}


# ---------------------------------------------------------------------------
# SourceManager — enable/disable hot-reload
# ---------------------------------------------------------------------------


def test_source_manager_enable_disable(fake_registry, tmp_path):
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        # claude만 활성 → claude 스레드만 기동
        mgr.apply_config(_doc({"claude": True, "codex": False}))
        time.sleep(0.05)
        assert "claude" in mgr._sources
        assert "codex" not in mgr._sources
        assert mgr._sources["claude"].thread.is_alive()
        # codex 활성 + claude 비활성 → 스레드 교체
        mgr.apply_config(_doc({"claude": False, "codex": True}))
        time.sleep(0.05)
        assert "claude" not in mgr._sources
        assert mgr._sources["codex"].thread.is_alive()
        assert mgr.snapshot()["codex"]["state"] == "active"
    finally:
        mgr.stop_all()


def test_source_manager_poll_change_restarts(fake_registry, tmp_path):
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        mgr.apply_config(_doc({"claude": True}, poll_seconds=30))
        time.sleep(0.05)
        first_engine = mgr._sources["claude"].engine
        mgr.apply_config(_doc({"claude": True}, poll_seconds=45))
        time.sleep(0.05)
        assert mgr._sources["claude"].engine is not first_engine
        assert mgr._sources["claude"].engine.poll_seconds == 45
    finally:
        mgr.stop_all()


def test_source_manager_disabled_source_never_starts(fake_registry, tmp_path):
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        mgr.apply_config(_doc({name: False for name in pc_cfg.KNOWN_SOURCES}))
        time.sleep(0.05)
        assert mgr._sources == {}
        # 스냅샷은 레지스트리 전체를 반환 — 비활성 소스는 disabled로 보고.
        snap = mgr.snapshot()
        assert set(snap) == {"claude", "codex"}
        assert all(v["state"] == "disabled" for v in snap.values())
    finally:
        mgr.stop_all()


def test_source_manager_engine_crash_recorded(fake_registry, tmp_path, monkeypatch):
    def _boom(**_kw):
        raise RuntimeError("init failed")

    # EngineSpec는 frozen — 레지스트리를 통째로 교체한다.
    monkeypatch.setattr(
        pc_col,
        "ENGINE_REGISTRY",
        [pc_col.EngineSpec(name="claude", factory=_boom)],
    )
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        mgr.apply_config(_doc({"claude": True}))
        time.sleep(0.05)
        assert "claude" not in mgr._sources  # init 실패는 스레드를 만들지 않는다
    finally:
        mgr.stop_all()


# ---------------------------------------------------------------------------
# SkillActionLoop — enabled 게이트
# ---------------------------------------------------------------------------


def test_skill_loop_respects_enabled(tmp_path, monkeypatch):
    calls: list[int] = []

    class _Runner:
        def poll_once(self):
            calls.append(1)
            return 0

    monkeypatch.setattr(pc_col, "SkillActionRunner", lambda http: _Runner())
    loop = pc_col.SkillActionLoop(http=None, interval_seconds=0.05)
    try:
        loop.set_enabled(False)
        loop.start()
        time.sleep(0.15)
        assert calls == []
        loop.set_enabled(True)
        deadline = time.time() + 2
        while not calls and time.time() < deadline:
            time.sleep(0.02)
        assert calls  # 활성화 후 폴링 재개
    finally:
        loop.stop()


# ---------------------------------------------------------------------------
# PcCollector — config 변경 콜백 통합
# ---------------------------------------------------------------------------


def test_pc_collector_on_config_change_applies(tmp_path, fake_registry):
    collector = pc_col.PcCollector(
        base_url="http://127.0.0.1:9",
        token="tok",
        state_dir=tmp_path / "state",
        config_dir=tmp_path / "cfg",
        config_poll_seconds=3600,
        skill_action_seconds=3600,
        http=None,  # CollectorHTTP 생성 — 실제 네트워크는 타지 않는다(run 미호출)
    )
    try:
        # 초기 적용 — sources 기본값(전부 enabled 아님: registry 2종만 True)
        collector._apply_current_config()
        time.sleep(0.05)
        assert set(collector.sources._sources) == {"claude", "codex"}
        # config 변경 — claude만 남기고 skill_actions off
        doc = _doc({"claude": True, "codex": False}, skill_actions={"enabled": False})
        collector._on_config_change(doc)
        time.sleep(0.05)
        assert set(collector.sources._sources) == {"claude"}
        assert collector.skill.enabled is False
        # heartbeat_seconds 반영
        doc2 = _doc({"claude": True}, heartbeat_seconds=99)
        collector._on_config_change(doc2)
        assert collector._heartbeat_seconds == 99.0
    finally:
        collector.sources.stop_all()
        collector.skill.stop()


def test_pc_collector_requires_env(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTCENTER_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCENTER_PC_STATE_DIR", str(tmp_path))
    # --status 아닌 경로는 env 없으면 2
    assert pc_col.main([]) == 2


def test_pc_collector_once_flag(tmp_path, monkeypatch, capsys):
    """--once는 env 검증 후 config 1회 조회·출력하고 종료한다."""
    monkeypatch.setenv("AGENTCENTER_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENTCENTER_CONNECTOR_TOKEN", "test-token")
    monkeypatch.setenv("AGENTCENTER_PC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGENTCENTER_PC_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv(pc_cfg.DISABLED_ENV, "1")  # 네트워크 없이 기본 문서
    assert pc_col.main(["--once"]) == 0
    out = capsys.readouterr().out
    assert "config version=" in out


# ---------------------------------------------------------------------------
# US4 — SOURCE_REGISTRY 5종 내장
# ---------------------------------------------------------------------------


class _FakeHTTP:
    """post_json/post_batch/post_heartbeat/get_json을 기록하는 최소 http."""

    def __init__(self):
        self.base_url = "http://127.0.0.1:9"
        self.posts: list[tuple[str, Any]] = []

    def post_json(self, path, payload, **_kw):
        self.posts.append((path, payload))
        return 200, {"ok": True}

    def post_batch(self, events):
        self.posts.append(("/api/v1/events/batch", events))
        return {"results": []}

    def post_heartbeat(self):
        return True

    def get_json(self, _path):
        return None


def test_source_registry_covers_known_sources():
    """SOURCE_REGISTRY는 config.sources 5종 전부를 등록한다."""
    assert set(pc_col.SOURCE_REGISTRY) == set(pc_cfg.KNOWN_SOURCES)
    assert [s.name for s in pc_col.ENGINE_REGISTRY] == list(pc_cfg.KNOWN_SOURCES)
    expected = {
        "claude": "ClaudeCodeCollector",
        "codex": "CodexCollector",
        "gemini": "GeminiCollector",
        "devin": "DevinCollector",
        "local_agent": "LocalAgentCollector",
    }
    for name, cls_name in expected.items():
        spec = pc_col.SOURCE_REGISTRY[name]
        assert spec.engine_cls is not None
        assert spec.engine_cls.__name__ == cls_name
        assert callable(spec.factory)
        assert spec.env_prefix


def test_registry_factories_state_path_separation(tmp_path):
    """5종 팩토리가 각각 독립된 state_path/data_dir로 엔진을 만든다."""
    http = _FakeHTTP()
    state_paths = set()
    for name, spec in pc_col.SOURCE_REGISTRY.items():
        state_path = tmp_path / f"{name}.json"
        engine = spec.factory(
            http=http,
            base_url="http://127.0.0.1:9",
            token="tok",
            state_path=state_path,
            data_dir=tmp_path / "data",
            poll_seconds=30.0,
            heartbeat_seconds=60.0,
        )
        assert engine._state_path == state_path
        state_paths.add(engine._state_path)
    # 소스별 state 파일이 전부 분리된다(research R2 — seq 기준선 공유 금지).
    assert len(state_paths) == len(pc_cfg.KNOWN_SOURCES)


def test_local_agent_engine_disables_inner_skill_polling(tmp_path):
    """내장 local_agent 엔진은 자체 skill 폴링을 끄고 스캔 소스를 제한한다."""
    spec = pc_col.SOURCE_REGISTRY["local_agent"]
    engine = spec.factory(
        http=_FakeHTTP(),
        base_url="http://127.0.0.1:9",
        token="tok",
        state_path=tmp_path / "local_agent.json",
        data_dir=tmp_path,
        poll_seconds=30.0,
        heartbeat_seconds=60.0,
    )
    # SkillActionLoop이 유일한 폴러 — 엔진 내부 폴링은 0으로 해제(T032).
    assert engine._skill_action_interval == 0.0
    # 전용 4종 세션 소스는 제외 — opencode/goose/crush/omp만 남는다.
    scanned = {s.name for s in engine._sources}
    assert scanned <= {"opencode", "goose", "crush", "omp"}
    assert not (scanned & {"claude", "codex", "gemini", "devin"})


def test_source_manager_real_engine_thread_start_stop(tmp_path, monkeypatch):
    """실제 레지스트리로 claude 엔진 스레드 기동→비활성 시 정지."""
    # 실제 홈 디렉터리 스캔을 피하기 위해 데이터 디렉터리를 tmp로 고정.
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "claude-data"))
    monkeypatch.setenv(pc_cfg.DISABLED_ENV, "")
    mgr = pc_col.SourceManager(
        http=_FakeHTTP(),
        state_root=tmp_path / "state",
        base_url="http://127.0.0.1:9",
        token="tok",
    )
    off_others = {name: False for name in pc_cfg.KNOWN_SOURCES if name != "claude"}
    try:
        mgr.apply_config(_doc({"claude": True, **off_others}, poll_seconds=10))
        time.sleep(0.2)
        entry = mgr._sources.get("claude")
        assert entry is not None and entry.thread.is_alive()
        assert entry.engine.__class__.__name__ == "ClaudeCodeCollector"
        assert entry.engine._state_path == tmp_path / "state" / "claude.json"
        # 다른 소스는 disabled로 보고된다.
        snap = mgr.snapshot()
        assert snap["claude"]["state"] == "active"
        assert snap["codex"]["state"] == "disabled"
        # 비활성화 → 스레드 정지
        mgr.apply_config(_doc({name: False for name in pc_cfg.KNOWN_SOURCES}, poll_seconds=10))
        time.sleep(0.2)
        assert "claude" not in mgr._sources
    finally:
        mgr.stop_all()


def test_source_manager_crash_backoff_marks_error(tmp_path, monkeypatch):
    """run() 반복 크래시 → 백오프 재기동 → 한도 초과 시 error 보고."""
    monkeypatch.setattr(pc_col, "MAX_CRASH_RESTARTS", 1)

    class _CrashEngine:
        poll_seconds = 30.0
        heartbeat_seconds = 60.0

        def __init__(self, **_kw):
            pass

        def run(self, stop_event=None):
            raise RuntimeError("boom")

    monkeypatch.setattr(
        pc_col,
        "ENGINE_REGISTRY",
        [pc_col.EngineSpec(name="claude", factory=lambda **kw: _CrashEngine(**kw))],
    )
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        mgr.apply_config(_doc({"claude": True}, poll_seconds=10))
        # 크래시1(2s 백오프)→재기동→크래시2>한도1 → error. 총 ~2s+α.
        deadline = time.time() + 15
        while time.time() < deadline:
            entry = mgr._sources.get("claude")
            if entry is not None and entry.state == "error":
                break
            time.sleep(0.1)
        entry = mgr._sources.get("claude")
        assert entry is not None
        assert entry.state == "error"
        assert "boom" in entry.last_error
        snap = mgr.snapshot()
        assert snap["claude"]["state"] == "error"
        assert snap["claude"]["last_error"] == "boom"
    finally:
        mgr.stop_all()


# ---------------------------------------------------------------------------
# US3/T025 — StatusReporter 페이로드
# ---------------------------------------------------------------------------


def test_status_reporter_payload_shape(tmp_path):
    http = _FakeHTTP()
    mgr = pc_col.SourceManager(http=http, state_root=tmp_path / "state")
    skill = pc_col.SkillActionLoop(http=http, interval_seconds=3600)
    reporter = pc_col.StatusReporter(
        http, sources=mgr, skill_loop=skill, agent_version="9.9.9", host_label="test-host"
    )
    assert reporter.report_once() is True
    path, payload = http.posts[-1]
    assert path == "/api/v1/connectors/self/status"
    assert payload["agent"] == "pc-collector"
    assert payload["agent_version"] == "9.9.9"
    assert payload["host_label"] == "test-host"
    # sources는 알려진 5종 전부 — 미실행은 disabled/null 계약.
    assert set(payload["sources"]) == set(pc_cfg.KNOWN_SOURCES)
    for entry in payload["sources"].values():
        assert set(entry) == {"state", "sessions", "last_error"}
        assert entry["state"] == "disabled"
        assert entry["sessions"] is None
    assert set(payload["skill_actions"]) == {"pending", "running", "last_error"}
    # 토큰·credential이 페이로드에 섞이지 않는다.
    assert "tok" not in json.dumps(payload)


def test_status_file_written_for_status_cli(tmp_path):
    """PcCollector._write_status_file이 --status가 읽는 스냅샷을 남긴다."""
    collector = pc_col.PcCollector(
        base_url="http://127.0.0.1:9",
        token="tok",
        state_dir=tmp_path / "state",
        config_dir=tmp_path / "cfg",
        config_poll_seconds=3600,
        skill_action_seconds=3600,
        http=_FakeHTTP(),
    )
    try:
        collector._write_status_file()
        snap = pc_col._load_status_snapshot(tmp_path / "state" / pc_col.STATUS_FILENAME)
        assert snap is not None
        assert set(snap["sources"]) >= set(pc_cfg.KNOWN_SOURCES)
        assert "skill_actions" in snap
        assert "written_at" in snap
    finally:
        collector.sources.stop_all()
        collector.skill.stop()


def test_status_cli_shows_runtime_snapshot(tmp_path, monkeypatch, capsys):
    """--status가 pc-status.json의 소스별 state·cycle 시각을 출력한다."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    doc = {
        "written_at": "2026-12-04T08:00:00+00:00",
        "config_version": 2,
        "sources": {
            "claude": {
                "state": "active",
                "sessions": 3,
                "last_error": None,
                "last_cycle_at": 1764830400.0,
            },
            "codex": {"state": "disabled", "sessions": None, "last_error": None},
        },
        "skill_actions": {"pending": 2, "running": None, "last_error": None},
        "status_reporter_error": None,
    }
    (state_dir / pc_col.STATUS_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setenv("AGENTCENTER_PC_STATE_DIR", str(state_dir))
    monkeypatch.setenv("AGENTCENTER_PC_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    assert pc_col.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "claude" in out and "active" in out and "sessions=3" in out
    assert "codex" in out and "disabled" in out
    assert "pending=2" in out
    assert "tok" not in out and "Bearer" not in out


# ---------------------------------------------------------------------------
# codex 리뷰 수정 회귀 — min_agent_version 게이트 / 종료 지연 재기동
# ---------------------------------------------------------------------------


class _StubSources:
    def __init__(self) -> None:
        self.applied: list[dict] = []

    def apply_config(self, document: dict) -> None:
        self.applied.append(document)


class _StubSkill:
    def __init__(self) -> None:
        self.enabled: list[bool] = []

    def set_enabled(self, value: bool) -> None:
        self.enabled.append(value)


class _StubReporter:
    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


def _bare_collector(tmp_path, sources, skill) -> pc_col.PcCollector:
    return pc_col.PcCollector(
        base_url="http://127.0.0.1:9",
        token="t",
        state_dir=tmp_path,
        sources=sources,
        skill_loop=skill,
        status_reporter=_StubReporter(),
    )


def test_min_agent_version_gate_blocks_sources(tmp_path, monkeypatch):
    """config.min_agent_version 미달 시 소스/스킬 적용을 건너뛴다."""
    monkeypatch.setenv("AGENTCENTER_PC_AGENT_VERSION", "0.1.0")
    sources, skill = _StubSources(), _StubSkill()
    c = _bare_collector(tmp_path, sources, skill)
    # min이 현재 버전보다 높으면 미적용
    c._on_config_change(_doc({"claude": True}, min_agent_version="99.0.0"))
    assert sources.applied == []
    assert skill.enabled == []
    # min 이하이면 정상 적용
    c._on_config_change(_doc({"claude": True}, min_agent_version="0.0.1"))
    assert len(sources.applied) == 1
    # 파싱 불가 min은 fail-open
    c._on_config_change(_doc({"claude": True}, min_agent_version="not-a-version"))
    assert len(sources.applied) == 2


class _StubbornEngine(FakeEngine):
    """stop_event를 무시하고 자체 release까지 기다리는 엔진."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._release = threading.Event()

    def run(self, stop_event=None):
        self._release.wait(5)


def test_source_manager_defers_restart_until_old_engine_stops(tmp_path, monkeypatch):
    """이전 엔진이 안 멈추면 새 엔진을 띄우지 않고 error 표시 + 지연 재기동."""
    monkeypatch.setattr(pc_col, "STOP_JOIN_SECONDS", 0.2)
    specs = [
        pc_col.EngineSpec(name="claude", factory=lambda **kw: _StubbornEngine(**kw)),
        pc_col.EngineSpec(name="codex", factory=_fake_factory),
    ]
    monkeypatch.setattr(pc_col, "ENGINE_REGISTRY", specs)
    mgr = pc_col.SourceManager(http=None, state_root=tmp_path)
    try:
        mgr.apply_config(_doc({"claude": True, "codex": False}))
        deadline = time.time() + 2
        while time.time() < deadline and "claude" not in mgr._sources:
            time.sleep(0.01)
        old_engine = mgr._sources["claude"].engine
        # poll 변경 → 재기동 시도 — stubborn 엔진은 stop을 무시한다.
        mgr.apply_config(_doc({"claude": True, "codex": False}, poll_seconds=45))
        entry = mgr._sources["claude"]
        assert entry.state == "error"
        assert "did not stop" in entry.last_error
        assert entry.engine is old_engine  # 새 엔진 미생성 — 이중 state 쓰기 없음
        # 이전 엔진 해제 → watcher가 apply_config 재호출 → 새 엔진 기동.
        old_engine._release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            eng = mgr._sources.get("claude")
            if eng is not None and eng.engine is not old_engine and eng.state == "active":
                break
            time.sleep(0.02)
        eng = mgr._sources.get("claude")
        assert eng is not None and eng.engine is not old_engine
        assert eng.state == "active"
    finally:
        mgr.stop_all()


# ---------------------------------------------------------------------------
# v1/v2 상호배제 — v2(agentcenter-collector run) 감지·대기
# ---------------------------------------------------------------------------


def test_is_v2_run_cmdline():
    assert pc_col._is_v2_run_cmdline(
        "  123 /Users/x/.local/bin/agentcenter-collector --config /c run"
    )
    assert pc_col._is_v2_run_cmdline("456 agentcenter-collector run")
    # enroll 등 일회성 명령·다른 바이너리·v1 자신은 제외.
    assert not pc_col._is_v2_run_cmdline(
        "  123 agentcenter-collector enroll --url https://x --token t"
    )
    assert not pc_col._is_v2_run_cmdline("  123 agentcenter-collector-runner run")
    assert not pc_col._is_v2_run_cmdline("  123 python connector/pc_collector.py")
    assert not pc_col._is_v2_run_cmdline("  123 /usr/bin/python3")
    # 바이너리가 아닌 인자로 등장하는 경우는 제외.
    assert not pc_col._is_v2_run_cmdline(
        "  9 python helper.py agentcenter-collector run"
    )
    # run 서브커맨드 없는 상시 명령도 제외.
    assert not pc_col._is_v2_run_cmdline(
        "  7 /x/agentcenter-collector --config /c/status.toml"
    )


def test_v2_collector_running_detects(monkeypatch):
    class _Proc:
        stdout = (
            "  1 /bin/agentcenter-collector --config /c run\n"
            "  2 python connector/pc_collector.py\n"
        )

    monkeypatch.setattr(pc_col.shutil, "which", lambda name: "/bin/ps")
    monkeypatch.setattr(pc_col.subprocess, "run", lambda *a, **k: _Proc())
    assert pc_col._v2_collector_running() is True


def test_v2_collector_running_negative_and_failopen(monkeypatch):
    class _Proc:
        stdout = "  2 python connector/pc_collector.py\n"

    monkeypatch.setattr(pc_col.shutil, "which", lambda name: "/bin/ps")
    monkeypatch.setattr(pc_col.subprocess, "run", lambda *a, **k: _Proc())
    assert pc_col._v2_collector_running() is False

    def _boom(*a, **k):
        raise OSError("ps missing")

    monkeypatch.setattr(pc_col.subprocess, "run", _boom)
    assert pc_col._v2_collector_running() is False


def test_v2_collector_running_failopen_when_ps_not_found(monkeypatch):
    """ps 실행 파일이 없으면(Windows 등) subprocess를 호출하지 않고 False(fail-open)."""
    monkeypatch.setattr(pc_col.shutil, "which", lambda name: None)

    def _must_not_run(*a, **k):
        raise AssertionError("subprocess.run must not be called without ps")

    monkeypatch.setattr(pc_col.subprocess, "run", _must_not_run)
    assert pc_col._v2_collector_running() is False


def _migration_state(*, pending=False):
    from connector.collector_common import CollectorEngine, SessionSnapshot, TurnSnapshot

    model = "gemini-4-hydrogen"
    turn = "antigravity-usage:s:" + hashlib.sha256(model.encode()).hexdigest()[:16]
    bucket = TurnSnapshot(turn, model=model, is_accounting=True,
                          tokens_in=100, tokens_out=20, tokens_cached=30)
    snapshot = SessionSnapshot(session_key="s", surface="antigravity-cli", model=model,
                               status="working", turns=[bucket], tokens_in=100,
                               tokens_out=20, tokens_cached=30)
    old = copy.deepcopy(snapshot)
    old.session_key = "gemini:s"
    old_key = CollectorEngine.accounting_key(old, bucket)
    new_key = CollectorEngine.accounting_key(snapshot, bucket)
    doc = {"version": 1, "sessions": {"gemini:s": {
        "seq": 5, "last_push": time.time(), "surface": snapshot.surface, "model": model,
    }}, "accounting_usage": {old_key: [100, 20, 30]}, "accounting_outbox": {},
        "accounting_baseline_prepared": True}
    if pending:
        event = {"id": "accounting:original-stable-id", "type": "usage_reported",
                 "session_id": "s", "run_id": "s", "source_sequence": 8,
                 "source_epoch": "original-process", "occurred_at": "2026-12-09T01:00:00Z",
                 "payload": {"surface": snapshot.surface, "response_model": model,
                             "usage": {"input_tokens": 11, "output_tokens": 6,
                                       "cached_tokens": 2}}}
        doc["accounting_outbox"][old_key] = {
            "event": event, "totals": [111, 26, 32], "source": "gemini",
        }
    return doc, old_key, new_key, snapshot


@pytest.mark.parametrize("pending", [False, True])
def test_migration_rekeys_accounting_without_changing_retry_envelope(pending):
    from scripts.migrate_collector_state import split_local_agent

    original, old_key, new_key, _ = _migration_state(pending=pending)
    before = copy.deepcopy(original)
    parts, _ = split_local_agent(original)
    assert original == before
    assert parts["gemini"]["accounting_usage"] == {new_key: [100, 20, 30]}
    assert parts["gemini"]["accounting_baseline_prepared"] is True
    assert old_key != new_key
    for source in ("claude", "local_agent"):
        assert parts[source]["accounting_usage"] == {}
        assert parts[source]["accounting_outbox"] == {}
        assert parts[source]["accounting_baseline_prepared"] is False
    if pending:
        assert parts["gemini"]["accounting_outbox"][new_key] == before["accounting_outbox"][old_key]
        parts["gemini"]["accounting_outbox"][new_key]["totals"][0] += 1
        assert original == before  # Nested values must not alias the source document.


def test_migration_retains_pending_envelope_after_observation_session_pruned():
    from scripts.migrate_collector_state import split_local_agent

    original, old_key, new_key, _ = _migration_state(pending=True)
    original["sessions"] = {}
    parts, _ = split_local_agent(original)
    assert parts["gemini"]["accounting_usage"][new_key] == [100, 20, 30]
    assert parts["gemini"]["accounting_outbox"][new_key] == original["accounting_outbox"][old_key]


def test_migration_unknown_old_model_requires_verified_scope():
    from scripts.migrate_collector_state import split_local_agent

    original, _, new_key, snapshot = _migration_state()
    original["sessions"]["gemini:s"]["model"] = "claude-sonnet-5-5"
    with pytest.raises(ValueError, match="accounting-scopes"):
        split_local_agent(original)
    scope = {"session_key": "gemini:s", "surface": snapshot.surface,
             "turn_id": snapshot.turns[0].turn_id}
    parts, _ = split_local_agent(original, [scope])
    assert parts["gemini"]["accounting_usage"][new_key] == [100, 20, 30]


@pytest.mark.parametrize("fault", [
    "bad-ledger", "bad-outbox", "wrong-source", "unknown-key", "wrong-envelope-session",
])
def test_migration_invalid_accounting_refused_before_writing(tmp_path, fault):
    from scripts.migrate_collector_state import main

    data, old_key, _, _ = _migration_state(pending=True)
    if fault == "bad-ledger":
        data["accounting_usage"][old_key] = [True, 20, 30]
    elif fault == "bad-outbox":
        data["accounting_outbox"][old_key]["totals"] = [1, -1, 2]
    elif fault == "wrong-source":
        data["accounting_outbox"][old_key]["source"] = "claude"
    elif fault == "unknown-key":
        data["accounting_usage"]["unrecoverable-hash"] = [1, 2, 0]
    else:
        data["accounting_outbox"][old_key]["event"]["session_id"] = "other-session"
    source = tmp_path / "original.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    before = source.read_bytes()
    dest = tmp_path / "out"
    assert main(["--local-agent", str(source), "--dest", str(dest), "--apply"]) == 2
    assert not dest.exists()
    assert source.read_bytes() == before


def test_migration_cli_preview_apply_backup_and_original_preservation(tmp_path):
    from scripts.migrate_collector_state import main

    data, _, new_key, _ = _migration_state(pending=True)
    data["sessions"].update({"codex:ignore": {}, "devin:ignore": {}, "local:host": {"seq": 7}})
    source, codex = tmp_path / "original.json", tmp_path / "codex-original.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    codex_doc = {"version": 1, "sessions": {"codex-s": {"seq": 2}}}
    codex.write_text(json.dumps(codex_doc), encoding="utf-8")
    side = tmp_path / "original_local.json"
    side.write_text('{"live_runs":{}}', encoding="utf-8")
    originals = {p: p.read_bytes() for p in (source, codex, side)}
    dest = tmp_path / "pc"
    args = ["--local-agent", str(source), "--codex", str(codex), "--dest", str(dest)]
    assert main(args) == 0
    assert not dest.exists()
    assert main([*args, "--apply"]) == 0
    old_output = (dest / "gemini.json").read_bytes()
    assert json.loads(old_output)["accounting_usage"] == {new_key: [100, 20, 30]}
    assert json.loads((dest / "codex.json").read_text()) == codex_doc
    assert (dest / "local_agent_local.json").read_bytes() == originals[side]
    assert main([*args, "--apply"]) == 2
    assert main([*args, "--apply", "--force"]) == 0
    backups = list(dest.glob("gemini.json.bak-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == old_output
    assert main([*args, "--apply", "--force"]) == 0
    backups = list(dest.glob("gemini.json.bak-*"))
    assert len(backups) == 2 and all(p.read_bytes() == old_output for p in backups)
    assert all(p.read_bytes() == content for p, content in originals.items())


def test_migration_cannot_overwrite_original_even_with_force(tmp_path):
    from scripts.migrate_collector_state import main

    data, _, _, _ = _migration_state()
    source = tmp_path / "gemini.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    before = source.read_bytes()
    assert main(["--local-agent", str(source), "--dest", str(tmp_path),
                 "--apply", "--force"]) == 2
    assert source.read_bytes() == before


@pytest.mark.parametrize("session_pruned", [False, True])
def test_migration_cli_explicit_scope_preserves_unrecoverable_old_model(tmp_path, session_pruned):
    from scripts.migrate_collector_state import main

    data, _, new_key, snapshot = _migration_state()
    if session_pruned:
        data["sessions"] = {}
    else:
        data["sessions"]["gemini:s"]["model"] = "new-model"
    source, scopes, dest = tmp_path / "old.json", tmp_path / "scopes.json", tmp_path / "pc"
    source.write_text(json.dumps(data), encoding="utf-8")
    scopes.write_text(json.dumps([{
        "session_key": "gemini:s", "surface": snapshot.surface,
        "turn_id": snapshot.turns[0].turn_id,
    }]), encoding="utf-8")
    before = source.read_bytes()
    args = ["--local-agent", str(source), "--dest", str(dest), "--apply"]
    assert main(args) == 2
    assert not dest.exists()
    assert main([*args, "--accounting-scopes", str(scopes)]) == 0
    assert json.loads((dest / "gemini.json").read_text())["accounting_usage"] == {
        new_key: [100, 20, 30],
    }
    assert source.read_bytes() == before


def test_migrated_baseline_prevents_history_and_emits_only_new_delta(tmp_path):
    from connector.gemini_collector import GeminiCollector
    from scripts.migrate_collector_state import split_local_agent

    data, _, new_key, snapshot = _migration_state()
    parts, _ = split_local_agent(data)
    path = tmp_path / "gemini.json"
    path.write_text(json.dumps(parts["gemini"]), encoding="utf-8")
    calls = []

    class HTTP:
        def post_batch(self, events):
            calls.extend(copy.deepcopy(events))
            return {"results": [{"event_id": e["id"], "status": "accepted"} for e in events]}

    def collector():
        c = GeminiCollector(base_url="http://unused.test", token="test", data_dir=tmp_path,
                            state_path=path, http=HTTP())
        c._scan_sessions = lambda now: [copy.deepcopy(snapshot)]
        return c

    c = collector()
    c.cycle()
    assert not [e for e in calls if e["type"] == "usage_reported"]
    snapshot.turns[0].tokens_in += 11
    snapshot.turns[0].tokens_out += 6
    snapshot.turns[0].tokens_cached += 2
    c.cycle()
    usage = [e for e in calls if e["type"] == "usage_reported"]
    assert len(usage) == 1
    assert usage[0]["payload"]["usage"] == {
        "input_tokens": 11, "output_tokens": 6, "cached_tokens": 2,
    }
    c = collector()
    c.cycle()
    assert len([e for e in calls if e["type"] == "usage_reported"]) == 1
    assert c.state.accounting_usage[new_key] == [111, 26, 32]


def test_migrated_pending_retries_exact_old_envelope_before_later_growth(tmp_path):
    from connector.gemini_collector import GeminiCollector
    from scripts.migrate_collector_state import split_local_agent

    data, old_key, new_key, snapshot = _migration_state(pending=True)
    envelope = copy.deepcopy(data["accounting_outbox"][old_key]["event"])
    parts, _ = split_local_agent(data)
    path = tmp_path / "gemini.json"
    path.write_text(json.dumps(parts["gemini"]), encoding="utf-8")
    bucket = snapshot.turns[0]
    bucket.tokens_in, bucket.tokens_out, bucket.tokens_cached = 116, 28, 33
    calls = []

    class HTTP:
        def post_batch(self, events):
            calls.extend(copy.deepcopy(events))
            return {"results": [{"event_id": e["id"], "status": (
                "duplicate" if e["id"] == envelope["id"] else "accepted"
            )} for e in events]}

    def collector():
        c = GeminiCollector(base_url="http://unused.test", token="test", data_dir=tmp_path,
                            state_path=path, http=HTTP())
        c._scan_sessions = lambda now: [copy.deepcopy(snapshot)]
        return c

    c = collector()
    c.cycle()
    usage = [e for e in calls if e["type"] == "usage_reported"]
    assert usage == [envelope]
    assert c.state.accounting_usage[new_key] == [111, 26, 32]
    c = collector()
    c.cycle()
    usage = [e for e in calls if e["type"] == "usage_reported"]
    assert len(usage) == 2
    assert usage[1]["payload"]["usage"] == {
        "input_tokens": 5, "output_tokens": 2, "cached_tokens": 1,
    }
    c = collector()
    c.cycle()
    assert len([e for e in calls if e["type"] == "usage_reported"]) == 2
    assert c.state.accounting_usage[new_key] == [116, 28, 33]
    assert c.state.accounting_outbox == {}
