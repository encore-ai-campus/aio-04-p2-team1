"""대화 추출기 — Claude / Codex / Antigravity 세션을 같은 형식의 '턴'으로 정규화한다 (1209-SV03).

1209-SS01 추출기(`session_summary/extract_sessions.py`)를 수집기로 옮긴 것이다.
사용자 요청, 진행 안내문(commentary), 최종 답변만 꺼낸다. 도구 결과·추론·시스템 주입
블록은 읽지 않는다. 원본 파일은 읽기만 하고 수정하지 않는다.

마스킹은 PC 안에서 서버 전송 전에 한다: 수집기 공용 `_redact_secrets`(키·토큰·비밀번호
형태)와 개인 홈 경로 치환. 패턴 기반이라 문장으로 쓴 비밀번호는 못 잡는다.

도구별로 읽는 곳:
  Claude      ``~/.claude/projects/<slug>/<id>.jsonl`` — type=user|assistant 줄의 text 블록.
  Codex       ``~/.codex/sessions/**/rollout-*.jsonl`` — item_completed, turn_aborted.
  Antigravity ``<base>/brain/<id>/.system_generated/logs/transcript.jsonl``.

마지막 턴 종료 신호(1211) — 세션의 ``last_turn_ended``가 True면 수집기가 정착 대기 없이 확정한다:
  Claude      마지막 assistant 줄의 ``stop_reason``이 end_turn·stop_sequence, 또는 사용자 중단.
  Codex       마지막 턴 뒤 ``task_complete``·``turn_aborted`` 이벤트(다시 ``task_started``면 해제).
  Antigravity 마지막 단계가 ``tool_calls`` 없는 ``PLANNER_RESPONSE``(DONE), 또는 취소.
신호가 없거나 도구 단계·시스템 메시지로 끝나면 False — 수집기가 시간 기준으로 판단한다.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from connector.collector_common import _redact_secrets

EXTRACTOR_VERSION = "conv-ext-1"

_HOME = re.compile(r"(?i)([A-Z]:[\\/]+Users[\\/]+)[^\\/\s]+")
_LINUX_HOME = re.compile(r"/home/[^/\s]+")


def mask(text: str, stats: Counter[str] | None = None) -> str:
    """비밀값·개인 홈 경로 마스킹(완전한 제거를 보장하지 않는다)."""
    out = _redact_secrets(text)
    if stats is not None and out != text:
        stats["secret"] += 1
    out2 = _HOME.sub(r"\1<user>", out)
    out2 = _LINUX_HOME.sub("/home/<user>", out2)
    if stats is not None and out2 != out:
        stats["home_path"] += 1
    return out2


def _turn(n: int, user: dict[str, Any]) -> dict[str, Any]:
    return {"turn": n, "user": user, "answers": [], "flags": []}


def _finish(turns: list[dict[str, Any]], promote: bool = True) -> None:
    """턴 마감: 마지막 답변은 final_answer, 앞의 것은 commentary, 상태를 정한다."""
    for t in turns:
        ans = t["answers"]
        if promote and ans and not any(a["kind"] == "final_answer" for a in ans):
            ans[-1]["kind"] = "final_answer"  # Claude·Antigravity: 마지막 본문이 최종 답변
        has_final = any(a["kind"] == "final_answer" for a in ans)
        if "aborted" in t["flags"]:
            t["status"] = "aborted"
        elif "tool_incomplete" in t["flags"]:
            t["status"] = "incomplete_tool" if has_final else "no_final_incomplete_tool"
        else:
            t["status"] = "complete" if has_final else "no_final"
        t["flags"] = sorted(set(t["flags"]))


def _session(tool: str, sid: str, title: str | None, turns: list[dict[str, Any]],
             **extra: Any) -> dict[str, Any]:
    s: dict[str, Any] = {"tool": tool, "session_id": sid, "title": title, "turns": turns}
    s.update(extra)
    return s


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


# ---------------------------------------------------------------- Claude
_CLAUDE_SKIP_PREFIX = (
    "<local-command-", "<command-name>", "<command-message>", "<system-reminder>", "Caveat:",
)


def _claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
    )


_CLAUDE_END_STOPS = ("end_turn", "stop_sequence")


def extract_claude(path: Path) -> dict[str, Any]:
    turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    title = None
    sid = path.stem
    ended = False  # 마지막 턴 종료 신호
    for pos, line in enumerate(_read_lines(path)):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "custom-title":
            raw_title = d.get("customTitle") or d.get("title")
            if raw_title:
                title = mask(str(raw_title))
            continue
        if t not in ("user", "assistant"):
            continue
        sid = d.get("sessionId") or sid
        if d.get("isSidechain"):
            continue
        msg = d.get("message") or {}
        text = _claude_text(msg.get("content", "")).strip()
        ts = d.get("timestamp")
        if t == "user":
            if d.get("isMeta") or d.get("isCompactSummary"):
                continue
            if not text:  # tool_result 전용 항목
                continue
            if text.startswith("[Request interrupted"):
                if cur is not None:
                    cur["flags"].append("aborted")
                    ended = True
                continue
            if text.startswith(_CLAUDE_SKIP_PREFIX):
                continue
            cur = _turn(len(turns) + 1, {"text": mask(text), "pos": pos, "ts": ts})
            turns.append(cur)
            ended = False
        elif cur is not None:
            # 도구 호출(tool_use)·길이 초과면 아직 진행 중, end_turn이면 답변 완료
            ended = msg.get("stop_reason") in _CLAUDE_END_STOPS
            if text:
                cur["answers"].append(
                    {"kind": "commentary", "text": mask(text), "pos": pos, "ts": ts}
                )
    _finish(turns)
    if not title and turns:
        title = turns[0]["user"]["text"][:40]
    return _session("claude", sid, title, turns, last_turn_ended=bool(turns) and ended)


# ---------------------------------------------------------------- Codex
def _question_reply_text(text: str) -> str:
    body = (
        text.replace("<send_user_message_question_reply>", "")
        .replace("</send_user_message_question_reply>", "")
        .strip()
    )
    try:
        items = json.loads(body)
    except ValueError:
        return "[AI 질문에 대한 사용자 선택] (해석 불가)"
    parts = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict):
            parts.append(f"[AI 질문] {it.get('question', '')}\n[사용자 답] {it.get('answer', '')}")
    return "\n".join(parts) or "[AI 질문에 대한 사용자 선택] (내용 없음)"


def extract_codex(path: Path) -> dict[str, Any]:
    turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    sid = path.stem
    source: Any = None
    ended = False  # 마지막 턴 종료 신호
    for pos, line in enumerate(_read_lines(path)):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        pl = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        et = d.get("type")
        if et == "session_meta":
            sid = pl.get("id") or sid
            source = pl.get("source")
            continue
        if et != "event_msg":
            continue
        pt = pl.get("type")
        if pt == "task_started":
            ended = False
        elif pt == "task_complete":
            ended = True
        if pt == "turn_aborted" and cur is not None:
            cur["flags"].append("aborted")
            ended = True
        elif pt == "item_completed":
            it = pl.get("item") or {}
            ty = it.get("type")
            if ty not in ("UserMessage", "AgentMessage"):
                continue
            c = it.get("content")
            text = (
                "".join(b.get("text", "") for b in c if isinstance(b, dict))
                if isinstance(c, list)
                else str(c or "")
            )
            text = text.replace("\\\n", "\n").strip()  # 마크다운 강제 줄바꿈 `\` 제거
            ts = d.get("timestamp")
            if ty == "UserMessage":
                if text.startswith("<send_user_message_question_reply>"):
                    cur = _turn(len(turns) + 1, {"text": mask(_question_reply_text(text)),
                                                 "pos": pos, "ts": ts})
                else:
                    cur = _turn(len(turns) + 1, {"text": mask(text), "pos": pos, "ts": ts})
                turns.append(cur)
                ended = False
            elif cur is not None and text:
                kind = "final_answer" if it.get("phase") == "final_answer" else "commentary"
                cur["answers"].append({"kind": kind, "text": mask(text), "pos": pos, "ts": ts})
    _finish(turns, promote=False)
    title = turns[0]["user"]["text"][:40] if turns else None
    helper = isinstance(source, dict) and "subagent" in source
    return _session(
        "codex", sid, title, turns, helper_session=helper, last_turn_ended=bool(turns) and ended
    )


# ---------------------------------------------------------------- Antigravity
_USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)


def transcript_path(brain_dir: Path) -> Path | None:
    for cand in (
        brain_dir / ".system_generated" / "logs" / "transcript.jsonl",
        brain_dir / "logs" / "transcript.jsonl",
        brain_dir / "transcript.jsonl",
    ):
        if cand.exists():
            return cand
    return None


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while i < len(b):
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        if not x & 0x80:
            return r, i
        s += 7
    raise ValueError("truncated varint")


def agy_parent(db_path: Path) -> dict[str, Any] | None:
    """대화 DB parent_references(protobuf)에서 부모 대화 ID(필드 6)와 분기 지점(필드 2)을 읽는다."""
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("select data from parent_references order by idx limit 1").fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not row:
        return None
    b = bytes(row[0])
    i = 0
    out: dict[int, Any] = {}
    try:
        while i < len(b):
            k, i = _varint(b, i)
            f, w = k >> 3, k & 7
            if w == 0:
                v, i = _varint(b, i)
            elif w == 2:
                ln, i = _varint(b, i)
                v = b[i:i + ln]
                i += ln
            else:
                break
            out[f] = v
    except ValueError:
        return None
    pid = out.get(6)
    return {"parent_id": pid.decode("utf-8", "replace") if isinstance(pid, bytes) else None,
            "branch_step": out.get(2)}


def extract_agy(brain_dir: Path, sid: str, agy_db: Path | None = None) -> dict[str, Any]:
    tpath = transcript_path(brain_dir)
    if tpath is None:
        raise FileNotFoundError(f"transcript.jsonl 없음: {brain_dir}")
    parent = agy_parent(agy_db) if agy_db is not None and agy_db.exists() else None
    branch_step = (
        parent["branch_step"] if parent and parent.get("branch_step") is not None else -1
    )
    turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    inherited_turns = 0
    ended = False  # 마지막 턴 종료 신호 — 마지막 단계가 도구 호출 없는 AI 답변(DONE)이면 True
    for pos, line in enumerate(_read_lines(tpath)):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        ty = d.get("type")
        step = int(d.get("step_index", pos))
        inherited = step <= branch_step
        if ty == "USER_INPUT":
            m = _USER_REQ.search(d.get("content") or "")
            text = (m.group(1) if m else (d.get("content") or "")).strip()
            if inherited:
                inherited_turns += 1
                cur = None
                continue
            cur = _turn(len(turns) + 1, {"text": mask(text), "pos": step,
                                         "ts": d.get("created_at")})
            turns.append(cur)
            ended = False
        elif cur is None:
            continue
        elif ty == "PLANNER_RESPONSE":
            st = d.get("status")
            ended = st == "CANCELED" or (st == "DONE" and not d.get("tool_calls"))
            if st == "CANCELED":  # AI 답변 단계 취소 = 사용자가 답변 도중 중단
                cur["flags"].append("aborted")
            text = (d.get("content") or "").strip()
            if text:
                cur["answers"].append({"kind": "commentary", "text": mask(text), "pos": step,
                                       "ts": d.get("created_at")})
                cur["_run_pending"] = False
        elif ty == "GENERIC":
            ended = False  # 도구 단계로 끝나면 신호 없음(시간 기준으로 판단)
            st = d.get("status")
            if st == "RUNNING":
                # 백그라운드 작업 시작 알림 — 뒤에 AI 답변이 이어지지 않을 때만 미완료로 본다.
                cur["_run_pending"] = True
            elif st == "CANCELED":
                cur["flags"].append("aborted")
            elif st == "ERROR":
                cur["flags"].append("tool_error")
        else:
            ended = False  # 시스템 메시지·체크포인트 등으로 끝나면 신호 없음
    for t in turns:
        if t.pop("_run_pending", False):
            t["flags"].append("tool_incomplete")
    _finish(turns)
    title = turns[0]["user"]["text"][:40] if turns else None
    return _session(
        "antigravity",
        sid,
        title,
        turns,
        parent=parent,
        inherited_user_steps=inherited_turns,
        last_turn_ended=bool(turns) and ended,
    )


def to_wire_turns(session: dict[str, Any]) -> list[dict[str, Any]]:
    """정규화 세션 → 서버 `POST /conversations/turns`의 turns 항목(안내문은 목록으로)."""
    parent = session.get("parent") or {}
    parent_id = parent.get("parent_id") or ""
    branch_no = session.get("inherited_user_steps") if parent_id else None
    out = []
    for t in session["turns"]:
        out.append({
            "turn_key": f"p{t['user']['pos']}",
            "turn_no": t["turn"],
            "user_text": t["user"]["text"],
            "commentary_text": [a["text"] for a in t["answers"] if a["kind"] == "commentary"],
            "final_answer_text": "\n\n".join(
                a["text"] for a in t["answers"] if a["kind"] == "final_answer"
            ),
            "status": t["status"],
            "occurred_at": str(t["user"].get("ts") or ""),
            "extractor_version": EXTRACTOR_VERSION,
            "parent_external_session_id": parent_id,
            "branch_turn_no": branch_no,
        })
    return out
