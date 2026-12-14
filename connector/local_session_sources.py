"""로컬 에이전트 추가 세션 소스 — opencode/goose/crush SQLite 스캔.

``local_agent_collector`` 전용 보조 모듈. 전용 커넥터가 없는 도구들의
로컬 상태 DB를 stdlib ``sqlite3``로 best-effort 읽는다(트랜스크립트
파일 콘텐츠가 아니라 DB 행만 — ``mode=ro`` 읽기 전용 연결).

- opencode: ``<root>/opencode.db`` — ``session_v2``(우선)/``session``
  테이블. time_updated는 epoch 밀리초.
- goose: ``<root>/sessions/sessions.db`` — ``sessions`` 테이블.
  updated_at은 ``"YYYY-MM-DD HH:MM:SS"`` UTC 텍스트(sqlite
  ``datetime('now')``)일 수 있고 RFC3339/epoch도 방어적으로 파싱한다.
- crush: ``<root>/projects.json`` 레지스트리가 나열하는 프로젝트별
  ``<data_dir>/crush.db`` — ``sessions`` 테이블. updated_at은 epoch
  초(마이그레이션 주석상 ms 가능 — 둘 다 처리).

스키마는 도구 버전에 따라 바뀌므로 테이블/컬럼 존재를 먼저 확인하고
없으면 빈 리스트를 반환한다 — 한 소스의 스키마 드리프트가 다른 소스
스캔을 죽이지 않는다(호출부에서도 소스별 예외를 격리한다).

시각 파싱·DB 접근만 다루는 순수 헬퍼는 단위 테스트 대상이다.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from connector.collector_common import (
    SessionSnapshot,
    _alive,
    _base_status,
    _clip,
    _iso,
    _mtime,
    _usage_int,
)

logger = logging.getLogger("agentcenter.local_session_sources")

# epoch 초/밀리초 판별 기준 — goose 저장소의 MILLISECOND_TIMESTAMP_THRESHOLD와
# 동일 값. 이 값보다 크면 밀리초로 본다(2023-11 이후 epoch 초는 ~1.7e9).
_MS_THRESHOLD = 10_000_000_000.0

# DB에서 가져오는 후보 행 상한 — 이후 recency 필터/max_sessions가 자른다.
_DB_ROW_LIMIT = 200


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """읽기 전용 SQLite 연결 — WAL DB도 안전하게 열기 위해 mode=ro.

    ``Path.as_uri()``는 경로를 퍼센트 인코딩하므로 ``#``/``?``/공백이
    들어간 프로젝트 경로도 URI 파라미터를 깨지 않는다."""
    return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def _table_names(con: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _epoch_seconds(value: object) -> float:
    """sqlite 시각 값 → epoch 초. best-effort.

    int/float 또는 숫자 문자열은 epoch으로 보고 1e10 초과 시 밀리초로
    환산한다. 텍스트는 ``"%Y-%m-%d %H:%M:%S"``(UTC), ISO8601 순으로
    파싱한다. 해석 불가 시 0.0."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > _MS_THRESHOLD else v
    s = str(value).strip()
    if not s:
        return 0.0
    try:
        v = float(s)
    except ValueError:
        v = -1.0
    if v >= 0:
        return v / 1000.0 if v > _MS_THRESHOLD else v
    try:
        # ISO8601/RFC3339를 먼저 — 오프셋(+09:00 등)을 보존해야 한다.
        # naive 문자열은 fromisoformat이 tzinfo=None을 반환 → UTC 간주.
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=UTC).timestamp()
        except ValueError:
            continue
    return 0.0


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _opt_int(value: object) -> int | None:
    return _usage_int(value)


def _model_from_json(value: object) -> str:
    """opencode/goose의 model 컬럼(JSON 문자열 또는 평문) → 모델 id."""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except (json.JSONDecodeError, ValueError):
            return ""
        if isinstance(obj, dict):
            for key in ("id", "model_name", "model", "name"):
                v = obj.get(key)
                if isinstance(v, str) and v.strip():
                    return _clip(v.strip(), 80)
            return ""
        return ""
    return _clip(s, 80)


