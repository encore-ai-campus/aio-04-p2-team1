"""gemini_collector 단위 테스트 — scan_gemini 픽스처(conversations/*.db +
conversation_summaries.db + presence/*.lock), 상태 매핑, ended 감지,
seq 롤백, HTTP 목킹."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from connector.collector_common import _clip, _redact_secrets
from connector.gemini_collector import (
    GeminiCollector,
    _blob_snippet,
    _gemini_db_mtime,
    desktop_conversations_dir,
    scan_gemini,
    scan_gemini_all,
)


@pytest.mark.parametrize(("name", "path", "complete", "expected"), [
    ("agy", "/home/u/.local/bin/agy", True, "running"),
    ("agy", None, True, "unknown"),
    ("agy", "/other/agy", True, "unknown"),
    ("language_server", "/other/language_server", True, "stopped"),
    ("language_server", "/other/language_server", False, "unknown"),
])
def test_linux_antigravity_native_cli_and_helper(name, path, complete, expected):
    from connector.process_snapshot import ProcessInfo
    from connector.scanners.gemini import classify_antigravity_linux_processes

    assert classify_antigravity_linux_processes(
        [ProcessInfo(1, 0, name, path)], complete=complete,
    ) == {"antigravity": expected}


@pytest.mark.parametrize(("rows", "complete", "expected"), [
    ([], True, ("stopped", "stopped")),
    ([], False, ("unknown", "unknown")),
    ([(1, 0, "Antigravity.exe", "C:/u/AppData/Local/Programs/antigravity/Antigravity.exe"),
      (2, 1, "Antigravity.exe", None),
      (3, 1, "language_server.exe",
       "C:/u/AppData/Local/Programs/antigravity/resources/bin/language_server.exe")],
     True, ("stopped", "running")),
    ([(1, 0, "agy.exe", "C:/u/AppData/Local/agy/bin/agy.exe")],
     True, ("running", "stopped")),
    ([(1, 0, "cmd.exe", "C:/cmd.exe"),
      (2, 1, "Antigravity.exe", "C:/u/AppData/Local/Programs/antigravity/Antigravity.exe")],
     True, ("stopped", "running")),
    ([(1, 0, "Antigravity.exe", "C:/u/AppData/Local/Programs/antigravity/Antigravity.exe"),
      (2, 0, "agy.exe", "C:/u/AppData/Local/agy/bin/agy.exe")],
     True, ("running", "running")),
    ([(1, 0, "Antigravity.exe", "C:/u/AppData/Local/Programs/antigravity/Antigravity.exe"),
      (2, 1, "agy.exe", "C:/u/AppData/Local/agy/bin/agy.exe")],
     True, ("stopped", "running")),
    ([(1, 0, "agy.exe", None)], True, ("unknown", "stopped")),
    ([(1, 0, "Antigravity.exe", None)], True, ("stopped", "unknown")),
    ([(1, 0, "agy.exe", "C:/other/agy.exe")], True, ("unknown", "stopped")),
    ([(1, 0, "language_server.exe",
       "C:/u/AppData/Local/Programs/antigravity/resources/bin/language_server.exe")],
     True, ("stopped", "stopped")),
])
def test_antigravity_runtime_separates_app_cli_and_helpers(rows, complete, expected):
    from connector.codex_collector import CodexProcess
    from connector.gemini_collector import classify_antigravity_processes

    result = classify_antigravity_processes((CodexProcess(*row) for row in rows), complete=complete)
    assert (result["antigravity"], result["antigravity-desktop"]) == expected

NOW = time.time()


def _make_conv_db(path: Path, payloads: list[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_payload BLOB)")
    for i, p in enumerate(payloads):
        con.execute("INSERT INTO steps (idx, step_payload) VALUES (?,?)", (i, p))
    con.commit()
    con.close()
    ts = NOW - 10
    os.utime(path, (ts, ts))
    return path


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def _pb_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _pb_ts(seconds: int, nanos: int = 0) -> bytes:
    return _pb_int(1, seconds) + (_pb_int(2, nanos) if nanos else b"")


def _tool_metadata(
    call_id: str,
    name: str,
    *,
    started: int,
    ended: int,
) -> bytes:
    """steps.metadata — 필드 4(도구 호출), 6(시작), 8(종료) 실측 구조."""
    call = _pb_bytes(1, call_id.encode()) + _pb_bytes(2, name.encode())
    call += _pb_bytes(3, b"{}") + _pb_bytes(7, b"encrypted-result")
    return (
        _pb_bytes(4, call)
        + _pb_bytes(6, _pb_ts(started))
        + _pb_bytes(8, _pb_ts(ended, 500_000_000))
    )


def _make_tool_db(path: Path, rows: list[tuple]) -> Path:
    """rows: (idx, status, metadata, error_details). 실측 스키마 전체 사용."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL,"
        " status INTEGER NOT NULL, metadata BLOB, error_details BLOB, step_payload BLOB)"
    )
    for idx, status, metadata, error_details in rows:
        con.execute(
            "INSERT INTO steps (idx, step_type, status, metadata, error_details)"
            " VALUES (?,132,?,?,?)",
            (idx, status, metadata, error_details),
        )
    con.commit()
    con.close()
    ts = NOW - 10
    os.utime(path, (ts, ts))
    return path


