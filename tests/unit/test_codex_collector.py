"""codex_collector 단위 테스트 — scan_codex 픽스처(jsonl/catalog),
상태 매핑, delta 계산, ended 감지, seq 롤백, HTTP 목킹."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from connector.codex_collector import (
    CodexCollector,
    _codex_session_key,
    _codex_text,
    _codex_title_entry,
    _codex_tokens,
    _zstd_edges,
    scan_codex,
)
from connector.collector_common import ENDED_SECONDS, acquire_instance_lock

NOW = time.time()


@pytest.mark.parametrize(("paths", "complete", "expected"), [
    ([], True, "stopped"), ([], False, "unknown"),
    (["/home/u/.codex/packages/standalone/releases/v/bin/codex"], True, "running"),
    (["/home/u/.codex/packages/app-server-daemon/releases/v/bin/codex"], True, "stopped"),
    (["/home/u/.codex/packages/app-server-daemon/releases/v/bin/codex"], False, "unknown"),
    (["/home/u/node_modules/@openai/codex/vendor/linux/codex/codex"], True, "running"),
    ([None], True, "unknown"), (["/unknown/codex"], True, "unknown"),
])
def test_linux_codex_distinguishes_standalone_and_daemon(paths, complete, expected):
    from connector.process_snapshot import ProcessInfo
    from connector.scanners.codex import classify_codex_linux_processes

    rows = [ProcessInfo(index + 1, 0, "codex", path) for index, path in enumerate(paths)]
    assert classify_codex_linux_processes(rows, complete=complete) == {"codex": expected}
UUID = "01a21b74-f68a-7b92-9397-b8d9049829b2"


@pytest.mark.parametrize(
    ("processes", "expected"),
    [
        ([], {"codex": "stopped", "codex-desktop": "stopped"}),
        ([(1, 0, "pwsh.exe", "C:/pwsh.exe"), (2, 1, "codex.exe", "C:/cli/codex.exe")],
         {"codex": "running", "codex-desktop": "stopped"}),
        ([(1, 0, "ChatGPT.exe", "C:/Program Files/WindowsApps/OpenAI.Codex_1/app/ChatGPT.exe"),
          (2, 1, "codex.exe",
           "C:/Program Files/WindowsApps/OpenAI.Codex_1/app/resources/codex.exe")],
         {"codex": "stopped", "codex-desktop": "running"}),
        ([(1, 0, "Code.exe", "C:/Code.exe"),
          (2, 1, "codex.exe", "C:/extensions/openai.chatgpt-1/bin/codex.exe")],
         {"codex": "stopped", "codex-desktop": "stopped"}),
        ([(2, 99, "codex.exe", None)],
         {"codex": "unknown", "codex-desktop": "unknown"}),
        ([(2, 99, "codex.exe", "C:/cli/codex.exe")],
         {"codex": "unknown", "codex-desktop": "stopped"}),
        ([(1, 2, "node", "C:/node.exe"), (2, 1, "codex", "C:/cli/codex.exe")],
         {"codex": "unknown", "codex-desktop": "stopped"}),
        ([(1, 0, "ChatGPT.exe", "C:/OtherApp/ChatGPT.exe")],
         {"codex": "stopped", "codex-desktop": "stopped"}),
        ([(1, 0, "ChatGPT.exe", "C:/Program Files/WindowsApps/OpenAI.Codex_1/app/ChatGPT.exe"),
          (2, 0, "pwsh", "C:/pwsh.exe"), (3, 2, "codex.exe", "C:/cli/codex.exe")],
         {"codex": "running", "codex-desktop": "running"}),
    ],
)
def test_codex_runtime_classification(processes, expected):
    from connector.codex_collector import CodexProcess, classify_codex_processes

    assert classify_codex_processes(CodexProcess(*p) for p in processes) == expected


def test_codex_runtime_incomplete_scan_does_not_claim_stopped():
    from connector.codex_collector import classify_codex_processes

    assert set(classify_codex_processes([], complete=False).values()) == {"unknown"}


def test_codex_runtime_scan_failure_is_unknown(monkeypatch):
    import connector.scanners.codex as mod

    monkeypatch.setattr(mod.sys, "platform", "win32")

    def denied():
        raise OSError("access denied")

    monkeypatch.setattr(mod, "_windows_codex_processes", denied)
    assert set(mod.observe_codex_runtime().values()) == {"unknown"}


def test_codex_runtime_unsupported_platform_is_unknown(monkeypatch):
    import connector.scanners.codex as mod

    monkeypatch.setattr(mod.sys, "platform", "linux")
    assert set(mod.observe_codex_runtime().values()) == {"unknown"}


def test_instance_lock_rejects_second_collector(tmp_path):
    path = tmp_path / "state.json.lock"
    first = acquire_instance_lock(path, "codex")
    assert first is not None
    try:
        assert acquire_instance_lock(path, "codex") is None
    finally:
        first.close()


def _write_rollout(
    root: Path,
    entries: list,
    *,
    name: str | None = None,
    mtime: float | None = None,
) -> Path:
    day = root / "2026" / "11" / "27"
    day.mkdir(parents=True, exist_ok=True)
    fname = name or f"rollout-2026-11-27T14-22-59-{UUID}.jsonl"
    path = day / fname
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    ts = mtime if mtime is not None else NOW - 10
    os.utime(path, (ts, ts))
    return path


def _meta(cwd: str = "/repo/proj", model: str = "gpt-5",
          originator: str = "codex_exec") -> dict:
    return {
        "timestamp": "2026-11-27T05:22:59.877Z",
        "type": "session_meta",
        "payload": {"cwd": cwd, "model": model, "id": UUID,
                    "originator": originator, "source": "vscode"},
    }


def _msg(role: str, text: str) -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        },
    }


def _call(name: str, call_id: str = "call_1", ts: str = "2026-11-27T05:23:00.000Z") -> dict:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {"type": "function_call", "name": name, "call_id": call_id, "arguments": "{}"},
    }


def _output(
    call_id: str = "call_1",
    text: str = "ok",
    ts: str = "2026-11-27T05:23:01.500Z",
    **payload,
) -> dict:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {"type": "function_call_output", "call_id": call_id, "output": text, **payload},
    }


def _token_count(i: int, o: int, cached: int | None = None) -> dict:
    usage = {"input_tokens": i, "output_tokens": o}
    if cached is not None:
        usage["cached_input_tokens"] = cached
    return {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage},
        },
    }


def _task_complete() -> dict:
    return {"type": "event_msg", "payload": {"type": "task_complete"}}


def _thread_settings(model: str) -> dict:
    return {
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_settings": {"model": model},
        },
    }


def _turn_context(turn_id: str, effort: str | None = None) -> dict:
    payload = {"turn_id": turn_id, "model": "gpt-5"}
    if effort is not None:
        payload["effort"] = effort
    return {
        "timestamp": "2026-11-27T05:23:00.000Z",
        "type": "turn_context",
        "payload": payload,
    }


def _token_usage_record(
    turn_id: str, i: int, o: int, cached: int | None = None
) -> dict:
    """token_usage_record — 턴 누적(turn_token_usage) 원천."""
    ttu: dict = {"input_tokens": i, "output_tokens": o}
    if cached is not None:
        ttu["cached_input_tokens"] = cached
    return {
        "type": "token_usage_record",
        "payload": {"turn_id": turn_id, "turn_token_usage": ttu},
    }


def _task_complete_turn(turn_id: str, completed_at: float = 1764243780.0) -> dict:
    return {
        "type": "event_msg",
        "payload": {
            "type": "task_complete",
            "turn_id": turn_id,
            "completed_at": completed_at,
            "last_agent_message": "turn finished",
        },
    }


# ---------------------------------------------------------------------------
# scan_codex
# ---------------------------------------------------------------------------


def test_scan_basic(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "fix the flaky test"),
            _msg("assistant", "looking at it"),
            _token_count(100, 40),
            _token_count(130, 55),  # 누적값 — 마지막 것을 취한다
        ],
    )
    states = scan_codex(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == UUID  # 파일명에서 UUID 추출
    assert s.title == "fix the flaky test"
    assert s.status == "working"  # 마지막 신호 assistant → mtime 기반
    assert s.model == "gpt-5"
    assert s.project == "proj"
    assert s.doing == "looking at it"
    assert s.tokens_in == 130  # 누적 마지막 값
    assert s.tokens_out == 55
    assert s.requests == 2


def test_scan_requested_model_from_thread_settings(tmp_path):
    """thread_settings_applied.thread_settings.model이 requested_model이 된다.
    turn_context의 model(관측)과 구분되며 세션 중 변경 시 마지막 값을 취한다."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(model="gpt-6.2-sol"),  # 관측 모델
            _thread_settings("gpt-6.1-sol"),
            _thread_settings("gpt-6-luna"),  # /model 변경 — 마지막 값
            _msg("user", "hi"),
        ],
    )
    states = scan_codex(root, NOW)
    s = states[0]
    assert s.requested_model == "gpt-6-luna"
    assert s.model == "gpt-6.2-sol"


