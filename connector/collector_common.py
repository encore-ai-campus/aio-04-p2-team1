"""커넥터 컬렉터 공통 기반 — scan 헬퍼, HTTP, 영속 상태, diff 엔진.

workmateboard `bridge_common.py`의 스캔 의미론과 `agent_bridge.py`의
Bridge diff/push 의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 공통 모듈이다. devin_collector를
포함한 각 도구 커넥터는 이 모듈의 `CollectorEngine`을 상속해 scan 함수와
식별자(provider_family/surface/evidence/client_name)만 제공한다.

실행 계약(모든 커넥터 동일):

- scan 로컬 소스 → 영속 상태와 diff → events/batch 배치 emit.
- session_started/session_ended/run_state_changed/usage_reported만
  emit한다 — 종결 상태(completed/failed/cancelled)는 매핑하지 않는다
  (로컬 CLI 세션은 재개 가능).
- POST 실패 시 사이클 중간 상태(seq 증가·스냅샷·ended 플래그)를 전부
  롤백한다 — 다음 사이클이 동일 seq로 이벤트를 재생성하므로 이벤트 id도
  동일해 서버에서 duplicate로 판정된다(conflict 아님).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

logger = logging.getLogger("agentcenter.collector_common")


def classify_native_tool_processes(
    processes: Iterable[Any], *, cli_client: str, desktop_client: str,
    cli_names: set[str], desktop_names: set[str],
    desktop_match: Callable[[str], bool], cli_match: Callable[[str], bool],
    helper_match: Callable[[str], bool] = lambda path: False,
    complete: bool = True,
) -> dict[str, str]:
    """실행 경로·부모 관계로 네이티브 CLI와 앱을 구분한다. argv는 읽지 않는다."""
    rows = list(processes)
    by_pid = {p.pid: p for p in rows}
    result = dict.fromkeys((cli_client, desktop_client), "stopped" if complete else "unknown")

    def path_of(p: Any) -> str:
        return (p.executable or "").replace("\\", "/").lower()

    def name_of(p: Any) -> str:
        return p.name.lower().removesuffix(".exe")

    def uncertain(client: str) -> None:
        if result[client] != "running":
            result[client] = "unknown"

    for p in rows:
        path, name = path_of(p), name_of(p)
        if desktop_match(path):
            result[desktop_client] = "running"
            continue
        known_cli = cli_match(path)
        if name not in cli_names | desktop_names and not known_cli:
            continue
        seen = {p.pid}
        parent = by_pid.get(p.parent_pid)
        app_parent = ambiguous_parent = False
        while parent and parent.pid not in seen:
            seen.add(parent.pid)
            parent_path, parent_name = path_of(parent), name_of(parent)
            app_parent |= desktop_match(parent_path)
            ambiguous_parent |= parent_name in desktop_names and not parent_path
            parent = by_pid.get(parent.parent_pid)
        if parent is not None:
            ambiguous_parent = True  # 순환 부모 관계는 실행 근거로 사용하지 않는다.
        if app_parent or helper_match(path):
            # 경로 접근이 막힌 앱 자식도 부모 앱이 확인되면 독립 CLI로 세지 않는다.
            continue
        if name in cli_names or known_cli:
            if path and not ambiguous_parent and known_cli:
                result[cli_client] = "running"
            else:
                uncertain(cli_client)
                if name in desktop_names:
                    uncertain(desktop_client)
        elif name in desktop_names:
            uncertain(desktop_client)
    return result

# ---------------------------------------------------------------------------
# 상수 — bridge_common.py에서 포팅
# ---------------------------------------------------------------------------

IDLE_SECONDS = 45.0
ENDED_SECONDS = 60.0
SUBAGENT_BUSY_SECONDS = 180.0
HTTP_TIMEOUT = 10.0

_CLAUDE_HEAD_BYTES = 128 * 1024
_CLAUDE_TAIL_BYTES = 512 * 1024
_CODEX_HEAD_BYTES = 64 * 1024
_CODEX_TAIL_BYTES = 256 * 1024

_STATUS_VALUES = ("working", "decision", "rest", "ended")

# 스캔 상태(working|decision|rest) → 서버 run status.
# 종결 상태는 의도적으로 매핑하지 않는다 — 로컬 CLI 세션은 재개된다.
_RUN_STATUS = {
    "working": "running",
    "decision": "waiting_input",
    "rest": "idle",
}

_DECISION_TOOLS = frozenset({"ask_user_question", "request_user_input"})


def run_status_for(scan_status: str) -> str:
    """스캔 상태 → 서버 run status. 미지는 'unknown'(비종결)."""
    return _RUN_STATUS.get(scan_status, "unknown")


# ---------------------------------------------------------------------------
# 공통 헬퍼 (bridge_common.py 포팅)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 비밀값 마스킹 — 프롬프트/툴 텍스트/ protobuf blob 에 섞여 들어온
# api key·token·password 류가 doing/title 등 이벤트 payload로 새지 않게
# 한다. _clip이 모든 사용자 텍스트의 단일 통과 지점(choke point)이다.
# ---------------------------------------------------------------------------

_REDACTED = "***"

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_AUTH_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
# JWT (eyJ...header.payload.signature)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")
# 알려진 서비스 토큰 접두사 — sk-..., sk_live_..., ghp_..., glpat-... 등
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk|rk|pk)[-_][A-Za-z0-9][A-Za-z0-9_-]{7,}"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{15,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{15,}"
    r"|\bglpat-[A-Za-z0-9_-]{15,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{8,}"
    r"|\bAKIA[0-9A-Z]{16}"
    r"|\bASIA[0-9A-Z]{16}"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\bya29\.[0-9A-Za-z_-]{20,}"
)
# URL userinfo — scheme://user:pass@host 형태. DATABASE_URL 같이
# 비밀 키워드가 이름에 없는 연결 문자열로 들어와도 자격증명이
# doing/title payload로 새지 않게 한다. userinfo는 authority 구간
# 안에서만 존재하므로 '/', '?', '#', '@'를 포함할 수 없다.
_URL_USERINFO_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#@]+@")
# NAME=VALUE / "name": "value" 형태 — 이름이 민감 키워드를 포함할 때만 마스킹.
# `input_tokens=5`·`token_count` 같은 비밀이 아닌 이름은 걸리지 않는다.
_KV_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_.\-]{0,63})\"?(\s*[:=]\s*)"
    r"(\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|[^\s\"',;)\]}]+)"
)
# token_count/input_token_total 같은 사용량 지표는 비밀이 아니므로
# keyword 뒤에 계량 접미사가 붙은 이름은 제외한다.
_SECRET_NAME_RE = re.compile(
    r"(?i)(^|[_\-])(key|token|secret|password|passwd|credential|apikey|authkey)"
    r"(?![_\-]?(?:count|total|used|remaining|limit|budget|cost|price)s?\b)($|[_\-])"
)
_SECRET_NAME_CAMEL_RE = re.compile(r"[a-z](Key|Token|Secret|Password|Passwd|Credential)")


def _kv_repl(m: re.Match[str]) -> str:
    name = m.group(1)
    if _SECRET_NAME_RE.search(name) or _SECRET_NAME_CAMEL_RE.search(name):
        value = m.group(3)
        if value[:1] in ('"', "'"):
            quote = value[0]
            return f"{name}{m.group(2)}{quote}{_REDACTED}{quote}"
        return f"{name}{m.group(2)}{_REDACTED}"
    return m.group(0)


def _redact_secrets(text: str) -> str:
    """텍스트에서 명백한 비밀값을 마스킹한다 — 관측 payload 안전 경계."""
    if not text:
        return text
    out = _PEM_RE.sub(_REDACTED, text)
    out = _AUTH_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", out)
    out = _JWT_RE.sub(_REDACTED, out)
    out = _TOKEN_PREFIX_RE.sub(_REDACTED, out)
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}@", out)
    return _KV_RE.sub(_kv_repl, out)


def _clip(text: str | None, limit: int) -> str:
    if not text:
        return ""
    # 모든 관측 텍스트(title/doing/ask)가 이 함수를 통과한다 — 여기서
    # 비밀값을 마스킹하면 payload 유출 경로가 단일 지점으로 모인다.
    return " ".join(_redact_secrets(text).split())[:limit].strip()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int((ts % 1) * 1000):03d}Z"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _alive(mtime: float, now: float) -> bool:
    """ENDED_SECONDS 이내 파일만 세션으로 취급."""
    return 0.0 < mtime and (now - mtime) <= ENDED_SECONDS


def _base_status(mtime: float, now: float) -> str:
    return "working" if (now - mtime) < IDLE_SECONDS else "rest"


def _is_decision_tool(name: str) -> bool:
    return name.rsplit(".", 1)[-1].lower() in _DECISION_TOOLS


def _usage_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _read_edges(path: Path, head_bytes: int, tail_bytes: int) -> tuple[bytes, bytes]:
    """파일 앞/뒤 일부만 읽는다. 작은 파일은 전체를 head로 반환."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(min(head_bytes, size))
            if size <= head_bytes:
                return head, b""
            if size <= head_bytes + tail_bytes:
                # 중간 크기 파일 — head 이후~EOF를 tail로 읽어 중간 구간 유실 방지
                f.seek(head_bytes)
                return head, f.read()
            f.seek(size - tail_bytes)
            tail = f.read(tail_bytes)
            return head, tail
    except OSError as e:
        logger.debug("read failed %s: %s", path, e)
        return b"", b""