def _write_summaries(root: Path, rows: list[tuple]) -> Path:
    """root = conversations dir → summaries db는 root.parent에 둔다."""
    db = root.parent / "conversation_summaries.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE conversation_summaries"
        " (conversation_id TEXT, title TEXT, workspace_uris TEXT)"
    )
    con.executemany("INSERT INTO conversation_summaries VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return db


def _write_lock(root: Path, stem: str, *, mtime: float | None = None) -> Path:
    pdir = root.parent / "presence"
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / f"{stem}.lock"
    path.write_bytes(b"")
    ts = mtime if mtime is not None else NOW - 5
    os.utime(path, (ts, ts))
    return path


# ---------------------------------------------------------------------------
# scan_gemini
# ---------------------------------------------------------------------------


def test_scan_db_with_summary(tmp_path):
    root = tmp_path / "conversations"
    stem = "14659217-c72c-4edb-a1fb-6820e0eb441a"
    _make_conv_db(root / f"{stem}.db", [b"\x00\x01implement the feature\x00\x02"])
    _write_summaries(
        root,
        [(stem, "Fix flaky tests", '["file:///repo/myproj"]')],
    )
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == stem
    assert s.title == "Fix flaky tests"
    assert s.project == "myproj"
    assert s.status == "working"  # db mtime 10s 전 → IDLE_SECONDS 이내
    assert "implement the feature" in s.doing


def test_scan_db_without_summary(tmp_path):
    root = tmp_path / "conversations"
    _make_conv_db(root / "abc.db", [b"\x00some readable text here\x00"])
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    assert states[0].title == ""
    assert states[0].project == ""
    # doing은 blob 스니펫 또는 fallback
    assert states[0].doing


def test_scan_no_steps_table_degrades(tmp_path):
    root = tmp_path / "conversations"
    db = root / "plain.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE other (x INTEGER)")
    con.commit()
    con.close()
    os.utime(db, (NOW - 10, NOW - 10))
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    assert states[0].doing == "gemini session"
    assert states[0].status == "working"


def test_scan_corrupt_db_degrades(tmp_path):
    root = tmp_path / "conversations"
    db = root / "bad.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a sqlite db")
    os.utime(db, (NOW - 10, NOW - 10))
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    assert states[0].doing == "gemini session"


def test_scan_stale_db_skipped(tmp_path):
    root = tmp_path / "conversations"
    db = _make_conv_db(root / "old.db", [b"payload"])
    os.utime(db, (NOW - 700, NOW - 700))
    assert scan_gemini(root, NOW) == []


def test_scan_missing_root(tmp_path):
    assert scan_gemini(tmp_path / "nope", NOW) == []


def test_presence_lock_only_session(tmp_path):
    root = tmp_path / "conversations"
    root.mkdir(parents=True)
    stem = "lockonly-1234"
    _write_lock(root, stem, mtime=NOW - 5)
    _write_summaries(root, [(stem, "Locked conv", '["file:///repo/lockproj"]')])
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == stem
    assert s.title == "Locked conv"
    assert s.project == "lockproj"
    assert s.status == "working"
    assert s.doing == "gemini session"


def test_presence_lock_stale_skipped(tmp_path):
    root = tmp_path / "conversations"
    root.mkdir(parents=True)
    _write_lock(root, "old-lock", mtime=NOW - 700)
    assert scan_gemini(root, NOW) == []


def test_lock_does_not_downgrade_fresh_db(tmp_path):
    root = tmp_path / "conversations"
    stem = "conv1"
    _make_conv_db(
        root / f"{stem}.db",
        [b"\x00fresh db content\x00"],
    )
    # db는 100초 전(rest), lock은 5초 전 — lock이 더 최신이면 working 유지
    db = root / f"{stem}.db"
    os.utime(db, (NOW - 100, NOW - 100))
    _write_lock(root, stem, mtime=NOW - 5)
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    assert states[0].status == "working"


def test_old_lock_does_not_downgrade(tmp_path):
    root = tmp_path / "conversations"
    stem = "conv2"
    _make_conv_db(root / f"{stem}.db", [b"\x00content\x00"])
    # db 5초 전(working), lock 100초 전 — 오래된 lock이 다운그레이드하면 안 됨
    db = root / f"{stem}.db"
    os.utime(db, (NOW - 5, NOW - 5))
    _write_lock(root, stem, mtime=NOW - 100)
    states = scan_gemini(root, NOW)
    assert states[0].status == "working"


def test_blob_snippet():
    assert _blob_snippet(None) == ""
    assert _blob_snippet(b"") == ""
    assert _blob_snippet(b"\x00\x01hello world foo\x00") == "hello world foo"
    # printable run이 없으면 빈 문자열
    assert _blob_snippet(b"\x00\x01\x02\x03") == ""


def test_wal_mtime_keeps_active_session(tmp_path):
    """실제 SQLite 쓰기 프레임이 있는 최신 WAL은 계속 활동 근거다."""
    root = tmp_path / "conversations"
    db = _make_conv_db(root / "walconv.db", [b"\x00\x01wal session work\x00"])
    writer = sqlite3.connect(db)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO steps VALUES(1, ?)", (b"new WAL write",))
        writer.commit()
        os.utime(db, (NOW - 700, NOW - 700))
        wal = root / "walconv.db-wal"
        os.utime(wal, (NOW - 5, NOW - 5))
        assert _gemini_db_mtime(db) == pytest.approx(NOW - 5, abs=1.0)
        states = scan_gemini(root, NOW)
        assert len(states) == 1
        assert states[0].session_key == "walconv"
        assert states[0].status == "working"
    finally:
        writer.close()


