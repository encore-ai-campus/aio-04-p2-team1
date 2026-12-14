"""[스캐너] Codex CLI → agentcenter 이벤트 수집기.

workmateboard `bridge_codex.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``CODEX_SESSIONS_DIR``(기본 ~/.codex/sessions) 아래
``**/*.jsonl`` + ``**/*.jsonl.zst``(rollout, zstd 압축) +
``~/.codex/sqlite/codex.db``의 ``local_thread_catalog``(데스크톱/IDE
스레드 — rollout과 thread_id가 겹치면 rollout 우선). emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|waiting_input|idle
  (미해결 decision tool call이 마지막 신호면 waiting_input,
  task_complete가 마지막 신호면 idle)
- usage_reported — 세션별 누적 토큰이 증가했을 때 델타만 전송
  (token_count의 total_token_usage는 누적값 — 마지막 것을 취한다)
- run_step — 도구 호출(call)과 output이 짝지어진 경우 완료/실패 단계.
  output이 없는 호출은 상태를 확정할 수 없어 emit하지 않는다.

실행::

    uv run python connector/codex_collector.py
    # 또는
    python -m connector.codex_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: CODEX_SESSIONS_DIR, CODEX_STATE_PATH, CODEX_POLL_SECONDS,
CODEX_MAX_SESSIONS, CODEX_HEARTBEAT_SECONDS,
AGENTCENTER_CODEX_CONNECTOR_ENV(env 파일 경로). .zst 압축 rollout은
시스템 ``zstd`` 바이너리가 필요하다(없으면 해당 파일은 건너뛴다).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.


이 모듈은 읽기 전용 스캐너다. 수집기 클래스·`main()`은
`connector.codex_collector`(호환 껍질)와 도구 표(`source_registry`)가 제공한다.
"""

from __future__ import annotations

import logging
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from connector.collector_common import (
    ENDED_SECONDS,
    SessionSnapshot,
    TurnSnapshot,
    _alive,
    _base_status,
    _clip,
    _is_decision_tool,
    _iso,
    _iter_jsonl,
    _mtime,
    _read_edges,
    _usage_int,
    normalize_effort,
)
from connector.process_snapshot import ProcessInfo as CodexProcess
from connector.process_snapshot import read_windows_processes as _windows_codex_processes

logger = logging.getLogger("agentcenter.codex_collector")

_CODEX_HEAD_BYTES = 256 * 1024
_CODEX_TAIL_BYTES = 256 * 1024

# 일반 ``.jsonl`` rollout을 열어 볼 mtime 상한 — Windows 데스크톱은 내용이 추가돼도
# 파일 수정 시각이 뒤처질 수 있어(실측 약 65분) ENDED_SECONDS 대신 넉넉한 상한을 둔다.
# 이보다 오래된 파일은 매 폴링마다 512KB씩 다시 읽지 않도록 열지 않는다.
# catalog 조인(check_alive=False)에는 적용하지 않는다.
_CODEX_JSONL_MAX_STALE_SECONDS = 24 * 3600.0

_CODEX_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# 마지막 100개 호출만 단계로 승격한다 — tail 스캔 범위와 무관하게 상한 고정.
_STEP_MAX = 100
_STEP_KEY_MAX = 200
# output 텍스트의 명시적 종료코드 표기 — 추정이 아니라 로그가 말한 신호만 쓴다.
_EXIT_CODE_RE = re.compile(
    r"(?im)^\s*(?:exit code|process exited with code|exit status)\s*[:=]?\s*(-?\d+)"
)


@dataclass
class _StepSnapshot(SessionSnapshot):
    """스캔 스냅샷 + run_step 승격 후보(scan_codex → Collector)."""

    steps: list[dict] = field(default_factory=list)
    steps_unmatched: int = 0


def _codex_origin(originator: object) -> tuple[str, str]:
    """session_meta의 명시적 출처만 사용한다. source=vscode는 판별 근거가 아니다."""
    if isinstance(originator, str):
        value = originator.casefold()
        if value == "codex desktop":
            return "codex-desktop", "desktop-app"
        if value in {"codex_exec", "codex-tui"}:
            return "codex", "codex-cli"
    return "codex-unknown", "unknown"


