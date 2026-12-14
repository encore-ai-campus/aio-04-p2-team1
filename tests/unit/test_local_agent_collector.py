"""local_agent_collector 단위 테스트 — 소스 집계, 호스트 세션,
프로세스 스캔, identity 복원, 상태 diff, redaction, HTTP 목킹."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import connector.local_agent_collector as lac
import pytest
from connector.collector_common import SessionSnapshot
from connector.local_agent_collector import (
    AgentProcessInfo,
    LocalAgentCollector,
    LocalSource,
    _comm_basename,
    _hostname,
    _LocalRunTracker,
    _parse_proc_stat,
    _parse_ps_detail_line,
    _parse_ps_etime,
    _parse_status_rss_kb,
    _proc_cwd_basename,
    _process_names,
    default_sources,
    scan_agent_process_details,
    scan_agent_processes,
)

NOW = time.time()


def _snap(key: str, *, status: str = "rest", title: str = "", doing: str = "", **kw):
    return SessionSnapshot(
        session_key=key,
        title=title,
        status=status,
        doing=doing,
        event_at=kw.pop("event_at", ""),
        **kw,
    )


def _src(name: str = "claude", scanner=None, *, root: Path | None = None) -> LocalSource:
    return LocalSource(
        name=name,
        root=root or Path("/nonexistent"),
        scanner=scanner or (lambda r, n, *, max_sessions=50: []),
    )


# ---------------------------------------------------------------------------
# scan — 소스 집계 + 호스트 세션
# ---------------------------------------------------------------------------


def test_scan_aggregates_sessions_and_host(tmp_path):
    def claude_scan(root, now, *, max_sessions=50):
        return [
            _snap("s1", status="working", title="fix bug", doing="editing"),
            _snap("s2", status="rest"),
        ]

    def codex_scan(root, now, *, max_sessions=50):
        return [_snap("c9", status="decision")]

    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        sources=[_src("claude", claude_scan), _src("codex", codex_scan)],
        process_scanner=lambda: {"Claude", "Codex", "not-an-agent"},
        hostname="testhost",
        http=_FakeHTTP(),
    )
    states = c._scan_sessions(NOW)
    keys = [s.session_key for s in states]
    # 도구 접두사 적용 + 호스트 세션 항상 존재
    assert "claude:s1" in keys and "claude:s2" in keys and "codex:c9" in keys
    host = next(s for s in states if s.session_key.startswith("local:host:"))
    assert host.session_key == "local:host:testhost"
    assert host.title == "testhost"
    # 집계 상태: decision이 가장 강한 신호
    assert host.status == "decision"
    assert "claude×2" in host.doing and "codex×1" in host.doing
    # 프로세스는 소문자 basename 매칭 — "not-an-agent"는 제외.
    # 이름×개수 그룹 요약 형식이다.
    assert "claude×1" in host.doing and "codex×1" in host.doing
    assert "not-an-agent" not in host.doing
    assert host.project  # platform 정보


def test_scan_source_failure_isolated(tmp_path):
    def boom(root, now, *, max_sessions=50):
        raise RuntimeError("source exploded")

    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state2.json",
        sources=[
            _src("claude", boom),
            _src("devin", lambda r, n, *, max_sessions=50: [_snap("d1")]),
        ],
        process_scanner=lambda: set(),
        hostname="h",
        http=_FakeHTTP(),
    )
    states = c._scan_sessions(NOW)
    keys = [s.session_key for s in states]
    assert "devin:d1" in keys
    assert any(k.startswith("local:host:") for k in keys)


def test_scan_no_sessions_still_emits_host(tmp_path):
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state3.json",
        sources=[_src("claude")],
        process_scanner=lambda: set(),
        hostname="quiet-host",
        http=_FakeHTTP(),
    )
    states = c._scan_sessions(NOW)
    assert len(states) == 1
    host = states[0]
    assert host.session_key == "local:host:quiet-host"
    assert host.status == "rest"
    assert "sessions none" in host.doing
    assert "procs -" in host.doing


def test_scan_strips_usage_fields(tmp_path):
    """토큰/요청/도구 카운터는 None으로 내려 usage_reported 이중 집계를 막는다."""

    def scan(root, now, *, max_sessions=50):
        return [
            _snap(
                "s1",
                tokens_in=100,
                tokens_out=50,
                requests=3,
                tool_calls=7,
            )
        ]

    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state4.json",
        sources=[_src("claude", scan)],
        process_scanner=lambda: set(),
        hostname="h",
        http=_FakeHTTP(),
    )
    states = c._scan_sessions(NOW)
    s = next(x for x in states if x.session_key == "claude:s1")
    assert s.tokens_in is None and s.tokens_out is None
    assert s.requests is None and s.tool_calls is None


def test_usage_sources_keep_counters_for_listed_source_only(tmp_path):
    """usage_sources의 소스만 토큰 카운터를 유지하고 나머지는 계속 억제한다."""

    def scan(root, now, *, max_sessions=50):
        return [_snap("s1", tokens_in=100, tokens_out=50, requests=3, tool_calls=7)]

    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state_usage.json",
        sources=[_src("claude", scan), _src("codex", scan)],
        process_scanner=lambda: set(),
        hostname="h",
        http=_FakeHTTP(),
        usage_sources=["claude"],
    )
    states = {x.session_key: x for x in c._scan_sessions(NOW)}
    assert states["claude:s1"].tokens_in == 100
    assert states["claude:s1"].tokens_out == 50
    assert states["codex:s1"].tokens_in is None
    assert states["codex:s1"].tokens_out is None
    assert states["codex:s1"].requests is None


def test_usage_sources_from_env(monkeypatch):
    from connector import local_agent_collector as m

    monkeypatch.delenv("AGENTCENTER_LOCAL_USAGE_SOURCES", raising=False)
    assert m._usage_source_names() == frozenset()
    monkeypatch.setenv("AGENTCENTER_LOCAL_USAGE_SOURCES", " Claude , nope ")
    assert m._usage_source_names() == frozenset({"claude"})


@pytest.mark.parametrize("enabled", [False, True])
def test_gemini_accounting_runs_preserve_models_and_opt_in(tmp_path, enabled):
    from connector.collector_common import TurnSnapshot

    def scan(root, now, *, max_sessions=50):
        return [_snap(
            "mixed", model="claude-sonnet-5-5-medium", client_name="antigravity-desktop",
            surface="desktop-app", tokens_in=240, tokens_out=30, tokens_cached=90,
            turns=[
                TurnSnapshot("gemini-bucket", status="completed", model="gemini-4-hydrogen",
                             is_accounting=True,
                             tokens_in=160, tokens_out=20, tokens_cached=60),
                TurnSnapshot("claude-bucket", status="completed", model="claude-sonnet-5-5-medium",
                             is_accounting=True,
                             tokens_in=80, tokens_out=10, tokens_cached=30),
            ],
        )]

    http = _FakeHTTP()
    collector, _ = _collector(tmp_path, http, sources=[_src("gemini", scan)],
                              usage_sources=["gemini"] if enabled else [])
    collector.cycle()
    collector.cycle()
    usage = [e for e in _all_events(http) if e["type"] == "usage_reported"]
    assert len(usage) == (2 if enabled else 0)
    if not enabled:
        assert not any(e["run_id"] in {"gemini-bucket", "claude-bucket"}
                       for e in _all_events(http))
    if enabled:
        assert {e["payload"]["response_model"] for e in usage} == {
            "gemini-4-hydrogen", "claude-sonnet-5-5-medium",
        }
        assert all(e["session_id"] == "mixed" for e in usage)
        assert all(e["payload"]["client_name"] == "antigravity-desktop" for e in usage)
        assert all(e["payload"]["surface"] == "desktop-app" for e in usage)
        assert sum(e["payload"]["usage"]["input_tokens"] for e in usage) == 240


def test_prepare_gemini_baseline_uses_all_sources_without_enabling_usage(tmp_path, monkeypatch):
    from connector.collector_common import TurnSnapshot
    from connector.scanners import gemini

    def all_sessions(root, now, *, max_sessions, include_inactive):
        assert max_sessions == 0 and include_inactive
        return [_snap("old", surface="desktop-app", turns=[TurnSnapshot(
            "model-bucket", is_accounting=True, model="gemini-4-hydrogen",
            tokens_in=160, tokens_out=20, tokens_cached=60,
        )])]

    monkeypatch.setattr(gemini, "scan_gemini_all", all_sessions)
    collector, _ = _collector(tmp_path, _FakeHTTP(), sources=[_src("gemini")], usage_sources=[])
    assert collector.prepare_gemini_baseline() == 1
    assert collector.prepare_gemini_baseline() == 0  # No reset of existing marks.
    assert list(collector.state.accounting_usage.values()) == [[160, 20, 60]]
    assert collector._usage_sources == frozenset()

    def unreadable(*args, **kwargs):
        raise ValueError("incomplete source")

    monkeypatch.setattr(gemini, "scan_gemini_all", unreadable)
    with pytest.raises(ValueError, match="incomplete"):
        collector.prepare_gemini_baseline()
    assert list(collector.state.accounting_usage.values()) == [[160, 20, 60]]


def test_cycle_usage_reported_only_for_usage_source(tmp_path):
    """claude만 허용하면 claude는 usage_reported를 내고 codex는 내지 않는다."""

    def scan(root, now, *, max_sessions=50):
        return [_snap("s1", tokens_in=10, tokens_out=5, requests=1, tool_calls=2)]

    http = _FakeHTTP()
    c, _ = _collector(
        tmp_path,
        http,
        sources=[_src("claude", scan), _src("codex", scan)],
        usage_sources=["claude"],
    )
    c.cycle()
    usage = [e for e in _all_events(http) if e["type"] == "usage_reported"]
    assert usage, "claude usage_reported must be emitted"
    assert {e["payload"]["client_name"] for e in usage} == {"claude-unknown"}


def test_cycle_suppresses_turn_usage_and_cached_tokens_for_unlisted_source(tmp_path):
    """usage_sources 밖 소스는 세션뿐 아니라 턴(TurnSnapshot) 토큰·캐시도 억제한다(CV-01)."""
    from connector.collector_common import TurnSnapshot

    def scan_claude(root, now, *, max_sessions=50):
        return [_snap("c1", tokens_in=100, tokens_out=10, tokens_cached=40)]

    def scan_codex(root, now, *, max_sessions=50):
        s = _snap("x1", tokens_in=500, tokens_out=50, tokens_cached=200)
        s.turns = [
            TurnSnapshot(
                turn_id="turn-1",
                status="completed",
                event_at=s.event_at,
                tokens_in=500,
                tokens_out=50,
                tokens_cached=200,
            )
        ]
        return [s]

    http = _FakeHTTP()
    c, _ = _collector(
        tmp_path,
        http,
        sources=[_src("claude", scan_claude), _src("codex", scan_codex)],
        usage_sources=["claude"],
    )
    c.cycle()
    events = _all_events(http)
    usage = [e for e in events if e["type"] == "usage_reported"]
    assert len(usage) == 1
    assert usage[0]["payload"]["client_name"] == "claude-unknown"
    assert not any(e["run_id"] == "turn-1" and e["type"] == "usage_reported" for e in events)
    # 턴 토큰은 억제하되 턴 상태(run_state_changed)는 정상 emit되어야 한다.
    assert any(
        e["run_id"] == "turn-1"
        and e["type"] == "run_state_changed"
        and e["payload"].get("status") == "completed"
        for e in events
    )


def test_cycle_keeps_scanner_classification_for_desktop_session(tmp_path):
    """스캐너가 세션별로 분류한 client_name/surface는 소스 기본값으로 덮지 않는다."""

    def scan(root, now, *, max_sessions=50):
        return [
            _snap("d1", client_name="claude-desktop", surface="desktop-app",
                  evidence="claude-desktop"),
                _snap("conflict", client_name="claude-conflict", surface="conflict",
                      evidence="claude-origin-conflict"),
            _snap("c1"),
        ]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    by_sid = {e["session_id"]: e for e in _all_events(http) if e["type"] == "session_started"}
    assert by_sid["d1"]["payload"]["client_name"] == "claude-desktop"
    assert by_sid["d1"]["payload"]["surface"] == "desktop-app"
    assert by_sid["conflict"]["payload"]["client_name"] == "claude-conflict"
    assert by_sid["conflict"]["payload"]["surface"] == "conflict"
    # 분류가 없는 세션은 소스 기본 identity를 쓴다
    assert by_sid["c1"]["payload"]["client_name"] == "claude-unknown"


def test_gemini_desktop_session_keeps_desktop_identity(tmp_path):
    """gemini 소스의 데스크톱 세션은 antigravity-desktop/desktop-app으로 전송된다."""

    def scan(root, now, *, max_sessions=50):
        return [
            _snap("d1", client_name="antigravity-desktop", surface="desktop-app",
                  evidence="antigravity-desktop"),
            _snap("c1"),
        ]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("gemini", scan)])
    c.cycle()
    by_sid = {e["session_id"]: e for e in _all_events(http) if e["type"] == "session_started"}
    assert by_sid["d1"]["payload"]["client_name"] == "antigravity-desktop"
    assert by_sid["d1"]["payload"]["surface"] == "desktop-app"
    assert by_sid["c1"]["payload"]["client_name"] == "antigravity"
    assert by_sid["c1"]["payload"]["surface"] == "antigravity-cli"


def test_cycle_turn_runs_keep_turn_run_id_and_usage(tmp_path):
    """턴 스냅샷이 있는 소스(Codex)도 크래시 없이 턴 run_id를 유지해 emit된다.

    엔진이 _record에 run_id/doing을 넘기는데 이전 override가 받지 못해 TypeError가 났다."""
    from connector.collector_common import TurnSnapshot

    def scan(root, now, *, max_sessions=50):
        return [
            _snap(
                "s1",
                tokens_in=100,
                tokens_out=20,
                tokens_cached=60,
                requested_model="gpt-x",
                model="gpt-x",
                turns=[
                    TurnSnapshot(
                        turn_id="t1",
                        status="completed",
                        event_at="2026-12-07T00:00:00Z",
                        tokens_in=100,
                        tokens_out=20,
                        tokens_cached=60,
                    )
                ],
            )
        ]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("codex", scan)], usage_sources=["codex"])
    c.cycle()
    events = _all_events(http)
    turn = [e for e in events if e["run_id"] == "t1"]
    assert {e["type"] for e in turn} >= {"run_state_changed", "usage_reported"}
    assert all(e["session_id"] == "s1" for e in turn)
    session = [e for e in events if e["run_id"] == "s1" and e["type"] != "session_ended"]
    assert session, "세션 run은 원래 키를 유지한다"
    assert any(e["payload"].get("requested_model") == "gpt-x" for e in events)


def test_cycle_emits_run_step_with_original_identity(tmp_path):
    """local_agent도 스냅샷의 steps를 run_step으로 보내고, 세션 id·분류를 원래 값으로 복원한다.

    재시도에 안전하도록 다음 사이클에서는 같은 단계를 다시 보내지 않는다."""
    from connector.local_agent_collector import SessionSnapshot as Base

    step = {
        "step_key": "call_1",
        "name": "Bash",
        "kind": "tool",
        "status": "completed",
        "started_at": "2026-12-07T00:00:00Z",
        "ended_at": "2026-12-07T00:00:01Z",
        "duration_ms": 1000,
        "attempt": 0,
        "error": None,
        "result_summary": "ok",
    }

    class _Snap(Base):
        steps: list = []

    def scan(root, now, *, max_sessions=50):
        s = _Snap(session_key="s1", title="t", status="rest", event_at="")
        s.client_name, s.surface, s.evidence = "claude-desktop", "desktop-app", "claude-desktop"
        s.steps = [step]
        return [s]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    steps = [e for e in _all_events(http) if e["type"] == "run_step"]
    assert len(steps) == 1
    ev = steps[0]
    assert ev["id"] == "step:s1:call_1"
    assert ev["session_id"] == "s1" and ev["run_id"] == "s1"
    assert ev["payload"]["client_name"] == "claude-desktop"
    assert ev["payload"]["surface"] == "desktop-app"
    assert ev["payload"]["step_key"] == "call_1" and ev["payload"]["name"] == "Bash"
    n = len([e for e in _all_events(http) if e["type"] == "run_step"])
    c.cycle()
    assert len([e for e in _all_events(http) if e["type"] == "run_step"]) == n


def test_run_step_rejected_in_200_rolls_back_and_retries(tmp_path):
    """run_step 배치가 HTTP 200 내 rejected를 반환하면 seq를 롤백하고 재시도한다(CV-03)."""
    from connector.local_agent_collector import SessionSnapshot as Base

    step = {
        "step_key": "call_1",
        "name": "Bash",
        "kind": "tool",
        "status": "completed",
        "started_at": "2026-12-07T00:00:00Z",
        "ended_at": "2026-12-07T00:00:01Z",
        "duration_ms": 1000,
        "attempt": 0,
        "error": None,
        "result_summary": "ok",
    }

    class _Snap(Base):
        steps: list = []

    def scan(root, now, *, max_sessions=50):
        s = _Snap(session_key="s1", title="t", status="rest", event_at="")
        s.steps = [step]
        return [s]

    class _RejectStepHTTP(_FakeHTTP):
        def __init__(self) -> None:
            super().__init__()
            self.reject_steps = True

        def post_batch(self, events):
            self.batches.append(events)
            if self.reject_steps and any(e.get("type") == "run_step" for e in events):
                return {
                    "summary": {"accepted": 0},
                    "results": [
                        {"event_id": e["id"], "status": "rejected", "reason": "temp"}
                        for e in events
                    ],
                }
            return {
                "summary": {"accepted": len(events)},
                "results": [{"event_id": e["id"], "status": "accepted"} for e in events],
            }

    http = _RejectStepHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("claude", scan)])
    first = c.cycle()
    assert first["steps"] == 0
    seq_after_reject = c.state.sessions["claude:s1"].seq
    # 거부된 step은 _emitted_steps에 확정되지 않으므로 다음 사이클에 재전송된다.
    http.reject_steps = False
    second = c.cycle()
    assert second["steps"] == 1
    assert c.state.sessions["claude:s1"].seq == seq_after_reject + 1
    step_events = [e for e in _all_events(http) if e["type"] == "run_step"]
    assert len(step_events) == 2
    assert step_events[0]["id"] == step_events[1]["id"] == "step:s1:call_1"
    assert step_events[0]["source_sequence"] == step_events[1]["source_sequence"]


def test_scan_aggregate_status_priority(tmp_path):
    """working만 있으면 working, 아무것도 없으면 rest."""

    def scan(root, now, *, max_sessions=50):
        return [_snap("w1", status="working")]

    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state5.json",
        sources=[_src("claude", scan)],
        process_scanner=lambda: set(),
        hostname="h",
        http=_FakeHTTP(),
    )
    host = c._scan_sessions(NOW)[-1]
    assert host.status == "working"


# ---------------------------------------------------------------------------
# 프로세스 스캔
# ---------------------------------------------------------------------------


def test_comm_basename():
    assert _comm_basename("/opt/homebrew/bin/Claude") == "claude"
    assert _comm_basename("  codex  ") == "codex"
    assert _comm_basename("/usr/bin/python3") == "python3"


def test_proc_comm_names(tmp_path):
    for pid, comm in (("101", "claude"), ("102", "/usr/bin/python3"), ("x", "codex")):
        d = tmp_path / pid
        d.mkdir()
        (d / "comm").write_text(comm + "\n", encoding="utf-8")
    (tmp_path / "notapid").mkdir()
    names = lac._proc_comm_names(tmp_path)
    assert names == {"claude", "python3"}  # 'x'는 pid가 아니므로 comm을 읽지 않는다


def test_scan_agent_processes_proc_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_NAMES", "")
    for pid, comm in (("1", "claude"), ("2", "node"), ("3", "devin")):
        d = tmp_path / pid
        d.mkdir()
        (d / "comm").write_text(comm, encoding="utf-8")
    out = scan_agent_processes(proc_root=tmp_path)
    assert out == {"claude", "devin"}  # node는 기본 대상이 아니다


def test_scan_agent_processes_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_NAMES", "node, MyAgent ")
    for pid, comm in (("1", "node"), ("2", "myagent"), ("3", "claude")):
        d = tmp_path / pid
        d.mkdir()
        (d / "comm").write_text(comm, encoding="utf-8")
    out = scan_agent_processes(proc_root=tmp_path)
    assert out == {"node", "myagent"}


def test_scan_agent_processes_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_NAMES", "none")
    d = tmp_path / "1"
    d.mkdir()
    (d / "comm").write_text("claude", encoding="utf-8")
    assert scan_agent_processes(proc_root=tmp_path) == set()


def test_scan_agent_processes_ps_fallback(tmp_path, monkeypatch):
    """proc_root가 디렉터리가 아니면 ps 폴백 — comm만 파싱한다."""
    monkeypatch.setattr(lac, "_ps_comm_names", lambda: {"claude", "vim", "codex"})
    out = scan_agent_processes(proc_root=tmp_path / "no-such-dir")
    assert out == {"claude", "codex"}


def test_process_names_default_and_none(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_PROCESS_NAMES", raising=False)
    names = _process_names()
    # 세션 소스 도구 + 프로세스 전용 도구(amp/cursor-agent 등) 포함
    assert {"claude", "codex", "gemini", "devin", "opencode", "goose", "crush", "omp"} <= names
    assert {"amp", "cursor-agent", "plandex", "aider", "cline"} <= names
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_NAMES", "off")
    assert _process_names() == frozenset()


def test_hostname_sanitized(monkeypatch):
    monkeypatch.setattr(lac.socket, "gethostname", lambda: "MacBook-Pro.local")
    assert _hostname() == "MacBook-Pro"
    monkeypatch.setattr(lac.socket, "gethostname", lambda: "bad host!")
    assert _hostname() == "bad-host-"
    monkeypatch.setattr(lac.socket, "gethostname", lambda: (_ for _ in ()).throw(OSError()))
    assert _hostname() == "localhost"


# ---------------------------------------------------------------------------
# default_sources / env 필터
# ---------------------------------------------------------------------------


def test_default_sources_env_filter(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_SOURCES", raising=False)
    names = {s.name for s in default_sources()}
    assert names == {"claude", "codex", "gemini", "devin", "opencode", "goose", "crush", "omp"}
    monkeypatch.setenv("AGENTCENTER_LOCAL_SOURCES", "claude, codex")
    assert {s.name for s in default_sources()} == {"claude", "codex"}
    monkeypatch.setenv("AGENTCENTER_LOCAL_SOURCES", "bogus,devin")
    assert {s.name for s in default_sources()} == {"devin"}


def test_source_identities_match_dedicated_collectors():
    """_SOURCE_SPECS의 identity는 전용 커넥터 클래스 속성과 정확히 같아야 한다.

    서버는 (org, machine, payload.client_name)으로 agent를 해석하므로
    한 필드라도 어긋나면 로컬 수집 세션이 전용 커넥터와 다른 agent/session에
    귀속돼 관측이 분리된다(gemini client_name="gemini"→"antigravity" 사례)."""
    from connector.claude_code_collector import ClaudeCodeCollector
    from connector.codex_collector import CodexCollector
    from connector.devin_collector import DevinCollector
    from connector.gemini_collector import GeminiCollector

    dedicated = {
        "claude": ClaudeCodeCollector,
        "codex": CodexCollector,
        "gemini": GeminiCollector,
        "devin": DevinCollector,
    }
    for spec in lac._SOURCE_SPECS:
        cls = dedicated.get(spec.name)
        if cls is None:
            # 전용 커넥터가 없는 신규 소스(opencode/goose/crush)는
            # local_agent_collector 자체 identity가 단일 기준이다.
            assert lac._TOOL_IDENTITIES[spec.name] == (
                spec.client_name,
                spec.provider_family,
                spec.surface,
                spec.evidence,
            )
            continue
        cls = dedicated[spec.name]
        assert (spec.client_name, spec.provider_family, spec.surface, spec.evidence) == (
            cls.client_name,
            cls.provider_family,
            cls.surface,
            cls.evidence,
        ), spec.name
        assert lac._TOOL_IDENTITIES[spec.name] == (
            spec.client_name,
            spec.provider_family,
            spec.surface,
            spec.evidence,
        )


def test_default_sources_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTCENTER_LOCAL_SOURCES", "claude")
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "custom"))
    (src,) = default_sources()
    assert src.root == tmp_path / "custom"


# ---------------------------------------------------------------------------
# Collector.cycle — identity 복원 + diff + HTTP 목킹
# ---------------------------------------------------------------------------


class _FakeHTTP:
    def __init__(self, fail: bool = False):
        self.batches: list[list[dict]] = []
        self.fail = fail
        self.heartbeats = 0

    def post_batch(self, events):
        if self.fail:
            return None
        self.batches.append(events)
        return {
            "summary": {"accepted": len(events)},
            "results": [{"event_id": e["id"], "status": "accepted"} for e in events],
        }

    def post_heartbeat(self):
        self.heartbeats += 1
        return True


def _collector(tmp_path, http, *, sources=None, now=None, **kw):
    t = {"now": now if now is not None else NOW}
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="tok",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        sources=sources if sources is not None else [_src("claude")],
        process_scanner=kw.pop("process_scanner", lambda: {"claude"}),
        hostname=kw.pop("hostname", "testhost"),
        # 기본 테스트에서는 host_metric emit을 끈다 — 주기 테스트는
        # health_seconds를 명시한다.
        health_seconds=kw.pop("health_seconds", 0.0),
        http=http,
        clock=lambda: t["now"],
        **kw,
    )
    return c, t


def _all_events(http):
    return [e for batch in http.batches for e in batch]


def test_cycle_first_emit_identity(tmp_path):
    http = _FakeHTTP()
    src = _src(
        "claude",
        lambda r, n, *, max_sessions=50: [
            _snap("uuid-1", status="working", title="fix flaky test", doing="editing")
        ],
    )
    c, _ = _collector(tmp_path, http, sources=[src])
    counts = c.cycle()
    # 세션 1 + 호스트 1
    assert counts["sessions"] == 2
    events = _all_events(http)
    types = [e["type"] for e in events]
    assert types.count("session_started") == 2
    assert types.count("run_state_changed") == 2

    sess = next(
        e for e in events if e["session_id"] == "uuid-1" and e["type"] == "run_state_changed"
    )
    assert sess["payload"]["client_name"] == "claude-unknown"
    assert sess["payload"]["provider_family"] == "anthropic"
    assert sess["payload"]["surface"] == "unknown"
    assert sess["payload"]["status"] == "running"
    # 이벤트 id는 local- 접두사 — 전용 커넥터 이벤트와 dedupe 키가 다르다
    assert sess["id"].startswith("local-")

    host = next(e for e in events if e["session_id"].startswith("host:"))
    assert host["payload"]["client_name"] == "local-agent"
    assert host["payload"]["provider_family"] == "local"
    assert host["payload"]["surface"] == "local-host"
    assert "sessions claude×1" in host["payload"]["doing"]
    assert "procs claude" in host["payload"]["doing"]


def test_cycle_per_tool_identities(tmp_path):
    http = _FakeHTTP()
    sources = [
        _src("claude", lambda r, n, *, max_sessions=50: [_snap("a")]),
        _src("devin", lambda r, n, *, max_sessions=50: [_snap("b")]),
    ]
    # 두 번째 소스의 identity도 실제 devin 값이어야 한다 — _src 헬퍼는
    # name 기준 identity를 쓰므로 devin은 cognition/devin-cli.
    c, _ = _collector(tmp_path, http, sources=sources)
    c.cycle()
    events = _all_events(http)
    by_sid = {e["session_id"]: e for e in events if e["type"] == "session_started"}
    assert by_sid["a"]["payload"]["client_name"] == "claude-unknown"
    assert by_sid["b"]["payload"]["client_name"] == "devin"
    assert by_sid["b"]["payload"]["provider_family"] == "cognition"


def test_cycle_no_change_skips_but_host_heartbeat(tmp_path):
    http = _FakeHTTP()
    src = _src("claude", lambda r, n, *, max_sessions=50: [_snap("s1")])
    c, t = _collector(tmp_path, http, sources=[src], heartbeat_seconds=10.0)
    c.cycle()
    n_batches = len(http.batches)
    t["now"] += 5  # heartbeat 미도래, 변화 없음
    counts = c.cycle()
    assert counts["skipped"] == 2  # 세션 + 호스트 모두 스킵
    assert len(http.batches) == n_batches
    t["now"] += 10  # heartbeat 도래 → run_state_changed 재emit
    counts = c.cycle()
    assert counts["emitted"] == 2
    last = http.batches[-1]
    assert sorted(e["type"] for e in last) == ["run_state_changed", "run_state_changed"]


def test_cycle_host_status_follows_sessions(tmp_path):
    """세션 상태 변화가 호스트 doing/status 시그니처를 바꿔 emit을 유발한다."""
    state = {"snap": _snap("s1", status="rest")}

    def scan(root, now, *, max_sessions=50):
        return [state["snap"]]

    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    t["now"] += 1
    state["snap"] = _snap("s1", status="working", doing="busy")
    c.cycle()
    host_events = [
        e
        for e in _all_events(http)
        if e["session_id"].startswith("host:") and e["type"] == "run_state_changed"
    ]
    assert host_events[-1]["payload"]["status"] == "running"


def test_cycle_session_ended(tmp_path):
    state = {"alive": True}

    def scan(root, now, *, max_sessions=50):
        return [_snap("s1")] if state["alive"] else []

    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    state["alive"] = False
    t["now"] += 5
    counts = c.cycle()
    assert counts["ended"] == 1
    ended = [e for e in _all_events(http) if e["type"] == "session_ended"]
    assert ended and ended[0]["session_id"] == "s1"
    # ended 이벤트도 원래 도구 identity를 유지한다
    assert ended[0]["payload"]["client_name"] == "claude-unknown"


def test_cycle_no_usage_reported(tmp_path):
    """토큰이 있어도 strip되므로 usage_reported는 절대 emit되지 않는다."""

    def scan(root, now, *, max_sessions=50):
        return [
            _snap(
                "s1",
                tokens_in=10,
                tokens_out=5,
                requests=1,
                tool_calls=2,
            )
        ]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    assert all(e["type"] != "usage_reported" for e in _all_events(http))


def test_cycle_post_failure_rolls_back(tmp_path):
    http = _FakeHTTP(fail=True)
    src = _src("claude", lambda r, n, *, max_sessions=50: [_snap("s1")])
    c, _ = _collector(tmp_path, http, sources=[src])
    c.cycle()
    assert http.batches == []
    assert c.state.sessions["claude:s1"].seq == 0
    http.fail = False
    c.cycle()
    ids = [e["id"] for e in _all_events(http)]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("local-") for i in ids)


def test_cycle_redaction_in_payload(tmp_path):
    """제목/doing에 섞인 비밀값은 _clip 마스킹으로 payload에 새지 않는다."""
    secret_title = "fix bug with api_key=sk-abcdefghijklmnop and token=ghp_abcdefghijklmnop"

    def scan(root, now, *, max_sessions=50):
        return [_snap("s1", title=secret_title, doing="using sk-zzz999999999999")]

    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    blob = json.dumps(_all_events(http), ensure_ascii=False)
    assert "sk-abcdefghijklmnop" not in blob
    assert "ghp_abcdefghijklmnop" not in blob
    assert "sk-zzz999999999999" not in blob
    assert "***" in blob


def test_chunked_http_splits_merges_and_fails_closed(tmp_path):
    """서버 배치 상한 초과 방지 — 큰 배치를 chunk_size로 분할하고,
    중간 청크 실패 시 None을 반환해 엔진 전체 롤백에 맡긴다."""
    inner = _FakeHTTP()
    http = lac._ChunkedHTTP(inner, chunk_size=2)
    events = [{"id": f"e{i}"} for i in range(5)]
    resp = http.post_batch(events)
    assert [len(b) for b in inner.batches] == [2, 2, 1]
    assert resp is not None and len(resp["results"]) == 5

    inner2 = _FakeHTTP(fail=True)
    http2 = lac._ChunkedHTTP(inner2, chunk_size=2)
    assert http2.post_batch(events) is None

    # 상한 이하 배치는 래핑 없이 그대로 통과
    inner3 = _FakeHTTP()
    http3 = lac._ChunkedHTTP(inner3, chunk_size=100)
    http3.post_batch(events[:2])
    assert inner3.batches == [events[:2]]


def test_cycle_heartbeat_posts(tmp_path):
    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, heartbeat_seconds=5.0)
    c.maybe_heartbeat()
    assert http.heartbeats == 1
    # 주기 미만 — 재호출해도 안 보냄
    t["now"] += 1
    c.maybe_heartbeat()
    assert http.heartbeats == 1
    t["now"] += 10
    c.maybe_heartbeat()
    assert http.heartbeats == 2


def test_cycle_host_only_when_all_sources_empty(tmp_path):
    """소스가 전부 비어도 호스트 세션 하나는 emit된다 — 머신 생존 신호."""
    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http)
    counts = c.cycle()
    assert counts["sessions"] == 1
    events = _all_events(http)
    assert all(e["session_id"].startswith("host:") for e in events)
    assert "session_started" in [e["type"] for e in events]


def test_state_roundtrip_preserves_internal_keys(tmp_path):
    http = _FakeHTTP()
    src = _src("claude", lambda r, n, *, max_sessions=50: [_snap("s1")])
    state_path = tmp_path / "state.json"
    c, _ = _collector(tmp_path, http, sources=[src])
    c.cycle()
    # 재기동 — state에서 internal key(claude:s1)가 복원된다
    c2 = LocalAgentCollector(
        base_url="http://localhost:9",
        token="tok",
        data_dir=tmp_path,
        state_path=state_path,
        sources=[src],
        process_scanner=lambda: {"claude"},
        hostname="testhost",
        http=_FakeHTTP(),
        clock=lambda: NOW + 1,
    )
    assert "claude:s1" in c2.state.sessions
    assert "local:host:testhost" in c2.state.sessions


def test_main_requires_env(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    assert lac.main() == 2


# ---------------------------------------------------------------------------
# 프로세스 상세 지표 — 파싱 헬퍼 + /proc 스캔 + ps 스캔 + env 해제
# ---------------------------------------------------------------------------


def test_parse_proc_stat_comm_with_parens():
    # comm 필드에 공백·괄호가 있어도 마지막 ')' 이후만 파싱한다.
    rest = ["S"] + ["0"] * 10 + ["2000", "500"] + ["0"] * 6 + ["50000"] + ["0"] * 10
    text = "1234 (weird (name)) " + " ".join(rest)
    assert _parse_proc_stat(text) == (2000, 500, 50000)
    assert _parse_proc_stat("garbage") is None
    assert _parse_proc_stat("1 (x) S") is None


def test_parse_status_rss_kb():
    text = "Name:\tclaude\nVmRSS:\t  204800 kB\nVmSize:\t 999 kB\n"
    assert _parse_status_rss_kb(text) == 204800
    assert _parse_status_rss_kb("Name:\tx\n") is None


def test_parse_ps_etime():
    assert _parse_ps_etime("05:23") == 5 * 60 + 23
    assert _parse_ps_etime("01:02:03") == 3723.0
    assert _parse_ps_etime("2-03:04:05") == 2 * 86400 + 3 * 3600 + 4 * 60 + 5
    assert _parse_ps_etime("bogus") is None
    assert _parse_ps_etime("") is None


def test_parse_ps_detail_line():
    row = _parse_ps_detail_line("  123  4.5  0.3 204800 01:02:03 /opt/bin/Claude")
    assert row == (123, 4.5, 0.3, 204800, 3723.0, "/opt/bin/Claude")
    # comm에 공백이 있어도 마지막 컬럼 전체를 취한다
    row2 = _parse_ps_detail_line("7 1.0 2.0 1024 00:10 My Agent")
    assert row2 is not None and row2[5] == "My Agent"
    assert _parse_ps_detail_line("not enough fields") is None
    assert _parse_ps_detail_line("x y z w v comm") is None


def test_proc_cwd_basename_only(tmp_path):
    """cwd 심링크에서 basename만 취한다 — 전체 경로는 절대 반환하지 않는다."""
    proc_dir = tmp_path / "4242"
    proc_dir.mkdir()
    os.symlink("/Users/someone/secret-project-dir", proc_dir / "cwd")
    assert _proc_cwd_basename(proc_dir) == "secret-project-dir"
    assert "/" not in _proc_cwd_basename(proc_dir)
    # 심링크 없음/끊어진 링크 → ""
    empty = tmp_path / "9999"
    empty.mkdir()
    assert _proc_cwd_basename(empty) == ""


def _fake_proc_root(tmp_path):
    """comm/stat/status/cwd/uptime/meminfo를 갖춘 가짜 /proc."""
    root = tmp_path / "proc"
    root.mkdir()
    (root / "uptime").write_text("1000.00 0.00\n", encoding="utf-8")
    (root / "meminfo").write_text("MemTotal:    1048576 kB\n", encoding="utf-8")
    pid_dir = root / "1234"
    pid_dir.mkdir()
    (pid_dir / "comm").write_text("claude\n", encoding="utf-8")
    rest = ["S"] + ["0"] * 10 + ["25000", "0"] + ["0"] * 6 + ["50000"] + ["0"] * 10
    (pid_dir / "stat").write_text("1234 (claude) " + " ".join(rest), encoding="utf-8")
    (pid_dir / "status").write_text("Name:\tclaude\nVmRSS:\t 204800 kB\n", encoding="utf-8")
    # 비대상 프로세스 — 필터링 확인용
    other = root / "77"
    other.mkdir()
    (other / "comm").write_text("vim\n", encoding="utf-8")
    return root, pid_dir


def test_scan_agent_process_details_proc(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_PROCESS_METRICS", raising=False)
    monkeypatch.delenv("AGENTCENTER_LOCAL_COLLECT_CWD", raising=False)
    root, pid_dir = _fake_proc_root(tmp_path)
    os.symlink("/work/myproj", pid_dir / "cwd")
    infos = scan_agent_process_details(proc_root=root)
    assert len(infos) == 1
    info = infos[0]
    assert info.name == "claude" and info.pid == 1234
    # uptime=1000, starttime=50000/hz(100)=500s 경과, jiffies 25000=250cpu-s
    # → 250/500 = cpu 50%
    assert info.cpu_pct == 50.0
    assert info.etime_seconds == 500.0
    assert info.rss_mb == 200.0
    assert info.mem_pct is not None and info.mem_pct > 19.0
    assert info.cwd_base == "myproj"


def test_scan_agent_process_details_metrics_and_cwd_off(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_METRICS", "off")
    monkeypatch.setenv("AGENTCENTER_LOCAL_COLLECT_CWD", "off")
    root, pid_dir = _fake_proc_root(tmp_path)
    os.symlink("/work/myproj", pid_dir / "cwd")
    (infos,) = scan_agent_process_details(proc_root=root)
    assert infos.name == "claude"
    assert infos.cpu_pct is None and infos.rss_mb is None and infos.etime_seconds is None
    assert infos.cwd_base == ""


def test_scan_agent_process_details_missing_files_best_effort(tmp_path, monkeypatch):
    """stat/status가 없어도 이름은 수집되고 지표는 None — 예외 없음."""
    monkeypatch.delenv("AGENTCENTER_LOCAL_PROCESS_METRICS", raising=False)
    root = tmp_path / "proc"
    root.mkdir()
    (root / "uptime").write_text("100.0 0.0\n", encoding="utf-8")
    pid_dir = root / "5"
    pid_dir.mkdir()
    (pid_dir / "comm").write_text("codex", encoding="utf-8")
    (infos,) = scan_agent_process_details(proc_root=root)
    assert infos.name == "codex" and infos.cpu_pct is None and infos.cwd_base == ""


def test_scan_agent_process_details_ps_metrics_off(tmp_path, monkeypatch):
    """비Linux + metrics off → comm 전용 스캔 경로."""
    monkeypatch.setattr(lac, "_ps_comm_names", lambda: {"claude", "vim"})
    infos = lac._ps_process_details(frozenset({"claude", "codex"}), metrics=False)
    assert [i.name for i in infos] == ["claude"]


def test_scan_agent_process_details_ps_metrics_on(tmp_path, monkeypatch):
    """비Linux + metrics on → ps 확장 컬럼 파싱."""
    monkeypatch.setattr(lac.shutil, "which", lambda name: "/bin/ps")
    stdout = (
        "  11  3.5  1.2 102400 02:03:04 /usr/local/bin/claude\n"
        "  22  0.1  0.5 51200 00:30 /bin/vim\n"
    )
    monkeypatch.setattr(
        lac.subprocess,
        "run",
        lambda *a, **k: type("P", (), {"returncode": 0, "stdout": stdout})(),
    )
    infos = lac._ps_process_details(frozenset({"claude"}), metrics=True)
    assert len(infos) == 1
    info = infos[0]
    assert info.name == "claude" and info.pid == 11
    assert info.cpu_pct == 3.5 and info.mem_pct == 1.2
    assert info.rss_mb == 100.0
    assert info.etime_seconds == 2 * 3600 + 3 * 60 + 4


def test_format_process_summary_and_projects():
    infos = [
        AgentProcessInfo(name="claude", pid=1, cpu_pct=6.0, rss_mb=170.0, cwd_base="alpha"),
        AgentProcessInfo(name="claude", pid=2, cpu_pct=6.0, rss_mb=170.0, cwd_base="beta"),
        AgentProcessInfo(name="codex", pid=3, cwd_base="alpha"),
        AgentProcessInfo(name="gemini", pid=4, cwd_base=""),
    ]
    summary = lac._format_process_summary(infos)
    assert "claude×2(cpu 12% mem 340MB)" in summary
    assert "codex×1" in summary and "gemini×1" in summary
    assert "codex×1(" not in summary  # 지표 없으면 괄호 없음
    projects = lac._project_basenames(infos)
    assert projects == ["alpha", "beta"]  # 중복 제거·빈 값 제외


def test_host_doing_includes_metrics_and_projects(tmp_path):
    http = _FakeHTTP()
    infos = [
        AgentProcessInfo(name="claude", pid=1, cpu_pct=10.0, rss_mb=200.0, cwd_base="proj-a"),
    ]
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        sources=[_src("claude")],
        process_scanner=lambda: infos,
        hostname="h",
        http=http,
    )
    host = c._scan_sessions(NOW)[-1]
    assert "claude×1(cpu 10% mem 200MB)" in host.doing
    assert "projects proj-a" in host.doing


# ---------------------------------------------------------------------------
# 장기 실행 추적 — _LocalRunTracker + collector 통합
# ---------------------------------------------------------------------------


def test_longrun_threshold_env(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", raising=False)
    assert lac._longrun_threshold_seconds() == 4 * 3600
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "8")
    assert lac._longrun_threshold_seconds() == 8 * 3600
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "off")
    assert lac._longrun_threshold_seconds() == 0
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "0")
    assert lac._longrun_threshold_seconds() == 0
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "bogus")
    assert lac._longrun_threshold_seconds() == 4 * 3600


def test_local_run_tracker_marks_suffix_and_cleans(tmp_path):
    tracker = _LocalRunTracker(tmp_path / "state_local.json", threshold_seconds=100.0)
    states = [_snap("claude:s1", status="working", doing="busy")]
    assert tracker.apply(states, 1000.0) == 0  # 첫 관측 — 마크만 기록
    assert tracker.apply(states, 1050.0) == 0  # 임계 미만
    assert "⚠" not in states[0].doing
    # 동일 스냅샷 재사용 시에도 접미사가 중복되지 않는다(멱등)
    assert tracker.apply(states, 1200.0) == 1
    assert states[0].doing.endswith("⚠1h+")
    assert states[0].doing.count("⚠") == 1
    assert tracker.apply(states, 1300.0) == 1
    assert states[0].doing.count("⚠") == 1
    # rest로 돌아가면 마크 제거 + doing은 다음 스캔에서 원래 값으로 복원
    states[0].status = "rest"
    states[0].doing = "busy"
    assert tracker.apply(states, 1400.0) == 0
    data = json.loads((tmp_path / "state_local.json").read_text(encoding="utf-8"))
    assert data["marks"] == {}


def test_local_run_tracker_persistence_and_stale(tmp_path):
    path = tmp_path / "state_local.json"
    t1 = _LocalRunTracker(path, threshold_seconds=100.0)
    states = [_snap("claude:s1", status="working")]
    # 실제 시각대 NOW 사용 — 30일 stale 필터가 과거 타임스탬프를 폐기한다
    t1.apply(states, NOW)
    # 재시작 — 새 인스턴스가 마크를 복원한다
    t2 = _LocalRunTracker(path, threshold_seconds=100.0)
    assert t2.apply(states, NOW + 200) == 1  # 200s 경과 — 첫 관측 시각 유지
    # 스캔 목록에서 사라진 세션의 마크는 stale로 제거
    t2.apply([], NOW + 300)
    assert t2._marks == {}


def test_cycle_long_running_suffix(tmp_path, monkeypatch):
    """임계 초과 세션 doing에 ⚠Nh+가 붙고 호스트 doing에 개수가 보인다."""
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "0.001")  # 3.6초

    def scan(root, now, *, max_sessions=50):
        # 매 스캔 새 스냅샷 — 실제 스캐너와 동일하게 doing 원문을 돌려준다
        return [_snap("s1", status="working", doing="editing")]

    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    t["now"] += 10  # 임계(3.6s) 초과
    c.cycle()
    rsc = [
        e for e in _all_events(http) if e["session_id"] == "s1" and e["type"] == "run_state_changed"
    ]
    assert rsc[-1]["payload"]["doing"].endswith("⚠1h+")
    host = [
        e
        for e in _all_events(http)
        if e["session_id"].startswith("host:") and e["type"] == "run_state_changed"
    ]
    assert "long-run" in host[-1]["payload"]["doing"]
    # 상태 파일이 남는다 — 재기동 후에도 추적이 유지된다
    assert (tmp_path / "state_local.json").exists()


def test_cycle_long_running_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_LOCAL_LONG_RUNNING_HOURS", "off")
    src = _src("claude", lambda r, n, *, max_sessions=50: [_snap("s1", status="working")])
    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[src])
    c.cycle()
    t["now"] += 100 * 3600
    c.cycle()
    assert all("⚠" not in (e["payload"].get("doing") or "") for e in _all_events(http))
    assert c._run_tracker is None
    assert not (tmp_path / "state_local.json").exists()


# ---------------------------------------------------------------------------


def test_host_label_sanitized(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_HOST_LABEL", raising=False)
    assert lac._host_label() == ""
    monkeypatch.setenv("AGENTCENTER_LOCAL_HOST_LABEL", "sec-macstudio (Mac Studio)")
    label = lac._host_label()
    assert label == "sec-macstudio-Mac-Studio"
    assert " " not in label and "(" not in label
    # 길이 상한
    monkeypatch.setenv("AGENTCENTER_LOCAL_HOST_LABEL", "a" * 200)
    assert len(lac._host_label()) == 64
    # 전부 무효 문자 → 빈 라벨(미설정과 동일 취급)
    monkeypatch.setenv("AGENTCENTER_LOCAL_HOST_LABEL", "!!! ()")
    assert lac._host_label() == ""


def test_host_label_in_host_title(tmp_path):
    """라벨이 있으면 호스트 세션 제목이 'hostname (label)' 형태가 된다.
    세션키는 hostname만 유지해 라벨 변경이 재생성을 유발하지 않는다."""
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state-label.json",
        sources=[_src("claude")],
        process_scanner=lambda: set(),
        hostname="testhost",
        host_label="Mac Studio",
        http=_FakeHTTP(),
    )
    host = c._scan_sessions(NOW)[-1]
    assert host.session_key == "local:host:testhost"
    assert host.title == "testhost (Mac Studio)"


def test_host_label_unset_title_unchanged(tmp_path):
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state-nolabel.json",
        sources=[_src("claude")],
        process_scanner=lambda: set(),
        hostname="testhost",
        host_label="",
        http=_FakeHTTP(),
    )
    assert c._scan_sessions(NOW)[-1].title == "testhost"


# ---------------------------------------------------------------------------
# 실패 알림 — _FailureNotifier 임계/streak 리셋, _FailureTrackingHTTP 기록
# ---------------------------------------------------------------------------


def test_failure_notifier_threshold_and_streak_reset():
    calls: list[str] = []
    n = lac._FailureNotifier(threshold=3, notify_fn=calls.append)
    n.record(False, reason="events/batch POST failed")
    n.record(False, reason="events/batch POST failed")
    assert calls == []
    n.record(False, reason="events/batch POST failed")
    assert len(calls) == 1
    assert "events/batch POST failed" in calls[0]
    assert "consecutive failures" in calls[0]
    # 같은 streak 지속 — 추가 알림 없음
    n.record(False, reason="events/batch POST failed")
    assert len(calls) == 1
    # 성공 → 리셋, 다음 streak은 다시 1회 알림
    n.record(True)
    assert n.consecutive == 0
    for _ in range(3):
        n.record(False)
    assert len(calls) == 2


def test_failure_notifier_env_threshold(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_NOTIFY_AFTER", raising=False)
    assert lac._notify_after() == 5
    monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY_AFTER", "2")
    assert lac._notify_after() == 2
    monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY_AFTER", "0")
    assert lac._notify_after() == 1  # 0 이하도 최소 1
    monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY_AFTER", "bogus")
    assert lac._notify_after() == 5


def test_notify_enabled_env(monkeypatch):
    monkeypatch.delenv("AGENTCENTER_LOCAL_NOTIFY", raising=False)
    assert lac._notify_enabled() is True
    for v in ("off", "OFF", "0", "false", "no"):
        monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY", v)
        assert lac._notify_enabled() is False
    monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY", "on")
    assert lac._notify_enabled() is True


def test_os_notify_disabled_is_noop(monkeypatch):
    """AGENTCENTER_LOCAL_NOTIFY=off면 osascript/경고 모두 발생하지 않는다."""
    monkeypatch.setenv("AGENTCENTER_LOCAL_NOTIFY", "off")

    # subprocess.run이 호출되면 실패하도록 감시 — 호출 자체가 없어야 한다
    def boom(*a, **kw):
        raise AssertionError("subprocess must not run when notify=off")

    monkeypatch.setattr(lac.subprocess, "run", boom)
    lac._os_notify("test message")  # 예외 없이 반환


def test_failure_tracking_http_records(tmp_path):
    inner = _FakeHTTP(fail=True)
    calls: list[str] = []
    notifier = lac._FailureNotifier(threshold=1, notify_fn=calls.append)
    http = lac._FailureTrackingHTTP(inner, notifier)
    assert http.post_batch([{"id": "e1"}]) is None
    assert len(calls) == 1
    inner.fail = False
    resp = http.post_batch([{"id": "e2"}])
    assert resp is not None
    assert notifier.consecutive == 0
    # heartbeat 실패도 같은 카운터를 공유한다
    inner2 = _FakeHTTP()
    inner2.post_heartbeat = lambda: False
    notifier2 = lac._FailureNotifier(threshold=1, notify_fn=calls.append)
    http2 = lac._FailureTrackingHTTP(inner2, notifier2)
    assert http2.post_heartbeat() is False
    assert notifier2.consecutive == 1
    assert "heartbeats POST failed" in calls[-1]


# ---------------------------------------------------------------------------
# 로그 로테이션 — 크기 판단 + rename 회전
# ---------------------------------------------------------------------------


def test_log_needs_rotation(tmp_path):
    log = tmp_path / "collector.log"
    assert lac._log_needs_rotation(log, 100) is False  # 없는 파일
    log.write_bytes(b"x" * 50)
    assert lac._log_needs_rotation(log, 100) is False
    log.write_bytes(b"x" * 101)
    assert lac._log_needs_rotation(log, 100) is True


def test_rotate_collector_log(tmp_path):
    log = tmp_path / "collector.log"
    log.write_bytes(b"x" * 200)
    assert lac._rotate_collector_log(log, max_bytes=100) is True
    assert (tmp_path / "collector.log.1").read_bytes() == b"x" * 200
    assert log.exists() and log.stat().st_size == 0
    # 상한 이하/부재는 회전하지 않는다
    assert lac._rotate_collector_log(log, max_bytes=100) is False
    assert lac._rotate_collector_log(tmp_path / "nope.log", max_bytes=1) is False


def test_collector_log_path_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTCENTER_LOCAL_LOG_PATH", str(tmp_path / "custom.log"))
    assert lac._collector_log_path() == tmp_path / "custom.log"
    monkeypatch.delenv("AGENTCENTER_LOCAL_LOG_PATH")
    monkeypatch.setenv("AGENTCENTER_LOCAL_STATE_PATH", str(tmp_path / "sub" / "state.json"))
    assert lac._collector_log_path() == tmp_path / "sub" / "collector.log"


# ---------------------------------------------------------------------------
# --status — env 없이 동작, 토큰 미노출, 락/emit 없음
# ---------------------------------------------------------------------------


def _isolate_status_env(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTCENTER_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCENTER_CONNECTOR_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCENTER_LOCAL_AGENT_ENV", raising=False)
    monkeypatch.delenv("AGENTCENTER_LOCAL_HOST_LABEL", raising=False)
    monkeypatch.delenv("AGENTCENTER_LOCAL_LOG_PATH", raising=False)
    monkeypatch.setenv("AGENTCENTER_LOCAL_SOURCES", "claude")
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "claude-empty"))
    (tmp_path / "claude-empty").mkdir()
    monkeypatch.setenv("AGENTCENTER_LOCAL_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("AGENTCENTER_LOCAL_PROCESS_NAMES", "none")


def test_print_status_no_env(monkeypatch, tmp_path, capsys):
    _isolate_status_env(monkeypatch, tmp_path)
    assert lac._print_status() == 0
    out = capsys.readouterr().out
    assert "host session key: local:host:" in out
    assert "claude:" in out and "sessions: 0" in out
    assert "base_url: (unset)" in out
    assert "token: (unset)" in out
    assert f"state: {tmp_path / 'state.json'}" in out
    assert "agent processes: (none detected)" in out


def test_print_status_never_leaks_token_or_url_credentials(monkeypatch, tmp_path, capsys):
    _isolate_status_env(monkeypatch, tmp_path)
    monkeypatch.setenv(
        "AGENTCENTER_BASE_URL", "https://user:secretpass@db.example.com:8443/api?x=1"
    )
    monkeypatch.setenv("AGENTCENTER_CONNECTOR_TOKEN", "tok-super-secret")
    monkeypatch.setenv("AGENTCENTER_LOCAL_HOST_LABEL", "Mac Studio (main)")
    assert lac._print_status() == 0
    out = capsys.readouterr().out
    assert "db.example.com" in out
    assert "user:secretpass" not in out
    assert "tok-super-secret" not in out
    assert "token: (set)" in out
    # 라벨은 sanitize돼 host 라인에 붙는다
    assert "Mac-Studio-main" in out


def test_main_status_flag_exits_without_env(monkeypatch, tmp_path, capsys):
    """--status는 BASE_URL/TOKEN 없이 0으로 종료하고 락도 잡지 않는다."""
    _isolate_status_env(monkeypatch, tmp_path)
    monkeypatch.setattr(lac.sys, "argv", ["local_agent_collector.py", "--status"])

    # 락 획득이 호출되면 실패하도록 감시 — --status는 state도 emit도 안 한다
    def no_lock(*a, **kw):
        raise AssertionError("instance lock must not be acquired for --status")

    monkeypatch.setattr(lac, "acquire_instance_lock", no_lock)
    assert lac.main() == 0
    assert "host session key:" in capsys.readouterr().out


# 세션 활동 신호 — event_at 전진 비교 (콘텐츠 미열람)
# ---------------------------------------------------------------------------


def test_activity_counts_sessions_with_advanced_event_at(tmp_path):
    """첫 스캔은 기준선, 두 번째 스캔에서 event_at이 전진한 세션만 active."""
    state = {"snap": _snap("s1", event_at="2024-01-01T00:00:00.000Z")}

    def scan(root, now, *, max_sessions=50):
        return [state["snap"]]

    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[_src("claude", scan)])
    c.cycle()
    # 첫 관측 — active 없음
    host = next(
        e
        for e in _all_events(http)
        if e["session_id"].startswith("host:") and e["type"] == "run_state_changed"
    )
    assert "active" not in host["payload"]["doing"]

    # event_at 전진 → 다음 스캔에서 active claude×1
    state["snap"] = _snap("s1", event_at="2024-01-01T00:00:30.000Z")
    t["now"] += 31
    c.cycle()
    host_events = [
        e
        for e in _all_events(http)
        if e["session_id"].startswith("host:") and e["type"] == "run_state_changed"
    ]
    assert "active claude×1" in host_events[-1]["payload"]["doing"]


def test_activity_off_via_flag(tmp_path):
    state = {"snap": _snap("s1", event_at="2024-01-01T00:00:00.000Z")}

    def scan(root, now, *, max_sessions=50):
        return [state["snap"]]

    http = _FakeHTTP()
    c, t = _collector(tmp_path, http, sources=[_src("claude", scan)], activity_enabled=False)
    c.cycle()
    state["snap"] = _snap("s1", event_at="2024-01-01T00:00:30.000Z")
    t["now"] += 31
    c.cycle()
    for e in _all_events(http):
        assert "active" not in e["payload"].get("doing", "")


# ---------------------------------------------------------------------------
# host_metric emit — custom:host_metric, 주기 게이트, seq 롤백
# ---------------------------------------------------------------------------


def test_cycle_emits_host_metric(tmp_path):
    http = _FakeHTTP()
    c, t = _collector(
        tmp_path,
        http,
        health_seconds=300.0,
        health_probe=lambda: {"load1": 0.5, "cpu_count": 8, "mem_used_pct": 42.0},
    )
    c.cycle()
    metrics_events = [e for e in _all_events(http) if e["type"] == "custom:host_metric"]
    assert len(metrics_events) == 1
    ev = metrics_events[0]
    assert ev["session_id"].startswith("host:")
    assert ev["payload"]["client_name"] == "local-agent"
    assert ev["payload"]["metrics"]["cpu_count"] == 8
    assert ev["payload"]["metrics"]["mem_used_pct"] == 42.0

    # 주기 미만 — 재emit 없음
    t["now"] += 100
    c.cycle()
    assert len([e for e in _all_events(http) if e["type"] == "custom:host_metric"]) == 1
    # 주기 경과 — 재emit
    t["now"] += 250
    c.cycle()
    assert len([e for e in _all_events(http) if e["type"] == "custom:host_metric"]) == 2


def test_host_metric_disabled_when_seconds_zero(tmp_path):
    http = _FakeHTTP()
    c, _ = _collector(
        tmp_path,
        http,
        health_seconds=0.0,
        health_probe=lambda: {"load1": 1.0},
    )
    c.cycle()
    assert not [e for e in _all_events(http) if e["type"] == "custom:host_metric"]


def test_host_metric_empty_metrics_skipped(tmp_path):
    http = _FakeHTTP()
    c, _ = _collector(tmp_path, http, health_seconds=300.0, health_probe=lambda: {})
    c.cycle()
    assert not [e for e in _all_events(http) if e["type"] == "custom:host_metric"]


def test_host_metric_post_failure_rolls_back_seq(tmp_path):
    http = _FakeHTTP(fail=True)
    c, t = _collector(
        tmp_path,
        http,
        health_seconds=300.0,
        health_probe=lambda: {"load1": 1.0},
    )
    c.cycle()
    host_key = "local:host:testhost"
    # 호스트 세션 seq는 health emit 실패로 롤백 — session_started/run_state_changed
    # 배치도 실패했으므로 seq는 0이다.
    assert c.state.sessions[host_key].seq == 0
    http.fail = False
    # 실패해도 emit 주기는 진행된다 — 다음 주기까지 기다린다.
    t["now"] += 301
    c.cycle()
    # 복구 후 동일 seq로 재emit — 이벤트 id도 동일해 duplicate 안전
    types = [e["type"] for e in _all_events(http)]
    assert "custom:host_metric" in types


def test_collect_host_health_smoke():
    """실제 호스트에서 best-effort 수집 — 최소 disk 지표는 항상 있다."""
    metrics = lac.collect_host_health()
    assert isinstance(metrics, dict)
    # 최소 하나의 지표 그룹은 수집되어야 한다(완전 실패 환경 제외).
    assert any(k in metrics for k in ("load1", "mem_used_pct", "disk_used_pct"))
    assert all(isinstance(v, (int, float)) for v in metrics.values())


# ---------------------------------------------------------------------------
# Skill 설치 실행기 opt-in 게이트 (QA Q-1, 2026-12-10)
# ---------------------------------------------------------------------------

_INSTALL_LOGGER = "agentcenter.local-agent_collector"


def _install_collector(tmp_path):
    return LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        sources=[],
        process_scanner=lambda: set(),
        hostname="testhost",
        http=_FakeHTTP(),
    )


def _install_env(monkeypatch, tmp_path, *, seconds, source):
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENTCENTER_SKILL_DIRS", f"main={skills}")
    if seconds is None:
        monkeypatch.delenv("AGENTCENTER_SKILL_INSTALL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("AGENTCENTER_SKILL_INSTALL_SECONDS", seconds)
    if source is None:
        monkeypatch.delenv("AGENTCENTER_SKILL_INSTALL_SOURCE", raising=False)
    else:
        monkeypatch.setenv("AGENTCENTER_SKILL_INSTALL_SOURCE", source)


@pytest.mark.parametrize(
    ("seconds", "source"),
    [(None, None), (None, "main"), ("0", "main")],
)
def test_skill_install_runner_off_by_default_without_warning(
    tmp_path, monkeypatch, caplog, seconds, source
):
    _install_env(monkeypatch, tmp_path, seconds=seconds, source=source)
    with caplog.at_level("WARNING", logger=_INSTALL_LOGGER):
        c = _install_collector(tmp_path)
    assert c._skill_install_runner is None
    assert not [r for r in caplog.records if "skill install executor disabled" in r.getMessage()]


@pytest.mark.parametrize("source", [None, "", "unknown"])
def test_skill_install_runner_refused_without_configured_source(
    tmp_path, monkeypatch, caplog, source
):
    _install_env(monkeypatch, tmp_path, seconds="30", source=source)
    with caplog.at_level("WARNING", logger=_INSTALL_LOGGER):
        c = _install_collector(tmp_path)
    assert c._skill_install_runner is None
    assert [r for r in caplog.records if "skill install executor disabled" in r.getMessage()]


def test_skill_install_runner_enabled_only_with_interval_and_known_source(
    tmp_path, monkeypatch
):
    from connector.skill_install_commands import SkillInstallCommandRunner

    _install_env(monkeypatch, tmp_path, seconds="30", source="main")
    c = _install_collector(tmp_path)
    assert isinstance(c._skill_install_runner, SkillInstallCommandRunner)
    assert c._skill_install_interval == 30.0


def test_skill_ops_are_polled_between_cycles(tmp_path, monkeypatch):
    """A delete queued on the server is claimed within seconds, not once per poll_seconds."""
    monkeypatch.delenv("AGENTCENTER_SKILL_OPS_SECONDS", raising=False)
    c = LocalAgentCollector(
        base_url="http://localhost:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        sources=[],
        process_scanner=lambda: set(),
        hostname="testhost",
        http=_FakeHTTP(),
    )
    assert c._skill_ops_interval == 5.0  # default
    polled = []
    c._skill_ops_runner.poll_once = lambda: polled.append(1) or {"done": 0, "failed": 0}
    now = {"t": 1000.0}
    c._clock = lambda: now["t"]
    c.idle_tick()
    for _ in range(50):  # the runner thread is started by the first due tick
        if polled:
            break
        time.sleep(0.02)
    assert polled == [1]
    c.idle_tick()  # not due again yet (interval 5s)
    time.sleep(0.1)
    assert polled == [1]
