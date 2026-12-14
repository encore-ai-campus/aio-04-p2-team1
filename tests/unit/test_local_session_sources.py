"""local_session_sources 단위 테스트 — opencode/goose/crush SQLite 스캔,
시각 파싱, 스키마 부재 방어."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from connector.local_session_sources import (
    _OMP_MAX_FILE_BYTES,
    _epoch_seconds,
    scan_crush,
    scan_goose,
    scan_omp,
    scan_opencode,
)

NOW = time.time()


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    return con


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# _epoch_seconds
# ---------------------------------------------------------------------------


def test_epoch_seconds_numeric_and_text():
    assert _epoch_seconds(0) == 0.0
    assert _epoch_seconds(None) == 0.0
    assert _epoch_seconds(True) == 0.0
    assert _epoch_seconds(1700000000) == 1700000000.0
    # 밀리초 → 초 환산
    assert _epoch_seconds(1700000000000) == 1700000000.0
    assert _epoch_seconds("1700000000000") == 1700000000.0
    # goose 스타일 "YYYY-MM-DD HH:MM:SS" UTC 텍스트
    assert _epoch_seconds("2023-11-14 22:13:20") == 1700000000.0
    # ISO8601
    assert _epoch_seconds("2023-11-14T22:13:20+00:00") == 1700000000.0
    assert _epoch_seconds("2023-11-14T22:13:20Z") == 1700000000.0
    assert _epoch_seconds("garbage") == 0.0


# ---------------------------------------------------------------------------
# opencode
# ---------------------------------------------------------------------------


def _make_opencode_db(root: Path) -> Path:
    db = root / "opencode.db"
    con = _connect(db)
    con.execute(
        "CREATE TABLE session_v2 ("
        " id TEXT PRIMARY KEY, title TEXT, directory TEXT, model TEXT,"
        " time_created INTEGER, time_updated INTEGER,"
        " tokens_input INTEGER, tokens_output INTEGER,"
        " time_busy INTEGER, time_idle INTEGER)"
    )
    con.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            "ses_live",
            "fix the bug",
            "/Users/x/proj",
            json.dumps({"id": "gpt-x", "providerID": "openai"}),
            int((NOW - 300) * 1000),
            int((NOW - 30) * 1000),  # ms epoch
            100,
            50,
            int((NOW - 20) * 1000),
            int((NOW - 40) * 1000),  # busy > idle → working
        ),
    )
    con.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            "ses_old",
            "old session",
            "/Users/x/old",
            None,
            int((NOW - 99999) * 1000),
            int((NOW - 99999) * 1000),
            1,
            1,
            None,
            None,
        ),
    )
    con.commit()
    con.close()
    return db


def test_scan_opencode(tmp_path):
    _make_opencode_db(tmp_path)
    states = scan_opencode(tmp_path, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == "ses_live"
    assert s.title == "fix the bug"
    assert s.project == "proj"
    assert s.model == "gpt-x"
    assert s.status == "working"  # time_busy > time_idle
    assert s.tokens_in == 100 and s.tokens_out == 50
    assert s.event_at


def test_scan_opencode_missing_db(tmp_path):
    assert scan_opencode(tmp_path, NOW) == []


def test_scan_opencode_session_fallback(tmp_path):
    """session_v2가 없으면 레거시 session 테이블을 읽는다."""
    db = tmp_path / "opencode.db"
    con = _connect(db)
    con.execute(
        "CREATE TABLE session ("
        " id TEXT PRIMARY KEY, title TEXT, directory TEXT, model TEXT,"
        " time_created INTEGER, time_updated INTEGER)"
    )
    con.execute(
        "INSERT INTO session VALUES (?,?,?,?,?,?)",
        ("ses_old1", "t", "/a/b", None, 1, int((NOW - 10) * 1000)),
    )
    con.commit()
    con.close()
    states = scan_opencode(tmp_path, NOW)
    assert [s.session_key for s in states] == ["ses_old1"]


# ---------------------------------------------------------------------------
# goose
# ---------------------------------------------------------------------------


def _make_goose_db(root: Path) -> Path:
    db = root / "sessions" / "sessions.db"
    con = _connect(db)
    con.execute(
        "CREATE TABLE sessions ("
        " id TEXT PRIMARY KEY, name TEXT, description TEXT,"
        " working_dir TEXT, created_at TEXT, updated_at TEXT,"
        " provider_name TEXT, model_config_json TEXT,"
        " parent_session_id TEXT, session_type TEXT, archived_at TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER)"
    )
    con.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "gs_live",
            "",
            "goose chat about auth",
            "/Users/x/gooseproj",
            _iso_utc(NOW - 600),
            _iso_utc(NOW - 20),
            "anthropic",
            json.dumps({"model_name": "claude-x"}),
            None,
            "user",
            None,
            10,
            5,
        ),
    )
    # 서브에이전트/아카이브는 제외
    con.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "gs_sub",
            "sub",
            "sub",
            "/x",
            _iso_utc(NOW - 20),
            _iso_utc(NOW - 10),
            None,
            None,
            "gs_live",
            "subagent",
            None,
            1,
            1,
        ),
    )
    con.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "gs_arch",
            "arch",
            "arch",
            "/x",
            _iso_utc(NOW - 20),
            _iso_utc(NOW - 10),
            None,
            None,
            None,
            "user",
            _iso_utc(NOW - 5),
            1,
            1,
        ),
    )
    con.commit()
    con.close()
    return db


def test_scan_goose(tmp_path):
    _make_goose_db(tmp_path)
    states = scan_goose(tmp_path, NOW)
    assert [s.session_key for s in states] == ["gs_live"]
    s = states[0]
    assert s.title == "goose chat about auth"  # name이 비면 description
    assert s.project == "gooseproj"
    assert s.model == "claude-x"
    assert s.tokens_in == 10


def test_scan_goose_missing(tmp_path):
    assert scan_goose(tmp_path, NOW) == []


# ---------------------------------------------------------------------------
# crush
# ---------------------------------------------------------------------------


def _make_crush_project(base: Path, name: str) -> Path:
    proj = base / name
    db = proj / ".crush" / "crush.db"
    con = _connect(db)
    con.execute(
        "CREATE TABLE sessions ("
        " id TEXT PRIMARY KEY, parent_session_id TEXT, title TEXT,"
        " prompt_tokens INTEGER, completion_tokens INTEGER,"
        " updated_at INTEGER, created_at INTEGER)"
    )
    con.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
        (
            f"crush-{name}",
            None,
            f"{name} session",
            7,
            3,
            int(NOW - 15),  # epoch 초
            int(NOW - 100),
        ),
    )
    con.commit()
    con.close()
    return proj


def test_scan_crush(tmp_path):
    root = tmp_path / "crushdata"
    root.mkdir()
    p1 = _make_crush_project(tmp_path, "projA")
    p2 = _make_crush_project(tmp_path, "projB")
    (root / "projects.json").write_text(
        json.dumps(
            [
                {"path": str(p1), "data_dir": ".crush"},
                {"path": str(p2)},  # data_dir 생략 → .crush 기본값
                {"path": ""},  # 깨진 항목은 무시
                "not-a-dict",
            ]
        ),
        encoding="utf-8",
    )
    states = scan_crush(root, NOW)
    assert {s.session_key for s in states} == {"crush-projA", "crush-projB"}
    by_key = {s.session_key: s for s in states}
    assert by_key["crush-projA"].project == "projA"
    assert by_key["crush-projB"].title == "projB session"


def test_scan_crush_missing_registry(tmp_path):
    assert scan_crush(tmp_path, NOW) == []
    (tmp_path / "projects.json").write_text("not json", encoding="utf-8")
    assert scan_crush(tmp_path, NOW) == []


def test_scan_crush_db_schema_drift(tmp_path):
    """sessions 테이블은 있지만 필요한 컬럼이 없으면 빈 결과."""
    root = tmp_path / "crushdata"
    root.mkdir()
    proj = tmp_path / "p"
    db = proj / ".crush" / "crush.db"
    con = _connect(db)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    con.commit()
    con.close()
    (root / "projects.json").write_text(json.dumps([{"path": str(proj)}]), encoding="utf-8")
    assert scan_crush(root, NOW) == []


# ---------------------------------------------------------------------------
# omp (oh my pi) — sessions/<프로젝트>/<ts>_<uuid>.jsonl
# ---------------------------------------------------------------------------


def _omp_fixture(root: Path, project_slug: str = "-proj-foo") -> Path:
    proj = root / "sessions" / project_slug
    proj.mkdir(parents=True)
    return proj


def _write_omp(proj: Path, name: str, lines: list[dict]) -> Path:
    f = proj / name
    f.write_text(
        "\n".join(json.dumps(o, ensure_ascii=False) for o in lines) + "\nnot-json\n",
        encoding="utf-8",
    )
    return f


def test_scan_omp(tmp_path):
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    _write_omp(
        proj,
        "2026-12-05T16-00-00-000Z_01a246f5-4396-7764-9bbd-88aed1ebeb7f.jsonl",
        [
            {"type": "session", "id": "sess-1", "cwd": "/Users/x/myproj", "title": "Fix bug"},
            {"type": "model_change", "model": "opencode-go/deepseek-v4.1-flash"},
            {
                "type": "model_usage",
                "model": "deepseek-v4.1-flash",
                "provider": "opencode-go",
                "usage": {"input": 100, "output": 40},
            },
            {"type": "custom", "customType": "tool_execution_start", "data": {"toolName": "bash"}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done fixing"}],
                },
            },
        ],
    )
    states = scan_omp(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == "sess-1"
    assert s.title == "Fix bug"
    assert s.project == "myproj"
    # model_usage.model이 마지막에 덮어쓴다 — Rust scan_omp와 동일 의미론.
    assert s.model == "deepseek-v4.1-flash"
    assert s.doing == "done fixing"
    assert s.tokens_in == 100
    assert s.tokens_out == 40
    assert s.requests == 1
    assert s.tool_calls == 1
    assert s.status == "working"  # mtime이 방금 — IDLE_SECONDS 이내


def test_scan_omp_stale_and_non_jsonl_skipped(tmp_path):
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    old = _write_omp(proj, "old.jsonl", [{"type": "session", "id": "old-1"}])
    # mtime을 alive 윈도우(600s) 밖으로.
    stale = NOW - 3600
    import os

    os.utime(old, (stale, stale))
    (proj / "notes.txt").write_text('{"type":"session","id":"txt"}', encoding="utf-8")
    (proj / ".hidden.jsonl").write_text('{"type":"session","id":"hid"}', encoding="utf-8")
    # 세션 디렉터리 내부의 서브에이전트 jsonl은 스캔하지 않는다.
    sub = proj / "2026-01-01T00-00-00-000Z_abc"
    sub.mkdir()
    _write_omp(sub, "subagent.jsonl", [{"type": "session", "id": "sub-1"}])
    assert scan_omp(root, NOW) == []


def test_scan_omp_filename_fallback(tmp_path):
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    _write_omp(
        proj,
        "2026-12-05T16-00-00-000Z_deadbeef-1234.jsonl",
        [{"type": "title", "title": "No session line"}],
    )
    states = scan_omp(root, NOW)
    assert len(states) == 1
    assert states[0].session_key == "deadbeef-1234"
    # cwd가 없으면 프로젝트 디렉터리 슬러그.
    assert states[0].project == "-proj-foo"
    assert states[0].title == "No session line"


def test_scan_omp_missing_sessions(tmp_path):
    assert scan_omp(tmp_path, NOW) == []
    (tmp_path / "sessions").write_text("not a dir", encoding="utf-8")
    assert scan_omp(tmp_path, NOW) == []


def test_scan_omp_tolerates_non_dict_tool_data(tmp_path):
    """data가 dict가 아닌 손상 라인이 세션 전체를 버리게 하지 않는다."""
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    _write_omp(
        proj,
        "2026-12-05T16-00-00-000Z_sess-nondict.jsonl",
        [
            {"type": "session", "id": "sess-ok", "cwd": "/Users/x/proj"},
            # data가 문자열 — 예전 구현은 AttributeError로 파일 전체를 버렸다.
            {"type": "custom", "customType": "tool_execution_start", "data": "oops"},
            {"type": "model_usage", "usage": {"input": 5, "output": 3}},
        ],
    )
    states = scan_omp(root, NOW)
    assert len(states) == 1
    assert states[0].session_key == "sess-ok"
    assert states[0].tokens_in == 5
    assert states[0].tool_calls == 1


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlink unsupported")
def test_scan_omp_skips_symlinked_files_and_dirs(tmp_path):
    """sessions/ 아래 심볼릭 링크는 따라가지 않는다(루트 밖 세션 유출 방지)."""
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.jsonl"
    target.write_text('{"type":"session","id":"leak"}\n', encoding="utf-8")
    os.symlink(target, proj / "linked.jsonl")
    # 디렉터리 심볼릭 링크도 프로젝트로 인식하지 않는다.
    os.symlink(outside, root / "sessions" / "-linked-project")
    assert scan_omp(root, NOW) == []


def test_scan_omp_skips_oversize_file(tmp_path):
    """파일 상한을 넘는 트랜스크립트는 읽지 않는다(스파스 파일로 확인)."""
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    big = proj / "2026-12-05T16-00-00-000Z_big.jsonl"
    with big.open("wb") as f:
        f.write(b'{"type":"session","id":"big"}\n')
        f.truncate(_OMP_MAX_FILE_BYTES + 1)
    assert scan_omp(root, NOW) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlink unsupported")
def test_scan_omp_sessions_symlink_not_followed(tmp_path):
    """~/.omp/agent/sessions 자체가 링크면 루트 밖이므로 수집하지 않는다."""
    real = tmp_path / "real"
    proj = _omp_fixture(real)
    _write_omp(proj, "2026-12-05T16-00-00-000Z_sess-1.jsonl", [{"type": "session", "id": "s1"}])
    root = tmp_path / "ompagent"
    root.mkdir()
    os.symlink(real / "sessions", root / "sessions")
    assert scan_omp(root, NOW) == []


def test_scan_omp_oversize_file_does_not_starve_later_files(tmp_path):
    """예산을 넘는 파일은 건너뛰고 다음(작은) 파일은 계속 스캔한다."""
    root = tmp_path / "ompagent"
    proj = _omp_fixture(root)
    small = proj / "2026-12-05T15-00-00-000Z_small.jsonl"
    small.write_text('{"type":"session","id":"small"}\n', encoding="utf-8")
    big = proj / "2026-12-05T16-00-00-000Z_big.jsonl"  # 더 최근 — 먼저 시도된다.
    with big.open("wb") as f:
        f.write(b'{"type":"session","id":"big"}\n')
        f.truncate(_OMP_MAX_FILE_BYTES + 1)
    states = scan_omp(root, NOW)
    assert [s.session_key for s in states] == ["small"]