def test_scan_effort_takes_last_observed_turn_value(tmp_path):
    """turn_context.effort는 턴마다 기록되며 마지막으로 관측된 값을 취한다."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [_meta(), _turn_context("t1", "low"), _msg("user", "hi"), _turn_context("t2", "high")],
    )
    assert scan_codex(root, NOW)[0].effort == "high"


@pytest.mark.parametrize("raw", [None, "xhigh", "minimal", ""])
def test_scan_effort_unobserved_values_are_empty(tmp_path, raw):
    """관측하지 않은 값·누락은 추측해 매핑하지 않고 빈 값으로 둔다."""
    root = tmp_path / "sessions"
    _write_rollout(root, [_meta(), _turn_context("t1", raw), _msg("user", "hi")])
    assert scan_codex(root, NOW)[0].effort == ""


def test_scan_turns_completed_and_running(tmp_path):
    """turn_context+task_complete가 턴 run 스냅샷이 된다.
    완료 이벤트를 놓친 중간 running 턴은 배제하고 마지막 turn_context만
    running으로 남긴다."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _turn_context("turn-0"),  # 완료 이벤트 미관측 — 중간 running → 배제
            _turn_context("turn-1"),
            _task_complete_turn("turn-1"),
            _turn_context("turn-2"),  # 진행 중 — 마지막이므로 running 유지
            _msg("user", "next"),
        ],
    )
    states = scan_codex(root, NOW)
    s = states[0]
    by_id = {t.turn_id: t for t in s.turns}
    assert set(by_id) == {"turn-1", "turn-2"}
    assert by_id["turn-1"].status == "completed"
    assert by_id["turn-1"].doing == "turn finished"
    assert by_id["turn-2"].status == "running"