@pytest.mark.parametrize("age", [50, 700])
@pytest.mark.parametrize("payload", [
    b"",  # 읽기 연결이 생성할 수 있는 0바이트 WAL
    b"\x37\x7f\x06\x82",  # 불완전한 헤더
    b"\x37\x7f\x06\x82" + b"\x00" * 4 + (4096).to_bytes(4, "big") + b"\x00" * 20,
    # 정상 헤더 뒤 불완전한 첫 프레임
    b"\x37\x7f\x06\x83" + b"\x00" * 4 + (4096).to_bytes(4, "big") + b"\x00" * 4119,
    b"\x00" * 8192,  # 크기만 큰 잘못된 헤더
    b"\x37\x7f\x06\x82" + b"\x00" * 4 + (513).to_bytes(4, "big") + b"\x00" * 8192,
])
def test_empty_or_incomplete_wal_is_not_activity(tmp_path, age, payload):
    db = _make_conv_db(tmp_path / "old.db", [b"old work"])
    os.utime(db, (NOW - age, NOW - age))
    wal = db.with_name(db.name + "-wal")
    wal.write_bytes(payload)
    os.utime(wal, (NOW - 5, NOW - 5))
    assert _gemini_db_mtime(db) == pytest.approx(NOW - age, abs=1.0)
    # 내용이 있는 손상 WAL은 SQLite로 열지 않고 활동 판정만 검증한다.
    if not payload:
        states = scan_gemini(tmp_path, NOW)
        assert [state.status for state in states] == (["rest"] if age == 50 else [])


def test_unreadable_wal_falls_back_to_database_mtime(tmp_path, monkeypatch):
    db = _make_conv_db(tmp_path / "old.db", [b"old work"])
    original_open = Path.open

    def denied(path, *args, **kwargs):
        if path.name.endswith("-wal"):
            raise PermissionError("synthetic WAL read denial")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    assert _gemini_db_mtime(db) == pytest.approx(NOW - 10, abs=1.0)


def test_shm_mtime_alone_is_not_activity(tmp_path):
    """-shm은 wal-index라 reader의 read-mark 갱신으로도 최신화된다 —
    활동 근거에서 제외해 유휴 세션이 영구 '활성'으로 남지 않게 한다."""
    root = tmp_path / "conversations"
    db = _make_conv_db(root / "shmconv.db", [b"\x00\x01old work\x00"])
    # 본체는 50초 전(rest, 60초 생존 범위 안) — -shm만 최신이어도 working이 아니다.
    os.utime(db, (NOW - 50, NOW - 50))
    shm = root / "shmconv.db-shm"
    shm.write_bytes(b"")
    os.utime(shm, (NOW - 5, NOW - 5))
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    assert states[0].status == "rest"


def test_wal_mtime_all_stale_skipped(tmp_path):
    root = tmp_path / "conversations"
    db = _make_conv_db(root / "stale.db", [b"\x00\x01old\x00"])
    wal = root / "stale.db-wal"
    wal.write_bytes(b"")
    for p in (db, wal):
        os.utime(p, (NOW - 700, NOW - 700))
    assert scan_gemini(root, NOW) == []


def test_blob_secret_redacted_in_doing(tmp_path):
    """protobuf blob 안의 KEY=secret 이 doing payload로 새지 않는다."""
    root = tmp_path / "conversations"
    secret = "sk-abc123def456ghi789"
    _make_conv_db(
        root / "sec1.db",
        [b"\x00\x01set OPENAI_API_KEY=" + secret.encode() + b" now\x00"],
    )
    states = scan_gemini(root, NOW)
    assert len(states) == 1
    doing = states[0].doing
    assert secret not in doing
    assert "OPENAI_API_KEY" in doing  # 키 이름은 남기고 값만 마스킹