def _trim_by_recency(states: list[SessionSnapshot], max_sessions: int) -> list[SessionSnapshot]:
    """최근 활동순 상한 — 다른 스캐너들과 동일한 recency 정렬."""
    if max_sessions <= 0 or len(states) <= max_sessions:
        return states

    def _recency(s: SessionSnapshot) -> float:
        try:
            return datetime.fromisoformat(s.event_at.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            return 0.0

    return sorted(states, key=_recency, reverse=True)[:max_sessions]


def _alive_snapshot(
    *,
    session_key: str,
    recency: float,
    now: float,
    title: str = "",
    project: str = "",
    doing: str = "",
    model: str = "",
    status: str = "",
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    path: str = "",
) -> SessionSnapshot | None:
    """recency가 살아있는 세션이면 스냅샷, 아니면 None."""
    if recency <= 0 or not _alive(recency, now):
        return None
    return SessionSnapshot(
        session_key=session_key,
        title=_clip(title, 60),
        status=status or _base_status(recency, now),
        doing=_clip(doing, 80),
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        event_at=_iso(recency),
        project=project,
        path=path,
    )


# ---------------------------------------------------------------------------
# opencode — ~/.local/share/opencode/opencode.db
# ---------------------------------------------------------------------------


def scan_opencode(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = opencode 데이터 디렉터리(opencode.db가 있는 곳)."""
    states: list[SessionSnapshot] = []
    db_path = root / "opencode.db"
    if not db_path.is_file():
        return states
    try:
        con = _connect_ro(db_path)
        try:
            tables = _table_names(con)
            # session_v2가 최신 스키마 — 없으면 레거시 session으로 폴백.
            table = (
                "session_v2"
                if "session_v2" in tables
                else ("session" if "session" in tables else "")
            )
            if not table:
                return states
            cols = _columns(con, table)
            if not {"id", "time_updated"} <= cols:
                return states
            # 컬럼은 존재 확인 후에만 SELECT에 넣는다 — 스키마 드리프트 방어.
            title_col = "title" if "title" in cols else "NULL"
            dir_col = "directory" if "directory" in cols else "NULL"
            model_col = "model" if "model" in cols else "NULL"
            tin_col = "tokens_input" if "tokens_input" in cols else "NULL"
            tout_col = "tokens_output" if "tokens_output" in cols else "NULL"
            busy_col = "time_busy" if "time_busy" in cols else "NULL"
            idle_col = "time_idle" if "time_idle" in cols else "NULL"
            rows = con.execute(
                # 컬럼/테이블명은 pragma 조회 결과와 리터럴 분기에서만
                # 온다 — 외부 입력이 아니므로 인젝션 경로가 없다.
                f"SELECT id, {title_col}, {dir_col}, {model_col}, time_updated,"  # noqa: S608
                f" {tin_col}, {tout_col}, {busy_col}, {idle_col}"
                f" FROM {table} ORDER BY time_updated DESC LIMIT {_DB_ROW_LIMIT}"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        logger.debug("opencode db read failed %s: %s", db_path, e)
        return states

    for sid, title, directory, model, updated, tin, tout, busy, idle in rows:
        if not sid:
            continue
        recency = _epoch_seconds(updated)
        # time_busy > time_idle이면 마지막 전이가 busy 종료가 아니라
        # busy 시작 — 세션이 아직 작업 중일 가능성이 높다.
        busy_f = _epoch_seconds(busy)
        idle_f = _epoch_seconds(idle)
        status = "working" if busy_f > 0 and busy_f > idle_f else ""
        project = Path(_text(directory)).name if _text(directory) else ""
        snap = _alive_snapshot(
            session_key=_text(sid),
            recency=recency,
            now=now,
            title=_text(title),
            project=project,
            model=_model_from_json(model),
            status=status,
            tokens_in=_opt_int(tin),
            tokens_out=_opt_int(tout),
            path=str(db_path),
        )
        if snap is not None:
            states.append(snap)
    return _trim_by_recency(states, max_sessions)


# ---------------------------------------------------------------------------
# goose — <root>/sessions/sessions.db
# ---------------------------------------------------------------------------


def scan_goose(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = goose 데이터 디렉터리(~/.local/share/goose)."""
    states: list[SessionSnapshot] = []
    db_path = root / "sessions" / "sessions.db"
    if not db_path.is_file():
        return states
    try:
        con = _connect_ro(db_path)
        try:
            if "sessions" not in _table_names(con):
                return states
            cols = _columns(con, "sessions")
            if not {"id", "updated_at"} <= cols:
                return states
            if {"name", "description"} <= cols:
                name_col = "COALESCE(NULLIF(name, ''), NULLIF(description, ''), '')"
            elif "name" in cols:
                name_col = "name"
            elif "description" in cols:
                name_col = "description"
            else:
                name_col = "''"
            dir_col = "working_dir" if "working_dir" in cols else "NULL"
            model_col = "model_config_json" if "model_config_json" in cols else "NULL"
            parent_col = "parent_session_id" if "parent_session_id" in cols else "NULL"
            type_col = "session_type" if "session_type" in cols else "NULL"
            arch_col = "archived_at" if "archived_at" in cols else "NULL"
            tin_col = "input_tokens" if "input_tokens" in cols else "NULL"
            tout_col = "output_tokens" if "output_tokens" in cols else "NULL"
            rows = con.execute(
                # 컬럼명은 pragma 조회 결과 기반 리터럴 분기 — 인젝션 경로 없음.
                f"SELECT id, {name_col}, {dir_col}, updated_at,"  # noqa: S608
                f" {model_col}, {parent_col}, {type_col}, {arch_col},"
                f" {tin_col}, {tout_col}"
                f" FROM sessions ORDER BY updated_at DESC LIMIT {_DB_ROW_LIMIT}"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        logger.debug("goose db read failed %s: %s", db_path, e)
        return states

    for sid, name, working_dir, updated, model_json, parent, stype, archived, tin, tout in rows:
        if not sid or parent or archived:
            continue  # 서브에이전트 세션·아카이브 제외
        if _text(stype).lower() in ("hidden", "subagent"):
            continue
        recency = _epoch_seconds(updated)
        project = Path(_text(working_dir)).name if _text(working_dir) else ""
        snap = _alive_snapshot(
            session_key=_text(sid),
            recency=recency,
            now=now,
            title=_text(name),
            project=project,
            # provider_name은 SessionSnapshot에 대응 필드가 없어 model에만 반영.
            model=_model_from_json(model_json),
            tokens_in=_opt_int(tin),
            tokens_out=_opt_int(tout),
            path=str(db_path),
        )
        if snap is not None:
            states.append(snap)
    return _trim_by_recency(states, max_sessions)


# ---------------------------------------------------------------------------
# crush — <root>/projects.json 레지스트리 → 프로젝트별 crush.db
# ---------------------------------------------------------------------------


def _crush_registry_entries(root: Path) -> list[tuple[Path, Path]]:
    """projects.json → [(프로젝트 루트, crush.db 경로)] 목록.

    레지스트리 형식: ``[{"path": ..., "data_dir": ...}]`` — data_dir은
    프로젝트 루트 기준 상대경로이거나 절대경로. 방어적으로 dict가
    아닌 항목·path 없는 항목은 건너뛴다."""
    reg_path = root / "projects.json"
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.debug("crush projects.json read failed %s: %s", reg_path, e)
        return []
    if not isinstance(data, list):
        return []
    out: list[tuple[Path, Path]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        proj = Path(raw_path).expanduser()
        data_dir = entry.get("data_dir")
        dd = Path(str(data_dir)).expanduser() if data_dir else Path(".crush")
        db_dir = dd if dd.is_absolute() else proj / dd
        db_path = db_dir / "crush.db"
        try:
            exists = db_path.is_file()
        except (OSError, ValueError):
            # NUL 등 잘못된 경로 문자가 들어오면 이 항목만 건너뛴다.
            continue
        if exists:
            out.append((proj, db_path))
    return out


def scan_crush(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = crush 데이터 디렉터리(projects.json이 있는 곳)."""
    states: list[SessionSnapshot] = []
    for proj, db_path in _crush_registry_entries(root):
        try:
            con = _connect_ro(db_path)
            try:
                if "sessions" not in _table_names(con):
                    continue
                cols = _columns(con, "sessions")
                if not {"id", "updated_at"} <= cols:
                    continue
                title_col = "title" if "title" in cols else "''"
                parent_col = "parent_session_id" if "parent_session_id" in cols else "NULL"
                tin_col = "prompt_tokens" if "prompt_tokens" in cols else "NULL"
                tout_col = "completion_tokens" if "completion_tokens" in cols else "NULL"
                rows = con.execute(
                    # 컬럼명은 pragma 조회 결과 기반 리터럴 분기 — 인젝션 경로 없음.
                    f"SELECT id, {title_col}, updated_at, {parent_col},"  # noqa: S608
                    f" {tin_col}, {tout_col}"
                    f" FROM sessions WHERE {parent_col} IS NULL"
                    f" ORDER BY updated_at DESC LIMIT {_DB_ROW_LIMIT}"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            logger.debug("crush db read failed %s: %s", db_path, e)
            continue
        for sid, title, updated, _parent, tin, tout in rows:
            if not sid:
                continue
            snap = _alive_snapshot(
                session_key=_text(sid),
                recency=_epoch_seconds(updated),
                now=now,
                title=_text(title),
                project=proj.name,
                tokens_in=_opt_int(tin),
                tokens_out=_opt_int(tout),
                path=str(db_path),
            )
            if snap is not None:
                states.append(snap)
    return _trim_by_recency(states, max_sessions)


# ---------------------------------------------------------------------------
# omp (oh my pi) — <root>/sessions/<project-slug>/<ts>_<uuid>.jsonl
# ---------------------------------------------------------------------------

# 파싱 상한 — 비정상적으로 큰 트랜스크립트는 건너뛴다(세션당 수십 MB 가능).
_OMP_MAX_FILE_BYTES = 64 * 1024 * 1024
# 스캔 1회 상한 — 매 폴링에서 모든 트랜스크립트를 읽으면 파일 수에 비례해
# 지연·메모리가 커진다. 최근 파일부터 세고 총 읽기 바이트에서 멈춘다.
_OMP_SCAN_MAX_FILES = 500
_OMP_SCAN_MAX_CANDIDATES = 2000
_OMP_SCAN_MAX_BYTES = 64 * 1024 * 1024


def _omp_session_id(stem: str) -> str:
    """파일명 `<ISO>_<uuid>` → uuid. session 라인이 없을 때의 폴백."""
    return stem.split("_", 1)[-1] if "_" in stem else stem


def _read_capped(path: Path, max_bytes: int) -> tuple[bytes, int]:
    """정확히 max_bytes까지만 읽고 (데이터, 읽은 바이트)를 반환한다.

    O_NOFOLLOW로 최종 컴포넌트가 링크면 열지 않는다(루트 밖 읽기 차단).
    읽기량이 상한을 1바이트도 넘지 않아 총 예산이 엄격히 지켜진다."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return b"", 0
    try:
        with os.fdopen(fd, "rb") as f:
            data = f.read(max_bytes)
    except OSError:
        # 부분 읽기 후 오류 — 실제 읽은 양을 알 수 없으므로 최악값으로 청구해
        # 총 예산 보장을 깨지 않는다.
        return b"", max_bytes
    return data, len(data)


def _scan_omp_file(
    path: Path, now: float, max_bytes: int = _OMP_MAX_FILE_BYTES
) -> tuple[SessionSnapshot | None, int]:
    """살아있는 omp 세션 jsonl 1개 → (스냅샷, 읽은 바이트).

    읽기 상한은 min(파일 상한, 남은 스캔 예산) — 초과하면 (None, 0)이라
    다음 파일이 예산을 이어 쓸 수 있다(큰 파일 하나가 스캔을 막지 않음)."""
    try:
        mtime = _mtime(path)
    except OSError:
        return None, 0
    if not _alive(mtime, now):
        return None, 0
    cap = min(_OMP_MAX_FILE_BYTES, max_bytes)
    if cap <= 0:
        return None, 0
    # 크기는 lstat로 먼저 본다 — 상한 초과 파일은 읽지 않고 건너뛰어
    # 뒤의 작은 파일이 예산을 이어 쓰게 한다(링크는 따라가지 않음).
    try:
        if os.stat(path, follow_symlinks=False).st_size > cap:
            return None, 0
    except OSError:
        return None, 0
    raw, consumed = _read_capped(path, cap)
    if not raw:
        return None, consumed
    lines = raw.decode("utf-8", errors="replace").splitlines()

    session_id = ""
    cwd = ""
    title = ""
    model = ""
    doing = ""
    tokens_in = 0
    tokens_out = 0
    requests = 0
    tool_calls = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        otype = obj.get("type")
        if otype == "session":
            session_id = _text(obj.get("id")) or session_id
            cwd = _text(obj.get("cwd")) or cwd
            title = _text(obj.get("title")) or title
        elif otype == "title":
            title = _text(obj.get("title")) or title
        elif otype == "model_change":
            model = _text(obj.get("model")) or model
        elif otype == "model_usage":
            requests += 1
            model = _text(obj.get("model")) or model
            usage = obj.get("usage")
            if isinstance(usage, dict):
                tin = usage.get("input")
                tout = usage.get("output")
                if isinstance(tin, int) and not isinstance(tin, bool) and tin >= 0:
                    tokens_in += tin
                if isinstance(tout, int) and not isinstance(tout, bool) and tout >= 0:
                    tokens_out += tout
        elif otype == "custom" and obj.get("customType") == "tool_execution_start":
            tool_calls += 1
            # data가 dict가 아닌 손상 라인이 파일 전체를 버리게 하지 않는다.
            data = obj.get("data")
            name = _text(data.get("toolName")) if isinstance(data, dict) else ""
            if name:
                doing = name
        elif otype == "message":
            msg = obj.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and _text(part.get("text"))
                ):
                    doing = _clip(_text(part.get("text")), 80)
                    break

    if not session_id:
        session_id = _omp_session_id(path.stem)
    if not session_id:
        return None, consumed
    # 프로젝트는 session 라인의 cwd basename — 없으면 디렉터리 슬러그.
    project = Path(cwd).name if cwd else path.parent.name
    snap = SessionSnapshot(
        session_key=session_id,
        title=_clip(title, 60),
        status=_base_status(mtime, now),
        doing=doing,
        model=_clip(model, 80),
        tokens_in=tokens_in or None,
        tokens_out=tokens_out or None,
        requests=requests or None,
        tool_calls=tool_calls or None,
        event_at=_iso(mtime),
        project=project,
        path=str(path),
    )
    return snap, consumed


def scan_omp(root: Path, now: float, *, max_sessions: int = 50) -> list[SessionSnapshot]:
    """root = omp 데이터 디렉터리(`~/.omp/agent`, sessions/ 포함).

    심볼릭 링크는 따라가지 않고(follow_symlinks=False), 최근 mtime 순으로
    파일 수/총 바이트 상한까지 스캔한다 — 링크로 루트 밖 세션을 읽거나
    파일 수에 비례해 폴링이 느려지는 것을 막는다."""
    states: list[SessionSnapshot] = []
    sessions_dir = root / "sessions"
    # sessions 자체가 링크면 루트 밖 디렉터리를 수집하게 된다 — 따라가지 않는다.
    try:
        if sessions_dir.is_symlink():
            return states
    except OSError:
        return states
    candidates: list[tuple[float, Path]] = []
    try:
        project_dirs = os.scandir(sessions_dir)
    except OSError:
        return states
    with project_dirs:
        for proj_entry in project_dirs:
            if len(candidates) >= _OMP_SCAN_MAX_CANDIDATES:
                break
            if not proj_entry.is_dir(follow_symlinks=False):
                continue
            try:
                entries = os.scandir(proj_entry.path)
            except OSError:
                continue
            with entries:
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    name = entry.name
                    if not name.endswith(".jsonl") or name.startswith("."):
                        continue
                    try:
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    candidates.append((mtime, Path(entry.path)))
                    if len(candidates) >= _OMP_SCAN_MAX_CANDIDATES:
                        break
    # 최근 파일 우선 — 상한에 걸려도 top-N recency가 최신 세션을 담는다.
    # (후보 수집은 위 루프에서 이미 상한을 건다.)
    candidates.sort(key=lambda item: item[0], reverse=True)
    budget = _OMP_SCAN_MAX_BYTES
    scanned = 0
    for _, path in candidates:
        if budget <= 0 or scanned >= _OMP_SCAN_MAX_FILES:
            break
        try:
            size = os.stat(path, follow_symlinks=False).st_size
        except OSError:
            continue
        # 상한 초과 파일은 파일 수 한도에 포함하지 않고 건너뛴다 —
        # 뒤의 작은 활성 세션이 슬롯·예산을 이어 쓰게 한다.
        if size > min(_OMP_MAX_FILE_BYTES, budget):
            continue
        scanned += 1
        try:
            snap, consumed = _scan_omp_file(path, now, budget)
        except Exception as e:  # 한 파일 실패가 전체 스캔을 죽이지 않게
            logger.debug("omp session scan failed %s: %s", path, e)
            continue
        budget -= consumed
        if snap is not None:
            states.append(snap)
    return _trim_by_recency(states, max_sessions)