def test_scan_turn_tokens_from_usage_record(tmp_path):
    """token_usage_record.turn_token_usage(턴 내 누적)가 턴 스냅샷에 붙는다."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _turn_context("turn-1"),
            _token_usage_record("turn-1", 100, 10, 50),
            _token_usage_record("turn-1", 150, 15, 60),  # 누적 갱신 — 마지막 값
            _task_complete_turn("turn-1"),
        ],
    )
    s = scan_codex(root, NOW)[0]
    t = s.turns[0]
    assert t.tokens_in == 150
    assert t.tokens_out == 15
    assert t.tokens_cached == 60


def test_cycle_turn_usage_and_session_residual(tmp_path):
    """턴 토큰은 턴 run의 usage_reported로, 세션 run에는 잔여만 간다 —
    총량(세션 누적)과 이중 집계 없이 일치해야 한다."""
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_rollout(
        root,
        [
            _meta(),
            _turn_context("turn-1"),
            _token_usage_record("turn-1", 100, 10, 50),
            _task_complete_turn("turn-1"),
            _turn_context("turn-2"),
            _token_usage_record("turn-2", 50, 5, 20),
            _token_count(200, 20, 80),  # 세션 누적 — 턴 합계(150/15/70)보다 큼
            _msg("user", "next"),
        ],
    )
    counts = c.cycle()
    assert counts["usage"] == 3  # 세션 잔여 1 + 턴 2
    events = http.batches[0]
    usage_events = [e for e in events if e["type"] == "usage_reported"]
    by_run = {e["run_id"]: e["payload"]["usage"] for e in usage_events}
    assert by_run[UUID] == {
        "input_tokens": 50,  # 200 - (100+50)
        "output_tokens": 5,  # 20 - (10+5)
        "cached_tokens": 10,  # 80 - (50+20)
    }
    assert by_run["turn-1"] == {
        "input_tokens": 100,
        "output_tokens": 10,
        "cached_tokens": 50,
    }
    assert by_run["turn-2"] == {
        "input_tokens": 50,
        "output_tokens": 5,
        "cached_tokens": 20,
    }

    # 턴 토큰 증가 → 턴 run에 델타만. 세션 총량도 증가시켜 잔여 유지.
    _write_rollout(
        root,
        [
            _meta(),
            _turn_context("turn-1"),
            _token_usage_record("turn-1", 150, 15, 60),
            _task_complete_turn("turn-1"),
            _turn_context("turn-2"),
            _token_usage_record("turn-2", 50, 5, 20),
            _token_count(260, 25, 95),
            _msg("user", "next"),
        ],
    )
    t["now"] = NOW
    c.cycle()
    usage2 = [
        e for e in http.batches[-1] if e["type"] == "usage_reported"
    ]
    by_run2 = {e["run_id"]: e["payload"]["usage"] for e in usage2}
    # 턴1 델타 50/5/10, 세션 잔여 = 260-(150+50)=60 → 델타 10/3/5
    assert by_run2["turn-1"] == {
        "input_tokens": 50,
        "output_tokens": 5,
        "cached_tokens": 10,
    }
    assert by_run2[UUID]["input_tokens"] == 10
    assert "turn-2" not in by_run2  # 증가 없음 — emit 안 함


def test_scan_requested_model_empty_without_settings(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(root, [_meta(), _msg("user", "hi")])
    states = scan_codex(root, NOW)
    assert states[0].requested_model == ""


def test_scan_skips_agentcenter_probe_to_avoid_double_count(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [_meta(), _msg("user", "# AGENTS.md instructions"),
         _msg("user", "AgentCenter demo health check. Reply with OK."),
         _token_count(100, 5)],
    )
    assert scan_codex(root, NOW) == []


def test_scan_stale_skipped(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(root, [_meta()], mtime=NOW - 700)
    assert scan_codex(root, NOW) == []


def test_scan_missing_root(tmp_path):
    assert scan_codex(tmp_path / "nope", NOW) == []


def test_decision_pending_call(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "deploy?"),
            _call("ask_user_question"),
        ],
    )
    states = scan_codex(root, NOW)
    assert states[0].status == "decision"
    assert states[0].doing == "ask_user_question"


def test_call_output_clears_pending(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "deploy?"),
            _call("ask_user_question"),
            _output(),
            _msg("assistant", "done"),
        ],
    )
    states = scan_codex(root, NOW)
    # output으로 pending 해소 + 마지막 신호 assistant → working
    assert states[0].status == "working"


def test_nondecision_pending_call_is_not_decision(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "run ls"),
            _call("shell"),
        ],
    )
    states = scan_codex(root, NOW)
    # decision tool이 아닌 pending call → mtime 기반 상태
    assert states[0].status == "working"
    assert states[0].doing == "shell"


def test_task_complete_forces_rest(tmp_path):
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "hi"),
            _msg("assistant", "all done"),
            _task_complete(),
        ],
    )
    states = scan_codex(root, NOW)
    assert states[0].status == "rest"


def test_zst_garbage_degrades(tmp_path):
    root = tmp_path / "sessions"
    day = root / "2026" / "11" / "27"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-11-27T00-00-00-{UUID}.jsonl.zst"
    path.write_bytes(b"not a zstd stream")
    os.utime(path, (NOW - 10, NOW - 10))
    states = scan_codex(root, NOW)
    # zstd 실패/빈 결과여도 세션 자체는 mtime 기준으로 보고된다
    assert len(states) == 1
    assert states[0].session_key == UUID
    assert states[0].tokens_in is None


def test_session_key_uuid_extraction():
    assert _codex_session_key(f"rollout-x-{UUID}.jsonl") == UUID
    assert _codex_session_key("plain-name.jsonl") == "plain-name.jsonl"


def test_catalog_merge_and_recency_boost(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir(parents=True)
    # rollout 세션 — mtime 100초 전(rest)인데 catalog recency가 5초 전
    _write_rollout(root, [_meta(), _msg("user", "t")], mtime=NOW - 100)
    dbdir = tmp_path / "sqlite"
    dbdir.mkdir()
    db = dbdir / "codex.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT,"
        " cwd TEXT, source_kind TEXT, source_recency_at REAL, missing_candidate INTEGER)"
    )
    con.execute(
        "INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)",
        (UUID, "catalog title", "/repo/other", "vscode", NOW - 5),
    )
    # rollout과 무관한 신규 스레드
    con.execute(
        "INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)",
        ("thread-new", "new thread", "/repo/newproj", "chatgpt", NOW - 3),
    )
    # 오래된 스레드는 제외
    con.execute(
        "INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)",
        ("thread-old", "old", "/repo/old", "vscode", NOW - 700),
    )
    con.commit()
    con.close()

    states = scan_codex(root, NOW)
    by_key = {s.session_key: s for s in states}
    assert UUID in by_key
    # catalog recency(5s)가 rollout mtime(100s)보다 최신 → working으로 끌어올림
    assert by_key[UUID].status == "working"
    assert "thread-new" in by_key
    assert by_key["thread-new"].project == "newproj"
    assert "thread-old" not in by_key


def test_catalog_join_fills_fields_from_stale_rollout(tmp_path):
    """catalog 행에 대응하는 rollout이 생존 창 밖이어도 thread_id로 조인해
    모델·토큰·상태를 보강한다 (catalog 스키마에는 해당 컬럼이 없다)."""
    root = tmp_path / "sessions"
    # rollout mtime이 ENDED_SECONDS 밖 — scan_codex 본루프에서는 제외된다
    _write_rollout(
        root,
        [
            _meta(model="gpt-6.2-sol"),
            _msg("user", "joined task"),
            _msg("assistant", "working on it"),
            _token_count(500, 60, 400),
        ],
        mtime=NOW - 700,
    )
    dbdir = tmp_path / "sqlite"
    dbdir.mkdir()
    db = dbdir / "codex.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT,"
        " cwd TEXT, source_kind TEXT, source_recency_at REAL, missing_candidate INTEGER)"
    )
    con.execute(
        "INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)",
        (UUID, "catalog title", "/repo/other", "vscode", NOW - 5),
    )
    con.commit()
    con.close()

    states = scan_codex(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == UUID
    assert s.model == "gpt-6.2-sol"
    assert s.tokens_in == 500
    assert s.tokens_out == 60
    assert s.tokens_cached == 400
    assert s.title == "catalog title"
    assert s.project == "proj"
    assert s.doing == "working on it"
    # catalog recency(NOW-5)가 rollout mtime(NOW-700)보다 최신 → working
    assert s.status == "working"


def test_catalog_row_without_rollout_stays_bare(tmp_path):
    """rollout이 없는 catalog 행은 기존처럼 제목·프로젝트만 보낸다."""
    root = tmp_path / "sessions"
    root.mkdir(parents=True)
    dbdir = tmp_path / "sqlite"
    dbdir.mkdir()
    db = dbdir / "codex.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT,"
        " cwd TEXT, source_kind TEXT, source_recency_at REAL, missing_candidate INTEGER)"
    )
    con.execute(
        "INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)",
        ("thread-orphan", "orphan", "/repo/orphan", "chatgpt", NOW - 3),
    )
    con.commit()
    con.close()

    states = scan_codex(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == "thread-orphan"
    assert s.title == "orphan"
    assert s.model == ""
    assert s.tokens_in is None


def test_catalog_corrupt_db_degrades(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir(parents=True)
    dbdir = tmp_path / "sqlite"
    dbdir.mkdir()
    (dbdir / "codex.db").write_bytes(b"not a sqlite db")
    _write_rollout(root, [_meta()])
    states = scan_codex(root, NOW)
    assert len(states) == 1  # rollout은 정상, catalog 실패는 무시


def test_helpers():
    assert _codex_text({"content": [{"text": "a"}, {"text": "b"}]}) == "a\nb"
    assert _codex_text({"content": "plain"}) == "plain"
    assert _codex_text({}) == ""
    assert _codex_title_entry(_msg("user", "title here")) == "title here"
    assert _codex_title_entry(_msg("assistant", "no")) == ""
    entries = [_token_count(1, 1, 0), _token_count(5, 9, 3)]
    assert _codex_tokens(entries) == (5, 9, 3)
    assert _codex_tokens([_meta()]) == (None, None, None)


# ---------------------------------------------------------------------------
# run_step — call/output 승격
# ---------------------------------------------------------------------------


def test_run_step_completed(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(
        root,
        [_meta(), _msg("user", "run ls"), _call("shell", "call_1"), _output()],
    )
    counts = c.cycle()
    assert counts["steps"] == 1
    event = _steps(http)[0]
    assert event["id"] == f"step:{UUID}:call_1"
    p = event["payload"]
    assert p["step_key"] == "call_1"
    assert p["name"] == "shell"
    assert p["kind"] == "tool"
    assert p["status"] == "completed"
    assert p["started_at"] == "2026-11-27T05:23:00.000Z"
    assert p["ended_at"] == "2026-11-27T05:23:01.500Z"
    assert p["duration_ms"] == 1500
    assert p["attempt"] is None
    assert p["error"] is None
    assert p["result_summary"] == "ok"


def test_run_step_failed_signal(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "run ls"),
            _call("shell", "call_1"),
            _output(is_error=True, text="permission denied\nretry later"),
        ],
    )
    c.cycle()
    p = _steps(http)[0]["payload"]
    assert p["status"] == "failed"
    assert p["error"] == "permission denied"
    assert p["result_summary"] == "permission denied"


def test_run_step_same_name_attempts(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "run twice"),
            _call("shell", "call_1"),
            _output("call_1"),
            _call("shell", "call_2", ts="2026-11-27T05:23:02.000Z"),
            _output("call_2", ts="2026-11-27T05:23:03.000Z"),
        ],
    )
    c.cycle()
    steps = _steps(http)
    assert [(s["payload"]["name"], s["payload"]["attempt"]) for s in steps] == [
        ("shell", None),
        ("shell", None),
    ]


def test_run_step_missing_output_omitted(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(root, [_meta(), _msg("user", "run ls"), _call("shell", "call_1")])
    counts = c.cycle()
    assert counts["steps"] == 0
    assert _steps(http) == []


def test_run_step_event_id_stable_across_rescan(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(
        root,
        [_meta(), _msg("user", "run ls"), _call("shell", "call_1"), _output()],
    )
    c.cycle()
    first_ids = [e["id"] for e in _steps(http)]

    # 재시작(새 인스턴스, 같은 state) — 동일 로그를 다시 스캔해도 같은 id.
    http2 = FakeHTTP()
    c2, _, _ = _collector(tmp_path, http2)
    c2.cycle()
    assert [e["id"] for e in _steps(http2)] == first_ids


# ---------------------------------------------------------------------------
# Collector.cycle — HTTP 목킹
# ---------------------------------------------------------------------------


class FakeHTTP:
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


def _collector(tmp_path, http, *, heartbeat_seconds=3600.0, now=None):
    root = tmp_path / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    t = {"now": now if now is not None else NOW}
    c = CodexCollector(
        base_url="http://localhost:9",
        token="tok",
        data_dir=root,
        state_path=state_path,
        heartbeat_seconds=heartbeat_seconds,
        max_sessions=50,
        http=http,
        clock=lambda: t["now"],
    )
    return c, root, t


def _types(events):
    return [e["type"] for e in events]


def test_step_payload_stable_after_restart_window_and_model_change(tmp_path):
    from connector.codex_collector import _codex_steps
    from connector.collector_common import SessionSnapshot, SessionTrack

    def emit(ids, model, title, state_path):
        http = FakeHTTP()
        collector = CodexCollector(
            base_url="http://unused", token="unused", data_dir=tmp_path,
            state_path=state_path, http=http,
        )
        calls = [{
            "name": "tool", "call_id": key, "started": "2026-12-08T00:00:00Z",
            "ended": "2026-12-08T00:00:01Z", "output": {"output": "synthetic OK"},
        } for key in ids]
        state = SessionSnapshot(session_key="s1", title=title, model=model,
                                requested_model=model, project=title)
        state.steps = _codex_steps(calls)[0]
        collector._step_states = [state]
        collector.state.sessions["s1"] = SessionTrack(seq=1)
        collector._emit_steps()
        return {event["id"]: event["payload"] for event in _steps(http)}

    before = emit(["call-a", "call-b"], "model-a", "before", tmp_path / "before.json")
    after = emit(["call-b", "call-c"], "model-b", "after", tmp_path / "after.json")
    assert before["step:s1:call-b"] == after["step:s1:call-b"]
    assert before["step:s1:call-b"]["attempt"] is None
    assert "response_model" not in after["step:s1:call-b"]


def _steps(http):
    return [e for b in http.batches for e in b if e["type"] == "run_step"]


def _sess_entries(i: int = 100, o: int = 40, cached: int | None = None):
    return [
        _meta(),
        _msg("user", "hello task"),
        _msg("assistant", "working"),
        _token_count(i, o, cached),
    ]


def test_cycle_first_emit(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(root, _sess_entries())

    counts = c.cycle()
    assert counts["sessions"] == 1
    assert len(http.batches) == 1
    events = http.batches[0]
    types = _types(events)
    assert "session_started" in types
    assert "run_state_changed" in types
    assert "usage_reported" in types
    rsc = next(e for e in events if e["type"] == "run_state_changed")
    assert rsc["payload"]["status"] == "running"
    assert rsc["session_id"] == UUID and rsc["run_id"] == UUID
    assert rsc["payload"]["client_name"] == "codex"
    assert rsc["payload"]["provider_family"] == "openai"
    assert rsc["payload"]["surface"] == "codex-cli"
    assert rsc["project_id"] == "proj"
    assert rsc["payload"]["response_model"] == "gpt-5"
    usage = next(e for e in events if e["type"] == "usage_reported")
    assert usage["payload"]["usage"]["input_tokens"] == 100
    assert usage["payload"]["usage"]["output_tokens"] == 40
    assert all(e["id"].startswith("codex-") for e in events)
    assert c.state.sessions[UUID].seq >= 3


def test_desktop_originator_is_not_classified_as_vscode_cli(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    path = _write_rollout(root, [_meta(originator="Codex Desktop"), _msg("user", "hello")])
    c.cycle()
    event = http.batches[0][0]
    assert event["payload"]["client_name"] == "codex-desktop"
    assert event["payload"]["surface"] == "desktop-app"
    assert event["payload"]["evidence"] == "codex-desktop"
    path.unlink()
    c.cycle()
    ended = next(e for e in http.batches[-1] if e["type"] == "session_ended")
    assert ended["payload"]["client_name"] == "codex-desktop"
    assert ended["payload"]["surface"] == "desktop-app"


def test_unrecognized_originator_keeps_surface_unknown(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(root, [_meta(originator="new-client"), _msg("user", "hello")])
    c.cycle()
    event = http.batches[0][0]
    assert event["payload"]["client_name"] == "codex-unknown"
    assert event["payload"]["surface"] == "unknown"
    assert event["payload"]["evidence"] == "codex-local"


def test_desktop_rollout_uses_event_time_when_file_mtime_is_stale(tmp_path):
    root = tmp_path / "sessions"
    recent = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW)),
              "type": "event_msg", "payload": {"type": "task_complete"}}
    _write_rollout(root, [_meta(originator="Codex Desktop"), recent],
                   mtime=NOW - ENDED_SECONDS - 60)
    states = scan_codex(root, NOW)
    assert len(states) == 1
    assert states[0].client_name == "codex-desktop"


def test_cycle_emits_turn_runs_once(tmp_path):
    """턴 완료·진행이 run_id=turn_id의 run_state_changed로 1회 emit된다."""
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_rollout(
        root,
        [
            _meta(),
            _turn_context("turn-1"),
            _task_complete_turn("turn-1"),
            _turn_context("turn-2"),
            _msg("user", "still working"),
        ],
    )
    counts = c.cycle()
    assert counts["turns"] == 2
    events = http.batches[0]
    turn_events = [
        e
        for e in events
        if e["type"] == "run_state_changed" and e["run_id"] in ("turn-1", "turn-2")
    ]
    assert len(turn_events) == 2
    assert all(e["session_id"] == UUID for e in turn_events)
    by_run = {e["run_id"]: e for e in turn_events}
    assert by_run["turn-1"]["payload"]["status"] == "completed"
    assert by_run["turn-2"]["payload"]["status"] == "running"

    t["now"] += 5
    counts2 = c.cycle()
    assert counts2["turns"] == 0  # turns_sent 영속 — 중복 emit 없음


def test_cycle_emits_turn_completion_after_running(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    entries = [_meta(), _turn_context("turn-1"), _msg("user", "working")]
    _write_rollout(root, entries)
    c.cycle()
    assert any(e["run_id"] == "turn-1" and e["payload"]["status"] == "running"
               for e in http.batches[-1] if e["type"] == "run_state_changed")
    _write_rollout(root, entries + [_task_complete_turn("turn-1")])
    c.cycle()
    assert any(e["run_id"] == "turn-1" and e["payload"]["status"] == "completed"
               for e in http.batches[-1] if e["type"] == "run_state_changed")
    count = len(http.batches)
    c.cycle()
    assert len(http.batches) == count
    reloaded, _, _ = _collector(tmp_path, http)
    reloaded.cycle()
    assert len(http.batches) == count


def test_cycle_late_turn_usage_does_not_double_session_total(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    entries = [_meta(), _token_count(100, 10, 40)]
    _write_rollout(root, entries)
    c.cycle()
    _write_rollout(root, entries + [_turn_context("turn-1"),
                                    _token_usage_record("turn-1", 100, 10, 40),
                                    _task_complete_turn("turn-1")])
    c.cycle()
    usage = [e["payload"]["usage"] for batch in http.batches
             for e in batch if e["type"] == "usage_reported"]
    assert sum(u.get("input_tokens", 0) for u in usage) == 100
    assert sum(u.get("output_tokens", 0) for u in usage) == 10
    assert sum(u.get("cached_tokens", 0) for u in usage) == 40
    reloaded, _, _ = _collector(tmp_path, http)
    reloaded.cycle()
    usage_after_restart = [e["payload"]["usage"] for batch in http.batches
                           for e in batch if e["type"] == "usage_reported"]
    assert usage_after_restart == usage


def test_cycle_rejected_event_is_retried(tmp_path):
    class RejectOnce(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.reject = True

        def post_batch(self, events):
            self.batches.append(events)
            return {"results": [{"event_id": e["id"],
                                  "status": ("rejected" if i == 0 else "accepted")
                                  if self.reject else
                                  ("accepted" if i == 0 else "duplicate")}
                                 for i, e in enumerate(events)]}

    http = RejectOnce()
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(root, [_meta(), _msg("user", "hi")])
    counts = c.cycle()
    assert counts["rejected"] == 1
    assert c.state.sessions[UUID].seq == 0
    http.reject = False
    c.cycle()
    assert http.batches[1][0]["id"] == http.batches[0][0]["id"]
    assert c.state.sessions[UUID].seq > 0
    batch_count = len(http.batches)
    c.cycle()
    assert len(http.batches) == batch_count


def test_cycle_no_change_skips(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_rollout(root, _sess_entries())
    c.cycle()
    n_batches = len(http.batches)
    t["now"] += 5
    counts = c.cycle()
    assert counts["skipped"] == 1
    assert len(http.batches) == n_batches


def test_cycle_heartbeat_reemits(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http, heartbeat_seconds=10.0)
    _write_rollout(root, [_meta(), _msg("user", "hi")])
    c.cycle()
    t["now"] += 20
    counts = c.cycle()
    assert counts["emitted"] == 1
    assert _types(http.batches[-1]) == ["run_state_changed"]


def test_cycle_usage_delta_only(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_rollout(root, _sess_entries(100, 50))
    c.cycle()
    # token_count 누적값 증가 — 마지막 total_token_usage만 취한다
    _write_rollout(root, _sess_entries(130, 70))
    t["now"] = NOW
    counts = c.cycle()
    assert counts["usage"] == 1
    last = http.batches[-1]
    usage_events = [e for e in last if e["type"] == "usage_reported"]
    assert len(usage_events) == 1
    u = usage_events[0]["payload"]["usage"]
    # 델타만 — 130-100=30, 70-50=20
    assert u["input_tokens"] == 30
    assert u["output_tokens"] == 20


def test_cycle_reports_cached_tokens_after_existing_state(tmp_path):
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    _write_rollout(root, _sess_entries(100, 5))
    collector.cycle()
    _write_rollout(root, _sess_entries(100, 5, 40))
    counts = collector.cycle()
    assert counts["usage"] == 1
    usage_events = [event for event in http.batches[-1] if event["type"] == "usage_reported"]
    assert usage_events[0]["payload"]["usage"] == {"cached_tokens": 40}


def test_cycle_session_ended_once_and_reappear(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    path = _write_rollout(root, [_meta(), _msg("user", "hi")])
    c.cycle()
    base_batches = len(http.batches)

    path.unlink()
    t["now"] += 5
    counts = c.cycle()
    assert counts["ended"] == 1
    last = http.batches[-1]
    assert _types(last) == ["session_ended"]
    assert c.state.sessions[UUID].ended is True

    t["now"] += 5
    c.cycle()
    assert len(http.batches) == base_batches + 1

    _write_rollout(root, [_meta(), _msg("user", "hi again")])
    t["now"] += 5
    c.cycle()
    last = http.batches[-1]
    assert "session_started" in _types(last)
    assert c.state.sessions[UUID].ended is False


def test_cycle_post_failure_rolls_back(tmp_path):
    http = FakeHTTP(fail=True)
    c, root, _ = _collector(tmp_path, http)
    _write_rollout(root, [_meta(), _msg("user", "hi")])
    c.cycle()
    assert http.batches == []
    assert c.state.sessions[UUID].seq == 0
    http.fail = False
    c.cycle()
    events = http.batches[0]
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("codex-") for i in ids)


def test_cycle_multiple_sessions_isolated(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    for i, stem in enumerate(
        ("aaaa1111-1111-4111-8111-111111111111", "bbbb2222-2222-4222-8222-222222222222")
    ):
        _write_rollout(
            root,
            [_meta(), _msg("user", f"task {i}")],
            name=f"rollout-2026-11-27T00-0{i}-00-{stem}.jsonl",
        )
    c.cycle()
    events = http.batches[0]
    sessions = {e["session_id"] for e in events}
    assert len(sessions) == 2
    for s in sessions:
        assert c.state.sessions[s].seq > 0


# ---------------------------------------------------------------------------
# .zst 압축 rollout — 상한/deadline 회귀
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd binary required")
def test_zstd_edges_size_cap_returns_partial(tmp_path, monkeypatch):
    """압축 해제 총량이 상한을 넘으면 프로세스를 kill하고 부분 head/tail 반환."""
    monkeypatch.setattr("connector.scanners.codex._ZSTD_MAX_DECOMPRESSED_BYTES", 4096)
    src = tmp_path / "big.jsonl"
    # ~40KB 비압축 — 상한(4KB)을 확실히 초과
    src.write_bytes(b'{"type":"x","pad":"' + b"y" * 900 + b'"}\n' * 40)
    zpath = tmp_path / "big.jsonl.zst"
    zstd = shutil.which("zstd")
    assert zstd is not None
    subprocess.run(  # noqa: S603 - 테스트 전용, 고정 argv
        [zstd, "-q", "-f", "-o", str(zpath), str(src)],
        check=True,
    )
    head, tail = _zstd_edges(zpath, 1024, 1024)
    assert head.startswith(b'{"type"')
    assert len(head) <= 1024
    assert len(tail) <= 1024


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd binary required")
def test_zst_rollout_scanned_with_cap(tmp_path, monkeypatch):
    """상한 초과 zst도 세션을 놓치지 않고 스캔된다 (부분 head/tail)."""
    monkeypatch.setattr("connector.scanners.codex._ZSTD_MAX_DECOMPRESSED_BYTES", 4096)
    root = tmp_path / "sessions"
    src = tmp_path / "roll.jsonl"
    lines = [_meta(), _msg("user", "zst task")]
    # 패딩으로 상한 초과 유도
    lines += [{"type": "x", "pad": "z" * 900} for _ in range(40)]
    src.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    zpath = root / "2026" / "11" / "27" / f"rollout-{UUID}.jsonl.zst"
    zpath.parent.mkdir(parents=True)
    zstd = shutil.which("zstd")
    assert zstd is not None
    subprocess.run(  # noqa: S603 - 테스트 전용, 고정 argv
        [zstd, "-q", "-f", "-o", str(zpath), str(src)],
        check=True,
    )
    states = scan_codex(root, NOW)
    assert len(states) == 1
    assert states[0].session_key == UUID


# ---------------------------------------------------------------------------
# PT-04 — 과거 .jsonl 스캔 상한(CV-05)과 probe + catalog 조합(CV-07)
# ---------------------------------------------------------------------------


def _make_catalog_db(tmp_path: Path, rows: list[tuple]) -> None:
    dbdir = tmp_path / "sqlite"
    dbdir.mkdir(exist_ok=True)
    con = sqlite3.connect(dbdir / "codex.db")
    con.execute(
        "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT,"
        " cwd TEXT, source_kind TEXT, source_recency_at REAL, missing_candidate INTEGER)"
    )
    con.executemany("INSERT INTO local_thread_catalog VALUES (?,?,?,?,?,0)", rows)
    con.commit()
    con.close()


def test_scan_does_not_open_jsonl_older_than_stale_cutoff(tmp_path, monkeypatch):
    """24h보다 오래된 .jsonl은 파일을 열지 않는다 — 매 폴링 전수 재읽기 방지(CV-05)."""
    import connector.scanners.codex as cc

    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [_meta(), _msg("user", "ancient")],
        mtime=NOW - cc._CODEX_JSONL_MAX_STALE_SECONDS - 60,
    )

    def _must_not_read(*args, **kwargs):
        raise AssertionError("stale rollout must not be read")

    monkeypatch.setattr(cc, "_read_edges", _must_not_read)
    assert scan_codex(root, NOW) == []


def test_scan_still_reads_desktop_rollout_with_65_minute_mtime_lag(tmp_path):
    """Windows 데스크톱의 실측 mtime 지연(약 65분)은 상한 안이라 계속 수집된다(CV-05)."""
    root = tmp_path / "sessions"
    recent = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW)),
        "type": "event_msg",
        "payload": {"type": "task_complete"},
    }
    _write_rollout(
        root,
        [_meta(originator="Codex Desktop"), recent],
        mtime=NOW - 65 * 60,
    )
    states = scan_codex(root, NOW)
    assert len(states) == 1
    assert states[0].client_name == "codex-desktop"


def test_catalog_join_reads_rollout_older_than_stale_cutoff(tmp_path):
    """상한은 본 스캔에만 적용 — catalog 조인(check_alive=False)은 오래된 rollout도 읽는다."""
    import connector.scanners.codex as cc

    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [_meta(model="gpt-6.2-sol"), _msg("user", "joined"), _token_count(500, 60, 400)],
        mtime=NOW - cc._CODEX_JSONL_MAX_STALE_SECONDS * 3,
    )
    _make_catalog_db(tmp_path, [(UUID, "catalog title", "/repo/other", "vscode", NOW - 5)])
    states = scan_codex(root, NOW)
    assert len(states) == 1
    assert states[0].model == "gpt-6.2-sol"
    assert states[0].tokens_in == 500


def test_catalog_row_with_agentcenter_probe_rollout_is_not_emitted(tmp_path):
    """점검 턴 rollout에 대응하는 catalog 행이 codex-unknown 세션으로 새지 않는다(CV-07)."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "AgentCenter demo health check. Reply with OK."),
            _token_count(100, 5),
        ],
    )
    _make_catalog_db(tmp_path, [(UUID, "probe", "/repo/proj", "vscode", NOW - 5)])
    assert scan_codex(root, NOW) == []


def test_scan_codex_filters_system_preamble_and_falls_back_to_catalog_title(tmp_path):
    """시스템 주입 블록(# AGENTS.md 등)을 건너뛰고 정상 제목·카탈로그를 사용한다(CV-14)."""
    root = tmp_path / "sessions"
    _write_rollout(
        root,
        [
            _meta(),
            _msg("user", "# AGENTS.md instructions for repo\n<INSTRUCTIONS>do x</INSTRUCTIONS>"),
            _msg("user", "<environment_context><cwd>/repo</cwd></environment_context>"),
            _msg("user", "Fix session title bug"),
        ],
    )
    states = scan_codex(root, NOW)
    assert len(states) == 1
    assert states[0].title == "Fix session title bug"

    # rollout에 유효한 user 메시지가 없으면 catalog display_title로 폴백한다
    root2 = tmp_path / "sessions2"
    _write_rollout(
        root2,
        [
            _meta(),
            _msg("user", "# AGENTS.md instructions only"),
        ],
    )
    _make_catalog_db(tmp_path, [(UUID, "Catalog fallback title", "/repo/proj", "vscode", NOW - 5)])
    states2 = scan_codex(root2, NOW)
    assert len(states2) == 1
    assert states2[0].title == "Catalog fallback title"
