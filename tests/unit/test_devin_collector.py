"""devin_collector 단위 테스트 — scan_devin 픽스처, 상태 매핑,
delta 계산, ended 감지, 상태 파일 왕복, HTTP 목킹."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from connector.collector_common import SessionSnapshot
from connector.devin_collector import (
    CollectorState,
    DevinCollector,
    DevinSessionState,
    SessionTrack,
    _devin_step_scan,
    _event_id,
    _signature,
    load_state,
    run_status_for,
    save_state,
    scan_devin,
)

NOW = time.time()


def _write_transcript(root: Path, stem: str, steps: list, *, mtime: float | None = None) -> Path:
    tdir = root / "transcripts"
    tdir.mkdir(parents=True, exist_ok=True)
    path = tdir / f"{stem}.json"
    path.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    ts = mtime if mtime is not None else NOW - 10
    os.utime(path, (ts, ts))
    return path


def _write_lock(root: Path, stem: str) -> None:
    ldir = root / "session_locks"
    ldir.mkdir(parents=True, exist_ok=True)
    (ldir / f"{stem}.lock").write_text("", encoding="utf-8")


def _remove_lock(root: Path, stem: str) -> None:
    (root / "session_locks" / f"{stem}.lock").unlink(missing_ok=True)


def _agent_step(
    msg: str,
    *,
    model: str | None = None,
    metrics: dict | None = None,
    tool_calls: list | None = None,
    observation: object = None,
) -> dict:
    step: dict = {"source": "agent", "message": msg}
    if model:
        step["model_name"] = model
    if metrics:
        step["metrics"] = metrics
    if tool_calls is not None:
        step["tool_calls"] = tool_calls
    if observation is not None:
        step["observation"] = observation
    return step


def _user_step(msg: str) -> dict:
    return {"source": "user", "message": msg}


# ---------------------------------------------------------------------------
# scan_devin
# ---------------------------------------------------------------------------


def test_scan_transcript_with_lock(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(
        root,
        "sess1",
        [
            _user_step("fix the flaky test"),
            _agent_step(
                "looking at it",
                model="devin-x",
                metrics={"prompt_tokens": 100, "completion_tokens": 20},
            ),
            _agent_step("done-ish", metrics={"prompt_tokens": 50, "completion_tokens": 10}),
        ],
    )
    _write_lock(root, "sess1")

    states = scan_devin(root, NOW)
    assert len(states) == 1
    s = states[0]
    assert s.session_key == "sess1"
    assert s.title == "fix the flaky test"
    assert s.status == "working"  # mtime 10s 전 → IDLE_SECONDS 이내
    assert s.model == "devin-x"
    # metrics는 step별 비누적 — 합산
    assert s.tokens_in == 150
    assert s.tokens_out == 30
    assert s.requests == 2


def test_scan_no_lock_not_returned(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(root, "sess1", [_user_step("hi")])
    # lock 없음 → 활성 아님
    states = scan_devin(root, NOW)
    assert states == []


def test_scan_missing_locks_dir_treats_all_ended(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(root, "sess1", [_user_step("hi")])
    # session_locks 디렉터리 자체가 없으면 transcript 수집 안 함
    assert scan_devin(root, NOW) == []


def test_scan_stale_transcript_skipped(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(root, "old1", [_user_step("hi")], mtime=NOW - 700)
    _write_lock(root, "old1")
    assert scan_devin(root, NOW) == []


def test_decision_detection_pending_ask(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(
        root,
        "sessd",
        [
            _user_step("deploy it?"),
            _agent_step(
                "",
                tool_calls=[{"function_name": "ask_user_question"}],
                # observation 없음 → pending decision
            ),
        ],
    )
    _write_lock(root, "sessd")
    states = scan_devin(root, NOW)
    assert len(states) == 1
    assert states[0].status == "decision"
    # 메시지가 없으면 doing은 pending tool 이름으로 폴백
    assert states[0].doing == "ask_user_question"


def test_decision_cleared_when_observation_present(tmp_path):
    root = tmp_path / "devin"
    _write_transcript(
        root,
        "sessd2",
        [
            _user_step("go"),
            _agent_step(
                "answered",
                tool_calls=[{"function_name": "ask_user_question"}],
                observation={"result": "prod"},
            ),
        ],
    )
    _write_lock(root, "sessd2")
    states = scan_devin(root, NOW)
    assert states[0].status == "working"


def test_step_scan_no_metrics_gives_none():
    scan = _devin_step_scan([_agent_step("hi")])
    assert scan["tokens_in"] is None
    assert scan["requests"] is None


def test_sessions_db_and_subagents(tmp_path):
    root = tmp_path / "devin"
    db = root / "sessions.db"
    root.mkdir(parents=True, exist_ok=True)
    # scan_devin은 transcripts/ 디렉터리가 없으면 조기 반환한다(port 동작)
    (root / "transcripts").mkdir()
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE sessions (id TEXT, title TEXT, working_directory TEXT,"
        " last_activity_at REAL, model TEXT, hidden INTEGER)"
    )
    con.execute("CREATE TABLE subagent_heads (session_id TEXT, agent_id TEXT, updated_at REAL)")
    con.execute(
        "INSERT INTO sessions VALUES ('sid1','DB title','/repo/proj',?, 'devin-slug', 0)",
        (NOW - 5,),
    )
    con.execute("INSERT INTO subagent_heads VALUES ('sid1','abcd1234',?)", (NOW - 3,))
    con.commit()
    con.close()

    states = scan_devin(root, NOW)
    by_key = {s.session_key: s for s in states}
    assert "sid1" in by_key
    assert by_key["sid1"].project == "proj"
    assert by_key["sid1"].requested_model == "devin-slug"
    # transcript enrich가 model을 못 채우면 requested_model만 남는다
    assert "sid1:sub:abcd1234" in by_key
    sub = by_key["sid1:sub:abcd1234"]
    assert sub.status == "working"  # updated_at 3초 전 → busy
    # 부모는 subagent busy로 rest→working 승격 대상(이미 working일 수 있음)


def test_sessions_db_corrupt_degrades(tmp_path):
    root = tmp_path / "devin"
    root.mkdir(parents=True, exist_ok=True)
    (root / "transcripts").mkdir()
    (root / "sessions.db").write_bytes(b"not a sqlite db")
    # transcript도 없으면 빈 결과 — 예외 없이 종료
    assert scan_devin(root, NOW) == []


def test_run_status_mapping():
    assert run_status_for("working") == "running"
    assert run_status_for("decision") == "waiting_input"
    assert run_status_for("rest") == "idle"
    assert run_status_for("bogus") == "unknown"
    # 종결 상태는 절대 매핑하지 않는다 — Devin 세션은 재개 가능
    for s in ("completed", "failed", "cancelled"):
        assert run_status_for(s) == "unknown"


# ---------------------------------------------------------------------------
# 상태 파일
# ---------------------------------------------------------------------------


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    st = CollectorState()
    st.sessions["s1"] = SessionTrack(
        seq=7,
        last_push=float(NOW),
        sig="a|b",
        ended=True,
        tokens_in=100,
        tokens_out=50,
        requests=3,
        tool_calls=9,
        title="t",
        status="rest",
        doing="d",
        project="p",
        model="m",
        requested_model="rm",
    )
    save_state(path, st, now=NOW)
    loaded = load_state(path)
    tr = loaded.sessions["s1"]
    assert tr.seq == 7 and tr.ended is True
    assert tr.tokens_in == 100 and tr.tokens_out == 50
    assert tr.requests == 3 and tr.tool_calls == 9
    assert tr.sig == "a|b"
    assert tr.title == "t" and tr.project == "p"


def test_load_state_missing_or_corrupt(tmp_path):
    assert load_state(tmp_path / "nope.json").sessions == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid collector state"):
        load_state(bad)


def test_event_id_deterministic():
    a = _event_id("s", "run_state_changed", "running", 3, "sig-a")
    b = _event_id("s", "run_state_changed", "running", 3, "sig-a")
    c = _event_id("s", "run_state_changed", "running", 4, "sig-a")
    d = _event_id("s", "run_state_changed", "running", 3, "sig-b")
    assert a == b and a != c and a != d
    assert a.startswith("devin-")


def test_signature_ignores_tokens():
    s1 = DevinSessionState(session_key="k", status="working", doing="a", title="t", project="p")
    s2 = DevinSessionState(
        session_key="k",
        status="working",
        doing="a",
        title="t",
        project="p",
        tokens_in=999,
        tokens_out=1,
    )
    assert _signature(s1) == _signature(s2)
    s3 = DevinSessionState(session_key="k", status="rest", doing="a", title="t", project="p")
    assert _signature(s1) != _signature(s3)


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
    root = tmp_path / "devin"
    root.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    t = {"now": now if now is not None else NOW}
    c = DevinCollector(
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


def test_cycle_first_emit(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    _write_transcript(
        root,
        "s1",
        [
            _user_step("hello task"),
            _agent_step(
                "working", model="m1", metrics={"prompt_tokens": 100, "completion_tokens": 40}
            ),
        ],
    )
    _write_lock(root, "s1")

    counts = c.cycle()
    assert counts["sessions"] == 1
    assert len(http.batches) == 1
    events = http.batches[0]
    types = _types(events)
    assert "session_started" in types
    assert "run_state_changed" in types
    assert "usage_reported" in types
    # run_state_changed status 매핑
    rsc = next(e for e in events if e["type"] == "run_state_changed")
    assert rsc["payload"]["status"] == "running"
    assert rsc["session_id"] == "s1" and rsc["run_id"] == "s1"
    assert rsc["payload"]["provider_family"] == "cognition"
    assert rsc["payload"]["surface"] == "devin-cli"
    # 첫 usage_reported는 전체 누적을 델타로 (이전 emit 없음 → 0 기준)
    usage = next(e for e in events if e["type"] == "usage_reported")
    assert usage["payload"]["usage"]["input_tokens"] == 100
    assert usage["payload"]["usage"]["output_tokens"] == 40
    # 상태 파일이 저장됐다
    assert c.state.sessions["s1"].seq >= 3


def test_cycle_no_change_skips(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_transcript(
        root,
        "s1",
        [_user_step("hi"), _agent_step("ok", metrics={"prompt_tokens": 1, "completion_tokens": 1})],
    )
    _write_lock(root, "s1")
    c.cycle()
    n_batches = len(http.batches)
    # 변화 없음 + heartbeat 미도래 → emit 없음
    t["now"] += 5
    counts = c.cycle()
    assert counts["skipped"] == 1
    assert len(http.batches) == n_batches


def test_cycle_heartbeat_reemits(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http, heartbeat_seconds=10.0)
    _write_transcript(root, "s1", [_user_step("hi")])
    _write_lock(root, "s1")
    c.cycle()
    t["now"] += 20
    counts = c.cycle()
    assert counts["emitted"] == 1  # run_state_changed 재emit
    last = http.batches[-1]
    assert _types(last) == ["run_state_changed"]


def test_cycle_usage_delta_only(tmp_path):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    path = _write_transcript(
        root,
        "s1",
        [
            _user_step("hi"),
            _agent_step("a", metrics={"prompt_tokens": 100, "completion_tokens": 50}),
        ],
    )
    _write_lock(root, "s1")
    c.cycle()
    # 토큰 증가 — transcript 갱신
    _write_transcript(
        root,
        "s1",
        [
            _user_step("hi"),
            _agent_step("a", metrics={"prompt_tokens": 100, "completion_tokens": 50}),
            _agent_step("b", metrics={"prompt_tokens": 30, "completion_tokens": 20}),
        ],
    )
    # mtime 갱신
    os.utime(path, (NOW, NOW))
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


@pytest.mark.parametrize("session_cls", [SessionSnapshot, DevinSessionState])
def test_cycle_session_ended_once_and_reappear(tmp_path, session_cls):
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    c.session_cls = session_cls
    _write_transcript(root, "s1", [_user_step("hi")])
    _write_lock(root, "s1")
    c.cycle()
    base_batches = len(http.batches)

    # lock 제거 → 세션 소멸
    _remove_lock(root, "s1")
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
    _write_lock(root, "s1")
    t["now"] += 5
    c.cycle()
    last = http.batches[-1]
    assert "session_started" in _types(last)
    assert c.state.sessions["s1"].ended is False


def test_cycle_post_failure_rolls_back(tmp_path):
    http = FakeHTTP(fail=True)
    c, root, _ = _collector(tmp_path, http)
    _write_transcript(root, "s1", [_user_step("hi")])
    _write_lock(root, "s1")
    c.cycle()
    # 실패 → seq 롤백, 배치 없음
    assert http.batches == []
    assert c.state.sessions["s1"].seq == 0
    # 복구 후 재시도 — 동일 이벤트 id 재생성
    http.fail = False
    c.cycle()
    events = http.batches[0]
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("devin-") for i in ids)


def test_cycle_multiple_sessions_isolated(tmp_path):
    http = FakeHTTP()
    c, root, _ = _collector(tmp_path, http)
    for stem in ("a", "b"):
        _write_transcript(root, stem, [_user_step(f"task {stem}")])
        _write_lock(root, stem)
    c.cycle()
    events = http.batches[0]
    sessions = {e["session_id"] for e in events}
    assert sessions == {"a", "b"}
    # 각 세션 독립 seq
    assert c.state.sessions["a"].seq > 0
    assert c.state.sessions["b"].seq > 0


def test_cycle_ended_event_has_empty_doing(tmp_path):
    """session_ended 페이로드의 doing은 빈 문자열 — 최종 텍스트 누출 없음."""
    http = FakeHTTP()
    c, root, t = _collector(tmp_path, http)
    _write_transcript(
        root,
        "s1",
        [_user_step("deploy task"), _agent_step("running the deploy now")],
    )
    _write_lock(root, "s1")
    c.cycle()
    _remove_lock(root, "s1")
    t["now"] += 5
    c.cycle()
    events = [e for b in http.batches for e in b]
    ended = [e for e in events if e["type"] == "session_ended"]
    assert ended
    assert ended[0]["payload"].get("doing", "x") == ""
    assert "running the deploy now" not in str(ended[0]["payload"])
