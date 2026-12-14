"""claude_code_collector 단위 테스트 — scan_claude 픽스처, 상태 매핑,
delta 계산, ended 감지, seq 롤백, HTTP 목킹."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from connector.claude_code_collector import (
    ClaudeCodeCollector,
    _claude_entries,
    _claude_slug_project,
    _claude_title,
    _claude_tokens,
    scan_claude,
)
from connector.collector_common import SessionTrack, save_state

NOW = time.time()


@pytest.mark.parametrize(("origins", "expected"), [
    ([], ("claude-unknown", "unknown", "claude-local")),
    ([{"entrypoint": "cli"}], ("claude-code", "claude-cli", "claude-code-cli")),
    ([{"clientPlatform": "desktop_app"}], ("claude-desktop", "desktop-app", "claude-desktop")),
    ([{"entrypoint": "cli", "clientPlatform": "desktop_app"}],
     ("claude-conflict", "conflict", "claude-origin-conflict")),
    ([{"entrypoint": "claude-desktop"}, {"entrypoint": "sdk-cli"}],
     ("claude-conflict", "conflict", "claude-origin-conflict")),
])
def test_origin_evidence_survives_scan_and_event_adapter(tmp_path, origins, expected):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(root, "-repo", "origin", [*origins, _user("task"), _assistant("done")])
    c.cycle()
    event = next(e for batch in http.batches for e in batch if e["type"] == "session_started")
    assert tuple(event["payload"][k] for k in ("client_name", "surface", "evidence")) == expected


@pytest.mark.parametrize("stored", [
    {},
    {"client_name": "claude-code", "surface": "claude-code", "evidence": "claude-code"},
    {"client_name": "claude-desktop", "surface": "desktop-app", "evidence": "claude-desktop"},
    {"client_name": "claude-conflict", "surface": "conflict", "evidence": "claude-origin-conflict"},
])
def test_restart_ended_keeps_stored_origin_and_missing_origin_is_unknown(tmp_path, stored):
    http = FakeHTTP()
    c, _, _ = _collector(tmp_path, http)
    c.state.sessions["old"] = SessionTrack(seq=1, **stored)
    save_state(tmp_path / "state.json", c.state, now=NOW)
    restored, _, _ = _collector(tmp_path, http)
    restored.cycle()
    event = next(e for batch in http.batches for e in batch if e["type"] == "session_ended")
    expected = stored or {
        "client_name": "claude-unknown", "surface": "unknown", "evidence": "claude-local",
    }
    assert {k: event["payload"][k] for k in expected} == expected


@pytest.mark.parametrize(("path", "complete", "expected"), [
    ("/home/u/.local/share/claude/versions/2.1.339", True, "running"),
    ("/home/u/.local/bin/claude", True, "running"),
    (None, True, "unknown"), ("/other/claude", True, "unknown"),
    ("/home/u/claude-code-sdk/claude", True, "unknown"),
    ("/home/u/claude-code-sdk/claude", False, "unknown"),
])
def test_linux_claude_native_versions_and_uncertainty(path, complete, expected):
    from connector.process_snapshot import ProcessInfo
    from connector.scanners.claude import classify_claude_linux_processes

    assert classify_claude_linux_processes(
        [ProcessInfo(1, 0, "claude", path)], complete=complete,
    ) == {"claude-code": expected}


@pytest.mark.parametrize(("rows", "complete", "expected"), [
    ([], True, ("stopped", "stopped")),
    ([], False, ("unknown", "unknown")),
    ([(1, 0, "claude.exe", "C:/WindowsApps/Claude_1/app/claude.exe"),
      (2, 1, "claude.exe", "C:/Claude-Data/app/claude-code/claude.exe"),
      (3, 1, "claude.exe", None)], True, ("stopped", "running")),
    ([(1, 0, "pwsh.exe", "C:/pwsh.exe"),
      (2, 1, "claude.exe", "C:/Users/u/.local/bin/claude.exe")],
     True, ("running", "stopped")),
    ([(1, 0, "claude.exe", "C:/Users/u/.local/bin/claude.exe")],
     True, ("running", "stopped")),
    ([(1, 0, "2.1.335", "C:/Users/u/.local/share/claude/versions/2.1.335")],
     True, ("running", "stopped")),
    ([(1, 0, "claude.exe", None)], True, ("unknown", "unknown")),
    ([(1, 0, "claude.exe", "C:/other/claude.exe")], True, ("unknown", "unknown")),
    ([(1, 0, "cmd.exe", "C:/cmd.exe"), (2, 1, "claude.exe", "C:/other/claude.exe")],
     True, ("unknown", "unknown")),
    ([(1, 0, "claude.exe", "C:/extensions/anthropic.claude-code-1/bin/claude.exe")],
     True, ("stopped", "stopped")),
    ([(1, 0, "claude.exe", "C:/WindowsApps/Claude_1/app/claude.exe"),
      (2, 0, "claude.exe", "C:/Users/u/.local/bin/claude.exe")],
     True, ("running", "running")),
    ([(1, 0, "claude.exe", "C:/WindowsApps/Claude_1/app/claude.exe"),
      (2, 1, "cmd.exe", "C:/cmd.exe"),
      (3, 2, "claude.exe", "C:/Users/u/.local/bin/claude.exe")],
     True, ("stopped", "running")),
    ([(1, 2, "claude.exe", "C:/Users/u/.local/bin/claude.exe"),
      (2, 1, "cmd.exe", "C:/cmd.exe")], True, ("unknown", "unknown")),
])
def test_claude_runtime_separates_app_and_native_cli(rows, complete, expected):
    from connector.claude_code_collector import classify_claude_processes
    from connector.codex_collector import CodexProcess

    result = classify_claude_processes((CodexProcess(*row) for row in rows), complete=complete)
    assert (result["claude-code"], result["claude-desktop"]) == expected


def _write_jsonl(
    root: Path, slug: str, stem: str, entries: list, *, mtime: float | None = None
) -> Path:
    pdir = root / slug
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / f"{stem}.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    ts = mtime if mtime is not None else NOW - 10
    os.utime(path, (ts, ts))
    return path


def _user(text: str, *, cwd: str = "/repo/proj", **kw) -> dict:
    e = {
        "type": "user",
        "isMeta": False,
        "isSidechain": False,
        "cwd": cwd,
        "message": {"role": "user", "content": text},
    }
    e.update(kw)
    return e


def _assistant(
    text: str = "",
    *,
    model: str = "claude-x",
    usage: dict | None = None,
    tools: list[str] | None = None,
    tool_ids: list[str] | None = None,
    timestamp: str | None = None,
    cwd: str = "/repo/proj",
    effort: str | None = None,
) -> dict:
    content: list[dict] = []
    if text:
        content.append({"type": "text", "text": text})
    for i, name in enumerate(tools or []):
        tid = tool_ids[i] if tool_ids else "tu1"
        content.append({"type": "tool_use", "id": tid, "name": name, "input": {}})
    e = {
        "type": "assistant",
        "isSidechain": False,
        "cwd": cwd,
        "message": {
            "role": "assistant",
            "model": model,
            "content": content,
            "usage": usage or {},
        },
    }
    if timestamp:
        e["timestamp"] = timestamp
    if effort is not None:
        e["perTurnEffort"] = effort
        e["effort"] = effort
    return e


def _tool_result(
    *,
    tool_use_id: str = "tu1",
    content: object = "ok",
    is_error: bool = False,
    timestamp: str | None = None,
) -> dict:
    e = {
        "type": "user",
        "isSidechain": False,
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": content,
                    "is_error": is_error,
                }
            ],
        },
    }
    if timestamp:
        e["timestamp"] = timestamp
    return e


def _step_events(http_batches: list[list[dict]]) -> list[dict]:
    return [e for batch in http_batches for e in batch if e["type"] == "run_step"]


# ---------------------------------------------------------------------------
# scan_claude
# ---------------------------------------------------------------------------


def test_custom_title_last_rename_wins_over_first_prompt(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(root, "-repo", "s1", [
        _user("first prompt"),
        {"type": "custom-title", "customTitle": "old name", "sessionId": "s1"},
        _assistant("ok"),
        {"type": "custom-title", "customTitle": "new name", "sessionId": "s1"},
    ])
    assert scan_claude(root, NOW)[0].title == "new name"


def test_custom_title_json_has_priority_and_falls_back(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(root, "-repo", "s1", [_user("first prompt"), _assistant("ok")])
    _write_jsonl(root, "-repo", "s2", [_user("other prompt"), _assistant("ok")])
    side = root / "-repo" / "s1"
    side.mkdir()
    (side / "custom-title.json").write_text(
        json.dumps({"customTitle": "renamed"}), encoding="utf-8")
    by_key = {s.session_key: s for s in scan_claude(root, NOW)}
    assert by_key["s1"].title == "renamed"
    assert by_key["s2"].title == "other prompt"


def test_rename_alone_revives_old_session(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(root, "-repo", "s1", [_user("p")], mtime=NOW - 5000)
    side = root / "-repo" / "s1"
    side.mkdir()
    (side / "custom-title.json").write_text(
        json.dumps({"customTitle": "renamed"}), encoding="utf-8")
    states = scan_claude(root, NOW)
    assert [s.title for s in states] == ["renamed"]


def test_scan_basic(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sess1",
        [
            _user("fix the flaky test"),
            _assistant(
                "looking at it",
                model="claude-opus",
                usage={"input_tokens": 100, "output_tokens": 40},
            ),
            _assistant(
                "more",
                model="claude-opus",
                usage={"input_tokens": 50, "output_tokens": 10},
            ),
        ],
    )
    states = scan_claude(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == "sess1"
    assert s.title == "fix the flaky test"
    assert s.status == "working"  # mtime 10s 전 → IDLE_SECONDS 이내
    assert s.model == "claude-opus"
    assert s.project == "proj"  # cwd basename 우선
    assert s.tokens_in == 150
    assert s.tokens_out == 50
    assert s.requests == 2


def test_scan_effort_last_observed_and_unknown_dropped(tmp_path):
    """assistant 항목의 perTurnEffort 마지막 관측값. 미관측 값은 빈 값."""
    root = tmp_path / "projects"
    _write_jsonl(root, "-repo-proj", "e1", [
        _user("go"), _assistant("a", effort="low"), _assistant("b", effort="medium"),
    ])
    _write_jsonl(root, "-repo-proj", "e2", [
        _user("go"), _assistant("a", effort="medium"), _assistant("b", effort="max"),
    ])
    _write_jsonl(root, "-repo-proj", "e3", [_user("go"), _assistant("a")])
    by_key = {s.session_key: s for s in scan_claude(root, NOW)}
    assert by_key["e1"].effort == "medium"
    assert by_key["e2"].effort == "medium"  # 미관측 'max'는 무시, 직전 관측값 유지
    assert by_key["e3"].effort == ""


def test_scan_stale_skipped(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(root, "-repo-proj", "old1", [_user("hi")], mtime=NOW - 700)
    assert scan_claude(root, NOW) == []


def test_scan_missing_root(tmp_path):
    assert scan_claude(tmp_path / "nope", NOW) == []


def test_memory_jsonl_skipped(tmp_path):
    root = tmp_path / "projects"
    # memory.jsonl은 transcript가 아니므로 스킵된다.
    _write_jsonl(root, "-repo-proj", "memory", [_user("hi")])
    states = scan_claude(root, NOW)
    assert all(s.session_key != "memory" for s in states)


def test_decision_pending_tool_use(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sessd",
        [
            _user("deploy it?"),
            _assistant("", tools=["AskUserQuestion"]),
        ],
    )
    states = scan_claude(root, NOW)
    assert len(states) == 1
    assert states[0].status == "decision"
    # 텍스트가 없으면 doing은 pending tool 이름으로 폴백
    assert states[0].doing == "AskUserQuestion"


def test_tool_result_clears_decision(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sessd2",
        [
            _user("go"),
            _assistant("", tools=["AskUserQuestion"]),
            _tool_result(),
        ],
    )
    states = scan_claude(root, NOW)
    assert states[0].status == "working"


def test_sidechain_ignored(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sesss",
        [
            _user("hi"),
            _assistant("main text", model="m1"),
            {**_assistant("subagent text", model="m2", cwd="/other"), "isSidechain": True},
        ],
    )
    states = scan_claude(root, NOW)
    s = states[0]
    # sidechain assistant는 model/doing 집계에서 제외 — 마지막 model은 m1
    assert s.model == "m1"
    assert s.doing == "main text"
    assert s.requests == 1


def test_project_slug_fallback(tmp_path):
    root = tmp_path / "projects"
    # cwd 없는 엔트리만 → slug에서 project 복원
    entries = [
        {"type": "user", "isMeta": False, "message": {"role": "user", "content": "hi"}},
    ]
    _write_jsonl(root, "-tmp-myproj", "sessp", entries)
    states = scan_claude(root, NOW)
    assert states[0].project == "myproj"
    assert _claude_slug_project("-Users-sec-Documents-foo") == "foo"


def test_meta_user_prompt_skipped_for_title(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sessm",
        [
            _user("<command-foo>meta</command-foo>"),
            _user("<local-command-stuff>"),
            {**_user("real question"), "isMeta": True},
            _user("actual title"),
        ],
    )
    states = scan_claude(root, NOW)
    assert states[0].title == "actual title"


def test_sessions_json_boosts_recency(tmp_path):
    root = tmp_path / "projects"
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    # transcript는 50초 전 → rest(60초 생존 범위 안). sessions/*.json이 5초 전 → working.
    _write_jsonl(root, "-repo-proj", "sessr", [_user("hi")], mtime=NOW - 50)
    sf = sdir / "sessr.json"
    sf.write_text(json.dumps({"sessionId": "sessr"}), encoding="utf-8")
    os.utime(sf, (NOW - 5, NOW - 5))
    states = scan_claude(root, NOW)
    assert len(states) == 1
    assert states[0].status == "working"


def test_sessions_json_does_not_downgrade_decision(tmp_path):
    root = tmp_path / "projects"
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    _write_jsonl(
        root,
        "-repo-proj",
        "sessd3",
        [_user("q"), _assistant("", tools=["AskUserQuestion"])],
        mtime=NOW - 10,
    )
    sf = sdir / "sessd3.json"
    sf.write_text(json.dumps({"session_id": "sessd3"}), encoding="utf-8")
    os.utime(sf, (NOW - 5, NOW - 5))
    states = scan_claude(root, NOW)
    assert states[0].status == "decision"  # decision은 더 강한 신호


def test_noninteractive_pending_tool_not_decision(tmp_path):
    """일반 tool_use(Bash 등) 미해결은 waiting_input이 아니다 — 계속 working."""
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sessb",
        [_user("run ls"), _assistant("", tools=["Bash"])],
    )
    states = scan_claude(root, NOW)
    assert len(states) == 1
    assert states[0].status == "working"
    # doing은 pending tool 이름으로 폴백
    assert states[0].doing == "Bash"


def test_exit_plan_mode_is_decision(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "sesse",
        [_user("plan?"), _assistant("", tools=["ExitPlanMode"])],
    )
    states = scan_claude(root, NOW)
    assert states[0].status == "decision"


def test_usage_scan_covers_middle_gap(tmp_path, monkeypatch):
    """head/tail 윈도우 밖 중간 구간의 usage도 합산된다 (회귀)."""
    import connector.scanners.claude as m

    monkeypatch.setattr(m, "_CLAUDE_HEAD_BYTES", 300)
    monkeypatch.setattr(m, "_CLAUDE_TAIL_BYTES", 300)
    root = tmp_path / "projects"
    entries = [
        _user("start task"),
        _assistant("a1", usage={"input_tokens": 10, "output_tokens": 5}),
    ]
    entries += [_user("p" * 200) for _ in range(10)]
    entries.append(_assistant("a2", usage={"input_tokens": 20, "output_tokens": 10}))
    entries += [_user("q" * 200) for _ in range(10)]
    entries.append(_assistant("a3", usage={"input_tokens": 30, "output_tokens": 15}))
    _write_jsonl(root, "-repo-proj", "sessu", entries)
    states = scan_claude(root, NOW)
    s = states[0]
    # 윈도우 합산이면 중간 a2(20/10)가 누락돼 40/25 — 전체 스캔은 60/30
    assert s.tokens_in == 60
    assert s.tokens_out == 30


def test_secret_redacted_in_title_and_doing(tmp_path):
    root = tmp_path / "projects"
    secret = "sk-abc123def456ghi"
    _write_jsonl(
        root,
        "-repo-proj",
        "secs",
        [
            _user(f"deploy with OPENAI_API_KEY={secret} please"),
            _assistant(f"using {secret} for auth"),
        ],
    )
    states = scan_claude(root, NOW)
    s = states[0]
    assert secret not in s.title
    assert secret not in s.doing
    assert "OPENAI_API_KEY" in s.title


def test_helpers_title_tokens_entries():
    entries = [
        _user("hello"),
        _assistant("ans", usage={"input_tokens": 3, "output_tokens": 2}),
    ]
    assert _claude_title(entries) == "hello"
    assert _claude_tokens(entries) == (3, 2, None)
    head, tail = _claude_entries(b'{"a":1}\n', b"")
    assert head == [{"a": 1}] and tail == []
    # usage 없는 assistant만 있으면 세 항목 모두 미수집이다.
    assert _claude_tokens([_assistant("x")]) == (None, None, None)


def test_claude_desktop_origin_and_cache_usage(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "desktop1",
        [
            {"type": "system", "entrypoint": "claude-desktop", "clientPlatform": "desktop_app"},
            _user("sample"),
            _assistant(
                "OK",
                usage={
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 22437,
                    "cache_read_input_tokens": 40817,
                    "output_tokens": 4,
                },
            ),
        ],
    )
    (snap,) = scan_claude(root, NOW)
    assert (snap.client_name, snap.surface, snap.evidence) == (
        "claude-desktop",
        "desktop-app",
        "claude-desktop",
    )
    assert (snap.tokens_in, snap.tokens_cached, snap.tokens_out) == (63256, 40817, 4)


def test_claude_cli_and_unknown_origin(tmp_path):
    root = tmp_path / "projects"
    _write_jsonl(
        root,
        "-repo-proj",
        "cli1",
        [
            {"type": "session-owner", "entrypoint": "cli"},
            _user("sample"),
            _assistant("OK", usage={"input_tokens": 2, "output_tokens": 4}),
        ],
    )
    _write_jsonl(
        root,
        "-repo-proj",
        "unknown1",
        [
            _user("sample"),
            _assistant("OK", usage={"input_tokens": 2, "output_tokens": 4}),
        ],
    )
    snaps = {s.session_key: s for s in scan_claude(root, NOW)}
    assert (snaps["cli1"].client_name, snaps["cli1"].surface) == ("claude-code", "claude-cli")
    assert (snaps["unknown1"].client_name, snaps["unknown1"].surface) == (
        "claude-unknown",
        "unknown",
    )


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
    root = tmp_path / "projects"
    root.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    t = {"now": now if now is not None else NOW}
    c = ClaudeCodeCollector(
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


def _sess_entries(text="working", usage=None):
    return [
        {"type": "session-owner", "entrypoint": "cli"},
        _user("hello task"),
        _assistant(text, usage=usage or {"input_tokens": 100, "output_tokens": 40}),
    ]


def test_cycle_first_emit(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(root, "-repo-proj", "s1", _sess_entries())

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
    assert rsc["session_id"] == "s1" and rsc["run_id"] == "s1"
    assert rsc["payload"]["client_name"] == "claude-code"
    assert rsc["payload"]["provider_family"] == "anthropic"
    assert rsc["payload"]["surface"] == "claude-cli"
    assert rsc["project_id"] == "proj"
    assert rsc["payload"]["response_model"] == "claude-x"
    usage = next(e for e in events if e["type"] == "usage_reported")
    assert usage["payload"]["usage"]["input_tokens"] == 100
    assert usage["payload"]["usage"]["output_tokens"] == 40
    assert all(e["id"].startswith("claude-") for e in events)
    assert c.state.sessions["s1"].seq >= 3


def test_cycle_desktop_origin_usage_and_step_delta(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    first = [
        {"type": "system", "entrypoint": "claude-desktop", "clientPlatform": "desktop_app"},
        _user("sample"),
        _assistant(
            "OK",
            usage={
                "input_tokens": 2,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 5,
                "output_tokens": 4,
            },
            tools=["Bash"],
            tool_ids=["tool1"],
            timestamp=T0,
        ),
        _tool_result(tool_use_id="tool1", content="done", timestamp=T1),
    ]
    _write_jsonl(root, "-repo-proj", "desktop1", first)
    c.cycle()
    first_events = [event for batch in http.batches for event in batch]
    assert {e["type"] for e in first_events} >= {
        "session_started",
        "run_state_changed",
        "usage_reported",
        "run_step",
    }
    assert all(e["payload"]["client_name"] == "claude-desktop" for e in first_events)
    assert all(e["payload"]["surface"] == "desktop-app" for e in first_events)
    usage = next(e["payload"]["usage"] for e in first_events if e["type"] == "usage_reported")
    assert usage == {"input_tokens": 17, "output_tokens": 4, "cached_tokens": 5}

    _write_jsonl(
        root,
        "-repo-proj",
        "desktop1",
        first
        + [
            _assistant(
                "more",
                usage={
                    "input_tokens": 3,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 7,
                    "output_tokens": 2,
                },
            ),
        ],
    )
    c.cycle()
    later = [e for e in http.batches[-1] if e["type"] == "usage_reported"]
    assert len(later) == 1
    assert later[0]["payload"]["usage"] == {
        "input_tokens": 30,
        "output_tokens": 2,
        "cached_tokens": 7,
    }
    batches = len(http.batches)
    c.cycle()
    assert len(http.batches) == batches


def test_cycle_no_change_skips(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_jsonl(root, "-repo-proj", "s1", _sess_entries())
    c.cycle()
    n_batches = len(http.batches)
    t["now"] += 5
    counts = c.cycle()
    assert counts["skipped"] == 1
    assert len(http.batches) == n_batches


def test_cycle_heartbeat_reemits(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http, heartbeat_seconds=10.0)
    _write_jsonl(root, "-repo-proj", "s1", [_user("hi")])
    c.cycle()
    t["now"] += 20
    counts = c.cycle()
    assert counts["emitted"] == 1
    last = http.batches[-1]
    assert _types(last) == ["run_state_changed"]


def test_cycle_usage_delta_only(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("hi"),
            _assistant("a", usage={"input_tokens": 100, "output_tokens": 50}),
        ],
    )
    c.cycle()
    # assistant 엔트리 추가 — 합산 토큰 증가
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("hi"),
            _assistant("a", usage={"input_tokens": 100, "output_tokens": 50}),
            _assistant("b", usage={"input_tokens": 30, "output_tokens": 20}),
        ],
    )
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


def test_cycle_session_ended_once_and_reappear(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    path = _write_jsonl(root, "-repo-proj", "s1", [_user("hi")])
    c.cycle()
    base_batches = len(http.batches)

    # jsonl 삭제 → 세션 소멸
    path.unlink()
    t["now"] += 5
    counts = c.cycle()
    assert counts["ended"] == 1
    last = http.batches[-1]
    assert _types(last) == ["session_ended"]
    assert c.state.sessions["s1"].ended is True

    # 계속 absent → 재emit 없음
    t["now"] += 5
    c.cycle()
    assert len(http.batches) == base_batches + 1

    # 재등장 → session_started 다시
    _write_jsonl(root, "-repo-proj", "s1", [_user("hi again")])
    t["now"] += 5
    c.cycle()
    last = http.batches[-1]
    assert "session_started" in _types(last)
    assert c.state.sessions["s1"].ended is False


def test_cycle_post_failure_rolls_back(tmp_path):
    http = FakeHTTP(fail=True)
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(root, "-repo-proj", "s1", [_user("hi")])
    c.cycle()
    assert http.batches == []
    assert c.state.sessions["s1"].seq == 0
    http.fail = False
    c.cycle()
    events = http.batches[0]
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("claude-") for i in ids)


def test_cycle_multiple_sessions_isolated(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    for stem in ("a", "b"):
        _write_jsonl(root, "-repo-proj", stem, [_user(f"task {stem}")])
    c.cycle()
    events = http.batches[0]
    sessions = {e["session_id"] for e in events}
    assert sessions == {"a", "b"}
    assert c.state.sessions["a"].seq > 0
    assert c.state.sessions["b"].seq > 0


# ---------------------------------------------------------------------------
# run_step — tool_use/tool_result 파싱
# ---------------------------------------------------------------------------

T0 = "2026-12-05T10:00:00.000Z"
T1 = "2026-12-05T10:00:01.500Z"


def test_run_step_completed_with_duration(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("run it"),
            _assistant("on it", tools=["Bash"], tool_ids=["tu1"], timestamp=T0),
            _tool_result(tool_use_id="tu1", content="ok\nsecond line", timestamp=T1),
        ],
    )
    counts = c.cycle()
    assert counts["steps"] == 1
    (ev,) = _step_events(http.batches)
    assert ev["type"] == "run_step"
    assert ev["session_id"] == "s1" and ev["run_id"] == "s1"
    assert ev["occurred_at"] == T1
    p = ev["payload"]
    assert p["step_key"] == "tu1"
    assert p["name"] == "Bash"
    assert p["kind"] == "tool"
    assert p["status"] == "completed"
    assert p["started_at"] == T0
    assert p["ended_at"] == T1
    assert p["duration_ms"] == 1500
    assert p["attempt"] is None
    assert p["error"] is None
    assert p["result_summary"] == "ok"


def test_run_step_failed_error_clipped(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("go"),
            _assistant("", tools=["Bash"], tool_ids=["tu1"], timestamp=T0),
            _tool_result(
                tool_use_id="tu1",
                content="boom " + "x" * 400,
                is_error=True,
                timestamp=T1,
            ),
        ],
    )
    c.cycle()
    (ev,) = _step_events(http.batches)
    p = ev["payload"]
    assert p["status"] == "failed"
    assert p["error"].startswith("boom")
    assert len(p["error"]) <= 300
    assert p["result_summary"] is None


def test_run_step_attempt_per_name(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("go"),
            _assistant("", tools=["Bash", "Read"], tool_ids=["tu1", "tu2"], timestamp=T0),
            _assistant("", tools=["Bash"], tool_ids=["tu3"], timestamp=T1),
            _tool_result(tool_use_id="tu1", content="a", timestamp=T1),
            _tool_result(tool_use_id="tu2", content="b", timestamp=T1),
            _tool_result(tool_use_id="tu3", content="c", timestamp=T1),
        ],
    )
    c.cycle()
    got = [(e["payload"]["name"], e["payload"]["attempt"]) for e in _step_events(http.batches)]
    assert got == [("Bash", None), ("Read", None), ("Bash", None)]


def test_run_step_event_id_stable_across_scans(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_jsonl(
        root,
        "-repo-proj",
        "s1",
        [
            _user("go"),
            _assistant("", tools=["Bash"], tool_ids=["tu1"], timestamp=T0),
            _tool_result(tool_use_id="tu1", content="ok", timestamp=T1),
        ],
    )
    c.cycle()
    ids = [e["id"] for e in _step_events(http.batches)]
    assert ids == ["step:s1:tu1"]
    # 같은 스캔 재실행 — 같은 프로세스에서는 재emit 없음
    c.cycle()
    assert [e["id"] for e in _step_events(http.batches)] == ids

    # 새 프로세스(빈 seen 집합)로 재스캔해도 id는 동일 — 서버 dedupe 전제
    http2 = FakeHTTP()
    c2 = ClaudeCodeCollector(
        base_url="http://localhost:9",
        token="tok",
        data_dir=root,
        state_path=tmp_path / "state.json",
        heartbeat_seconds=3600.0,
        max_sessions=50,
        http=http2,
        clock=lambda: NOW,
    )
    c2.cycle()
    assert [e["id"] for e in _step_events(http2.batches)] == ids