def test_redact_secrets_unit():
    # KEY=value / "key": "value" / Bearer / JWT / sk- / PEM
    assert "sk-abc123def456" not in _redact_secrets("use OPENAI_API_KEY=sk-abc123def456 now")
    assert "sk-abc123def456" not in _clip("token: sk-abc123def456 end", 200)
    out = _redact_secrets('config {"db_password": "hunter2"}')
    assert "hunter2" not in out and "db_password" in out
    assert "abc.def.ghi" not in _redact_secrets("auth Bearer abc.def.ghi.jkl more")
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"
    )
    assert jwt not in _redact_secrets(f"token {jwt}")
    pem = "-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----"
    assert "MIIB" not in _redact_secrets(f"key {pem} end")
    # 비밀이 아닌 이름은 그대로 — input_tokens=5, token_count, monkey=1
    plain = "input_tokens=5 token_count=9 monkey=1"
    assert _clip(plain, 200) == plain
    # URL userinfo 자격증명 — DATABASE_URL 같이 비밀 키워드 없는 이름으로
    # 들어와도 scheme://user:pass@ 의 password가 마스킹된다.
    url = "postgres://admin:s3cretpw@db.internal:5432/app"
    out = _redact_secrets(f"connect {url} now")
    assert "s3cretpw" not in out
    assert "admin" not in out.split("postgres://", 1)[-1].split("@", 1)[0]
    assert out.startswith("connect postgres://***@db.internal")
    # userinfo 없는 일반 URL은 그대로
    plain_url = "see https://example.com/path for details"
    assert _clip(plain_url, 200) == plain_url
    # 비밀번호 없는 user@host 도 마스킹 (보수적)
    assert "***@" in _redact_secrets("open https://user@example.com now")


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
    root = tmp_path / "conversations"
    root.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    t = {"now": now if now is not None else NOW}
    c = GeminiCollector(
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


def _steps(http):
    return [e for b in http.batches for e in b if e["type"] == "run_step"]


def _make_session(root: Path, stem: str = "conv-1") -> Path:
    return _make_conv_db(
        root / f"{stem}.db",
        [b"\x00\x01working on the task\x00"],
    )


def _gen_row(model_id: str | None, label: str | None) -> bytes:
    """gen_metadata.data — 필드 1(메시지) 안에 19=모델 id, 21=표시명(실측 구조)."""
    inner = _pb_int(3, 1525)
    if model_id is not None:
        inner += _pb_bytes(19, model_id.encode())
    if label is not None:
        inner += _pb_bytes(21, label.encode())
    return _pb_bytes(1, inner)


def _make_gen_db(path: Path, rows: list[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_payload BLOB)")
    con.execute(
        "INSERT INTO steps (idx, step_payload) VALUES (0, ?)", (b"\x00working text here\x00",)
    )
    con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER)")
    for i, data in enumerate(rows):
        con.execute("INSERT INTO gen_metadata VALUES (?,?,?)", (i, data, len(data)))
    con.commit()
    con.close()
    ts = NOW - 10
    os.utime(path, (ts, ts))
    return path


def _usage_gen(model="gemini-4-hydrogen", rid="r1", *, ti=100, out=20,
               cached=60, write=0, thinking=5):
    """Synthetic installed ModelUsageStats; contains no conversation text."""
    usage = b"".join(_pb_int(n, v) for n, v in (
        (2, ti), (3, out), (4, write), (5, cached), (9, thinking), (10, out - thinking),
    ))
    if rid is not None:
        usage += _pb_bytes(11, rid.encode())
    chat = _pb_bytes(4, usage)
    if model:
        chat += _pb_bytes(19, model.encode())
    return _pb_bytes(1, chat)


def _append_usage(path, idx, row):
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO gen_metadata VALUES (?,?,?)", (idx, row, len(row)))
    os.utime(path, (NOW - 1, NOW - 1))


@pytest.mark.parametrize("surface", ["antigravity", "antigravity-cli"])
def test_usage_keeps_gemini_and_claude_separate(surface, tmp_path):
    root = tmp_path / ".gemini" / surface / "conversations"
    first = _usage_gen()
    _make_gen_db(root / "mixed.db", [first, first, _usage_gen(
        "claude-sonnet-5-5-medium", "r2", ti=10, out=7, cached=30, write=4, thinking=2,
    )])
    state = scan_gemini(root, NOW)[0]
    assert state.model == "claude-sonnet-5-5-medium"
    assert (state.tokens_in, state.tokens_out, state.tokens_cached) == (204, 27, 90)
    groups = {t.model: t for t in state.turns}
    assert (groups["gemini-4-hydrogen"].tokens_in,
            groups["gemini-4-hydrogen"].tokens_out) == (160, 20)
    assert groups["claude-sonnet-5-5-medium"].tokens_in == 44
    assert len({t.turn_id for t in state.turns}) == 2
    assert all(t.status == "completed" for t in state.turns)


def test_usage_missing_message_is_unknown_but_proto3_omitted_scalar_is_zero(tmp_path):
    root = tmp_path / "conversations"
    path = _make_gen_db(root / "missing.db", [_gen_row("gemini-4-hydrogen", None)])
    state = scan_gemini(root, NOW)[0]
    assert state.tokens_in is state.tokens_out is state.tokens_cached is None
    # Known usage block with just uncached input: absent proto3 output/cache = 0.
    row = _pb_bytes(1, _pb_bytes(4, _pb_int(2, 12)))
    _append_usage(path, 1, row)
    state = scan_gemini(root, NOW)[0]
    assert (state.tokens_in, state.tokens_out, state.tokens_cached) == (12, 0, 0)
    assert state.turns[0].model == "unknown"  # never inherit the latest session model


@pytest.mark.parametrize("bad", [
    b"\x0a\x10\x00",  # truncated outer wrapper
    _pb_bytes(1, _pb_bytes(4, b"\x10\x80")),  # truncated integer
    _pb_bytes(1, _pb_bytes(4, _pb_int(2, 2) + _pb_int(2, 3))),
    _pb_bytes(1, _pb_bytes(4, _pb_bytes(2, b"not-a-number"))),
    _usage_gen(out=4, thinking=2) + b"\x00",  # corrupt envelope suffix
    _pb_bytes(1, _pb_bytes(4, _pb_int(3, 99) + _pb_int(9, 3) + _pb_int(10, 4))),
    _pb_bytes(1, _pb_bytes(4, _pb_int(2, 1 << 63))),
])
def test_usage_rejects_bad_accounting_without_partial_totals(tmp_path, bad):
    root = tmp_path / "conversations"
    _make_gen_db(root / "bad.db", [_usage_gen(), bad])
    state = scan_gemini(root, NOW)[0]
    assert state.tokens_in is None and state.turns == []
    assert state.model  # other observations survive accounting failure


def test_usage_conflicting_response_id_is_not_summed(tmp_path):
    root = tmp_path / "conversations"
    _make_gen_db(root / "bad.db", [_usage_gen(), _usage_gen(ti=101)])
    assert scan_gemini(root, NOW)[0].tokens_in is None


def test_usage_without_response_id_and_scan_limit(tmp_path, monkeypatch):
    from connector.scanners import gemini

    root = tmp_path / "conversations"
    _make_gen_db(root / "no-id.db", [_usage_gen(rid=None), _usage_gen(rid=None)])
    assert scan_gemini(root, NOW)[0].tokens_in == 320
    monkeypatch.setattr(gemini, "_USAGE_MAX_ROWS", 1)
    assert scan_gemini(root, NOW)[0].tokens_in is None


def test_many_generations_use_bounded_model_counters(tmp_path):
    root = tmp_path / "conversations"
    _make_gen_db(root / "long.db", [_usage_gen(rid=f"r{i}") for i in range(1005)])
    state = scan_gemini(root, NOW)[0]
    assert len(state.turns) == 1
    assert state.tokens_in == 160 * 1005


def test_known_zero_survives_accounting_event(tmp_path):
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "zero.db", [_usage_gen(ti=10, out=0, thinking=0, cached=0)])
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert usage[0]["payload"]["usage"] == {
        "input_tokens": 10, "output_tokens": 0, "cached_tokens": 0,
    }


