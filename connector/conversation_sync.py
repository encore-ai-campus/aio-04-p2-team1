"""대화 턴 서버 전송 — 로컬 수집기의 SV03 기능 (1209-SV03).

세션 파일을 읽어 사용자 요청·안내문·최종 답변을 `POST /api/v1/conversations/turns`로
보낸다. 이 모듈에는 LLM 키가 필요 없다(요약·임베딩은 서버가 한다).

동작 규칙(1209-SV02 결정):
- **기본은 꺼짐**(opt-in). 켜려면 ``AGENTCENTER_CONV_UPLOAD=1``. 대화 본문이 PC를 떠나므로
  사용자가 명시적으로 켜야 한다.
- **마지막 턴은 진행 중으로 먼저 전송**(1211 변경, 1209-SV02 보완): 세션의 마지막 턴은
  파일이 ``settle_seconds``(기본 90초, 1211에 300초에서 단축) 동안 바뀌지 않아야
  끝난 것으로 본다. 그 전에는
  ``status=in_progress``로 먼저 보내 저장만 해 두고(서버 검색·임베딩은 complete만 사용),
  확정되면 원래 상태로 다시 보내 덮어쓴다. 마지막 이전 턴은 바로 원래 상태로 보낸다.
  세션 파일에 턴 종료 신호가 있으면(추출기 ``last_turn_ended``, 1211) 대기 없이 바로 확정한다.
  이미 확정해 보낸 턴은 파일에 메타데이터만 덧붙어도 진행 중으로 되돌리지 않는다.
- 마스킹은 추출 단계에서 끝낸다(`conversation_extract.mask`). 서버가 한 번 더 확인한다.
- 오프라인·서버 오류 시 상태 파일에 보낸 턴을 기록해 두고 다음 주기에 이어서 보낸다.
  세션별 지수 백오프(최대 1시간). 큰 세션은 턴 수·바이트 상한으로 나눠 보낸다.
- 제외: ``AGENTCENTER_CONV_EXCLUDE_TOOLS``(claude,codex,antigravity),
  ``AGENTCENTER_CONV_EXCLUDE_PATHS``(원본 경로에 포함되면 제외하는 문자열, 쉼표 구분).

로그에는 대화 본문을 남기지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from connector import conversation_extract as cx

logger = logging.getLogger("agentcenter.conversation_sync")

UPLOAD_ENV = "AGENTCENTER_CONV_UPLOAD"
SECONDS_ENV = "AGENTCENTER_CONV_SECONDS"
SETTLE_ENV = "AGENTCENTER_CONV_SETTLE_SECONDS"
EXCLUDE_TOOLS_ENV = "AGENTCENTER_CONV_EXCLUDE_TOOLS"
EXCLUDE_PATHS_ENV = "AGENTCENTER_CONV_EXCLUDE_PATHS"
MAX_TURNS_ENV = "AGENTCENTER_CONV_MAX_TURNS"
MAX_BYTES_ENV = "AGENTCENTER_CONV_MAX_BYTES"

DEFAULT_SECONDS = 60.0
DEFAULT_SETTLE_SECONDS = 90.0  # 1211 사용자 결정(300초 → 90초). 저장은 진행 중 상태로 먼저 된다
DEFAULT_MAX_TURNS = 50  # 서버 conversation_batch_max_turns 기본값과 같다
DEFAULT_MAX_BYTES = 900_000
BACKOFF_CAP_SECONDS = 3600.0
STATE_FILENAME = "conversations.json"
PATH = "/api/v1/conversations/turns"
IN_PROGRESS_STATUS = "in_progress"  # 확정 전 마지막 턴 — 서버 TURN_STATUSES와 같은 값

# 서버 계약의 도구별 식별(source_registry와 같은 값 — 서버가 이벤트로 이미 만든 세션이 있으면
# 그 세션의 agent를 재사용하므로 fallback 용도다).
_TOOL_IDENTITY = {
    "claude": ("claude-unknown", "anthropic", "unknown"),
    "codex": ("codex", "openai", "codex-cli"),
    "antigravity": ("antigravity", "google", "antigravity-cli"),
}


def upload_enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env if env is not None else os.environ).get(UPLOAD_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str) -> list[str]:
    return [p.strip() for p in os.environ.get(name, "").split(",") if p.strip()]


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class SessionSource:
    tool: str  # claude | codex | antigravity
    key: str  # 서버 external_session_id (이벤트 수집기와 같은 키)
    path: Path  # 지문(mtime·size)을 읽는 파일
    brain_dir: Path | None = None
    db_path: Path | None = None


def _roots() -> dict[str, Path | list[Path]]:
    home = Path.home()
    antigravity: list[Path] = []
    custom = os.environ.get("GEMINI_CONVERSATIONS_DIR", "").strip()
    bases = [Path(custom).expanduser().parent] if custom else []
    bases += [home / ".gemini" / "antigravity", home / ".gemini" / "antigravity-cli"]
    for b in bases:
        if b not in antigravity:
            antigravity.append(b)
    return {
        "claude": Path(
            os.environ.get("CLAUDE_PROJECTS_DIR", "").strip() or home / ".claude" / "projects"
        ),
        "codex": Path(
            os.environ.get("CODEX_SESSIONS_DIR", "").strip() or home / ".codex" / "sessions"
        ),
        "antigravity": antigravity,
    }


def discover(
    excluded_tools: set[str], excluded_paths: list[str], roots: dict[str, Any] | None = None
) -> Iterator[SessionSource]:
    """읽을 세션 원본을 찾는다. 제외 설정에 걸리면 건너뛴다(읽지도 않는다)."""
    r = roots or _roots()

    def skip(tool: str, p: Path) -> bool:
        if tool in excluded_tools:
            return True
        s = str(p)
        return any(x in s for x in excluded_paths)

    root = Path(r["claude"])
    if "claude" not in excluded_tools and root.is_dir():
        for p in sorted(root.glob("*/*.jsonl")):
            if p.name != "memory.jsonl" and p.is_file() and not skip("claude", p):
                yield SessionSource("claude", p.stem, p)
    root = Path(r["codex"])
    if "codex" not in excluded_tools and root.is_dir():
        from connector.scanners.codex import _codex_session_key

        for p in sorted(root.rglob("rollout-*.jsonl")):
            if p.is_file() and not skip("codex", p):
                yield SessionSource("codex", _codex_session_key(p.name), p)
    if "antigravity" not in excluded_tools:
        for base in r["antigravity"]:
            brain = Path(base) / "brain"
            if not brain.is_dir():
                continue
            brain_real = brain.resolve()
            for d in sorted(brain.iterdir()):
                if d.is_symlink() or not d.is_dir():
                    continue
                real_d = d.resolve()
                if brain_real not in real_d.parents:
                    continue
                t = cx.transcript_path(real_d)
                if t is None:
                    continue
                real_t = t.resolve()
                if real_d not in real_t.parents:
                    continue
                if skip("antigravity", d) or skip("antigravity", real_d) \
                        or skip("antigravity", real_t):
                    continue
                db = Path(base) / "conversations" / f"{d.name}.db"
                yield SessionSource("antigravity", d.name, real_t, brain_dir=real_d,
                                    db_path=db if db.exists() else None)


def _fingerprint(p: Path) -> list[int]:
    st = p.stat()
    return [st.st_mtime_ns, st.st_size]


def _turn_hash(t: dict[str, Any]) -> str:
    raw = json.dumps(
        [t["user_text"], t["commentary_text"], t["final_answer_text"], t["status"],
         t["parent_external_session_id"], t["branch_turn_no"]],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _chunks(
    turns: list[dict[str, Any]], max_turns: int, max_bytes: int
) -> Iterator[list[dict[str, Any]]]:
    """턴 수와 본문 크기(바이트) 상한으로 나눈다. 턴 하나가 상한보다 커도 단독으로 보낸다."""
    cur: list[dict[str, Any]] = []
    size = 0
    for t in turns:
        n = len(json.dumps(t, ensure_ascii=False).encode("utf-8"))
        if cur and (len(cur) >= max_turns or size + n > max_bytes):
            yield cur
            cur, size = [], 0
        cur.append(t)
        size += n
    if cur:
        yield cur


class ConversationSync:
    """세션 원본 → 서버 전송. `cycle()`을 주기 호출한다."""

    def __init__(
        self,
        http: Any,
        state_dir: Path,
        *,
        settle_seconds: float | None = None,
        max_turns: int | None = None,
        max_bytes: int | None = None,
        excluded_tools: set[str] | None = None,
        excluded_paths: list[str] | None = None,
        roots: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._path = Path(state_dir) / STATE_FILENAME
        self._settle = (
            settle_seconds if settle_seconds is not None
            else _float_env(SETTLE_ENV, DEFAULT_SETTLE_SECONDS)
        )
        self._max_turns = int(max_turns or _float_env(MAX_TURNS_ENV, DEFAULT_MAX_TURNS))
        self._max_bytes = int(max_bytes or _float_env(MAX_BYTES_ENV, DEFAULT_MAX_BYTES))
        self._ex_tools = (
            excluded_tools if excluded_tools is not None
            else {t.lower() for t in _csv(EXCLUDE_TOOLS_ENV)}
        )
        self._ex_paths = excluded_paths if excluded_paths is not None else _csv(EXCLUDE_PATHS_ENV)
        self._roots = roots
        self._clock = clock
        self._state = self._load()
        self.last_error = ""
        self.last_stats: dict[str, int] = {}

    # ---- 상태 ----
    def _load(self) -> dict[str, Any]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("sessions"), dict):
                return doc
        except (OSError, ValueError):
            pass
        return {"sessions": {}}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("conversation state save failed: %s", e)

    # ---- 한 주기 ----
    def cycle(self) -> dict[str, int]:
        """모든 세션을 한 번 훑어 새 턴을 보낸다. 반환: 처리 통계."""
        stats = dict.fromkeys(
            ("sessions", "sent", "unchanged", "rejected", "deferred", "failed"), 0
        )
        now = self._clock()
        for src in discover(self._ex_tools, self._ex_paths, self._roots):
            try:
                self._sync_session(src, now, stats)
            except Exception as e:  # 세션 하나의 실패가 전체를 막지 않는다
                stats["failed"] += 1
                self.last_error = f"{src.tool}: {type(e).__name__}"
                logger.warning("conversation sync %s failed: %s", src.tool, type(e).__name__)
        self._save()
        self.last_stats = stats
        return stats

    def _sync_session(self, src: SessionSource, now: float, stats: dict[str, int]) -> None:
        skey = f"{src.tool}:{src.key}"
        rec = self._state["sessions"].setdefault(skey, {"fp": None, "sent": {}, "fail": 0,
                                                         "retry_after": 0.0})
        fp = _fingerprint(src.path)
        # 시간 기준 확정 — 상태에는 이 값만 기록한다(종료 신호로 확정한 뒤에도 매 주기
        # 다시 읽지 않도록). 종료 신호는 파일을 읽은 뒤에 반영한다.
        settled_by_time = (now - fp[0] / 1e9) >= self._settle
        if (rec["fp"] == fp and not rec.get("pending")
                and settled_by_time == rec.get("settled", settled_by_time)):
            return
        if rec.get("retry_after", 0.0) > now:
            stats["deferred"] += 1
            return
        if src.tool == "claude":
            session = cx.extract_claude(src.path)
        elif src.tool == "codex":
            session = cx.extract_codex(src.path)
        else:
            assert src.brain_dir is not None
            session = cx.extract_agy(src.brain_dir, src.key, src.db_path)
        if session.get("helper_session"):
            rec["fp"] = fp
            return
        stats["sessions"] += 1
        wire = cx.to_wire_turns(session)
        settled = settled_by_time or bool(session.get("last_turn_ended"))
        # 마지막 턴은 종료 신호가 있거나 파일이 settle_seconds 동안 멈춰야 확정이다.
        # 그 전에는 진행 중으로 먼저 보내 저장해 두고, 확정되면 원래 상태로 다시 보낸다
        # (상태가 해시에 들어가 재전송됨).
        # 이미 원래 상태로 보낸 턴이 그대로면(메타데이터만 덧붙음) 진행 중으로 되돌리지 않는다.
        ready = list(wire)
        held = False
        if wire and not settled:
            last = wire[-1]
            if rec["sent"].get(last["turn_key"]) != _turn_hash(last):
                ready[-1] = dict(last, status=IN_PROGRESS_STATUS)
                held = True
                stats["deferred"] += 1
        todo = [t for t in ready if rec["sent"].get(t["turn_key"]) != _turn_hash(t)]
        stats["unchanged"] += len(ready) - len(todo)
        ok = True
        for chunk in _chunks(todo, self._max_turns, self._max_bytes):
            if not self._post(src, session, chunk, rec, stats):
                ok = False
                break
        if ok:
            rec["fail"] = 0
            rec["retry_after"] = 0.0
            rec["fp"] = fp
            rec["settled"] = settled_by_time
            rec["pending"] = held
        else:
            rec["fail"] = int(rec.get("fail", 0)) + 1
            rec["retry_after"] = now + min(BACKOFF_CAP_SECONDS, 30.0 * (2 ** min(rec["fail"], 7)))
            rec["fp"] = None  # 다음 허용 시점에 다시 시도

    def _post(self, src: SessionSource, session: dict[str, Any], chunk: list[dict[str, Any]],
              rec: dict[str, Any], stats: dict[str, int]) -> bool:
        client_name, family, surface = _TOOL_IDENTITY[src.tool]
        body = {
            "client_name": client_name,
            "provider_family": family,
            "surface": surface,
            "session_id": src.key,
            "title": session.get("title") or "",
            "turns": chunk,
        }
        digest = hashlib.sha256(
            (src.key + "|" + "|".join(f"{t['turn_key']}:{_turn_hash(t)}" for t in chunk)).encode()
        ).hexdigest()[:40]
        status, data = self._http.post_json(PATH, body, idempotency_key=f"conv-{digest}")
        if status != 200 or not data:
            self.last_error = f"HTTP {status}"
            logger.warning("conversation upload %s -> HTTP %s", src.tool, status)
            return False
        results = {r.get("turn_key"): r for r in data.get("results", []) if isinstance(r, dict)}
        retry = False
        for t in chunk:
            r = results.get(t["turn_key"]) or {}
            st = r.get("status")
            if st in ("inserted", "unchanged", "updated"):
                rec["sent"][t["turn_key"]] = _turn_hash(t)
                stats["sent" if st != "unchanged" else "unchanged"] += 1
            elif st == "rejected" and r.get("reason") != "internal_error":
                # 내용 문제로 거부된 턴은 같은 내용으로 다시 보내지 않는다(내용이 바뀌면 재시도).
                rec["sent"][t["turn_key"]] = _turn_hash(t)
                stats["rejected"] += 1
                logger.warning("conversation turn rejected (%s)", r.get("reason"))
            else:
                retry = True
        self.last_error = "" if not retry else "server storage error"
        return not retry


class ConversationSyncLoop:
    """ConversationSync를 주기 실행하는 데몬 스레드 — SkillActionLoop와 같은 패턴."""

    def __init__(self, sync: ConversationSync, interval_seconds: float | None = None) -> None:
        self._sync = sync
        self._interval = max(5.0, interval_seconds if interval_seconds is not None
                             else _float_env(SECONDS_ENV, DEFAULT_SECONDS))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def last_error(self) -> str:
        return self._sync.last_error

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pc-conversation-sync", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                stats = self._sync.cycle()
                if stats["sent"] or stats["rejected"] or stats["failed"]:
                    logger.info("conversation sync stats=%s", stats)
            except Exception as e:
                logger.warning("conversation sync cycle error: %s", type(e).__name__)
            self._stop.wait(self._interval)
