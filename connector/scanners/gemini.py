"""[스캐너] Gemini / Antigravity CLI → agentcenter 이벤트 수집기.

workmateboard `bridge_gemini.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``GEMINI_CONVERSATIONS_DIR``(기본
~/.gemini/antigravity-cli/conversations) 아래 ``*.db``(SQLite —
steps.step_payload는 protobuf blob) + ``../conversation_summaries.db``
(제목/워크스페이스 메타) + ``../presence/*.lock``(db가 오래돼도 lock이
최근이면 활성 세션). emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|idle (스캔 상태는 mtime
  기반 working/rest 뿐 — decision 판정 없음)
- 응답 모델 — conversations/*.db의 gen_metadata(생성 호출당 1행)에서 모델 id를
  읽어 response_model로 싣는다(없으면 비워 둔다). 요청 모델은 별도 필드를
  확인하지 못해 보내지 않는다.
- usage_reported — 앱·CLI gen_metadata의 생성별 토큰을 모델별로 합산한다.
  통합 수집기는 gemini 소스의 계량을 명시적으로 허용한 경우에만 전송한다.
- run_step — steps.step_type=132(도구 실행) 행의 metadata protobuf에서
  call_id/도구명을 읽어 완료(3)/실패(7) 단계를 emit한다. 결과 본문은
  암호문이라 result_summary는 비운다(에러는 error_details에서 읽는다).

실행::

    uv run python connector/gemini_collector.py
    # 또는
    python -m connector.gemini_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: GEMINI_CONVERSATIONS_DIR, GEMINI_STATE_PATH,
GEMINI_POLL_SECONDS, GEMINI_MAX_SESSIONS, GEMINI_HEARTBEAT_SECONDS,
AGENTCENTER_GEMINI_CONNECTOR_ENV(env 파일 경로).

주의: steps 테이블은 protobuf blob 기반이라 스키마가 불안정하다.
최신 step의 payload에서 텍스트 조각을 best-effort로 추출하고,
실패하면 doing='gemini session'으로 degrade한다.

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.


이 모듈은 읽기 전용 스캐너다. 수집기 클래스·`main()`은 `connector.gemini_collector`(호환 껍질)와
도구 표(`source_registry`)가 제공한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from connector.collector_common import (
    SessionSnapshot,
    TurnSnapshot,
    _alive,
    _base_status,
    _clip,
    _iso,
    _mtime,
    normalize_effort,
)

logger = logging.getLogger("agentcenter.gemini_collector")

_STEP_MAX = 100
_STEP_KEY_MAX = 200
# steps.step_type — 실측 conversations/*.db에서 132가 도구 실행(metadata 필드 4에
# call_id·도구명·인자가 들어 있다). 14/15/17/101은 메시지/사고 단계다.
_GEMINI_TOOL_STEP = 132
# steps.status — 3=성공, 7=실패(error_details 존재). 6은 중단으로 보이며
# completed/failed 어느 쪽으로도 단정할 수 없어 건너뛴다.
_GEMINI_STEP_STATUS = {3: "completed", 7: "failed"}


@dataclass
class _StepSnapshot(SessionSnapshot):
    """스캔 스냅샷 + run_step 승격 후보(scan_gemini → Collector)."""

    steps: list[dict] = field(default_factory=list)
    steps_unmatched: int = 0


# ---------------------------------------------------------------------------
# 스캔 — bridge_gemini.py 포팅
# ---------------------------------------------------------------------------


def _blob_snippet(blob: object, limit: int = 80) -> str:
    """protobuf blob에서 읽을 수 있는 문자열 조각을 추출 (best-effort)."""
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return ""
    text = bytes(blob).decode("utf-8", errors="ignore")
    # 길이 있는 printable run 중 가장 긴 것을 사용
    runs = re.findall(r"[\w가-힣][\w가-힣 .,:;_\-/()\[\]{}<>#%'\"+=!?]{7,}", text)
    if not runs:
        return ""
    return _clip(max(runs, key=len), limit)


def _gemini_summaries(root: Path) -> dict[str, dict[str, str]]:
    """conversation_summaries.db — conversation_id → {title, project}.

    conversations/*.db는 protobuf blob이라 제목/워크스페이스를 못 읽지만
    summaries DB에는 정리된 메타데이터가 있다. 실패 시 빈 맵."""
    db_path = root.parent / "conversation_summaries.db"
    out: dict[str, dict[str, str]] = {}
    if not db_path.is_file():
        return out
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        try:
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "conversation_summaries" not in tables:
                return out
            rows = con.execute(
                "SELECT conversation_id, title, workspace_uris"
                " FROM conversation_summaries LIMIT 200"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        logger.debug("gemini summaries read failed %s: %s", db_path, e)
        return out
    for cid, title, uris in rows:
        if not cid:
            continue
        project = ""
        try:
            ws = json.loads(uris) if isinstance(uris, str) else uris
            if isinstance(ws, list) and ws:
                project = Path(str(ws[0]).removeprefix("file://")).name
        except (ValueError, TypeError):
            project = ""
        out[str(cid)] = {"title": _clip(str(title or ""), 60), "project": project}
    return out


def _gemini_db_mtime(path: Path) -> float:
    """대화 db의 실효 mtime — 본체 + WAL 부산물(-wal) 중 최댓값.

    Antigravity는 SQLite WAL 모드로 쓴다 — 활성 세션의 쓰기는 -wal에
    먼저 기록되므로 본체 .db mtime만 보면 진행 중인 세션을 놓쳐
    ENDED로 수렴시킨다. -shm은 wal-index(공유 메모리 인덱스)라
    읽기 트랜잭션의 read-mark 갱신으로도 최신화된다 — 이 수집기
    자신을 포함한 reader가 mtime을 계속 갱신해 유휴 세션이 영구
    '활성'으로 남는 자기영속 루프가 되므로 활동 근거에서 제외한다.

    읽기 전용 연결도 빈 -wal을 만들 수 있다. SQLite WAL 헤더(32바이트)와
    적어도 한 프레임(24바이트 + 페이지)이 있는 경우만 WAL 시각을 사용한다.
    이는 활동 후보 판별이며, 커밋 여부나 체크섬을 검증하는 무결성 검사는 아니다.
    """
    latest = _mtime(path)
    try:
        with path.with_name(path.name + "-wal").open("rb") as wal:
            stat = os.fstat(wal.fileno())
            if stat.st_mtime <= latest or stat.st_size < 32:
                return latest
            header = wal.read(32)
        if len(header) != 32 or header[:4] not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
            return latest
        page_size = int.from_bytes(header[8:12], "big")
        if (512 <= page_size <= 65536 and page_size & (page_size - 1) == 0
                and stat.st_size >= 32 + 24 + page_size):
            latest = stat.st_mtime
    except OSError:
        pass  # WAL 부재·삭제·읽기 실패 시 본체의 활동 시각을 보존한다.
    return latest


def _pb_varint(data: bytes, i: int) -> tuple[int | None, int]:
    value = shift = 0
    while i < len(data):
        b = data[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            break
    return None, i


def _pb_fields(data: bytes) -> dict[int, bytes | int]:
    """스키마 없이 protobuf wire 포맷의 최상위 필드만 best-effort 디코드."""
    out: dict[int, bytes | int] = {}
    i = 0
    while i < len(data):
        key, i = _pb_varint(data, i)
        if key is None or key >> 3 <= 0:
            break
        field_no, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _pb_varint(data, i)
            if value is None:
                break
            out.setdefault(field_no, value)
        elif wire == 2:
            size, i = _pb_varint(data, i)
            if size is None or i + size > len(data):
                break
            out.setdefault(field_no, data[i : i + size])
            i += size
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        else:
            break
    return out


def _pb_time(field_value: object) -> float | None:
    """google.protobuf.Timestamp 유사 필드 {1: seconds, 2: nanos}."""
    if not isinstance(field_value, (bytes, bytearray)):
        return None
    fields = _pb_fields(bytes(field_value))
    seconds, nanos = fields.get(1), fields.get(2)
    if not isinstance(seconds, int) or seconds <= 0:
        return None
    return seconds + (nanos if isinstance(nanos, int) else 0) / 1e9


def _iso_ts(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _gemini_error_text(blob: object) -> str | None:
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return None
    raw = _pb_fields(bytes(blob)).get(2)
    text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else ""
    return _clip(_first_line(text), 300) or None


def _gemini_steps(con: sqlite3.Connection) -> tuple[list[dict], int]:
    """마지막 100개 도구 실행 행 → run_step payload. 결과 본문은 암호문이라
    result_summary는 비운다(본문/비밀값 유출 방지)."""
    rows = con.execute(
        "SELECT idx, status, metadata, error_details FROM steps"
        " WHERE step_type = ? ORDER BY idx DESC LIMIT ?",
        (_GEMINI_TOOL_STEP, _STEP_MAX),
    ).fetchall()
    steps: list[dict] = []
    attempts: dict[str, int] = {}
    missing = 0
    for idx, status, metadata, error_details in reversed(rows):
        top = _pb_fields(bytes(metadata or b""))
        raw_call = top.get(4)
        call = _pb_fields(bytes(raw_call)) if isinstance(raw_call, (bytes, bytearray)) else {}
        name_raw = call.get(2)
        if not isinstance(name_raw, bytes) or not name_raw:
            missing += 1
            continue
        name = name_raw.decode("utf-8", "replace")
        attempt = attempts.get(name, 0)
        attempts[name] = attempt + 1
        mapped = _GEMINI_STEP_STATUS.get(status)
        if mapped is None:
            missing += 1
            continue
        call_id = call.get(1)
        call_id_s = call_id.decode("utf-8", "replace") if isinstance(call_id, bytes) else ""
        started_ts = _pb_time(top.get(6))
        ended_ts = _pb_time(top.get(8))
        duration_ms = None
        if started_ts is not None and ended_ts is not None:
            duration_ms = max(0, int((ended_ts - started_ts) * 1000))
        key = call_id_s or f"{name}:{idx}"
        steps.append(
            {
                "step_key": key[:_STEP_KEY_MAX],
                "name": name[:_STEP_KEY_MAX],
                "kind": "tool",
                "status": mapped,
                "started_at": _iso_ts(started_ts) if started_ts is not None else None,
                "ended_at": _iso_ts(ended_ts) if ended_ts is not None else None,
                "duration_ms": duration_ms,
                "attempt": attempt,
                "error": _gemini_error_text(error_details) if mapped == "failed" else None,
                "result_summary": None,
            }
        )
    return steps, missing


_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}")
_MODEL_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+-]{1,63}")
# gen_metadata(생성 호출당 1행)의 최근 몇 행까지 모델을 찾을지. 행은 수백 KB라
# 상한을 둔다 — 마지막 행에 모델 id가 없는 경우가 있어 1행으로는 부족하다.
_GEN_METADATA_ROWS = 3
# gen_metadata.data → 필드 1(메시지) → 19=모델 id, 21=표시명 (실측: 필드 19는
# 'gemini-4-hydrogen', 21은 'Gemini 4 Hydrogen (High)'). 스키마가 불안정하므로
# 형식이 맞지 않으면 빈 문자열로 degrade한다.
_GEN_MODEL_ID_FIELD = 19
_GEN_MODEL_LABEL_FIELD = 21

# Read whole sessions or report no usage; silently truncating a cumulative
# counter would lose tokens or attribute its residual to the latest model.
_USAGE_MAX_ROWS = 10000
_USAGE_MAX_BYTES = 64 * 1024 * 1024
_USAGE_MAX_ROW_BYTES = 8 * 1024 * 1024
_USAGE_MAX_MODELS = 64
_TOKEN_MAX = (1 << 63) - 1


def _usage_fields(blob: bytes, *, singular: set[int] | None = None) -> dict[int, bytes | int]:
    """Strict wire reader for accounting. Never accept a truncated prefix."""
    result: dict[int, bytes | int] = {}
    i = 0
    while i < len(blob):
        tag, i = _pb_varint(blob, i)
        if tag is None or not 0 < tag >> 3 < (1 << 29):
            raise ValueError("invalid usage tag")
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, i = _pb_varint(blob, i)
            if value is None:
                raise ValueError("invalid usage integer")
        elif wire == 2:
            size, i = _pb_varint(blob, i)
            if size is None or i + size > len(blob):
                raise ValueError("truncated usage message")
            value = blob[i:i + size]
            i += size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if i + size > len(blob):
                raise ValueError("truncated fixed field")
            i += size
            continue
        else:
            raise ValueError("unsupported usage wire type")
        if number in result and (singular is None or number in singular):
            # Repeated unrelated fields occur in ChatModel; only fields used
            # for accounting are inspected separately below.
            if result[number] != value:
                raise ValueError("ambiguous usage field")
        result[number] = value
    return result


def _gemini_usage(
    con: sqlite3.Connection, tables: set[str], session_id: str, *, strict: bool = False,
) -> list[TurnSnapshot]:
    """Read limits and counters from the same SQLite snapshot, including WAL."""
    owned = not con.in_transaction
    try:
        if owned:
            con.execute("BEGIN")
        return _read_gemini_usage(con, tables, session_id, strict=strict)
    except sqlite3.Error:
        if strict:
            raise
        logger.warning("Antigravity usage unavailable: database read failed")
        return []
    finally:
        if owned and con.in_transaction:
            con.rollback()  # End the read transaction; never checkpoint the source.


def _read_gemini_usage(
    con: sqlite3.Connection, tables: set[str], session_id: str, *, strict: bool = False,
) -> list[TurnSnapshot]:
    """gen_metadata #1.#4 ModelUsageStats -> cumulative usage-only model counters.

    Installed 1.5.23/2.38.0 descriptors: #2 uncached input, #3 output including
    thinking (#9 + #10), #4 cache write, #5 cache read, #11 response ID.
    Omitted scalar counters in a recognized proto3 usage message mean zero;
    an absent/empty usage message is unknown and contributes nothing.
    """
    if "gen_metadata" not in tables:
        if strict:
            raise ValueError("missing generation schema in baseline source")
        return []
    try:
        count, size, largest = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(length(data)),0),"
            " COALESCE(MAX(length(data)),0) FROM gen_metadata"
        ).fetchone()
        if count > _USAGE_MAX_ROWS or size > _USAGE_MAX_BYTES or largest > _USAGE_MAX_ROW_BYTES:
            raise ValueError("usage scan limit exceeded")
        seen: dict[str, tuple[str, int, int, int]] = {}
        for idx, blob in con.execute("SELECT idx,data FROM gen_metadata ORDER BY idx"):
            if not isinstance(blob, bytes):
                raise ValueError("nonbinary generation")
            # Ignore repeated unrelated metadata, validate singular accounting
            # fields and the complete envelope before trusting any counter.
            root = _usage_fields(blob, singular={1})
            chat = root.get(1)
            if not isinstance(chat, bytes):
                continue
            fields = _usage_fields(chat, singular={4, 19, 21})
            raw = fields.get(4)
            if raw is None or raw == b"":
                continue
            if not isinstance(raw, bytes):
                raise ValueError("invalid usage message")
            usage = _usage_fields(raw)
            numbers = {}
            for n in (2, 3, 4, 5, 9, 10):
                value = usage.get(n, 0)
                if not isinstance(value, int) or not 0 <= value <= _TOKEN_MAX:
                    raise ValueError("invalid token counter")
                numbers[n] = value
            if not any(n in usage for n in (2, 3, 4, 5, 9, 10)):
                continue
            if numbers[3] != numbers[9] + numbers[10]:
                raise ValueError("output token identity mismatch")
            model = (_pb_text(fields.get(19), _MODEL_ID_RE)
                     or _pb_text(fields.get(21), _MODEL_LABEL_RE) or "unknown")
            response = usage.get(11)
            if response is not None and (not isinstance(response, bytes) or len(response) > 1024):
                raise ValueError("invalid response ID")
            identity = "response:" + response.hex() if response else f"row:{idx}"
            values = (model, numbers[2] + numbers[4] + numbers[5], numbers[3], numbers[5])
            if identity in seen and seen[identity] != values:
                raise ValueError("conflicting generation counters")
            seen[identity] = values
        grouped: dict[str, list[int]] = {}
        for model, ti, to, tc in seen.values():
            bucket = grouped.setdefault(model, [0, 0, 0])
            for i, value in enumerate((ti, to, tc)):
                bucket[i] += value
                if bucket[i] > _TOKEN_MAX:
                    raise ValueError("token total overflow")
        if len(grouped) > _USAGE_MAX_MODELS:
            raise ValueError("too many accounting models")
        return [TurnSnapshot(
            turn_id=f"antigravity-usage:{session_id}:{hashlib.sha256(model.encode()).hexdigest()[:16]}",
            status="completed", doing="Antigravity model token accounting", model=model,
            is_accounting=True,
            tokens_in=values[0], tokens_out=values[1], tokens_cached=values[2],
        ) for model, values in sorted(grouped.items()) if any(values)]
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        if strict:
            raise ValueError("cannot seed an incomplete Antigravity usage baseline") from None
        # Don't expose blobs, model responses or credentials in diagnostics.
        logger.warning("Antigravity usage unavailable: invalid or oversized accounting data")
        return []


def _pb_text(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, (bytes, bytearray)) or not value:
        return ""
    text = bytes(value).decode("utf-8", "ignore").strip()
    return text if pattern.fullmatch(text) else ""


def _gemini_model(con: sqlite3.Connection, tables: set[str]) -> str:
    """gen_metadata 최근 행에서 응답 모델을 읽는다(없으면 빈 문자열).

    모델 id(필드 19)를 우선하고, 최근 행에 id가 없을 때만 표시명(필드 21)을
    쓴다. 프롬프트·응답 본문은 읽지 않는다."""
    if "gen_metadata" not in tables:
        return ""
    try:
        rows = con.execute(
            "SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT ?",
            (_GEN_METADATA_ROWS,),
        ).fetchall()
    except sqlite3.Error:
        return ""
    label = ""
    for (blob,) in rows:
        if not isinstance(blob, (bytes, bytearray)) or not blob:
            continue
        inner = _pb_fields(bytes(blob)).get(1)
        if not isinstance(inner, (bytes, bytearray)):
            continue
        fields = _pb_fields(bytes(inner))
        model_id = _pb_text(fields.get(_GEN_MODEL_ID_FIELD), _MODEL_ID_RE)
        if model_id:
            return model_id
        label = label or _pb_text(fields.get(_GEN_MODEL_LABEL_FIELD), _MODEL_LABEL_RE)
    return label


_EFFORT_IN_LABEL_RE = re.compile(r"\((low|medium|high)\)\s*$", re.IGNORECASE)


def _gemini_effort(con: sqlite3.Connection, tables: set[str]) -> str:
    """gen_metadata 가장 최근 행의 모델 표시명(필드 21) 끝 괄호에서 추론 강도를 읽는다.

    실측 표시명 'Gemini 4 Hydrogen (High)'의 'High'. low/medium/high 외 값이나
    괄호가 없으면 추측하지 않고 빈 문자열이다. 프롬프트·응답 본문은 읽지 않는다."""
    if "gen_metadata" not in tables:
        return ""
    try:
        rows = con.execute(
            "SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT ?",
            (_GEN_METADATA_ROWS,),
        ).fetchall()
    except sqlite3.Error:
        return ""
    for (blob,) in rows:
        if not isinstance(blob, (bytes, bytearray)) or not blob:
            continue
        inner = _pb_fields(bytes(blob)).get(1)
        if not isinstance(inner, (bytes, bytearray)):
            continue
        label = _pb_text(
            _pb_fields(bytes(inner)).get(_GEN_MODEL_LABEL_FIELD), _MODEL_LABEL_RE
        )
        m = _EFFORT_IN_LABEL_RE.search(label)
        if m:
            return normalize_effort(m.group(1))
    return ""


_DESKTOP_DIR_NAME = "antigravity"
_CLI_DIR_NAME = "antigravity-cli"


def _gemini_origin(root: Path) -> tuple[str, str, str]:
    """대화 폴더의 상위 폴더로 출처를 분류한다 → (client_name, surface, evidence).

    데스크톱 앱은 ``~/.gemini/antigravity``, CLI는 ``~/.gemini/antigravity-cli``에
    같은 형식의 대화 db를 남긴다(2026-12-07 Windows 점검). 데스크톱만 별도로
    표시하고, 그 밖(CLI·알 수 없는 폴더)은 빈 값 → 수집기 기본값(CLI)을 쓴다."""
    if root.parent.name == _DESKTOP_DIR_NAME:
        return "antigravity-desktop", "desktop-app", "antigravity-desktop"
    return "", "", ""


def desktop_conversations_dir(cli_root: Path) -> Path | None:
    """CLI 대화 폴더에서 같은 ``.gemini`` 아래 데스크톱 앱 대화 폴더를 유추한다."""
    if cli_root.parent.name != _CLI_DIR_NAME:
        return None
    return cli_root.parent.parent / _DESKTOP_DIR_NAME / cli_root.name


def scan_gemini_all(
    root: Path, now: float, *, max_sessions: int = 50, include_inactive: bool = False,
) -> list[SessionSnapshot]:
    """CLI 폴더와 데스크톱 앱 폴더를 함께 스캔한다(없는 폴더는 건너뜀).

    ``root``가 기본 CLI 폴더가 아니면(테스트·사용자 지정 경로) 그 폴더만 읽는다."""
    states = scan_gemini(root, now, max_sessions=max_sessions, include_inactive=include_inactive)
    desktop = desktop_conversations_dir(root)
    if desktop is not None and desktop.is_dir():
        states.extend(scan_gemini(
            desktop, now, max_sessions=max_sessions, include_inactive=include_inactive,
        ))
        if max_sessions > 0 and len(states) > max_sessions:
            states.sort(key=lambda s: s.event_at or "", reverse=True)
            states = states[:max_sessions]
    return states


def scan_gemini(
    root: Path, now: float, *, max_sessions: int = 50, include_inactive: bool = False,
) -> list[SessionSnapshot]:
    """root = ~/.gemini/antigravity-cli/conversations(또는 데스크톱 앱 폴더).

    주의: steps 테이블은 protobuf blob 기반이라 스키마가 불안정하다.
    최신 step의 payload에서 텍스트 조각을 best-effort로 추출하고,
    실패하면 mtime 기반 working/rest + doing='gemini session'으로 degrade한다.
    """
    states: list[SessionSnapshot] = []
    origin_client, origin_surface, origin_evidence = _gemini_origin(root)
    summaries = _gemini_summaries(root)
    mtimes: dict[str, float] = {}  # session_key → db 파일 mtime (lock 병합용)
    if not root.is_dir():
        return states
    for path in sorted(root.glob("*.db")):
        if not path.is_file():
            continue
        # WAL 모드 — 본체가 오래돼도 -wal이 최신이면 활성 세션이다.
        mtime = _gemini_db_mtime(path)
        if not include_inactive and not _alive(mtime, now):
            continue
        mtimes[path.stem] = mtime
        doing = "gemini session"
        model = ""
        effort = ""
        steps: list[dict] = []
        steps_unmatched = 0
        usage_turns: list[TurnSnapshot] = []
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                # 모델은 steps 파싱 실패와 무관하게 읽는다(스키마 불안정 대비).
                model = _gemini_model(con, tables)
                effort = _gemini_effort(con, tables)
                usage_turns = _gemini_usage(con, tables, path.stem, strict=include_inactive)
                if "steps" in tables and not include_inactive:
                    row = con.execute(
                        "SELECT step_payload FROM steps ORDER BY idx DESC LIMIT 1"
                    ).fetchone()
                    if row:
                        doing = _blob_snippet(row[0]) or doing
                    steps, steps_unmatched = _gemini_steps(con)
            finally:
                con.close()
        except sqlite3.Error as e:
            if include_inactive:
                raise ValueError("cannot read complete Antigravity baseline") from e
            logger.debug("gemini db read failed %s: %s", path, e)

        meta = summaries.get(path.stem) or {}
        states.append(
            _StepSnapshot(
                session_key=path.stem,
                project=meta.get("project", ""),
                title=meta.get("title", ""),
                status=_base_status(mtime, now),
                doing=doing,
                model=model,
                effort=effort,
                turns=usage_turns,
                tokens_in=sum(t.tokens_in or 0 for t in usage_turns) if usage_turns else None,
                tokens_out=sum(t.tokens_out or 0 for t in usage_turns) if usage_turns else None,
                tokens_cached=(sum(t.tokens_cached or 0 for t in usage_turns)
                               if usage_turns else None),
                event_at=_iso(mtime),
                path=str(path),
                steps=steps,
                steps_unmatched=steps_unmatched,
                client_name=origin_client,
                surface=origin_surface,
                evidence=origin_evidence,
            )
        )

    # presence/*.lock — 대화 db 파일이 오래돼도 lock이 최근이면 활성 세션.
    # lock stem = conversations/*.db stem 이므로 같은 session_key로 병합한다.
    by_key = {s.session_key: s for s in states}
    pdir = root.parent / "presence"
    if pdir.is_dir():
        for lock in sorted(pdir.glob("*.lock")):
            lm = _mtime(lock)
            if not _alive(lm, now):
                continue
            existing = by_key.get(lock.stem)
            if existing is not None:
                # lock이 db mtime보다 최신일 때만 끌어올린다 — 오래된 lock이
                # working을 rest로 다운그레이드하는 것을 방지 (다른 스캐너와 동일 규칙)
                if lm <= mtimes.get(lock.stem, 0.0):
                    continue
                mtimes[lock.stem] = lm
                existing.status = _base_status(lm, now)
                existing.event_at = _iso(lm)
            else:
                meta = summaries.get(lock.stem) or {}
                st = SessionSnapshot(
                    session_key=lock.stem,
                    project=meta.get("project", ""),
                    title=meta.get("title", ""),
                    status=_base_status(lm, now),
                    doing="gemini session",
                    event_at=_iso(lm),
                    path=str(lock),
                    client_name=origin_client,
                    surface=origin_surface,
                    evidence=origin_evidence,
                )
                states.append(st)
                by_key[lock.stem] = st

    # 최근 활동순 상한 — db 다수 + lock 합산 결과를 자른다.
    if max_sessions > 0 and len(states) > max_sessions:

        def _recency(s: SessionSnapshot) -> float:
            try:
                return datetime.fromisoformat(s.event_at.replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                return 0.0

        states = sorted(states, key=_recency, reverse=True)[:max_sessions]
    return states


# ---------------------------------------------------------------------------
# Antigravity 네이티브 CLI(agy)와 데스크톱 앱 실행 판별
# ---------------------------------------------------------------------------


def classify_antigravity_linux_processes(
    processes: Iterable, *, complete: bool = True
) -> dict[str, str]:
    from connector.process_snapshot import classify_linux_cli

    return classify_linux_cli(
        processes, client="antigravity", names={"agy", "antigravity"}, complete=complete,
        executable_match=lambda path: path.endswith("/.local/bin/agy"),
        helper_match=lambda path: False,
    )


def classify_antigravity_processes(
    processes: Iterable, *, complete: bool = True
) -> dict[str, str]:
    from connector.collector_common import classify_native_tool_processes

    return classify_native_tool_processes(
        processes, cli_client="antigravity", desktop_client="antigravity-desktop",
        cli_names={"agy"}, desktop_names={"antigravity"}, complete=complete,
        desktop_match=lambda path: path.endswith("/antigravity/antigravity.exe")
        and ("/appdata/local/programs/" in path or "/program files/" in path),
        cli_match=lambda path: path.endswith("/agy/bin/agy.exe"),
        helper_match=lambda path: "/antigravity/resources/" in path,
    )