@pytest.mark.parametrize("limit,value", [
    ("_USAGE_MAX_BYTES", 1), ("_USAGE_MAX_ROW_BYTES", 1), ("_USAGE_MAX_MODELS", 0),
])
def test_usage_budget_failure_preserves_unknown(tmp_path, monkeypatch, limit, value):
    from connector.scanners import gemini

    root = tmp_path / "conversations"
    _make_gen_db(root / "limited.db", [_usage_gen()])
    monkeypatch.setattr(gemini, limit, value)
    assert scan_gemini(root, NOW)[0].tokens_in is None


def test_usage_reads_uncheckpointed_wal_and_releases_read_transaction(tmp_path):
    from connector.scanners.gemini import _gemini_usage

    path = _make_gen_db(tmp_path / "conversations" / "wal.db", [_usage_gen()])
    with sqlite3.connect(path) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("INSERT INTO gen_metadata VALUES(1,?,?)", (
            _usage_gen(rid="r2"), len(_usage_gen(rid="r2")),
        ))
        writer.commit()
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as reader:
            groups = _gemini_usage(reader, {"gen_metadata"}, "wal")
            assert groups[0].tokens_in == 320
            assert not reader.in_transaction


def test_readonly_empty_wal_does_not_reactivate_or_replay_history(tmp_path):
    """시험 DB에서 조회 부산물 → 무전송, 실제 쓰기 → 새 차액만 전송."""
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "historical.db", [_usage_gen()])
    setup = sqlite3.connect(path)
    try:
        assert setup.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        setup.close()
    os.utime(path, (NOW - 86400, NOW - 86400))

    reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert reader.execute("SELECT COUNT(*) FROM gen_metadata").fetchone()[0] == 1
        wal = path.with_name(path.name + "-wal")
        assert wal.exists() and wal.stat().st_size == 0
        collector.cycle()
        assert http.batches == []
        assert collector.state.sessions == {}
        assert collector.seed_accounting_baseline(
            scan_gemini(root, NOW, include_inactive=True),
        ) == 1
        collector.cycle()
        assert http.batches == []

        writer = sqlite3.connect(path)
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            row = _usage_gen(rid="new", ti=9, out=6, cached=2)
            writer.execute("INSERT INTO gen_metadata VALUES(1,?,?)", (row, len(row)))
            writer.commit()
            assert wal.stat().st_size > 32
            collector.cycle()
            restarted, _, _ = _collector(tmp_path, http)
            restarted.cycle()
            usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
            assert len(usage) == 1
            assert usage[0]["payload"]["usage"] == {
                "input_tokens": 11, "output_tokens": 6, "cached_tokens": 2,
            }
        finally:
            writer.close()
    finally:
        reader.close()


def test_usage_transport_failure_and_source_counter_rewind(tmp_path):
    http = FakeHTTP(fail=True)
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "rewind.db", [_usage_gen()])
    collector.cycle()
    assert collector.state.sessions["rewind"].turn_usage == {}
    http.fail = False
    collector.cycle()
    with sqlite3.connect(path) as con:
        row = _usage_gen(ti=90)
        con.execute("UPDATE gen_metadata SET data=?,size=? WHERE idx=0", (row, len(row)))
    collector.cycle()
    with sqlite3.connect(path) as con:
        row = _usage_gen(ti=105)
        con.execute("UPDATE gen_metadata SET data=?,size=? WHERE idx=0", (row, len(row)))
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 2
    assert usage[-1]["payload"]["usage"] == {
        "input_tokens": 5, "output_tokens": 0, "cached_tokens": 0,
    }


def test_model_usage_deltas_survive_restart_and_model_switch(tmp_path):
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "mixed.db", [_usage_gen()])
    collector.cycle()
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 1
    assert usage[0]["payload"]["response_model"] == "gemini-4-hydrogen"
    assert usage[0]["payload"]["usage"] == {
        "input_tokens": 160, "output_tokens": 20, "cached_tokens": 60,
    }
    _append_usage(path, 1, _usage_gen("claude-sonnet-5-5-medium", "r2", ti=10))
    collector.cycle()
    restarted, _, _ = _collector(tmp_path, http)
    restarted.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 2
    assert usage[-1]["payload"]["response_model"] == "claude-sonnet-5-5-medium"
    assert usage[0]["run_id"] == usage[1]["run_id"] == "mixed"
    assert not any(e["run_id"].startswith("antigravity-usage:")
                   for b in http.batches for e in b)
    _append_usage(path, 2, _usage_gen("gemini-4-hydrogen", "r3", ti=9, out=6, cached=2))
    restarted.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert usage[-1]["payload"]["response_model"] == "gemini-4-hydrogen"
    assert usage[-1]["payload"]["usage"] == {
        "input_tokens": 11, "output_tokens": 6, "cached_tokens": 2,
    }
    assert usage[0]["run_id"] == usage[-1]["run_id"]


def test_usage_partial_rejection_retries_same_event(tmp_path):
    class RejectOnce(FakeHTTP):
        rejected = False

        def post_batch(self, events):
            result = super().post_batch(events)
            if not self.rejected and any(e["type"] == "usage_reported" for e in events):
                for event, answer in zip(events, result["results"], strict=True):
                    if event["type"] == "usage_reported":
                        answer["status"] = "rejected"
                self.rejected = True
            return result

    http = RejectOnce()
    collector, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "retry.db", [_usage_gen()])
    assert collector.cycle()["rejected"] == 1
    assert collector.cycle()["rejected"] == 0
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 2
    assert usage[0] == usage[1]
    collector.cycle()
    assert len([e for b in http.batches for e in b if e["type"] == "usage_reported"]) == 2