def _iter_jsonl(data: bytes) -> Iterable[dict]:
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(obj, dict):
            yield obj


def _text_of_content(content: object) -> str:
    """message.content(str | list[block])에서 텍스트를 추출."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block.get("type") == "output_text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _blocks(content: object) -> list[dict]:
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _tool_use_names(content: object) -> list[str]:
    return [
        str(b.get("name") or "tool")
        for b in _blocks(content)
        if b.get("type") in ("tool_use", "tool_call", "function_call")
    ]


def _has_tool_result(content: object) -> bool:
    return any(b.get("type") == "tool_result" for b in _blocks(content))


# ---------------------------------------------------------------------------
# 세션 스냅샷 — 스캐너 출력 계약 (SessionState 대응)
# ---------------------------------------------------------------------------


@dataclass
class TurnSnapshot:
    """세션 내부 턴 1개 — run_id=turn_id의 run_state_changed emit용.

    파일 기반 수집에서 세션은 재개 가능 단위이므로 턴 완료를 세션 상태로
    표현할 수 없다. 턴을 별도 run으로 기록하기 위한 최소 스냅샷이다."""

    turn_id: str
    status: str = "running"  # running | completed | failed | cancelled
    event_at: str = ""  # ISO timestamp
    doing: str = ""
    # 턴 누적 토큰 (원천 제공 시) — usage_reported(run_id=turn_id)용.
    tokens_in: int | None = None
    tokens_out: int | None = None
    tokens_cached: int | None = None
    # None inherits the session model (existing collectors). Accounting runs
    # may pin a model so a later session model switch cannot reattribute usage.
    model: str | None = None
    is_accounting: bool = False  # Model counter bucket, not a user conversation turn.


_OBSERVED_EFFORTS = frozenset({"low", "medium", "high"})


def normalize_effort(value: Any) -> str:
    """추론 강도 원문 → 'low'|'medium'|'high'|''.

    실측으로 확인된 값만 통과시킨다. 그 밖의 값(미관측 단계·형식 오류)은
    추측해 매핑하지 않고 빈 문자열로 버린다."""
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    return text if text in _OBSERVED_EFFORTS else ""


@dataclass
class SessionSnapshot:
    """스캔 1회 결과 — 세션 1개의 관측 스냅샷.

    devin_collector의 DevinSessionState와 동일 필드 계약을 가진다 —
    엔진이 attribute 접근만 하므로 어느 스냅샷 타입이든 호환된다."""

    session_key: str
    turns: list[TurnSnapshot] = field(default_factory=list)
    title: str = ""
    status: str = "rest"  # working | decision | rest
    doing: str = ""
    model: str = ""  # 응답 모델 (response_model)
    requested_model: str = ""  # 요청 모델 (선택 출처)
    effort: str = ""  # 추론 강도 low|medium|high (관측된 값만, 없으면 빈 값)
    tokens_in: int | None = None  # 누적 입력 토큰 (수집 불가 시 None)
    tokens_out: int | None = None
    tokens_cached: int | None = None
    requests: int | None = None
    tool_calls: int | None = None
    event_at: str = ""  # ISO timestamp (파일 mtime/last_activity_at 기준)
    project: str = ""
    path: str = ""
    client_name: str = ""
    surface: str = ""
    evidence: str = ""


# ---------------------------------------------------------------------------
# 영속 상태 — 세션별 seq/토탈/마지막 시그니처 (Bridge._last/_last_push/
# _ended_sent에 대응)
# ---------------------------------------------------------------------------

_ENDED_KEEP_SECONDS = 30 * 24 * 3600.0  # ended 항목은 델타 기준 유지를 위해 보존
_STATE_VERSION = 1


@dataclass
class SessionTrack:
    """세션별 영속 추적 상태."""

    seq: int = 0  # 이 세션의 다음 source_sequence
    last_push: float = 0.0
    sig: str = ""  # 마지막 emit 시그니처 (status|doing|title|project|model)
    ended: bool = False
    # 마지막으로 관측/emit된 누적값 — usage_reported 델타 계산 기준
    tokens_in: int | None = None
    tokens_out: int | None = None
    tokens_cached: int | None = None
    requests: int | None = None
    tool_calls: int | None = None
    # emit 완료된 턴 id — 턴 run의 중복 emit 방지(최근 500개만 유지)
    turns_sent: list[str] = field(default_factory=list)
    turn_status: dict[str, str] = field(default_factory=dict)
    # 턴별 마지막 emit 누적 [in,out,cached] (-1=미관측) — usage 델타 기준
    turn_usage: dict[str, list[int]] = field(default_factory=dict)
    turn_seen_usage: dict[str, list[int]] = field(default_factory=dict)
    # 세션 run에 emit된 미귀속 잔여 누적 — usage_reported 델타 기준.
    # 세션 총량에서 관측된 턴 토큰 합을 뺀 값(스캔 창 밖 턴·집계 오차 흡수).
    resid_in: int | None = None
    resid_out: int | None = None
    resid_cached: int | None = None
    # ended 이벤트 재구성용 마지막 스냅샷
    title: str = ""
    status: str = ""
    doing: str = ""
    project: str = ""
    model: str = ""
    requested_model: str = ""
    effort: str = ""
    client_name: str = ""
    surface: str = ""
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "last_push": self.last_push,
            "sig": self.sig,
            "ended": self.ended,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "tokens_cached": self.tokens_cached,
            "requests": self.requests,
            "tool_calls": self.tool_calls,
            "turns_sent": self.turns_sent[-500:],
            "turn_status": dict(list(self.turn_status.items())[-500:]),
            "turn_usage": {
                k: [int(x) for x in v[:3]]
                for k, v in list(self.turn_usage.items())[-1000:]
                if isinstance(v, list) and len(v) >= 3
            },
            "turn_seen_usage": dict(list(self.turn_seen_usage.items())[-1000:]),
            "resid_in": self.resid_in,
            "resid_out": self.resid_out,
            "resid_cached": self.resid_cached,
            "title": self.title,
            "status": self.status,
            "doing": self.doing,
            "project": self.project,
            "model": self.model,
            "requested_model": self.requested_model,
            "effort": self.effort,
            "client_name": self.client_name,
            "surface": self.surface,
            "evidence": self.evidence,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> SessionTrack:
        def _i(v: Any) -> int | None:
            return v if isinstance(v, int) and not isinstance(v, bool) else None

        return SessionTrack(
            seq=_i(d.get("seq")) or 0,
            last_push=float(d.get("last_push") or 0.0),
            sig=str(d.get("sig") or ""),
            ended=bool(d.get("ended")),
            tokens_in=_i(d.get("tokens_in")),
            tokens_out=_i(d.get("tokens_out")),
            tokens_cached=_i(d.get("tokens_cached")),
            requests=_i(d.get("requests")),
            tool_calls=_i(d.get("tool_calls")),
            turns_sent=(
                [str(x) for x in d["turns_sent"] if isinstance(x, str)][-500:]
                if isinstance(d.get("turns_sent"), list)
                else []
            ),
            turn_status=(
                {str(k): str(v) for k, v in d["turn_status"].items()
                 if isinstance(k, str) and isinstance(v, str)}
                if isinstance(d.get("turn_status"), dict) else {}
            ),
            turn_usage=(
                {
                    str(k): [int(x) for x in v[:3]]
                    for k, v in d["turn_usage"].items()
                    if isinstance(v, list)
                    and len(v) >= 3
                    and all(isinstance(x, int) and not isinstance(x, bool) for x in v[:3])
                }
                if isinstance(d.get("turn_usage"), dict)
                else {}
            ),
            turn_seen_usage=(
                {str(k): [int(x) for x in v[:3]]
                 for k, v in d["turn_seen_usage"].items()
                 if isinstance(k, str) and isinstance(v, list) and len(v) >= 3
                 and all(isinstance(x, int) and not isinstance(x, bool) for x in v[:3])}
                if isinstance(d.get("turn_seen_usage"), dict) else {}
            ),
            resid_in=_i(d.get("resid_in")),
            resid_out=_i(d.get("resid_out")),
            resid_cached=_i(d.get("resid_cached")),
            title=str(d.get("title") or ""),
            status=str(d.get("status") or ""),
            doing=str(d.get("doing") or ""),
            project=str(d.get("project") or ""),
            model=str(d.get("model") or ""),
            requested_model=str(d.get("requested_model") or ""),
            effort=normalize_effort(d.get("effort")),
            client_name=str(d.get("client_name") or ""),
            surface=str(d.get("surface") or ""),
            evidence=str(d.get("evidence") or ""),
        )


@dataclass
class CollectorState:
    sessions: dict[str, SessionTrack] = field(default_factory=dict)
    # Accounting high-water marks and exact retry envelopes are not subject to
    # the 30-day observation-session cleanup. Scope is this collector state file.
    accounting_usage: dict[str, list[int]] = field(default_factory=dict)
    accounting_outbox: dict[str, dict[str, Any]] = field(default_factory=dict)
    accounting_baseline_prepared: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _STATE_VERSION,
            "sessions": {k: v.to_dict() for k, v in self.sessions.items()},
            "accounting_usage": self.accounting_usage,
            "accounting_outbox": self.accounting_outbox,
            "accounting_baseline_prepared": self.accounting_baseline_prepared,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> CollectorState:
        st = CollectorState()
        st.accounting_baseline_prepared = d.get("accounting_baseline_prepared") is True
        ledger = d.get("accounting_usage", {})
        outbox = d.get("accounting_outbox", {})
        if not isinstance(ledger, dict) or not isinstance(outbox, dict):
            raise ValueError("invalid accounting state; restore a verified state copy")
        for key, values in ledger.items():
            if (isinstance(key, str) and isinstance(values, list) and len(values) == 3
                    and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                            for v in values)):
                st.accounting_usage[key] = values
            else:
                raise ValueError("invalid accounting high-water mark")
        for key, item in outbox.items():
            if (isinstance(key, str) and isinstance(item, dict)
                    and isinstance(item.get("event"), dict)
                    and isinstance(item.get("totals"), list) and len(item["totals"]) == 3
                    and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                            for v in item["totals"])):
                st.accounting_outbox[key] = item
            else:
                raise ValueError("invalid accounting outbox")
        raw = d.get("sessions") if isinstance(d, dict) else None
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    st.sessions[str(k)] = SessionTrack.from_dict(v)
        return st


def load_state(path: Path) -> CollectorState:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return CollectorState()
    except json.JSONDecodeError as exc:
        raise ValueError(
            "invalid collector state; restore a verified copy before collecting"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError("collector state must be an object; restore a verified copy")
    return CollectorState.from_dict(data)


def save_state(path: Path, state: CollectorState, *, now: float) -> None:
    """tmp+rename 원자적 저장. ended 장기 항목은 프루닝한다."""
    # ended 세션은 재등장 시 seq/델타 기준이 필요해 보존하되, 너무 오래된
    # 것은 버린다 — 재등장하면 새 세션처럼 session_started부터 다시 시작.
    cutoff = now - _ENDED_KEEP_SECONDS
    state.sessions = {
        k: v for k, v in state.sessions.items() if not v.ended or v.last_push >= cutoff
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # pid 포함 tmp명 — 동시 실행 인스턴스가 서로의 임시 파일을 rename으로
    # 훔치거나 혼합 JSON을 쓰는 것을 막는다(인스턴스 락과 이중 방어).
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _signature(state: Any) -> str:
    """변경 감지용 시그니처 — 토큰/시각은 제외(usage/heartbeat이 담당)."""
    return "|".join(
        [
            str(state.status),
            str(state.doing),
            str(state.title),
            str(state.project),
            str(state.model),
            str(state.requested_model),
            str(getattr(state, "effort", "")),
            str(getattr(state, "client_name", "")),
            str(getattr(state, "surface", "")),
        ]
    )


def _event_id(session_key: str, etype: str, status: str, seq: int, tag: str, *, prefix: str) -> str:
    """결정적 이벤트 id — 내용 태그를 포함해 "같은 seq + 다른 payload"가
    서버 conflict가 아닌 신규 이벤트로 수용되게 한다. 동일 내용 재전송은
    동일 id+동일 payload라 duplicate로 판정된다."""
    raw = f"{session_key}|{etype}|{status}|{seq}|{tag}"
    # sha1은 보안 용도가 아니라 결정적 dedupe id 생성 — 충돌 저항이면 충분.
    return prefix + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:32]  # noqa: S324


# ---------------------------------------------------------------------------
# HTTP — urllib stdlib, 타임아웃 10s, 네트워크 오류 지수 백오프 재시도
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리디렉션 거부 — urllib 기본 핸들러는 301/302/303에서 Authorization
    헤더를 새 호스트로 그대로 전달해 Bearer token이 유출될 수 있다.
    AgentCenter API는 리디렉션을 반환하지 않으므로 3xx는 오류로 처리한다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN202
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)

# 응답 본문 상한 — 서버가 계속 데이터를 흘려도 read()가 무기한 블록되지
# 않도록 총량을 제한한다(초과 시 잘린 본문은 JSON 파싱 실패로 수렴).
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class CollectorHTTP:
    """events/batch + heartbeats POST 클라이언트."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = HTTP_TIMEOUT,
        user_agent: str = "agentcenter-collector/0.1",
    ):
        base = base_url.rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("AGENTCENTER_BASE_URL must be http(s)")
        self.base_url = base
        self._token = token
        self._timeout = timeout
        self._user_agent = user_agent

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[int, bytes]:
        """JSON 1회 — (status, body). GET은 payload가 없다."""
        url = f"{self.base_url}{path}"
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        )
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "User-Agent": self._user_agent,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        # noqa: S310 — base_url은 운영자가 지정한 커넥터 엔드포인트이며
        # http/https 스킴만 허용한다(__init__에서 검증).
        req = urllib.request.Request(url, data=body, method=method, headers=headers)  # noqa: S310
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self._timeout) as resp:  # noqa: S310
                return resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            raw = b""
            try:
                raw = e.read(MAX_RESPONSE_BYTES + 1) if e.fp else b""
            except Exception as read_err:
                logger.debug("error body read failed: %s", read_err)
            return e.code, raw

    def get_json(self, path: str) -> dict[str, Any] | None:
        """GET JSON — 네트워크 오류/비200/비JSON은 None."""
        try:
            status, raw = self._request_json("GET", path)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            logger.warning("GET %s network error: %s", path, e)
            return None
        if status != 200:
            logger.warning("GET %s HTTP %d", path, status)
            return None
        if len(raw) > MAX_RESPONSE_BYTES:
            logger.warning("GET %s response exceeds %d bytes", path, MAX_RESPONSE_BYTES)
            return None
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("GET %s returned non-JSON 200", path)
            return None
        return data if isinstance(data, dict) else {"items": []}

    def post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """POST JSON 1회 — (http_status, parsed_body|None). 재시도는 호출부."""
        try:
            status, raw = self._request_json("POST", path, payload, idempotency_key=idempotency_key)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            logger.warning("POST %s network error: %s", path, e)
            return 0, None
        data: dict[str, Any] | None = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8") or "{}")
                data = parsed if isinstance(parsed, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                data = None
        return status, data

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> tuple[int, bytes]:
        """POST JSON 1회 — (status, body). 네트워크 오류는 호출자에게 전파."""
        url = f"{self.base_url}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "User-Agent": self._user_agent,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        # noqa: S310 — base_url은 운영자가 지정한 커넥터 엔드포인트이며
        # http/https 스킴만 허용한다(__init__에서 검증).
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)  # noqa: S310
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self._timeout) as resp:  # noqa: S310
                return resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            raw = b""
            try:
                raw = e.read(MAX_RESPONSE_BYTES + 1) if e.fp else b""
            except Exception as read_err:
                logger.debug("error body read failed: %s", read_err)
            return e.code, raw

    def post_batch(self, events: list[dict[str, Any]]) -> dict[str, Any] | None:
        """POST /api/v1/events/batch — 결과 dict 또는 None(전송 실패).

        재시도 시 새 Idempotency-Key를 쓰지만 이벤트 id는 동일하므로
        서버 측 이벤트 dedupe가 중복 수용을 보장한다."""
        payload = {"events": events}
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                status, raw = self._post_json(
                    "/api/v1/events/batch",
                    payload,
                    idempotency_key=uuid.uuid4().hex,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = e
                logger.warning("events/batch network error (attempt %d/3): %s", attempt + 1, e)
                time.sleep(min(2.0**attempt, 8.0))
                continue
            if status == 200:
                if len(raw) > MAX_RESPONSE_BYTES:
                    logger.warning("events/batch response exceeds %d bytes", MAX_RESPONSE_BYTES)
                    return None
                try:
                    data = json.loads(raw.decode("utf-8") or "{}")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logger.warning("events/batch returned non-JSON 200")
                    return None
                return data if isinstance(data, dict) else {"results": []}
            if 500 <= status < 600 or status == 429:
                logger.warning("events/batch HTTP %d (attempt %d/3)", status, attempt + 1)
                time.sleep(min(2.0**attempt, 8.0))
                continue
            # 4xx — 재시도 무의미. 본문은 로깅하지 않는다(내용물 불명).
            logger.warning("events/batch HTTP %d — batch rejected", status)
            return None
        logger.warning("events/batch failed after retries: %s", last_err)
        return None

    def post_heartbeat(self) -> bool:
        """POST /api/v1/heartbeats — 성공 여부."""
        from connector.source_registry import observe_runtime

        try:
            status, _ = self._post_json(
                "/api/v1/heartbeats",
                {
                    "runtime_observations": observe_runtime(),
                    "hostname": socket.gethostname().split(".")[0],
                },
            )
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            logger.warning("heartbeats network error: %s", e)
            return False
        if not (200 <= status < 300):
            logger.warning("heartbeats HTTP %d", status)
            return False
        return True


# ---------------------------------------------------------------------------
# env 파일 / 인스턴스 락 헬퍼
# ---------------------------------------------------------------------------


def load_env_file(path: Path) -> int:
    """KEY=VALUE 형태 env 파일을 읽어 os.environ에 채운다.

    이미 설정된 변수는 덮어쓰지 않는다(실제 환경변수가 우선). '#' 주석과
    빈 줄은 무시한다. 반환값은 새로 설정된 키 수."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0
    loaded = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or key in os.environ:
            continue
        os.environ[key] = value
        loaded += 1
    return loaded


def acquire_instance_lock(lock_path: Path, tool: str) -> BinaryIO | None:
    """state 파일 옆 .lock에 OS별 배타 락 — 이미 잡혀 있으면 None.

    반환된 파일 핸들은 프로세스 수명 동안 열어둬야 한다(닫으면 락 해제)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")  # noqa: SIM115 — 프로세스 수명 동안 유지
    try:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.error("another %s collector instance holds %s — exiting", tool, lock_path)
            fh.close()
            return None
    except ImportError:
        import msvcrt

        if lock_path.stat().st_size == 0:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            logger.error("another %s collector instance holds %s — exiting", tool, lock_path)
            fh.close()
            return None
    return fh


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("invalid %s=%r — using default %s", name, raw, default)
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid %s=%r — using default %s", name, raw, default)
        return default


# ---------------------------------------------------------------------------
# CollectorEngine — Bridge.push 의미론을 이벤트 배치로 포팅
# ---------------------------------------------------------------------------


class CollectorEngine:
    """scan 결과를 diff해 events/batch로 emit하는 공통 엔진.

    서브클래스는 클래스 속성(tool 식별자)과 `_scan_sessions()`만 구현한다.

    - 변경(상태/doing/title/project/model) 또는 heartbeat 주기마다
      run_state_changed emit.
    - 세션 소멸 시 session_ended를 1회 emit 후 추적 중단(토탈은 ended
      기준선으로 보존). 재등장 시 ended 추적을 리셋하고 session_started부터
      다시 시작한다.
    - usage_reported는 누적 토큰이 마지막 emit 대비 증가했을 때만,
      델타 값으로 emit한다.

    POST 실패 시 사이클 중간 상태(seq 증가·스냅샷·ended 플래그)를 전부
    롤백한다 — 다음 사이클이 동일 seq로 이벤트를 재생성하므로 이벤트 id도
    동일해 서버에서 duplicate로 판정된다(conflict 아님)."""

    # 서브클래스가 지정하는 식별자
    tool: str = ""
    client_name: str = ""
    provider_family: str = ""
    surface: str = ""
    evidence: str = ""
    event_prefix: str = "event-"
    session_cls: type = SessionSnapshot
    adapter_cls: type | None = None  # client_name kwarg를 받는 어댑터 클래스

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        data_dir: Path,
        state_path: Path,
        poll_seconds: float = 30.0,
        heartbeat_seconds: float = 60.0,
        max_sessions: int = 50,
        adapter: Any = None,
        http: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.data_dir = data_dir
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.max_sessions = max_sessions
        if adapter is not None:
            self.adapter = adapter
        elif self.adapter_cls is not None:
            self.adapter = self.adapter_cls(client_name=self.client_name)
        else:
            raise ValueError(f"{type(self).__name__} requires adapter or adapter_cls")
        self.http = http or CollectorHTTP(
            base_url,
            token,
            user_agent=f"agentcenter-{self.tool}-collector/0.1",
        )
        self._clock = clock
        self._log = logging.getLogger(f"agentcenter.{self.tool}_collector")
        self.state = load_state(state_path)
        self._state_path = state_path
        self._last_heartbeat = 0.0
        # 사이클 단위 임시 상태 — __init__에서 초기화하고 cycle 시작 시 리셋.
        self._pending: dict[str, dict[str, Any]] = {}
        self._backup: dict[str, tuple[int, bool]] = {}
        self._ended_keys: set[str] = set()
        # run_step 공용 emit — 사이클의 스냅샷과 프로세스 내 중복 emit 방지 집합.
        # 재시작 시에는 동일 event_id로 재전송되어 서버 dedupe가 흡수한다.
        self._step_states: list[Any] = []
        self._emitted_steps: set[str] = set()

    # -- 서브클래스 구현 ---------------------------------------------------

    def _scan_sessions(self, now: float) -> list[Any]:
        """로컬 소스 스캔 → SessionSnapshot 호환 객체 리스트."""
        raise NotImplementedError

    # -- 세션 트랙 접근 ---------------------------------------------------

    def _track(self, key: str) -> SessionTrack:
        """세션 트랙 조회/생성. 첫 접근 시 (seq, ended)를 백업해 롤백에 쓴다."""
        tr = self.state.sessions.get(key)
        if tr is None:
            tr = SessionTrack()
            self.state.sessions[key] = tr
        if key not in self._backup:
            self._backup[key] = (tr.seq, tr.ended)
        return tr

    def _alloc_seq(self, key: str) -> int:
        tr = self._track(key)
        tr.seq += 1
        return tr.seq

    # -- 레코드 생성 -------------------------------------------------------

    def _record(
        self,
        state: Any,
        *,
        kind: str,
        occurred_at: str,
        status: str = "",
        usage: dict[str, Any] | None = None,
        run_id: str | None = None,
        doing: str | None = None,
    ) -> dict[str, Any]:
        """세션 상태 → 입력 레코드. seq는 emit 성공 시에만 커밋된다."""
        key = state.session_key
        seq = self._alloc_seq(key)
        # 내용 태그 — 상태 이벤트는 signature, usage는 토큰 델타 내용.
        # seq 롤백 후 내용이 바뀐 재emit이 conflict로 유실되지 않게 한다.
        if usage is not None:
            tag = "u:" + json.dumps(usage, sort_keys=True, separators=(",", ":"))
        else:
            tag = _signature(state)
        model_name = state.model or state.requested_model or None
        from connector.source_registry import infer_model_provider

        model_provider = infer_model_provider(model_name)
        record: dict[str, Any] = {
            "id": _event_id(key, kind, status, seq, tag, prefix=self.event_prefix),
            "kind": kind,
            "occurred_at": occurred_at,
            "session_id": key,
            "run_id": run_id or key,
            "source_sequence": seq,
            "title": _clip(state.title, 60),
            "doing": _clip(doing if doing is not None else state.doing, 80),
            "project": state.project,
            "response_model": state.model or None,
            "requested_model": state.requested_model or None,
            "reasoning_effort": normalize_effort(getattr(state, "effort", "")) or None,
            "provider_family": self.provider_family,
            "surface": getattr(state, "surface", "") or self.surface,
            "evidence": getattr(state, "evidence", "") or self.evidence,
            "client_name": getattr(state, "client_name", "") or self.client_name,
        }
        if model_provider:
            record["model_provider"] = model_provider
        if status:
            record["status"] = status
        if usage is not None:
            record["usage"] = usage
        return record

    # -- 사이클 -----------------------------------------------------------

    def cycle(self) -> dict[str, int]:
        """스캔 → diff → 배치 emit 1회 + run_step 추가 emit. 반환: 카운트 dict.

        스냅샷이 ``steps``(run_step 후보 목록) 속성을 가진 소스만 단계 기록을 보낸다.
        그런 스냅샷이 하나도 없으면 반환 dict에 ``steps`` 키를 넣지 않는다."""
        self._step_states = []
        counts = self._cycle_states()
        accounting_accepted = self._emit_accounting()
        counts["usage"] += accounting_accepted
        counts["accepted"] += accounting_accepted
        counts["rejected"] += self._accounting_rejected
        if any(hasattr(st, "steps") for st in self._step_states):
            counts["steps"] = self._emit_steps()
        return counts

    @staticmethod
    def accounting_key(state: Any, bucket: Any) -> str:
        """Source/session/surface/model scope; no dependence on observation seq."""
        scope = [state.session_key, getattr(state, "surface", ""), bucket.turn_id]
        return hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()

    def seed_accounting_baseline(self, states: Iterable[Any]) -> int:
        """Prepare an in-memory cutover snapshot; caller explicitly saves a COPY.

        Existing acknowledged marks/outbox are preserved. Never clear old data
        or seed a partial/failed source scan as zero. Production activation is
        deliberately outside this helper.
        """
        if self.state.accounting_baseline_prepared:
            return 0  # A repeated preparation must not swallow post-cutover new models.
        pending = {}
        for state in states:
            for bucket in getattr(state, "turns", ()):
                if not getattr(bucket, "is_accounting", False):
                    continue
                key = self.accounting_key(state, bucket)
                if (key not in self.state.accounting_usage
                        and key not in self.state.accounting_outbox):
                    values = [
                        bucket.tokens_in, bucket.tokens_out, bucket.tokens_cached,
                    ]
                    if not all(isinstance(v, int) and not isinstance(v, bool)
                               and 0 <= v < (1 << 63) for v in values):
                        raise ValueError("baseline requires complete validated model counters")
                    pending[key] = values
        self.state.accounting_usage.update(pending)
        self.state.accounting_baseline_prepared = True
        return len(pending)

    def _emit_accounting(self) -> int:
        """Usage-only events on the real session Run, with a durable outbox.

        Persist before HTTP. Unknown outcomes replay the identical envelope,
        even if source counters grow in the meantime; partial ACKs advance only
        their own model high-water marks. No completed accounting Run is made.
        """
        self._accounting_rejected = 0
        snapshots = [s for s in self._step_states if any(
            getattr(t, "is_accounting", False) for t in getattr(s, "turns", ())
        )]
        if not snapshots and not self.state.accounting_outbox:
            return 0
        before = CollectorState.from_dict(self.state.to_dict())
        # Make an independent rollback copy (from_dict intentionally keeps JSON vectors).
        before = CollectorState.from_dict(json.loads(json.dumps(before.to_dict())))
        for state in snapshots:
            tr = self.state.sessions.get(state.session_key)
            if tr is None or tr.seq == 0:
                continue  # Wait until the actual session exists on the server.
            for bucket in state.turns:
                if not getattr(bucket, "is_accounting", False):
                    continue
                key = self.accounting_key(state, bucket)
                if key in self.state.accounting_outbox:
                    continue
                previous = self.state.accounting_usage.get(key, [0, 0, 0])
                current = [max(previous[i], v) for i, v in enumerate(
                    (bucket.tokens_in, bucket.tokens_out, bucket.tokens_cached)
                )]
                delta = [current[i] - previous[i] for i in range(3)]
                if not any(delta):
                    continue
                rec = self._record(
                    self._turn_state(state, bucket), kind="usage_reported",
                    occurred_at=_now_iso(), usage=dict(zip(
                        ("input_tokens", "output_tokens", "cached_tokens"), delta, strict=True,
                    )),
                )
                digest = hashlib.sha256(json.dumps([previous, current]).encode()).hexdigest()[:24]
                rec["id"] = f"accounting:{key}:{digest}"
                for name in (
                    "title", "doing", "project", "requested_model", "model_label",
                    "reasoning_effort",
                ):
                    rec.pop(name, None)  # A delayed retry must not restore old work metadata.
                # No accounting-only run_id/status. The per-event model is
                # persisted independently by the usage store, not by runs.
                event = self.adapter.normalize(rec)
                self.state.accounting_outbox[key] = {
                    "event": event, "totals": current,
                    "source": state.session_key.partition(":")[0]
                    if self.tool == "local-agent" else self.tool,
                }
        if not self.state.accounting_outbox:
            return 0
        try:
            save_state(self._state_path, self.state, now=self._clock())
        except OSError:
            self.state = before
            self._log.warning("accounting outbox not durable; postponing transmission")
            return 0
        items = [(key, item) for key, item in self.state.accounting_outbox.items()
                 if self._accounting_allowed(item)][:100]
        if not items:
            return 0
        events = [item["event"] for _, item in items]
        response = self.http.post_batch(events)
        results = response.get("results") if isinstance(response, dict) else None
        if (not isinstance(results, list) or len(results) != len(events)
                or not all(isinstance(r, dict) for r in results)):
            return 0
        ids = [r.get("event_id") for r in results if isinstance(r, dict)]
        if (not all(isinstance(eid, str) for eid in ids)
                or len(ids) != len(events) or len(set(ids)) != len(ids)
                or set(ids) != {e["id"] for e in events}):
            return 0
        accepted = {r["event_id"] for r in results if r.get("status") in {"accepted", "duplicate"}}
        self._accounting_rejected = len(events) - len(accepted)
        for key, item in items:
            if item["event"]["id"] in accepted:
                self.state.accounting_usage[key] = item["totals"]
                del self.state.accounting_outbox[key]
        self._maybe_save()  # Failure leaves the old durable outbox safe to replay.
        self._log.info("accounting: accepted=%d pending=%d",
                       len(accepted), len(self.state.accounting_outbox))
        return len(accepted)

    def _accounting_allowed(self, item: dict[str, Any]) -> bool:
        return True

    def _step_session_id(self, state: Any) -> str:
        """run_step event_id에 쓰는 외부 세션 id — 서브클래스가 접두어를 복원할 수 있다."""
        return str(state.session_key)

    def _validate_batch_results(
        self, resp: Any, events: list[dict[str, Any]]
    ) -> tuple[bool, int]:
        """events/batch 응답의 항목별 결과를 검증한다 → (전체 수용 여부, 거부 건수)."""
        results = resp.get("results") if isinstance(resp, dict) else None
        if not isinstance(results, list):
            self._log.warning("events/batch response has no item results; retrying")
            return False, 0
        rejected = 0
        for r in results:
            if isinstance(r, dict) and r.get("status") in (
                "rejected",
                "conflict",
                "unresolved",
            ):
                rejected += 1
                self._log.warning(
                    "event %s status=%s reason=%s",
                    str(r.get("event_id") or "?")[:80],
                    r.get("status"),
                    str(r.get("reason") or "")[:120],
                )
        expected_ids = {event["id"] for event in events}
        result_ids = [r.get("event_id") for r in results if isinstance(r, dict)]
        if (
            len(results) != len(events)
            or set(result_ids) != expected_ids
            or len(result_ids) != len(set(result_ids))
            or any(
                not isinstance(r, dict)
                or r.get("status")
                not in {"accepted", "duplicate", "rejected", "conflict", "unresolved"}
                for r in results
            )
        ):
            self._log.warning("events/batch item results mismatch; retrying")
            return False, 0
        return rejected == 0, rejected

    def _emit_steps(self) -> int:
        """스냅샷의 ``steps``를 run_step 이벤트로 보낸다 — 도구 공용.

        event_id는 (외부 세션 id, step_key)로 안정적이라 전용 수집기와
        local_agent_collector 간에도 동일하며 재전송은 서버가 duplicate로
        흡수한다. 세션 시작 배치가 아직 커밋되지 않았으면(seq==0) 다음 사이클로
        미루고, 전송 실패·개별 거부 시 이번에 할당한 seq를 되돌린다. identity
        (client_name·surface·evidence)는 ``_record``가 세션 스냅샷 기준으로 채운다.
        현재 세션 모델·제목은 단계 payload에서 제외하고, 스캔 순번을 실제
        재시도로 오인하지 않도록 attempt는 미상(None)으로 전송한다."""
        events: list[dict[str, Any]] = []
        event_ids: list[str] = []
        current: set[str] = set()
        seq0: dict[str, int] = {}
        for st in self._step_states:
            steps = getattr(st, "steps", None)
            if not steps:
                continue
            skey = st.session_key
            step_sid = self._step_session_id(st)
            tr = self.state.sessions.get(skey)
            for step in steps:
                eid = f"step:{step_sid}:{step['step_key']}"[:256]
                current.add(eid)
            if tr is None or tr.seq == 0:
                continue
            for step in steps:
                eid = f"step:{step_sid}:{step['step_key']}"[:256]
                if eid in self._emitted_steps:
                    continue
                if skey not in seq0:
                    seq0[skey] = tr.seq
                rec = self._record(
                    st,
                    kind="run_step",
                    occurred_at=step.get("ended_at") or step.get("started_at") or _now_iso(),
                    doing=_clip(str(step.get("name") or ""), 80),
                )
                rec["id"] = eid
                env = self.adapter.normalize(rec)
                env["type"] = "run_step"
                env["payload"].update(step)
                # 고정 단계 ID에는 현재 세션의 가변 정보를 넣지 않는다.
                # 각 스캐너의 attempt는 실제 재시도가 아닌 스캔 창 안의 순번이다.
                for field_name in (
                    "title", "response_model", "requested_model", "model_label", "project",
                    "reasoning_effort",
                ):
                    env["payload"].pop(field_name, None)
                env["payload"]["attempt"] = None
                events.append(env)
                event_ids.append(eid)
        if not events:
            # 윈도우를 벗어난 step id는 버려 집합 크기를 현재 스캔 범위로 제한.
            self._emitted_steps &= current
            return 0
        resp = self.http.post_batch(events)
        ok, _ = self._validate_batch_results(resp, events) if resp is not None else (False, 0)
        if not ok:
            for key, seq in seq0.items():
                self.state.sessions[key].seq = seq
            self._log.warning("run_step emit failed — will retry next cycle")
            return 0
        self._emitted_steps = (self._emitted_steps | set(event_ids)) & current
        self._maybe_save()
        return len(events)

    def _cycle_states(self) -> dict[str, int]:
        """스캔 → diff → 세션·사용량·턴 이벤트 배치 emit 1회."""
        now = self._clock()
        counts = {
            "sessions": 0,
            "emitted": 0,
            "ended": 0,
            "usage": 0,
            "turns": 0,
            "accepted": 0,
            "rejected": 0,
            "skipped": 0,
        }
        # 사이클 임시 상태 리셋 — 이전 사이클 예외 잔여물이 남지 않게.
        self._pending = {}
        self._backup = {}
        self._ended_keys = set()
        try:
            states = self._scan_sessions(now)
        except Exception as e:  # 스캐너 실패가 루프를 죽이지 않게
            self._log.warning("scan failed: %s", e)
            return counts
        self._step_states = list(states)
        counts["sessions"] = len(states)
        current = {s.session_key: s for s in states}

        records: list[tuple[dict[str, Any], str]] = []
        # (record, session_key)

        # 1) 사라진 세션 → session_ended 1회 (Bridge._ended_sent 의미론)
        for key, tr in list(self.state.sessions.items()):
            if key in current or tr.ended:
                continue
            pseudo = self.session_cls(
                session_key=key,
                title=tr.title,
                status=tr.status or "rest",
                model=tr.model,
                requested_model=tr.requested_model,
                effort=tr.effort,
                client_name=tr.client_name,
                surface=tr.surface,
                evidence=tr.evidence,
                project=tr.project,
                event_at=_iso(now),
            )
            records.append(
                (
                    self._record(pseudo, kind="session_ended", occurred_at=_now_iso()),
                    key,
                )
            )
            self._ended_keys.add(key)
            counts["ended"] += 1

        # 2) 현재 세션 diff — emit이 1건이라도 있는 세션만 스냅샷 보류
        for key, st in current.items():
            tr = self._track(key)
            reappeared = tr.ended
            is_new = tr.seq == 0 or reappeared
            sig = _signature(st)
            changed = is_new or tr.sig != sig
            heartbeat_due = (now - tr.last_push) >= self.heartbeat_seconds
            touched = False

            if is_new:
                records.append(
                    (
                        self._record(
                            st,
                            kind="session_started",
                            occurred_at=st.event_at or _now_iso(),
                        ),
                        key,
                    )
                )
                touched = True
            if changed or heartbeat_due:
                records.append(
                    (
                        self._record(
                            st,
                            kind="run_state_changed",
                            occurred_at=st.event_at or _now_iso(),
                            status=run_status_for(st.status),
                        ),
                        key,
                    )
                )
                counts["emitted"] += 1
                touched = True
            else:
                counts["skipped"] += 1

            all_turns = list(getattr(st, "turns", None) or [])
            accounting = any(getattr(t, "is_accounting", False) for t in all_turns)
            turns = [t for t in all_turns if not getattr(t, "is_accounting", False)]
            resid_vals: list[int] | None = None
            resid_committed: list[int] | None = None

            # usage_reported — 세션 run에는 미귀속 잔여(세션 누적 − 관측된
            # 턴 누적 합)만 보낸다. 턴 토큰이 없는 세션은 잔여=총량이라
            # 기존 동작과 동일하다. 스캔 창 밖 턴·집계 오차는 잔여가 흡수해
            # 턴 run과의 이중 집계 없이 총량을 유지한다.
            if st.tokens_in is not None and st.tokens_out is not None and not accounting:
                turn_in = sum(getattr(t, "tokens_in", None) or 0 for t in turns)
                turn_out = sum(getattr(t, "tokens_out", None) or 0 for t in turns)
                turn_cached = sum(
                    getattr(t, "tokens_cached", None) or 0 for t in turns
                )
                resid_vals = [
                    max(0, (st.tokens_in or 0) - turn_in),
                    max(0, (st.tokens_out or 0) - turn_out),
                    (
                        max(0, (st.tokens_cached or 0) - turn_cached)
                        if st.tokens_cached is not None
                        else 0
                    ),
                ]
                prev_resid = [
                    tr.resid_in or 0,
                    tr.resid_out or 0,
                    tr.resid_cached or 0,
                ]
                prev_turn_emitted = [
                    sum(max(0, v[i]) for v in tr.turn_usage.values())
                    for i in range(3)
                ]
                totals = [st.tokens_in or 0, st.tokens_out or 0,
                          st.tokens_cached or 0]
                # emit 기준은 단조 증가 — 잔여가 줄어도(턴 귀속이 먼저
                # 관측된 경우) 이미 보낸 누적을 되돌릴 수 없으므로
                # baseline은 max로 유지한다.
                resid_committed = [
                    max(prev_resid[i], min(resid_vals[i],
                        max(0, totals[i] - prev_turn_emitted[i])))
                    for i in range(3)
                ]
                if (
                    any(resid_committed[i] > prev_resid[i] for i in range(3))
                ):
                    usage: dict[str, Any] = {}
                    if resid_committed[0] > prev_resid[0]:
                        usage["input_tokens"] = resid_committed[0] - prev_resid[0]
                    if resid_committed[1] > prev_resid[1]:
                        usage["output_tokens"] = resid_committed[1] - prev_resid[1]
                    if st.tokens_cached is not None and resid_committed[2] > prev_resid[2]:
                        usage["cached_tokens"] = resid_committed[2] - prev_resid[2]
                    if (
                        st.requests is not None
                        and tr.requests is not None
                        and st.requests > tr.requests
                    ):
                        usage["requests"] = st.requests - tr.requests
                    if (
                        st.tool_calls is not None
                        and tr.tool_calls is not None
                        and st.tool_calls > tr.tool_calls
                    ):
                        usage["tool_calls"] = st.tool_calls - tr.tool_calls
                    records.append(
                        (
                            self._record(
                                st,
                                kind="usage_reported",
                                occurred_at=_now_iso(),
                                usage=usage,
                            ),
                            key,
                        )
                    )
                    counts["usage"] += 1
                    touched = True

            # 턴 단위 run — run_id=turn_id의 run_state_changed.
            # 세션 run은 재개 가능 단위로 유지하고 턴 완료·진행을 별도
            # run으로 기록한다(App Server 데모 수집기와 동일 계약).
            turns_sent = list(getattr(tr, "turns_sent", None) or [])
            sent_set = set(turns_sent)
            status_prev = dict(tr.turn_status)
            status_new: dict[str, str] = {}
            new_turn_ids: list[str] = []
            for t in turns:
                tid = getattr(t, "turn_id", "")
                status = getattr(t, "status", "") or "unknown"
                turn_state = self._turn_state(st, t)
                previous_status = status_prev.get(tid)
                if (not tid or previous_status == status or
                    (previous_status in {"completed", "failed", "cancelled"}
                     and status not in {"completed", "failed", "cancelled"})):
                    continue
                status_new[tid] = status
                if tid not in sent_set:
                    sent_set.add(tid)
                    new_turn_ids.append(tid)
                records.append(
                    (
                        self._record(
                            turn_state,
                            kind="run_state_changed",
                            occurred_at=(
                                getattr(t, "event_at", "")
                                or st.event_at
                                or _now_iso()
                            ),
                            status=status,
                            run_id=tid,
                            doing=getattr(t, "doing", "") or None,
                        ),
                        key,
                    )
                )
                counts["turns"] += 1
                touched = True

            # 턴별 usage_reported — run_id=turn_id, 턴 누적 델타.
            # 토큰 원천이 없는 턴은 건너뛴다. baseline은 요소별 max로
            # 잡아 집계 역행(원천 수정·재계산) 시 재emit 부풀림을 막는다.
            tu_prev = dict(getattr(tr, "turn_usage", None) or {})
            seen_prev = {**tu_prev, **tr.turn_seen_usage}
            tu_new: dict[str, list[int]] = {}
            seen_new: dict[str, list[int]] = {}
            remaining = (
                [max(0, totals[i] - resid_committed[i] - prev_turn_emitted[i])
                 for i in range(3)]
                if resid_committed is not None else None
            )
            for t in turns:
                tid = getattr(t, "turn_id", "")
                if not tid:
                    continue
                ti = getattr(t, "tokens_in", None)
                to = getattr(t, "tokens_out", None)
                tc = getattr(t, "tokens_cached", None)
                if ti is None and to is None and tc is None:
                    continue
                prev = tu_prev.get(tid) or [-1, -1, -1]
                seen = seen_prev.get(tid) or [-1, -1, -1]
                cur = [
                    ti if ti is not None else -1,
                    to if to is not None else -1,
                    tc if tc is not None else -1,
                ]
                base = [max(cur[i], seen[i]) for i in range(3)]
                seen_new[tid] = base
                emitted = list(prev)
                usage = {}
                for name, idx in (
                    ("input_tokens", 0),
                    ("output_tokens", 1),
                    ("cached_tokens", 2),
                ):
                    c, p = base[idx], seen[idx]
                    if c >= 0 and (p < 0 or c > p):
                        delta = c - max(p, 0)
                        if remaining is not None and not (idx == 2 and st.tokens_cached is None):
                            delta = min(delta, remaining[idx])
                            remaining[idx] -= delta
                        if delta:
                            usage[name] = delta
                            emitted[idx] = max(prev[idx], 0) + delta
                tu_new[tid] = emitted
                if not usage:
                    continue
                if getattr(t, "is_accounting", False):
                    # A recognized proto3 zero is known, not missing. Keep
                    # these zeros in the first/nonzero accounting delta.
                    for name, value in (("input_tokens", ti), ("output_tokens", to),
                                        ("cached_tokens", tc)):
                        if value == 0:
                            usage[name] = 0
                records.append(
                    (
                        self._record(
                            self._turn_state(st, t),
                            kind="usage_reported",
                            occurred_at=(
                                getattr(t, "event_at", "")
                                or st.event_at
                                or _now_iso()
                            ),
                            usage=usage,
                            run_id=tid,
                        ),
                        key,
                    )
                )
                counts["usage"] += 1
                touched = True
            if tu_new:
                tu_merged = dict(tu_prev)
                tu_merged.update(tu_new)
                tr_turn_usage = dict(list(tu_merged.items())[-1000:])
            else:
                tr_turn_usage = tu_prev
            tr_turn_seen = dict(list({**seen_prev, **seen_new}.items())[-1000:])
            if tr_turn_seen != seen_prev:
                touched = True

            if touched:
                self._pending[key] = {
                    "last_push": now,
                    "sig": sig,
                    "ended": False,  # 재등장 세션의 ended 추적 리셋
                    "tokens_in": st.tokens_in,
                    "tokens_out": st.tokens_out,
                    "tokens_cached": st.tokens_cached,
                    "requests": st.requests,
                    "tool_calls": st.tool_calls,
                    "title": st.title,
                    "status": st.status,
                    "doing": st.doing,
                    "project": st.project,
                    "model": st.model,
                    "requested_model": st.requested_model,
                    "effort": normalize_effort(getattr(st, "effort", "")),
                    "client_name": getattr(st, "client_name", ""),
                    "surface": getattr(st, "surface", ""),
                    "evidence": getattr(st, "evidence", ""),
                    "turns_sent": (turns_sent + new_turn_ids)[-500:],
                    "turn_status": dict(list({**status_prev, **status_new}.items())[-500:]),
                    "turn_usage": tr_turn_usage,
                    "turn_seen_usage": tr_turn_seen,
                    "resid_in": (
                        resid_committed[0]
                        if resid_committed is not None
                        else tr.resid_in
                    ),
                    "resid_out": (
                        resid_committed[1]
                        if resid_committed is not None
                        else tr.resid_out
                    ),
                    "resid_cached": (
                        resid_committed[2]
                        if resid_committed is not None
                        else tr.resid_cached
                    ),
                }

        if not records:
            for key, snap in self._pending.items():
                tr = self.state.sessions[key]
                for k, v in snap.items():
                    setattr(tr, k, v)
            if self._pending:
                self._maybe_save()
            self._pending = {}
            self._backup = {}
            return counts

        # 3) 배치 emit
        events = [self.adapter.normalize(rec) for rec, _ in records]
        resp = self.http.post_batch(events)
        if resp is None:
            # 전송 실패 — seq/스냅샷/ended 플래그를 롤백해 다음 사이클이
            # 동일 이벤트를 재생성한다(동일 id → 서버 duplicate 안전).
            self._rollback()
            return counts

        ok, rejected = self._validate_batch_results(resp, events)
        if not ok:
            if rejected:
                counts["accepted"] = len(events) - rejected
                counts["rejected"] = rejected
            # 수용된 항목은 동일 이벤트 ID로 재전송돼 서버에서 중복 처리된다.
            # 일부 거부가 있어도 세션 스냅샷 전체를 확정하면 해당 항목이 유실된다.
            self._rollback()
            return counts
        counts["accepted"] = len(events)
        counts["rejected"] = 0
        self._log.info(
            "batch: sessions=%d emitted=%d ended=%d usage=%d accepted=%d rejected=%d skipped=%d",
            counts["sessions"],
            counts["emitted"],
            counts["ended"],
            counts["usage"],
            counts["accepted"],
            counts["rejected"],
            counts["skipped"],
        )

        # 성공 — 보류 스냅샷 커밋 + ended 마킹
        for key, snap in self._pending.items():
            tr = self.state.sessions[key]
            for k, v in snap.items():
                setattr(tr, k, v)
        for key in self._ended_keys:
            ended_tr = self.state.sessions.get(key)
            if ended_tr is not None:
                ended_tr.ended = True
        self._pending = {}
        self._backup = {}
        self._ended_keys = set()
        self._maybe_save()
        return counts

    @staticmethod
    def _turn_state(state: Any, turn: Any) -> Any:
        """Pin an explicitly supplied accounting model without mutating the session."""
        model = getattr(turn, "model", None)
        if model is None:
            return state
        result = copy(state)
        result.model = model
        result.requested_model = ""
        return result

    def _rollback(self) -> None:
        """POST 실패 — 사이클 중 seq/ended 변경을 백업으로 되돌린다."""
        for key, (seq0, ended0) in self._backup.items():
            tr = self.state.sessions.get(key)
            if tr is not None:
                tr.seq = seq0
                tr.ended = ended0
        # 신규 세션 트랙은 백업값 (seq=0, ended=False)으로 복원됐으므로
        # 다음 사이클이 처음부터 다시 emit한다 — 제거 불필요.
        self._pending = {}
        self._backup = {}
        self._ended_keys = set()

    def _maybe_save(self) -> None:
        try:
            save_state(self._state_path, self.state, now=self._clock())
        except OSError as e:
            self._log.warning("state save failed: %s", e)

    # -- heartbeat / run -------------------------------------------------

    def idle_tick(self) -> None:
        """Called about once a second while waiting for the next cycle (default: nothing).

        Subclasses use it for work that must react faster than ``poll_seconds``."""

    def maybe_heartbeat(self) -> None:
        now = self._clock()
        if (now - self._last_heartbeat) >= self.heartbeat_seconds:
            if self.http.post_heartbeat():
                self._last_heartbeat = now

    def run(self, stop_event: threading.Event | None = None) -> None:
        """수집 루프 — SIGINT/SIGTERM 또는 stop_event로 종료한다.

        stop_event을 넘기면(통합 pc_collector의 소스 스레드) 신호 대신
        이벤트로 종료를 지시한다 — signal.signal은 메인 스레드에서만
        등록 가능하므로 현재 스레드가 메인 스레드일 때만 등록한다.
        stop_event이 None이면 기존 동작과 동일하다."""
        self._log.info(
            "%s collector starting: base=%s data_dir=%s poll=%ss heartbeat=%ss max_sessions=%d",
            self.tool,
            self.http.base_url,
            self.data_dir,
            self.poll_seconds,
            self.heartbeat_seconds,
            self.max_sessions,
        )
        stop = False

        def _sig(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        def _stopped() -> bool:
            return stop or (stop_event is not None and stop_event.is_set())

        import signal

        # signal.signal은 메인 스레드에서만 등록 가능 — 워커 스레드에서
        # run()을 호출하는 통합 수집기(pc_collector)는 stop_event로 종료한다.
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _sig)
            signal.signal(signal.SIGTERM, _sig)
        while not _stopped():
            try:
                self.cycle()
            except Exception as e:  # 루프는 절대 죽지 않는다
                self._log.warning("cycle failed: %s", e)
            self.maybe_heartbeat()
            # poll 간격 sleep — signal은 sleep을 깨우고, stop_event은
            # 최대 1초 내 감지된다(1초 단위 분할 sleep 유지).
            for _ in range(max(1, int(self.poll_seconds))):
                if _stopped():
                    break
                time.sleep(1)
                self.idle_tick()
        self._maybe_save()
        self._log.info("%s collector stopped", self.tool)