# ---------------------------------------------------------------------------
# 스캔 — bridge_codex.py 포팅
# ---------------------------------------------------------------------------


def _codex_session_key(name: str) -> str:
    m = _CODEX_UUID_RE.search(name)
    return m.group(0) if m else name


# zstd 해제 스트림의 상한 — 비정상적으로 큰/끝없는 스트림이 스캔을
# 무한정 블록하지 않게 벽시계 deadline과 총량 상한을 둔다.
_ZSTD_DEADLINE_SECONDS = 30.0
_ZSTD_MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024


def _zstd_edges(path: Path, head_bytes: int, tail_bytes: int) -> tuple[bytes, bytes]:
    """`zstd -dc` 출력을 앞/뒤 일부만 메모리에 유지하며 스트리밍.

    bufsize=0(unbuffered) + select 대기로 read가 무한 블록하지 않게 하고,
    deadline/총량 상한 초과 시 자식 프로세스를 반드시 kill한다.
    상한 초과 시 지금까지의 head/tail을 반환한다 — tail은 kill 시점까지의
    최신 바이트라 부분적이지만 유효하며, 엔트리 파서가 잘린 첫 라인을
    버리므로 안전하다(세션을 통째로 놓치는 것보다 낫다)."""
    try:
        zstd = shutil.which("zstd")
        if not zstd:
            logger.debug("zstd not found; skip %s", path)
            return b"", b""
        proc = subprocess.Popen(  # noqa: S603 - 고정 argv, 로컬 파일 경로만 전달
            [zstd, "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError as e:
        logger.debug("zstd spawn failed for %s: %s", path, e)
        return b"", b""
    assert proc.stdout is not None
    head = bytearray()
    tail = bytearray()
    head_done = False
    chunk_size = 1024 * 1024
    aborted = False
    deadline = time.monotonic() + _ZSTD_DEADLINE_SECONDS
    total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or total >= _ZSTD_MAX_DECOMPRESSED_BYTES:
                aborted = True
                break
            try:
                ready = select.select([proc.stdout], [], [], remaining)[0]
            except (OSError, ValueError):
                # select 불가 환경 — 블로킹 read로 진행(총량 상한은 유지).
                ready = [proc.stdout]
            if not ready:
                aborted = True
                break
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if not head_done:
                need = head_bytes - len(head)
                if len(chunk) <= need:
                    head.extend(chunk)
                    continue
                head.extend(chunk[:need])
                chunk = chunk[need:]
                head_done = True
            tail.extend(chunk)
            if len(tail) > tail_bytes:
                del tail[: len(tail) - tail_bytes]
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if aborted:
        logger.warning(
            "zstd decompress aborted for %s (deadline=%.0fs cap=%dB) — partial edges",
            path,
            _ZSTD_DEADLINE_SECONDS,
            _ZSTD_MAX_DECOMPRESSED_BYTES,
        )
    return bytes(head), bytes(tail)


def _codex_entries(head: bytes, tail: bytes) -> tuple[list[dict], list[dict]]:
    head_entries = list(_iter_jsonl(head))
    if tail:
        tail = tail.split(b"\n", 1)[1] if b"\n" in tail else b""
        return head_entries, list(_iter_jsonl(tail))
    return head_entries, []


def _payload(entry: dict) -> dict:
    p = entry.get("payload")
    return p if isinstance(p, dict) else {}


def _codex_text(payload: dict) -> str:
    content = payload.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    if isinstance(content, str):
        return content
    return ""


_NOISE_TITLE_PREFIXES = (
    "# AGENTS.md",
    "AGENTS.md",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<user_instructions>",
    "<SYSTEM_MESSAGE>",
    "The following is the ",
    "AgentCenter demo health check.",
)


_NOISE_TITLE_CONTAINS = (
    "AGENTS.md",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<user_instructions>",
    "<SYSTEM_MESSAGE>",
)


def _clean_codex_title(text: str) -> str:
    """시스템 주입 프리앰블·점검 프롬프트를 제외한 유효 세션 타이틀만 반환한다."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned or cleaned.startswith("<"):
        return ""
    for prefix in _NOISE_TITLE_PREFIXES:
        if cleaned.startswith(prefix):
            return ""
    head = cleaned[:64]
    if any(token in head for token in _NOISE_TITLE_CONTAINS):
        return ""
    return cleaned


def _codex_title_entry(entry: dict) -> str:
    if entry.get("type") != "response_item":
        return ""
    p = _payload(entry)
    if p.get("type") == "message" and p.get("role") == "user":
        return _clip(_codex_text(p), 60)
    return ""


def _codex_tokens(entries: Iterable[dict]) -> tuple[int | None, int | None, int | None]:
    """event_msg/token_count의 total_token_usage — 누적값이라 마지막 것을 취한다.

    head+tail을 시간순으로 넘기면 tail의 최신 이벤트가 마지막에 온다."""
    tokens_in = tokens_out = tokens_cached = None
    for e in entries:
        if e.get("type") != "event_msg":
            continue
        p = _payload(e)
        if p.get("type") != "token_count":
            continue
        info = p.get("info")
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            continue
        i = _usage_int(total.get("input_tokens"))
        o = _usage_int(total.get("output_tokens"))
        cached = _usage_int(total.get("cached_input_tokens"))
        if i is not None:
            tokens_in = i
        if o is not None:
            tokens_out = o
        if cached is not None:
            tokens_cached = cached
    return tokens_in, tokens_out, tokens_cached


def _scan_rollout(
    path: Path, now: float, *, check_alive: bool = True
) -> tuple[SessionSnapshot | None, float]:
    """rollout jsonl/.zst 1개를 파싱해 (snapshot|None, mtime) 반환.

    None은 스킵 대상(생존 창 밖·AgentCenter probe·판독 불가)이다.
    check_alive=False면 catalog 조인용으로 mtime과 무관하게 파싱한다."""
    snap, activity_at, _probe = _scan_rollout_ex(path, now, check_alive=check_alive)
    return snap, activity_at


def _scan_rollout_ex(
    path: Path, now: float, *, check_alive: bool = True
) -> tuple[SessionSnapshot | None, float, bool]:
    """``_scan_rollout`` 본체 — (snapshot|None, mtime, is_probe).

    ``is_probe``는 AgentCenter 점검 턴이라 의도적으로 제외했음을 뜻한다. catalog 조인이
    이 경우를 "rollout 없음"과 구분해 점검 스레드를 별도 세션으로 만들지 않게 한다."""
    mtime = _mtime(path)
    # Windows 데스크톱 rollout은 내용이 추가되어도 파일 수정 시각이 뒤처질 수 있다.
    # 압축된 옛 파일은 재해제 비용이 커서 기존 mtime 상한을 유지한다.
    if check_alive and path.name.endswith(".zst") and not _alive(mtime, now):
        return None, mtime, False
    # 일반 jsonl은 넉넉한 상한(24h)보다 오래되면 열지 않는다 — 과거 파일 전수 재읽기 방지.
    if (
        check_alive
        and not path.name.endswith(".zst")
        and mtime > 0
        and (now - mtime) > _CODEX_JSONL_MAX_STALE_SECONDS
    ):
        return None, mtime, False
    if path.name.endswith(".zst"):
        head, tail = _zstd_edges(path, _CODEX_HEAD_BYTES, _CODEX_TAIL_BYTES)
    else:
        head, tail = _read_edges(path, _CODEX_HEAD_BYTES, _CODEX_TAIL_BYTES)
    head_entries, tail_entries = _codex_entries(head, tail)
    activity_at = mtime
    for entry in head_entries + tail_entries:
        stamp = entry.get("timestamp")
        if not isinstance(stamp, str):
            continue
        try:
            observed_at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if observed_at <= now + 60:
            activity_at = max(activity_at, observed_at)
    if check_alive and not _alive(activity_at, now):
        return None, activity_at, False
    # claude와 동일 — head+tail 모두 사용해 중간 구간 엔트리 누락 방지.
    entries = head_entries + tail_entries

    project = ""
    title = ""
    model = ""
    requested_model = ""
    effort = ""
    client_name, surface = _codex_origin(None)
    is_agentcenter_probe = any(
        _codex_title_entry(entry).startswith("AgentCenter demo health check.")
        for entry in head_entries + tail_entries
    )
    for e in head_entries:
        p = _payload(e)
        if e.get("type") == "session_meta":
            client_name, surface = _codex_origin(p.get("originator"))
            cwd = p.get("cwd")
            if isinstance(cwd, str) and cwd:
                project = Path(cwd).name
        # 모델은 turn_context/world_state/session_meta 어느 엔트리에든 올 수 있다
        for container in (p, p.get("state") if isinstance(p.get("state"), dict) else {}):
            mv = container.get("model") if isinstance(container, dict) else None
            if isinstance(mv, str) and mv:
                model = mv
        candidate_title = _clean_codex_title(_codex_title_entry(e))
        if not title and candidate_title:
            title = candidate_title
    if is_agentcenter_probe:
        # App Server 전용 점검 수집기가 같은 턴의 사용량을 보고한다.
        # 파일 수집기가 다시 투영하면 별도 Run으로 이중 집계된다.
        return None, activity_at, True
    if not project:
        # sessions/YYYY/MM/DD 구조 — 날짜 디렉터리를 건너뛰고
        # 프로젝트명에 가까운 조상을 사용 (없으면 "")
        for anc in path.parents:
            n = anc.name
            if not n or n.startswith(".") or n == "sessions":
                break
            if re.fullmatch(r"\d{4}|\d{2}", n):
                continue
            project = n
            break

    # 마지막 의미 payload 기준 상태 판정
    # (name, call_id) — output은 call_id가 일치하는 call만 제거한다.
    # call_id 없는 output은 가장 최근 call과 짝지어 제거 (FIFO 가정).
    pending_calls: list[tuple[str, str]] = []
    doing = ""
    saw_task_complete = False
    last_signal = ""  # assistant | call | output | task_complete
    requests = 0
    tool_calls = 0
    step_calls: list[dict] = []
    step_by_id: dict[str, dict] = {}
    open_steps: list[dict] = []
    # 턴 단위 run — turn_context(시작)·task_complete(종료)를 turn_id로 추적.
    # head+tail 스캔이라 중간 턴은 누락될 수 있다(아래에서 마지막만 running).
    turn_info: dict[str, dict[str, str]] = {}
    turn_order: list[str] = []
    # 턴별 누적 토큰 — token_usage_record.turn_token_usage(턴 내 누적,
    # 응답마다 갱신)의 마지막 값을 취한다. 세션 총량과 별도로 턴 run의
    # usage_reported 원천이 된다.
    turn_tokens: dict[str, tuple[int | None, int | None, int | None]] = {}
    for e in entries:
        etype = e.get("type")
        p = _payload(e)
        ptype = p.get("type")
        if etype == "token_usage_record":
            tid = str(p.get("turn_id") or p.get("root_turn_id") or "")
            ttu = p.get("turn_token_usage")
            if tid and isinstance(ttu, dict):
                turn_tokens[tid] = (
                    _usage_int(ttu.get("input_tokens")),
                    _usage_int(ttu.get("output_tokens")),
                    _usage_int(ttu.get("cached_input_tokens")),
                )
            continue
        # 모델/요청/도구 집계 — head+tail 스캔 범위 내 best-effort
        if not model:
            for container in (
                p,
                p.get("state") if isinstance(p.get("state"), dict) else {},
            ):
                mv = container.get("model") if isinstance(container, dict) else None
                if isinstance(mv, str) and mv:
                    model = mv
        if etype == "event_msg":
            if ptype == "token_count":
                requests += 1
            elif ptype == "thread_settings_applied":
                # 요청 모델 — thread_settings.model은 -m/설정값이 반영된
                # 적용값이다(turn_context의 model은 관측/해석 모델).
                # 세션 중 /model 변경이 있으면 마지막 값을 취한다.
                ts = p.get("thread_settings")
                if isinstance(ts, dict):
                    rm = ts.get("model")
                    if isinstance(rm, str) and rm:
                        requested_model = rm
        elif etype == "response_item" and ptype in (
            "function_call",
            "custom_tool_call",
            "local_shell_call",
        ):
            tool_calls += 1
        if etype == "event_msg" and ptype == "task_complete":
            saw_task_complete = True
            last_signal = "task_complete"
            tid = str(p.get("turn_id") or p.get("root_turn_id") or "")
            if tid:
                if tid not in turn_info:
                    turn_order.append(tid)
                ca = p.get("completed_at")
                try:
                    eat = _iso(float(ca)) if ca else str(e.get("timestamp") or "")
                except (TypeError, ValueError):
                    eat = str(e.get("timestamp") or "")
                turn_info[tid] = {
                    "status": "completed",
                    "event_at": eat,
                    "doing": _clip(str(p.get("last_agent_message") or ""), 60),
                }
            continue
        if etype == "turn_context":
            # 턴별 추론 강도(실측: turn_context.effort). 마지막 관측값을 취한다.
            ev = normalize_effort(p.get("effort"))
            if ev:
                effort = ev
            tid = str(p.get("turn_id") or "")
            if tid and tid not in turn_info:
                turn_info[tid] = {
                    "status": "running",
                    "event_at": str(e.get("timestamp") or ""),
                    "doing": "",
                }
                turn_order.append(tid)
            continue
        if etype != "response_item":
            continue
        if ptype == "message":
            role = p.get("role")
            text = _clip(_codex_text(p), 80)
            if role == "assistant" and text:
                doing = text
                last_signal = "assistant"
            elif role == "user" and not title:
                title = _clean_codex_title(_clip(text, 60))
        elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
            pending_calls.append((str(p.get("name") or "tool"), str(p.get("call_id") or "")))
            call = {
                "name": str(p.get("name") or "tool"),
                "call_id": str(p.get("call_id") or ""),
                "started": e.get("timestamp"),
                "ended": None,
                "output": None,
            }
            step_calls.append(call)
            if call["call_id"]:
                step_by_id[call["call_id"]] = call
            open_steps.append(call)
            last_signal = "call"
        elif isinstance(ptype, str) and ptype.endswith("_output"):
            cid = str(p.get("call_id") or "")
            if cid:
                pending_calls = [c for c in pending_calls if c[1] != cid]
            elif pending_calls:
                pending_calls.pop()
            # call_id가 없는 output은 가장 최근 미해소 호출과 짝짓는다.
            target = step_by_id.get(cid) if cid else (open_steps[-1] if open_steps else None)
            if target is not None and target["output"] is None:
                target["output"] = p
                target["ended"] = e.get("timestamp")
                if target in open_steps:
                    open_steps.remove(target)
            last_signal = "output"

    steps, steps_unmatched = _codex_steps(step_calls)
    pending_call = pending_calls[-1][0] if pending_calls else ""
    decision = bool(pending_call) and _is_decision_tool(pending_call) and last_signal == "call"
    if decision:
        status = "decision"
    elif saw_task_complete and last_signal == "task_complete":
        status = "rest"
    else:
        status = _base_status(activity_at, now)

    tokens_in = tokens_out = tokens_cached = None
    try:
        tokens_in, tokens_out, tokens_cached = _codex_tokens(head_entries + tail_entries)
    except Exception as e:
        logger.debug("codex token scan failed %s: %s", path, e)

    # 턴 목록 — head+tail 스캔 범위 내 best-effort. task_complete가 없는
    # turn_context는 running이지만, 중간 구간 절단으로 완료 이벤트를 놓친
    # 경우가 있어 가장 마지막 turn_context만 running 후보로 남긴다.
    turns: list[TurnSnapshot] = []
    for tid in turn_order:
        info = turn_info[tid]
        if info["status"] == "running" and tid != turn_order[-1]:
            continue
        ti, to, tc = turn_tokens.get(tid, (None, None, None))
        turns.append(
            TurnSnapshot(
                turn_id=tid,
                status=info["status"],
                event_at=info["event_at"],
                doing=info["doing"],
                tokens_in=ti,
                tokens_out=to,
                tokens_cached=tc,
            )
        )

    return (
        _StepSnapshot(
            session_key=_codex_session_key(path.name),
            turns=turns,
            project=project,
            title=title,
            status=status,
            doing=doing or pending_call,
            model=model,
            requested_model=requested_model,
            effort=effort,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            event_at=_iso(activity_at),
            path=str(path),
            requests=requests or None,
            tool_calls=tool_calls or None,
            steps=steps,
            steps_unmatched=steps_unmatched,
            client_name=client_name,
            surface=surface,
            evidence=("codex-desktop" if surface == "desktop-app" else
                      "codex-cli" if surface == "codex-cli" else "codex-local"),
        ),
        activity_at,
        False,
    )


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _codex_output_text(payload: dict) -> str:
    out = payload.get("output")
    if isinstance(out, str):
        return out
    if isinstance(out, list):
        parts = [
            b["text"]
            for b in out
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        return "\n".join(parts)
    if isinstance(out, dict):
        for key in ("output", "text", "content", "stdout"):
            v = out.get(key)
            if isinstance(v, str):
                return v
    return ""


def _codex_output_failed(payload: dict, text: str) -> bool:
    if payload.get("is_error") is True:
        return True
    status = payload.get("status")
    if isinstance(status, str) and status.lower() in ("failed", "error", "failure"):
        return True
    out = payload.get("output")
    if isinstance(out, dict):
        if out.get("is_error") is True:
            return True
        exit_code = out.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            return True
    elif isinstance(out, list):
        if any(
            isinstance(b, dict) and b.get("type") in ("error", "tool_error") for b in out
        ):
            return True
    exit_code = payload.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    m = _EXIT_CODE_RE.search(text or "")
    return bool(m and int(m.group(1)) != 0)


def _codex_steps(calls: list[dict]) -> tuple[list[dict], int]:
    """call/output 쌍을 run_step payload로 승격 — output 없는 호출은 제외."""
    steps: list[dict] = []
    attempts: dict[str, int] = {}
    unmatched = 0
    for call in calls[-_STEP_MAX:]:
        name = call["name"]
        attempt = attempts.get(name, 0)
        attempts[name] = attempt + 1
        output = call["output"]
        if output is None:
            unmatched += 1
            continue
        text = _codex_output_text(output)
        failed = _codex_output_failed(output, text)
        started_dt = _parse_ts(call["started"])
        ended_dt = _parse_ts(call["ended"])
        started = call["started"] if started_dt is not None else None
        ended = call["ended"] if ended_dt is not None else None
        duration_ms = None
        if started_dt is not None and ended_dt is not None:
            duration_ms = max(0, int((ended_dt - started_dt).total_seconds() * 1000))
        summary = _clip(_first_line(text), 200) or None
        error = _clip(_first_line(text), 300) if failed else None
        # call_id가 없으면 이름+시작시각(없으면 순번)으로 안정 키를 만든다.
        key = call["call_id"] or f"{name}:{started or attempt}"
        steps.append(
            {
                "step_key": key[:_STEP_KEY_MAX],
                "name": name[:_STEP_KEY_MAX],
                "kind": "tool",
                "status": "failed" if failed else "completed",
                "started_at": started,
                "ended_at": ended,
                "duration_ms": duration_ms,
                "attempt": attempt,
                "error": error,
                "result_summary": summary,
            }
        )
    return steps, unmatched


def scan_codex(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = ~/.codex/sessions 디렉터리."""
    states: list[SessionSnapshot] = []
    key_mtimes: dict[str, float] = {}  # session_key → 파일 mtime (catalog 병합용)
    rollout_by_key: dict[str, Path] = {}  # session_key → rollout 경로 (catalog 조인용)
    if not root.is_dir():
        return states
    paths = sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and (p.name.endswith(".jsonl") or p.name.endswith(".jsonl.zst"))
    )
    for path in paths:
        skey = _codex_session_key(path.name)
        rollout_by_key.setdefault(skey, path)
        snap, mtime = _scan_rollout(path, now)
        key_mtimes[skey] = mtime
        if snap is not None:
            states.append(snap)

    # 데스크톱/앱 서버 스레드 — ~/.codex/sqlite/codex.db (local_thread_catalog)
    # rollout jsonl과 thread_id가 같으면 rollout 쪽을 우선한다.
    by_key = {s.session_key: s for s in states}
    db_path = root.parent / "sqlite" / "codex.db"
    states.extend(_codex_catalog_sessions(db_path, by_key, key_mtimes, now, rollout_by_key))

    # 최근 활동순 상한 — rollout 다수 + catalog 합산 결과를 자른다.
    if max_sessions > 0 and len(states) > max_sessions:

        def _recency(s: SessionSnapshot) -> float:
            try:
                return datetime.fromisoformat(s.event_at.replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                return 0.0

        states = sorted(states, key=_recency, reverse=True)[:max_sessions]
    return states


def _codex_catalog_sessions(
    db_path: Path,
    by_key: dict[str, SessionSnapshot],
    key_mtimes: dict[str, float],
    now: float,
    rollout_by_key: dict[str, Path] | None = None,
) -> list[SessionSnapshot]:
    """codex.db local_thread_catalog — Codex 데스크톱/IDE(chatgpt, vscode) 스레드.

    rollout과 thread_id가 겹치면 상태만 갱신한다 — catalog의
    source_recency_at이 rollout mtime보다 최신이면 recency를 끌어올려
    긴 도구 실행 중 rest로 떨어지는 것을 막는다.
    catalog에 대응 rollout이 없으면 thread_id로 rollout 파일을 찾아
    모델·토큰·상태를 보강한다(catalog 스키마에는 해당 컬럼이 없다)."""
    states: list[SessionSnapshot] = []
    if not db_path.is_file():
        return states
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        try:
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "local_thread_catalog" not in tables:
                return states
            rows = con.execute(
                "SELECT thread_id, display_title, cwd, source_kind,"
                " source_recency_at FROM local_thread_catalog"
                " WHERE missing_candidate = 0"
                " ORDER BY source_recency_at DESC LIMIT 50"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        logger.debug("codex catalog read failed %s: %s", db_path, e)
        return states

    for thread_id, title, cwd, source_kind, recency in rows:
        if not thread_id:
            continue
        try:
            recency_f = float(recency or 0)
        except (TypeError, ValueError):
            continue
        display_title = _clean_codex_title(_clip(str(title or ""), 60))
        existing = by_key.get(thread_id)
        if existing is not None:
            # rollout 세션 — catalog recency가 더 최신이면 상태만 끌어올린다
            if display_title:
                existing.title = display_title
            if recency_f > key_mtimes.get(thread_id, 0.0):
                key_mtimes[thread_id] = recency_f
                if existing.status != "decision":
                    existing.status = _base_status(recency_f, now)
                existing.event_at = _iso(recency_f)
            continue
        if recency_f <= 0 or (now - recency_f) > ENDED_SECONDS:
            continue
        project = Path(cwd).name if isinstance(cwd, str) and cwd else str(source_kind or "")
        # catalog 행은 모델·토큰이 없다 — thread_id로 rollout을 찾아 보강.
        # rollout이 없거나 probe/판독 불가면 기존처럼 제목·프로젝트만 보낸다.
        rollout_path = (rollout_by_key or {}).get(thread_id)
        if rollout_path is not None:
            snap, rmtime, is_probe = _scan_rollout_ex(rollout_path, now, check_alive=False)
            if is_probe:
                # AgentCenter 점검 턴 — App Server 수집기가 이미 보고한다.
                # catalog 행을 별도 codex-unknown 세션으로 만들면 이중 집계된다.
                continue
            if snap is not None:
                eff = max(rmtime, recency_f)
                if snap.status != "decision":
                    snap.status = _base_status(eff, now)
                snap.event_at = _iso(eff)
                if display_title:
                    snap.title = display_title
                elif not snap.title:
                    snap.title = _clip(str(title or ""), 60)
                if not snap.project:
                    snap.project = project
                key_mtimes[thread_id] = eff
                states.append(snap)
                continue
        states.append(
            SessionSnapshot(
                session_key=thread_id,
                project=project,
                title=_clip(str(title or ""), 60),
                status=_base_status(recency_f, now),
                doing="",
                event_at=_iso(recency_f),
                path=str(db_path),
                client_name="codex-unknown",
                surface="unknown",
                evidence="codex-local",
            )
        )
    return states


# ---------------------------------------------------------------------------
# Codex 실행 여부 — 로그 활동과 분리된 읽기 전용 프로세스 관측
# ---------------------------------------------------------------------------


def classify_codex_processes(
    processes: Iterable[CodexProcess], *, complete: bool = True
) -> dict[str, str]:
    """프로세스 이름만으로 CLI를 추정하지 않는다. 실패·모호함은 unknown.

    반환값은 앱 실행 여부(running/stopped/unknown)다. 수집기 연결이나
    AI 작업 상태가 아니며, 경로·PID·대화 내용은 결과에 포함하지 않는다.
    """
    rows = list(processes)
    by_pid = {p.pid: p for p in rows}
    result = dict.fromkeys(("codex", "codex-desktop"), "stopped" if complete else "unknown")
    shells = {"bash", "zsh", "fish", "sh", "pwsh", "powershell", "cmd"}

    def normalized(path: str | None) -> str:
        return (path or "").replace("\\", "/").lower()

    def desktop(path: str) -> bool:
        return (
            "/windowsapps/openai.codex_" in path
            and path.endswith(("/app/chatgpt.exe", "/app/codex.exe"))
        ) or path.endswith("/codex.app/contents/macos/codex")

    def mark_unknown(key: str) -> None:
        if result[key] != "running":
            result[key] = "unknown"

    for p in rows:
        path = normalized(p.executable)
        name = p.name.lower().removesuffix(".exe")
        if desktop(path):
            result["codex-desktop"] = "running"
            continue
        if name != "codex":
            # ChatGPT.exe는 다른 앱과 이름이 겹칠 수 있어 경로 확인이 필요하다.
            if name == "chatgpt" and not path:
                mark_unknown("codex-desktop")
            continue
        if not path:
            mark_unknown("codex")
            mark_unknown("codex-desktop")
            continue
        # 데스크톱에 포함된 보조 프로그램과 IDE 확장은 독립 CLI가 아니다.
        if "/windowsapps/openai.codex_" in path or "/codex.app/contents/" in path:
            continue
        if "/extensions/openai.chatgpt-" in path:
            continue
        seen = {p.pid}
        parent = by_pid.get(p.parent_pid)
        resolved = False
        while parent and parent.pid not in seen:
            seen.add(parent.pid)
            parent_path = normalized(parent.executable)
            parent_name = parent.name.lower().removesuffix(".exe")
            if desktop(parent_path) or parent_name == "code":
                # IDE 안의 터미널은 중간의 셸에서 먼저 판정한다.
                resolved = True
                break
            if parent_name in shells:
                result["codex"] = "running"
                resolved = True
                break
            parent = by_pid.get(parent.parent_pid)
        if not resolved:
            mark_unknown("codex")
    return result


def classify_codex_linux_processes(
    processes: Iterable, *, complete: bool = True
) -> dict[str, str]:
    from connector.process_snapshot import classify_linux_cli

    return classify_linux_cli(
        processes, client="codex", names={"codex"}, complete=complete,
        executable_match=lambda path: (
            "/.codex/packages/standalone/releases/" in path and path.endswith("/bin/codex")
        ) or ("/node_modules/@openai/codex/" in path and path.endswith("/codex/codex")),
        helper_match=lambda path: "/.codex/packages/app-server-daemon/" in path,
    )


def observe_codex_runtime() -> dict[str, str]:
    """1단계 Windows 관측. 미지원 OS와 조사 실패는 종료로 판단하지 않는다."""
    if sys.platform != "win32":
        return dict.fromkeys(("codex", "codex-desktop"), "unknown")
    try:
        return classify_codex_processes(_windows_codex_processes())
    except OSError:
        return dict.fromkeys(("codex", "codex-desktop"), "unknown")
