"""[스캐너] Claude Code → agentcenter 이벤트 수집기.

workmateboard `bridge_claude.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``CLAUDE_PROJECTS_DIR``(기본 ~/.claude/projects) 아래
``<slug>/*.jsonl``(transcript) + ``~/.claude/sessions/*.json``(실행 중
세션의 sessionId+mtime — transcript가 멈춰도 recency를 끌어올린다).
emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|waiting_input|idle
  (미해결 interactive tool_use(AskUserQuestion/ExitPlanMode)가 있으면
  waiting_input — 일반 tool_use 미해결은 running/idle)
- usage_reported — 세션별 누적 토큰이 증가했을 때 델타만 전송
- run_step — transcript tail의 tool_use/tool_result 쌍(최대 100개)

실행::

    uv run python connector/claude_code_collector.py
    # 또는
    python -m connector.claude_code_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: CLAUDE_PROJECTS_DIR, CLAUDE_STATE_PATH, CLAUDE_POLL_SECONDS,
CLAUDE_MAX_SESSIONS, CLAUDE_HEARTBEAT_SECONDS,
AGENTCENTER_CLAUDE_CONNECTOR_ENV(env 파일 경로).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.


이 모듈은 읽기 전용 스캐너다. 수집기 클래스·`main()`은
`connector.claude_code_collector`(호환 껍질)와 도구 표(`source_registry`)가 제공한다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from connector.collector_common import (
    SessionSnapshot,
    _alive,
    _base_status,
    _blocks,
    _clip,
    _has_tool_result,
    _iso,
    _iter_jsonl,
    _mtime,
    _read_edges,
    _text_of_content,
    _tool_use_names,
    _usage_int,
    classify_native_tool_processes,
    normalize_effort,
)

logger = logging.getLogger("agentcenter.claude_code_collector")

_CLAUDE_HEAD_BYTES = 128 * 1024
_CLAUDE_TAIL_BYTES = 512 * 1024

# 한 사이클에서 파싱할 최대 tool_use/tool_result 쌍 — 큰 transcript의
# 앞부분을 전부 파싱하지 않기 위한 상한(가장 최근 것만).
_CLAUDE_STEP_LIMIT = 100
# 파일 본문을 그대로 반환하는 tool의 결과 첫 줄은 요약으로 남기지 않는다.
_CLAUDE_STEP_SUMMARY_SKIP = frozenset({"read", "notebookread"})


# ---------------------------------------------------------------------------
# 스캔 — bridge_claude.py 포팅
# ---------------------------------------------------------------------------


def _claude_entries(head: bytes, tail: bytes) -> tuple[list[dict], list[dict]]:
    """(head_entries, tail_entries) — title 용 head, 상태 용 tail."""
    head_entries = list(_iter_jsonl(head))
    if tail:
        # tail 첫 라인은 잘린 라인일 수 있으므로 첫 줄을 버린다.
        tail = tail.split(b"\n", 1)[1] if b"\n" in tail else b""
        return head_entries, list(_iter_jsonl(tail))
    return head_entries, []


def _claude_title(entries: Iterable[dict]) -> str:
    for e in entries:
        if e.get("type") != "user" or e.get("isMeta"):
            continue
        text = _text_of_content((e.get("message") or {}).get("content"))
        text = text.strip()
        # <command-...>, <local-command-...> 같은 메타 프롬프트 제외
        if text and not text.startswith("<"):
            return _clip(text, 60)
    return ""


def _custom_title_text(value: object) -> str:
    return _clip(value.strip(), 60) if isinstance(value, str) and value.strip() else ""


def _claude_custom_title(path: Path) -> str:
    """사용자가 바꾼 세션 제목 — 없으면 빈 문자열.

    우선순위: ``<세션id>/custom-title.json`` → transcript의 마지막
    ``type=custom-title`` 줄. 이름을 여러 번 바꿀 수 있어 마지막 값이 이긴다.
    큰 파일도 놓치지 않도록 해당 문자열이 든 줄만 파싱하며 파일 끝까지 훑는다."""
    companion = path.with_suffix("") / "custom-title.json"
    try:
        data = json.loads(companion.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            title = _custom_title_text(data.get("customTitle"))
            if title:
                return title
    except (OSError, ValueError):
        pass
    title = ""
    try:
        with path.open("rb") as f:
            for raw in f:
                if b'"custom-title"' not in raw:
                    continue
                try:
                    e = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(e, dict) and e.get("type") == "custom-title":
                    title = _custom_title_text(e.get("customTitle")) or title
    except OSError:
        return ""
    return title


def _claude_slug_project(slug: str) -> str:
    """'-Users-sec-Documents-foo' → 'foo' (basename).

    한계: Claude Code는 프로젝트 디렉터리명을 만들어 slug로 쓸 때
    경로 구분자뿐 아니라 일부 특수문자도 '-'로 치환한다. 원래 이름에
    '-'나 치환 대상 문자가 있으면 구분이 모호해지므로 이 값은
    best-effort다 — 정확한 프로젝트명은 transcript의 cwd 메타데이터가
    우선 사용되어야 한다(scan_claude 참조)."""
    decoded = slug.lstrip("-").replace("-", "/")
    return decoded.rsplit("/", 1)[-1] if decoded else slug


def _claude_usage_values(usage: dict) -> tuple[int | None, int | None, int | None]:
    """Claude의 일반·캐시 생성·캐시 읽기 입력을 전체 입력으로 합친다."""
    plain = _usage_int(usage.get("input_tokens"))
    created = _usage_int(usage.get("cache_creation_input_tokens"))
    cached = _usage_int(usage.get("cache_read_input_tokens"))
    output = _usage_int(usage.get("output_tokens"))
    inputs = (plain, created, cached)
    total = (
        sum(value or 0 for value in inputs) if any(value is not None for value in inputs) else None
    )
    return total, output, cached


def _claude_tokens(entries: Iterable[dict]) -> tuple[int | None, int | None, int | None]:
    """assistant usage를 합산한다. 세 번째 값은 캐시 읽기 입력이다."""
    tin = tout = cached_total = 0
    seen = False
    saw_cached = False
    for e in entries:
        if e.get("type") != "assistant":
            continue
        msg = e.get("message")
        usage = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(usage, dict):
            continue
        i, o, cached = _claude_usage_values(usage)
        if i is None and o is None:
            continue
        tin += i or 0
        tout += o or 0
        if cached is not None:
            cached_total += cached
            saw_cached = True
        seen = True
    return (tin, tout, cached_total if saw_cached else None) if seen else (None, None, None)


def _claude_origin(entries: Iterable[dict]) -> tuple[str, str, str]:
    """명시된 출처만 분류한다. 근거 없음과 상충하는 근거를 구분한다."""
    desktop = False
    cli = False
    for entry in entries:
        desktop |= (
            entry.get("entrypoint") == "claude-desktop"
            or entry.get("clientPlatform") == "desktop_app"
        )
        cli |= entry.get("entrypoint") in ("cli", "sdk-cli")
    if desktop and cli:
        return "claude-conflict", "conflict", "claude-origin-conflict"
    if desktop:
        return "claude-desktop", "desktop-app", "claude-desktop"
    if cli:
        return "claude-code", "claude-cli", "claude-code-cli"
    return "claude-unknown", "unknown", "claude-local"


def _step_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _claude_steps(entries: Iterable[dict]) -> list[dict]:
    """assistant tool_use ↔ user tool_result를 id로 매칭해 run_step payload 생성.

    스캔 범위(entries) 안에서만 매칭한다 — 파일 앞부분이 윈도우 밖이면
    그 tool_use의 결과를 못 찾아 조용히 빠진다(부분 관측). 결과가 아직
    도착하지 않은 tool_use는 '완료'로 주장하지 않고 생략한다."""
    uses: list[dict] = []
    results: dict[str, dict] = {}
    seen: dict[str, int] = {}
    for e in entries:
        if e.get("isSidechain"):
            continue
        etype = e.get("type")
        raw_msg = e.get("message")
        msg = raw_msg if isinstance(raw_msg, dict) else {}
        content = msg.get("content")
        ts = e.get("timestamp")
        ts = ts if isinstance(ts, str) else None
        if etype == "assistant":
            for b in _blocks(content):
                if b.get("type") != "tool_use":
                    continue
                name = _clip(str(b.get("name") or "tool"), 200)
                attempt = seen.get(name, 0)
                seen[name] = attempt + 1
                tid = b.get("id")
                key = (
                    _clip(tid, 200)
                    if isinstance(tid, str) and tid.strip()
                    else _clip(f"{name}:{attempt}", 200)
                )
                uses.append({"key": key, "name": name, "attempt": attempt, "ts": ts})
        elif etype == "user":
            for b in _blocks(content):
                if b.get("type") != "tool_result":
                    continue
                rid = b.get("tool_use_id")
                if isinstance(rid, str) and rid:
                    results[rid] = {
                        "ts": ts,
                        "content": b.get("content"),
                        "is_error": bool(b.get("is_error")),
                    }

    steps: list[dict] = []
    for u in uses[-_CLAUDE_STEP_LIMIT:]:
        r = results.get(u["key"])
        if r is None:
            continue
        start_raw, end_raw = u["ts"], r["ts"]
        start_dt, end_dt = _parse_iso(start_raw), _parse_iso(end_raw)
        duration: int | None = None
        if start_dt is not None and end_dt is not None:
            try:
                ms = int((end_dt - start_dt).total_seconds() * 1000)
            except TypeError:  # naive/aware 혼합
                ms = -1
            if ms >= 0:
                duration = ms
        first = _clip(_first_line(_step_text(r["content"])), 300)
        failed = r["is_error"]
        steps.append(
            {
                "step_key": u["key"],
                "name": u["name"],
                "kind": "tool",
                "status": "failed" if failed else "completed",
                "started_at": start_raw if start_dt is not None else None,
                "ended_at": end_raw if end_dt is not None else None,
                "duration_ms": duration,
                "attempt": u["attempt"],
                "error": (first or None) if failed else None,
                "result_summary": (
                    None
                    if failed or u["name"].lower() in _CLAUDE_STEP_SUMMARY_SKIP
                    else (_clip(first, 200) or None)
                ),
            }
        )
    return steps


@dataclass
class _ClaudeSnapshot(SessionSnapshot):
    """스캔 스냅샷 + 이번 윈도우에서 파싱한 run_step 목록."""

    steps: list[dict] = field(default_factory=list)


# usage 누적합은 파일 전체를 봐야 정확하다 — 크기 상한을 두면 상한을
# 넘는 순간 부분 합산값으로 폴백해 누적 토큰이 급감하고, 엔진의
# 델타 기준선(마지막 emit 누적값)보다 작아져 usage가 영구히 멈춘다.
# 스트리밍 + 라인 단위 `"usage"` 프리필터라 메모리는 O(1)이고 큰
# 파일도 순차 I/O 1회분 비용만 든다 — 정확성을 위해 상한을 두지 않는다.
def _claude_usage_scan(path: Path) -> tuple[int | None, int | None, int | None]:
    """transcript 전체를 스트리밍해 assistant usage를 합산한다.

    head/tail 부분 파싱만으로는 큰 파일의 중간 구간 usage가 누락돼
    누적 토큰이 과소집계된다 — usage가 영향받는 레코드는 절대 건너뛰지
    않도록 파일을 끝까지 순회한다. `"usage"` 부분문자열이 없는 라인은
    json 파싱 없이 건너뛰어 비용을 줄인다. I/O 오류 시 세 값 모두 None —
    호출자가 윈도우 합산으로 폴백한다."""
    tin = tout = cached_total = 0
    seen = False
    saw_cached = False
    try:
        with path.open("rb") as f:
            for raw in f:
                if b'"usage"' not in raw:
                    continue
                try:
                    e = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(e, dict) or e.get("type") != "assistant":
                    continue
                msg = e.get("message")
                usage = msg.get("usage") if isinstance(msg, dict) else None
                if not isinstance(usage, dict):
                    continue
                i, o, cached = _claude_usage_values(usage)
                if i is None and o is None:
                    continue
                tin += i or 0
                tout += o or 0
                if cached is not None:
                    cached_total += cached
                    saw_cached = True
                seen = True
    except OSError:
        return None, None, None
    return (tin, tout, cached_total if saw_cached else None) if seen else (None, None, None)


# 사람 입력이 필요한 interactive tool만 decision(waiting_input)으로 본다 —
# Bash/Read 같은 일반 tool_use가 미해결인 것만으로는 waiting_input이 아니다.
_CLAUDE_DECISION_TOOLS = frozenset({"askuserquestion", "exitplanmode"})


def _is_claude_decision_tool(name: str) -> bool:
    return name.rsplit(".", 1)[-1].lower() in _CLAUDE_DECISION_TOOLS


def scan_claude(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = ~/.claude/projects 디렉터리."""
    states: list[SessionSnapshot] = []
    if not root.is_dir():
        return states
    for path in sorted(root.glob("*/*.jsonl")):
        if path.name == "memory.jsonl" or not path.is_file():
            continue
        mtime = _mtime(path)
        # 제목만 바꾼 세션도 감지되도록 custom-title.json 갱신 시각을 생존 판정에 포함.
        title_mtime = _mtime(path.with_suffix("") / "custom-title.json")
        if not _alive(max(mtime, title_mtime), now):
            continue
        head, tail = _read_edges(path, _CLAUDE_HEAD_BYTES, _CLAUDE_TAIL_BYTES)
        head_entries, tail_entries = _claude_entries(head, tail)
        # head+tail을 모두 사용 — 중간 크기 파일에서 tail만 쓰면
        # head 구간의 초기 엔트리(session_meta, 첫 user 메시지 등)가 누락된다.
        # 큰 파일은 tail 첫 라인이 잘려 있을 수 있으나 _claude_entries가 처리.
        entries = head_entries + tail_entries

        title = (
            _claude_custom_title(path)
            or _claude_title(head_entries)
            or _claude_title(entries)
        )
        project = ""
        cwd = ""
        for e in reversed(entries):
            c = e.get("cwd")
            if isinstance(c, str) and c:
                cwd = c
                break
        if cwd:
            project = Path(cwd).name
        if not project:
            project = _claude_slug_project(path.parent.name)

        # 마지막 assistant 이후 미해결 tool_use → decision
        pending: list[str] = []
        doing = ""
        model = ""
        effort = ""
        requests = 0
        tool_calls = 0
        for e in entries:
            if e.get("isSidechain"):
                continue
            etype = e.get("type")
            raw_msg = e.get("message")
            msg = raw_msg if isinstance(raw_msg, dict) else {}
            content = msg.get("content")
            if etype == "assistant":
                mv = msg.get("model")
                if isinstance(mv, str) and mv:
                    model = mv
                # 턴별 추론 강도 — assistant 항목의 perTurnEffort/effort(실측).
                # 마지막으로 관측된 값을 취한다.
                ev = normalize_effort(e.get("perTurnEffort") or e.get("effort"))
                if ev:
                    effort = ev
                requests += 1
                names = _tool_use_names(content)
                tool_calls += len(names)
                if names:
                    pending.extend(names)
                text = _text_of_content(content)
                if _clip(text, 1):
                    doing = _clip(text, 80)
            elif etype == "user" and _has_tool_result(content):
                # tool_result 도착 → 대기 해소 (id 매칭 없이 순서 기반)
                pending.clear()
        # interactive tool(AskUserQuestion/ExitPlanMode)만 decision —
        # 일반 tool_use 미해결은 에이전트가 계속 작업 중인 것이므로
        # waiting_input으로 오분류하지 않는다.
        decision = any(_is_claude_decision_tool(n) for n in pending)

        client_name, surface, evidence = _claude_origin(entries)
        tokens_in = tokens_out = tokens_cached = None
        try:
            # 우선 전체 스트리밍 스캔 — head/tail 윈도우 밖 usage 누락 방지.
            # 값이 없으면 윈도우 합산으로 폴백(대용량 파일 부분 집계).
            tokens_in, tokens_out, tokens_cached = _claude_usage_scan(path)
            if tokens_in is None:
                tokens_in, tokens_out, tokens_cached = _claude_tokens(entries)
        except Exception as e:
            logger.debug("claude token scan failed %s: %s", path, e)

        status = "decision" if decision else _base_status(mtime, now)
        try:
            steps = _claude_steps(entries)
        except Exception as e:  # step 파싱 실패는 조용히 생략 — 기존 동작 불변
            logger.debug("claude step scan failed %s: %s", path, e)
            steps = []
        states.append(
            _ClaudeSnapshot(
                session_key=path.stem,
                project=project,
                title=title,
                status=status,
                doing=doing or (pending[-1] if pending else ""),
                model=model,
                effort=effort,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_cached=tokens_cached,
                event_at=_iso(mtime),
                path=str(path),
                requests=requests or None,
                tool_calls=tool_calls or None,
                steps=steps,
                client_name=client_name,
                surface=surface,
                evidence=evidence,
            )
        )

    # ~/.claude/sessions/*.json — 실행 중 세션의 sessionId+mtime.
    # 긴 도구 실행으로 transcript jsonl이 멈춰도 세션 파일이 최신이면
    # working을 유지한다 (devin sessions.db / codex catalog와 동일 패턴).
    by_key = {s.session_key: s for s in states}
    sdir = root.parent / "sessions"
    mtimes = {s.session_key: _mtime(Path(s.path)) for s in states}
    if sdir.is_dir():
        for sf in sorted(sdir.glob("*.json")):
            sm = _mtime(sf)
            if not _alive(sm, now):
                continue
            try:
                meta = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(meta, dict):
                continue
            sid = str(meta.get("sessionId") or meta.get("session_id") or "")
            existing = by_key.get(sid)
            if existing is None or sm <= mtimes.get(sid, 0.0):
                continue
            mtimes[sid] = sm
            if existing.status != "decision":
                existing.status = _base_status(sm, now)
            existing.event_at = _iso(sm)

    # 최근 활동순 상한 — jsonl 다수 결과를 자른다.
    if max_sessions > 0 and len(states) > max_sessions:

        def _recency(s: SessionSnapshot) -> float:
            try:
                return datetime.fromisoformat(s.event_at.replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                return 0.0

        states = sorted(states, key=_recency, reverse=True)[:max_sessions]
    return states


# ---------------------------------------------------------------------------
# Claude 네이티브 실행 판별 — 앱 내부 Claude Code는 독립 CLI가 아니다.
# ---------------------------------------------------------------------------


def classify_claude_linux_processes(
    processes: Iterable, *, complete: bool = True
) -> dict[str, str]:
    from connector.process_snapshot import classify_linux_cli

    return classify_linux_cli(
        processes, client="claude-code", names={"claude"}, complete=complete,
        executable_match=lambda path: "/.local/share/claude/versions/" in path
        or path.endswith("/.local/bin/claude"),
        helper_match=lambda path: False,
    )


def classify_claude_processes(processes: Iterable, *, complete: bool = True) -> dict[str, str]:
    return classify_native_tool_processes(
        processes, cli_client="claude-code", desktop_client="claude-desktop",
        cli_names={"claude"}, desktop_names={"claude"}, complete=complete,
        desktop_match=lambda path: "/windowsapps/claude_" in path
        and path.endswith("/app/claude.exe"),
        cli_match=lambda path: path.endswith("/.local/bin/claude.exe")
        or "/.local/share/claude/versions/" in path,
        helper_match=lambda path: "/claude-data/" in path
        or "/extensions/anthropic.claude-code-" in path,
    )