def test_persistent_baseline_survives_cleanup_and_cutover_activity(tmp_path):
    from connector.collector_common import save_state

    http = FakeHTTP()
    collector, root, clock = _collector(tmp_path, http)
    path = _make_gen_db(root / "mixed.db", [
        _usage_gen(), _usage_gen("claude-sonnet-5-5-medium", "c1", ti=10),
    ])
    assert collector.seed_accounting_baseline(scan_gemini(root, NOW)) == 2
    # New Gemini activity happens AFTER capture and BEFORE the very first cycle.
    _append_usage(path, 2, _usage_gen(rid="g2", ti=9, out=6, cached=2))
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 1
    assert usage[0]["payload"]["response_model"] == "gemini-4-hydrogen"
    assert usage[0]["payload"]["usage"] == {
        "input_tokens": 11, "output_tokens": 6, "cached_tokens": 2,
    }
    assert not any(e["run_id"].startswith("antigravity-usage:")
                   for b in http.batches for e in b)
    collector.state.sessions["mixed"].ended = True
    collector.state.sessions["mixed"].last_push = NOW - 31 * 86400
    save_state(collector._state_path, collector.state, now=NOW)
    assert "mixed" not in collector.state.sessions
    assert len(collector.state.accounting_usage) == 2
    restored, _, _ = _collector(tmp_path, http)
    restored.cycle()
    assert len([e for b in http.batches for e in b if e["type"] == "usage_reported"]) == 1
    assert clock["now"] == NOW


def test_no_completed_accounting_runs_even_with_zero_initial_usage(tmp_path):
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "old.db", [_usage_gen(), _usage_gen("claude-sonnet-5-5", "c1")])
    collector.seed_accounting_baseline(scan_gemini(root, NOW))
    collector.cycle()
    events = [e for b in http.batches for e in b]
    assert not any(e["type"] == "usage_reported" for e in events)
    assert not any(e["payload"].get("status") == "completed" for e in events)
    assert {e["run_id"] for e in events} == {"old"}


def test_outbox_replays_exact_event_after_lost_ack_restart_and_growth(tmp_path):
    class LostAck(FakeHTTP):
        lost = False

        def post_batch(self, events):
            response = super().post_batch(events)
            if any(e["type"] == "usage_reported" for e in events) and not self.lost:
                self.lost = True
                return None  # Server might have accepted it; client cannot know.
            return response

    http = LostAck()
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "lost.db", [_usage_gen()])
    collector.cycle()
    assert len(collector.state.accounting_outbox) == 1
    _append_usage(path, 1, _usage_gen(rid="new", ti=2, out=6, cached=1))
    restored, _, _ = _collector(tmp_path, http)
    restored.cycle()
    restored.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 3
    assert usage[0] == usage[1]
    assert usage[2]["payload"]["usage"] == {
        "input_tokens": 3, "output_tokens": 6, "cached_tokens": 1,
    }
    assert restored.state.accounting_outbox == {}


def test_accounting_requires_durable_storage_before_http(tmp_path, monkeypatch):
    from connector import collector_common

    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "no-disk.db", [_usage_gen()])

    def denied(*args, **kwargs):
        raise PermissionError("synthetic disk failure")

    monkeypatch.setattr(collector_common, "save_state", denied)
    collector.cycle()
    assert not any(e["type"] == "usage_reported" for b in http.batches for e in b)
    assert collector.state.accounting_usage == {}


def test_inactive_baseline_scan_is_complete_and_failure_is_not_zero(tmp_path):
    root = tmp_path / "conversations"
    path = _make_gen_db(root / "inactive.db", [_usage_gen()])
    os.utime(path, (NOW - 86400, NOW - 86400))
    assert scan_gemini(root, NOW) == []
    old = scan_gemini(root, NOW, max_sessions=0, include_inactive=True)
    assert old[0].tokens_in == 160
    with sqlite3.connect(path) as con:
        con.execute("UPDATE gen_metadata SET data=?", (b"\x0a\x80",))
    with pytest.raises(ValueError, match="incomplete"):
        scan_gemini(root, NOW, max_sessions=0, include_inactive=True)


def test_repeated_preparation_cannot_swallow_a_new_post_cutover_model(tmp_path):
    http = FakeHTTP()
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "new-model.db", [_usage_gen()])
    assert collector.seed_accounting_baseline(scan_gemini(root, NOW)) == 1
    _append_usage(path, 1, _usage_gen("claude-sonnet-5-5", "c1", ti=2, out=6, cached=1))
    assert collector.seed_accounting_baseline(scan_gemini(root, NOW)) == 0
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len(usage) == 1
    assert usage[0]["payload"]["response_model"] == "claude-sonnet-5-5"
    assert usage[0]["payload"]["usage"]["input_tokens"] == 3


def test_partial_model_ack_preserves_other_model_outbox(tmp_path):
    class Partial(FakeHTTP):
        rejected_id = None

        def post_batch(self, events):
            result = super().post_batch(events)
            if self.rejected_id is None:
                for event, answer in zip(events, result["results"], strict=True):
                    if (event["type"] == "usage_reported"
                            and event["payload"]["response_model"].startswith("claude-")):
                        answer["status"] = "rejected"
                        self.rejected_id = event["id"]
            return result

    http = Partial()
    collector, root, _ = _collector(tmp_path, http)
    path = _make_gen_db(root / "partial.db", [_usage_gen(), _usage_gen("claude-sonnet-5-5", "c1")])
    assert collector.cycle()["rejected"] == 1
    assert len(collector.state.accounting_usage) == 1
    assert len(collector.state.accounting_outbox) == 1
    pending = next(iter(collector.state.accounting_outbox.values()))["event"]
    _append_usage(path, 2, _usage_gen(rid="g2", ti=2, out=6, cached=1))
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert len([e for e in usage if e["id"] == pending["id"]]) == 2
    assert [e for e in usage if e["id"] == pending["id"]] == [pending, pending]
    gemini = [e for e in usage if e["payload"]["response_model"].startswith("gemini-")]
    assert len(gemini) == 2
    assert sum(e["payload"]["usage"]["input_tokens"] for e in gemini) == 163
    assert collector.state.accounting_outbox == {}


@pytest.mark.parametrize("failure", ["missing", "extra", "bad-id", "unresolved"])
def test_malformed_accounting_ack_keeps_durable_outbox(tmp_path, failure):
    class BadAck(FakeHTTP):
        def post_batch(self, events):
            response = super().post_batch(events)
            if any(e["type"] == "usage_reported" for e in events):
                if failure == "missing":
                    return {}
                if failure == "extra":
                    response["results"].append(None)
                if failure == "bad-id":
                    response["results"][0]["event_id"] = []
                if failure == "unresolved":
                    response["results"][0]["status"] = "unresolved"
            return response

    http = BadAck()
    collector, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "bad-ack.db", [_usage_gen()])
    collector.cycle()
    assert len(collector.state.accounting_outbox) == 1
    assert collector.state.accounting_usage == {}
    collector.cycle()
    usage = [e for b in http.batches for e in b if e["type"] == "usage_reported"]
    assert usage[0] == usage[1]
    assert not {"title", "doing", "requested_model", "model_label"} & usage[0]["payload"].keys()


def test_scan_reads_model_id_from_gen_metadata(tmp_path):
    root = tmp_path / "conversations"
    _make_gen_db(
        root / "m1.db",
        [_gen_row("gemini-4-hydrogen", "Gemini 4 Hydrogen (High)")],
    )
    states = scan_gemini(root, NOW)
    assert [s.model for s in states] == ["gemini-4-hydrogen"]


def test_scan_model_falls_back_to_earlier_row_id(tmp_path):
    """실측: 마지막 행에는 모델 id 없이 표시명만 있는 경우가 있다."""
    root = tmp_path / "conversations"
    _make_gen_db(
        root / "m2.db",
        [
            _gen_row("gemini-4-hydrogen", "Gemini 4 Hydrogen (High)"),
            _gen_row(None, "Gemini 4 Hydrogen (High)"),
        ],
    )
    assert scan_gemini(root, NOW)[0].model == "gemini-4-hydrogen"


def test_scan_model_uses_label_when_no_id(tmp_path):
    root = tmp_path / "conversations"
    _make_gen_db(root / "m3.db", [_gen_row(None, "Gemini 4 Hydrogen (High)")])
    assert scan_gemini(root, NOW)[0].model == "Gemini 4 Hydrogen (High)"


def test_scan_model_ignores_non_model_text(tmp_path):
    """모델 id 형식이 아닌 값(공백·개행 포함 본문 조각)은 버린다."""
    root = tmp_path / "conversations"
    _make_gen_db(root / "m4.db", [_gen_row("secret prompt text\nwith newline", None)])
    assert scan_gemini(root, NOW)[0].model == ""


def test_scan_without_gen_metadata_has_empty_model(tmp_path):
    root = tmp_path / "conversations"
    _make_conv_db(root / "m5.db", [b"\x00some readable text here\x00"])
    assert scan_gemini(root, NOW)[0].model == ""


def test_collector_emits_response_model(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _make_gen_db(root / "conv-1.db", [_gen_row("gemini-4-hydrogen", "Gemini 4 Hydrogen (High)")])
    c.cycle()
    payloads = [e["payload"] for b in http.batches for e in b if e["type"] != "run_step"]
    models = {p.get("response_model") for p in payloads}
    assert "gemini-4-hydrogen" in models


def test_run_step_completed(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _make_tool_db(
        root / "conv-1.db",
        [(0, 3, _tool_metadata("call_1", "read_file", started=1795097009, ended=1795097009), b"")],
    )
    counts = c.cycle()
    assert counts["steps"] == 1
    p = _steps(http)[0]["payload"]
    assert p["step_key"] == "call_1" and p["name"] == "read_file" and p["kind"] == "tool"
    assert p["status"] == "completed"
    assert p["started_at"] == "2026-11-19T14:03:29.000Z"
    assert p["ended_at"] == "2026-11-19T14:03:29.500Z"
    assert p["duration_ms"] == 500
    assert p["attempt"] is None
    assert p["error"] is None
    assert p["result_summary"] is None  # 결과 본문은 암호문 — 비운다


def test_run_step_failed_and_attempts(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    err = _pb_bytes(2, b"file does not exist")
    _make_tool_db(
        root / "conv-1.db",
        [
            (
                0,
                3,
                _tool_metadata("call_1", "run_command", started=1795097009, ended=1795097009),
                b"",
            ),
            (
                1,
                7,
                _tool_metadata("call_2", "run_command", started=1795097010, ended=1795097010),
                err,
            ),
        ],
    )
    c.cycle()
    steps = _steps(http)
    assert [(s["payload"]["name"], s["payload"]["attempt"]) for s in steps] == [
        ("run_command", None),
        ("run_command", None),
    ]
    assert steps[0]["payload"]["status"] == "completed"
    assert steps[1]["payload"]["status"] == "failed"
    assert steps[1]["payload"]["error"] == "file does not exist"


def test_cycle_first_emit(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _make_session(root)
    _write_summaries(root, [("conv-1", "My conv", '["file:///repo/gemproj"]')])

    counts = c.cycle()
    assert counts["sessions"] == 1
    assert len(http.batches) == 1
    events = http.batches[0]
    types = _types(events)
    assert "session_started" in types
    assert "run_state_changed" in types
    # gemini 스캔은 토큰을 수집하지 않으므로 usage_reported는 emit되지 않는다
    assert "usage_reported" not in types
    rsc = next(e for e in events if e["type"] == "run_state_changed")
    assert rsc["payload"]["status"] == "running"
    assert rsc["session_id"] == "conv-1" and rsc["run_id"] == "conv-1"
    assert rsc["payload"]["client_name"] == "antigravity"
    assert rsc["payload"]["provider_family"] == "google"
    assert rsc["payload"]["surface"] == "antigravity-cli"
    assert rsc["project_id"] == "gemproj"
    assert "working on the task" in (rsc["payload"]["doing"] or "")
    assert all(e["id"].startswith("gemini-") for e in events)
    assert c.state.sessions["conv-1"].seq >= 2


def test_cycle_no_change_skips(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _make_session(root)
    c.cycle()
    n_batches = len(http.batches)
    t["now"] += 5
    counts = c.cycle()
    assert counts["skipped"] == 1
    assert len(http.batches) == n_batches


def test_cycle_heartbeat_reemits(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http, heartbeat_seconds=10.0)
    _make_session(root)
    c.cycle()
    t["now"] += 20
    counts = c.cycle()
    assert counts["emitted"] == 1
    assert _types(http.batches[-1]) == ["run_state_changed"]


def test_cycle_session_ended_once_and_reappear(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    path = _make_session(root)
    c.cycle()
    base_batches = len(http.batches)

    path.unlink()
    t["now"] += 5
    counts = c.cycle()
    assert counts["ended"] == 1
    last = http.batches[-1]
    assert _types(last) == ["session_ended"]
    assert c.state.sessions["conv-1"].ended is True

    t["now"] += 5
    c.cycle()
    assert len(http.batches) == base_batches + 1

    _make_session(root)
    t["now"] += 5
    c.cycle()
    last = http.batches[-1]
    assert "session_started" in _types(last)
    assert c.state.sessions["conv-1"].ended is False


def test_cycle_post_failure_rolls_back(tmp_path):
    http = FakeHTTP(fail=True)
    c, root, _ = _collector(tmp_path, http)
    _make_session(root)
    c.cycle()
    assert http.batches == []
    assert c.state.sessions["conv-1"].seq == 0
    http.fail = False
    c.cycle()
    events = http.batches[0]
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("gemini-") for i in ids)


def test_cycle_multiple_sessions_isolated(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _make_conv_db(root / "a.db", [b"\x00aaa task\x00"])
    _make_conv_db(root / "b.db", [b"\x00bbb task\x00"])
    c.cycle()
    events = http.batches[0]
    sessions = {e["session_id"] for e in events}
    assert sessions == {"a", "b"}
    assert c.state.sessions["a"].seq > 0
    assert c.state.sessions["b"].seq > 0


def test_desktop_folder_is_classified_as_desktop_app(tmp_path):
    """~/.gemini/antigravity(데스크톱)는 antigravity-desktop/desktop-app, CLI는 기본값."""
    desktop = tmp_path / ".gemini" / "antigravity" / "conversations"
    cli = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    _make_conv_db(desktop / "d1.db", [b"x"])
    _make_conv_db(cli / "c1.db", [b"x"])
    d = scan_gemini(desktop, NOW)[0]
    c = scan_gemini(cli, NOW)[0]
    assert (d.client_name, d.surface, d.evidence) == (
        "antigravity-desktop", "desktop-app", "antigravity-desktop")
    assert (c.client_name, c.surface, c.evidence) == ("", "", "")


def test_scan_gemini_all_reads_cli_and_desktop(tmp_path):
    desktop = tmp_path / ".gemini" / "antigravity" / "conversations"
    cli = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    _make_conv_db(desktop / "d1.db", [b"x"])
    _make_conv_db(cli / "c1.db", [b"x"])
    assert desktop_conversations_dir(cli) == desktop
    got = {s.session_key: s.client_name for s in scan_gemini_all(cli, NOW)}
    assert got == {"c1": "", "d1": "antigravity-desktop"}


def test_scan_gemini_all_without_desktop_folder_or_custom_root(tmp_path):
    cli = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    _make_conv_db(cli / "c1.db", [b"x"])
    assert [s.session_key for s in scan_gemini_all(cli, NOW)] == ["c1"]
    custom = tmp_path / "custom"
    _make_conv_db(custom / "z.db", [b"x"])
    assert desktop_conversations_dir(custom) is None
    assert [s.session_key for s in scan_gemini_all(custom, NOW)] == ["z"]


def test_collector_keeps_desktop_client_name_in_events(tmp_path):
    """전용 수집기도 데스크톱 세션의 client_name(antigravity-desktop)을 그대로 보낸다."""
    desktop = tmp_path / ".gemini" / "antigravity" / "conversations"
    _make_conv_db(desktop / "d1.db", [b"x"])
    http = FakeHTTP()
    c = GeminiCollector(
        base_url="http://localhost:9",
        token="tok",
        data_dir=desktop,
        state_path=tmp_path / "state.json",
        heartbeat_seconds=3600.0,
        max_sessions=50,
        http=http,
        clock=lambda: NOW,
    )
    c.cycle()
    started = [e for b in http.batches for e in b if e["type"] == "session_started"]
    assert started and started[0]["payload"]["client_name"] == "antigravity-desktop"
    assert started[0]["payload"]["surface"] == "desktop-app"


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Gemini 4 Hydrogen (High)", "high"),
        ("Gemini 4 Carbon (Medium)", "medium"),
        ("Gemini 4 Hydrogen (low)", "low"),
        ("Gemini 4 Hydrogen (Ultra)", ""),  # 미관측 단계는 추측하지 않는다
        ("Gemini 4 Hydrogen", ""),
    ],
)
def test_scan_effort_from_model_label(tmp_path, label, expected):
    root = tmp_path / "conversations"
    stem = "14659217-c72c-4edb-a1fb-6820e0eb441a"
    _make_gen_db(root / f"{stem}.db", [_gen_row("gemini-4-hydrogen", label)])
    states = scan_gemini(root, NOW)
    assert states[0].model == "gemini-4-hydrogen"
    assert states[0].effort == expected
