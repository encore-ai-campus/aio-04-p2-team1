"""로컬 세션 로그 스캐너 — phosphor-hud LogParsers/LogScanner/UsageLedger/
TokenUsage.swift 포팅 (spec 011 T017-T018).

claude/codex/gemini/cline/roo 로그에서 토큰 사용량만 읽는다 — 프롬프트·
응답 원문은 절대 파싱 결과에 남기지 않는다. 파일별 byte offset으로 증분
스캔하고, ledger는 ~/.agentcenter/usage-hud/usage-ledger.json에 원자적으로
저장한다. 보고는 token_daily[] 행(일별 source|model 합계)으로 나간다.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from connector.phosphor import _core as core
from connector.phosphor.pricing import PriceTable

logger = logging.getLogger("agentcenter.phosphor.logscanner")

# TokenUsage/UsageEvent/DayKey — models.py에 이미 포팅돼 있으면 그것을 쓰고,
# standalone 브랜치에서는 아래 폴백 정의를 쓴다(TokenUsage.swift 동일 의미).
try:  # pragma: no cover - depends on connector-core merge state
    from connector.phosphor.models import DayKey, TokenUsage, UsageEvent
except Exception:  # noqa: BLE001

    @dataclass
    class TokenUsage:  # type: ignore[no-redef]
        """정규화된 토큰 카운트 — input은 캐시 토큰을 포함하지 않는다."""

        input: int = 0
        output: int = 0
        cache_read: int = 0
        cache_write: int = 0
        logged_cost: float | None = None

        @property
        def total(self) -> int:
            return self.input + self.output + self.cache_read + self.cache_write

        @property
        def is_zero(self) -> bool:
            return self.total == 0 and (self.logged_cost or 0) == 0

        def __add__(self, other: TokenUsage) -> TokenUsage:
            if self.logged_cost is None and other.logged_cost is None:
                cost = None
            else:
                cost = (self.logged_cost or 0.0) + (other.logged_cost or 0.0)
            return TokenUsage(
                input=self.input + other.input,
                output=self.output + other.output,
                cache_read=self.cache_read + other.cache_read,
                cache_write=self.cache_write + other.cache_write,
                logged_cost=cost,
            )

        def to_dict(self) -> dict[str, Any]:
            return {
                "input": self.input,
                "output": self.output,
                "cache_read": self.cache_read,
                "cache_write": self.cache_write,
                "logged_cost": self.logged_cost,
            }

        @classmethod
        def from_dict(cls, d: dict[str, Any]) -> TokenUsage:
            return _usage_from_dict(d)

    @dataclass
    class UsageEvent:  # type: ignore[no-redef]
        """로그 1행에서 뽑은 사용 기록."""

        source: str
        model: str
        date: datetime
        usage: TokenUsage
        dedupe_key: str | None = None

    class DayKey:  # type: ignore[no-redef]
        """ "yyyy-MM-dd" 일 버킷 키 — 로컬 타임존 기본."""

        @staticmethod
        def of(dt: datetime, tz: tzinfo | None = None) -> str:
            if tz is not None:
                dt = dt.astimezone(tz)
            return dt.strftime("%Y-%m-%d")

        @staticmethod
        def date(key: str, tz: tzinfo | None = None) -> datetime | None:
            parts = key.split("-")
            if len(parts) != 3:
                return None
            try:
                y, m, d = (int(p) for p in parts)
                return datetime(y, m, d, tzinfo=tz or UTC)
            except ValueError:
                return None


def _usage_from_dict(d: dict[str, Any]) -> TokenUsage:
    """TokenUsage 복원 — models/폴백 클래스 모두 같은 생성자 시그니처."""
    return TokenUsage(
        input=int(d.get("input") or 0),
        output=int(d.get("output") or 0),
        cache_read=int(d.get("cache_read") or 0),
        cache_write=int(d.get("cache_write") or 0),
        logged_cost=core.num(d.get("logged_cost")),
    )


def _local_tz() -> tzinfo:
    """로컬 타임존 — /etc/localtime 심볼릭 링크에서 IANA 이름을 얻어
    DST를 반영하는 ZoneInfo를 쓴다(고정 오프셋 astimezone()은 DST 경계에서
    과거 로그의 일 버킷을 하루씩 틀리게 한다)."""
    try:
        real = os.path.realpath("/etc/localtime")
        idx = real.find("zoneinfo/")
        if idx >= 0:
            from zoneinfo import ZoneInfo

            return ZoneInfo(real[idx + len("zoneinfo/") :])
    except Exception as e:  # noqa: BLE001 — tz 조회 실패는 고정 오프셋으로 폴백
        logger.debug("local tz lookup failed: %s", type(e).__name__)
    return datetime.now().astimezone().tzinfo or UTC


def _ensure_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _parse_iso(s: Any) -> datetime | None:
    """ISO.parse — fractional/plain/microsecond 변형 허용."""
    if not isinstance(s, str) or not s:
        return None
    return core._parse_iso(s)  # noqa: SLF001 — 같은 패키지 내부 헬퍼


# ---------------------------------------------------------------------------
# UsageLedger — LogScanner.swift의 일별 집계 + 스캔 재개 상태
# ---------------------------------------------------------------------------


@dataclass
class FileMark:
    """파일 1개의 스캔 상태 — size/mtime/offset + codex 누적 카운터.

    `ino`는 같은 size/mtime으로 교체된 파일을 잡기 위한 inode — 이전
    ledger에는 없으므로 None이면 검사하지 않는다."""

    size: int = 0
    mtime: float = 0.0
    offset: int = 0
    codex: dict[str, Any] | None = None
    ino: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "size": self.size,
            "mtime": self.mtime,
            "offset": self.offset,
            "codex": self.codex,
            "ino": self.ino,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FileMark:
        ino = d.get("ino")
        return cls(
            size=int(d.get("size") or 0),
            mtime=float(d.get("mtime") or 0.0),
            offset=int(d.get("offset") or 0),
            codex=d.get("codex") if isinstance(d.get("codex"), dict) else None,
            ino=int(ino) if isinstance(ino, (int, float)) else None,
        )


@dataclass
class DayTotal:
    day: str
    source: str
    tokens: int
    cost: float
    unpriced_tokens: int


@dataclass
class Summary:
    tokens: int = 0
    cost: float = 0.0
    unpriced_tokens: int = 0


class UsageLedger:
    """day → "source|model" → TokenUsage + 파일별 스캔 마크 + dedupe 해시."""

    def __init__(self) -> None:
        self.version = 1
        self.files: dict[str, FileMark] = {}
        self.days: dict[str, dict[str, TokenUsage]] = {}
        self.seen: dict[str, list[int]] = {}
        self.scanned_at: datetime | None = None
        self.since: datetime | None = None

    # -- 기록 ---------------------------------------------------------------

    @staticmethod
    def fnv(s: str) -> int:
        """FNV-1a 64 — dedupe 키 해시."""
        h = 0xCBF29CE484222325
        for b in s.encode("utf-8"):
            h ^= b
            h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        return h

    def add(
        self, e: UsageEvent, *, tz: tzinfo | None = None, seen_set: set[int] | None = None
    ) -> None:
        tz = tz or _local_tz()
        day = DayKey.of(_ensure_aware(e.date), tz)
        if e.dedupe_key:
            h = self.fnv(e.dedupe_key)
            if seen_set is not None:
                if h in seen_set:
                    return
                seen_set.add(h)
            self.seen.setdefault(day, []).append(h)
        key = f"{e.source}|{e.model}"
        row = self.days.setdefault(day, {})
        row[key] = row.get(key, TokenUsage()) + e.usage

    def seen_set(self) -> set[int]:
        out: set[int] = set()
        for hashes in self.seen.values():
            out.update(hashes)
        return out

    def prune(
        self, keep_days: int, *, now: datetime | None = None, tz: tzinfo | None = None
    ) -> None:
        tz = tz or _local_tz()
        now = now or datetime.now(tz)
        cutoff = DayKey.of(_ensure_aware(now) - timedelta(days=keep_days), tz)
        self.days = {d: r for d, r in self.days.items() if d >= cutoff}
        self.seen = {d: h for d, h in self.seen.items() if d >= cutoff}

    # -- 읽기 ---------------------------------------------------------------

    def daily_totals(self, prices: PriceTable) -> list[DayTotal]:
        out: list[DayTotal] = []
        for day, rows in self.days.items():
            by_source: dict[str, DayTotal] = {}
            for key, u in rows.items():
                source, _, model = key.partition("|")
                model = model or "unknown"
                t = by_source.get(source) or DayTotal(day, source, 0, 0.0, 0)
                t.tokens += u.total
                cost = prices.cost(u, model) if prices is not None else None
                if cost is None:
                    t.unpriced_tokens += u.total
                else:
                    t.cost += cost
                by_source[source] = t
            out.extend(by_source.values())
        out.sort(key=lambda t: (t.day, t.source))
        return out

    def summary(
        self,
        last_days: int,
        *,
        source: str | None = None,
        prices: PriceTable | None = None,
        now: datetime | None = None,
        tz: tzinfo | None = None,
    ) -> Summary:
        tz = tz or _local_tz()
        now = now or datetime.now(tz)
        cutoff = DayKey.of(_ensure_aware(now) - timedelta(days=last_days - 1), tz)
        s = Summary()
        for t in self.daily_totals(prices or PriceTable()):
            if t.day >= cutoff and (source is None or t.source == source):
                s.tokens += t.tokens
                s.cost += t.cost
                s.unpriced_tokens += t.unpriced_tokens
        return s

    def model_breakdown(
        self, last_days: int, source: str, *, now: datetime | None = None, tz: tzinfo | None = None
    ) -> list[tuple[str, TokenUsage]]:
        tz = tz or _local_tz()
        now = now or datetime.now(tz)
        cutoff = DayKey.of(_ensure_aware(now) - timedelta(days=last_days - 1), tz)
        acc: dict[str, TokenUsage] = {}
        prefix = f"{source}|"
        for day, rows in self.days.items():
            if day < cutoff:
                continue
            for key, u in rows.items():
                if key.startswith(prefix):
                    model = key[len(prefix) :]
                    acc[model] = acc.get(model, TokenUsage()) + u
        return sorted(acc.items(), key=lambda kv: kv[1].total, reverse=True)

    # -- 영속화 -------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "files": {p: m.to_dict() for p, m in self.files.items()},
            "days": {
                d: {k: _usage_to_dict(u) for k, u in rows.items()} for d, rows in self.days.items()
            },
            "seen": {d: list(h) for d, h in self.seen.items()},
            "scanned_at": self.scanned_at.isoformat() if self.scanned_at else None,
            "since": self.since.isoformat() if self.since else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> UsageLedger:
        led = cls()
        led.version = int(d.get("version") or 1)
        for p, m in (d.get("files") or {}).items():
            if isinstance(m, dict):
                led.files[p] = FileMark.from_dict(m)
        for day, rows in (d.get("days") or {}).items():
            if isinstance(rows, dict):
                led.days[day] = {
                    k: _usage_from_dict(v) for k, v in rows.items() if isinstance(v, dict)
                }
        for day, hashes in (d.get("seen") or {}).items():
            if isinstance(hashes, list):
                led.seen[day] = [int(h) for h in hashes]
        led.scanned_at = core.date_value(d.get("scanned_at"))
        led.since = core.date_value(d.get("since"))
        return led


def _usage_to_dict(u: TokenUsage) -> dict[str, Any]:
    if hasattr(u, "to_dict"):
        return u.to_dict()
    return {
        "input": u.input,
        "output": u.output,
        "cache_read": u.cache_read,
        "cache_write": u.cache_write,
        "logged_cost": u.logged_cost,
    }


# ---------------------------------------------------------------------------
# LogParsers — 포맷별 1레코드 → UsageEvent
# ---------------------------------------------------------------------------


def _i(d: dict[str, Any], k: str) -> int:
    v = core.num(d.get(k))
    return int(v) if v is not None else 0


def parse_claude(obj: dict[str, Any]) -> UsageEvent | None:
    """Claude Code — message.usage 4필드 + requestId dedupe."""
    msg = obj.get("message")
    msg = msg if isinstance(msg, dict) else {}
    u = msg.get("usage")
    u = u if isinstance(u, dict) else {}
    ts = _parse_iso(obj.get("timestamp"))
    if not u or ts is None:
        return None
    model = msg.get("model")
    model = model if isinstance(model, str) and model else "unknown"
    if model == "<synthetic>":
        return None
    usage = TokenUsage(
        input=_i(u, "input_tokens"),
        output=_i(u, "output_tokens"),
        cache_read=_i(u, "cache_read_input_tokens"),
        cache_write=_i(u, "cache_creation_input_tokens"),
    )
    if usage.is_zero:
        return None
    key = None
    mid = msg.get("id")
    if isinstance(mid, str):
        key = f"claude:{mid}:{obj.get('requestId') or ''}"
    return UsageEvent(source="claude", model=model, date=ts, usage=usage, dedupe_key=key)


@dataclass
class CodexCounters:
    """codex token_count의 누적 카운터 — delta 계산용."""

    input: int = 0
    cached: int = 0
    cache_write: int = 0
    output: int = 0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CodexCounters:
        return cls(
            input=_i(d, "input_tokens"),
            cached=_i(d, "cached_input_tokens"),
            cache_write=_i(d, "cache_write_input_tokens"),
            output=_i(d, "output_tokens"),
        )

    def minus(self, o: CodexCounters) -> CodexCounters | None:
        r = CodexCounters(
            input=self.input - o.input,
            cached=self.cached - o.cached,
            cache_write=self.cache_write - o.cache_write,
            output=self.output - o.output,
        )
        if min(r.input, r.cached, r.cache_write, r.output) < 0:
            return None
        return r

    @property
    def usage(self) -> TokenUsage:
        """OpenAI는 cached를 input 안에, reasoning을 output 안에 센다."""
        return TokenUsage(
            input=max(0, self.input - self.cached),
            output=self.output,
            cache_read=self.cached,
            cache_write=self.cache_write,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input,
            "cached_input_tokens": self.cached,
            "cache_write_input_tokens": self.cache_write,
            "output_tokens": self.output,
        }

    @classmethod
    def from_state(cls, d: dict[str, Any]) -> CodexCounters:
        return cls(
            input=int(d.get("input") or 0),
            cached=int(d.get("cached") or 0),
            cache_write=int(d.get("cache_write") or 0),
            output=int(d.get("output") or 0),
        )

    def to_state(self) -> dict[str, int]:
        return {
            "input": self.input,
            "cached": self.cached,
            "cache_write": self.cache_write,
            "output": self.output,
        }


class CodexState:
    """codex 파서의 파일 단위 상태 — model + 마지막 누적 카운터."""

    def __init__(self, model: str | None = None, last: CodexCounters | None = None) -> None:
        self.model = model
        self.last = last

    def to_dict(self) -> dict[str, Any]:
        return {"model": self.model, "last": self.last.to_state() if self.last else None}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> CodexState:
        if not isinstance(d, dict):
            return cls()
        last = d.get("last")
        return cls(
            model=d.get("model") if isinstance(d.get("model"), str) else None,
            last=CodexCounters.from_state(last) if isinstance(last, dict) else None,
        )


def parse_codex(obj: dict[str, Any], state: CodexState) -> UsageEvent | None:
    """Codex — turn_context(model) + token_count 누적값의 delta."""
    typ = obj.get("type")
    payload = obj.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    if not isinstance(typ, str) or not payload:
        return None
    if typ == "turn_context":
        m = payload.get("model")
        if isinstance(m, str):
            state.model = m
        return None
    if not (typ == "event_msg" and payload.get("type") == "token_count"):
        return None
    info = payload.get("info")
    info = info if isinstance(info, dict) else {}
    total = info.get("total_token_usage")
    total = total if isinstance(total, dict) else {}
    ts = _parse_iso(obj.get("timestamp"))
    if not total or ts is None:
        return None
    now = CodexCounters.from_dict(total)
    if state.last is not None:
        delta = now.minus(state.last)
        if delta is None:
            # 카운터 리셋(세션 재시작 등) — last_token_usage를 그대로 쓴다.
            last_usage = info.get("last_token_usage")
            delta = (
                CodexCounters.from_dict(last_usage)
                if isinstance(last_usage, dict)
                else CodexCounters()
            )
    else:
        delta = now
    state.last = now
    usage = delta.usage
    if usage.is_zero:
        return None
    return UsageEvent(source="codex", model=state.model or "unknown", date=ts, usage=usage)


def parse_gemini(obj: dict[str, Any]) -> UsageEvent | None:
    """Gemini CLI — type=gemini tokens{input,output,thoughts,cached}."""
    if obj.get("type") != "gemini":
        return None
    t = obj.get("tokens")
    t = t if isinstance(t, dict) else {}
    ts = _parse_iso(obj.get("timestamp"))
    if not t or ts is None:
        return None
    cached = _i(t, "cached")
    # Gemini의 prompt 수는 cached를 포함하고, thinking은 output으로 과금된다.
    usage = TokenUsage(
        input=max(0, _i(t, "input") - cached),
        output=_i(t, "output") + _i(t, "thoughts"),
        cache_read=cached,
    )
    if usage.is_zero:
        return None
    key = None
    gid = obj.get("id")
    if isinstance(gid, str):
        key = f"gemini:{gid}"
    model = obj.get("model")
    return UsageEvent(
        source="gemini",
        model=model if isinstance(model, str) and model else "gemini",
        date=ts,
        usage=usage,
        dedupe_key=key,
    )


def parse_cline_task(messages: list[Any], source: str, task_id: str) -> list[UsageEvent]:
    """Cline/Roo — ui_messages.json의 api_req_started 행들."""
    out: list[UsageEvent] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("say") != "api_req_started":
            continue
        text = m.get("text")
        ts = core.num(m.get("ts"))
        if not isinstance(text, str) or ts is None:
            continue
        try:
            info = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(info, dict):
            continue
        cost = core.num(info.get("cost"))
        usage = TokenUsage(
            input=_i(info, "tokensIn"),
            output=_i(info, "tokensOut"),
            cache_read=_i(info, "cacheReads"),
            cache_write=_i(info, "cacheWrites"),
            logged_cost=cost,
        )
        if usage.is_zero:
            continue
        model = info.get("model")
        out.append(
            UsageEvent(
                source=source,
                model=model if isinstance(model, str) and model else f"{source} (logged cost)",
                date=datetime.fromtimestamp(ts / 1000, UTC),
                usage=usage,
                dedupe_key=f"{source}:{task_id}:{int(ts)}",
            )
        )
    return out


# ---------------------------------------------------------------------------
# LogSource / LogScanner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogSource:
    """로그 파일 1패밀리 — roots 아래 file_suffix 파일을 읽는 규칙."""

    id: str
    format: str  # claude | codex | gemini | cline
    roots: tuple[str, ...]
    needles: tuple[str, ...] = ()
    file_suffix: str = ".jsonl"
    whole_file: bool = False

    @staticmethod
    def standard(
        home: str | Path | None = None, env: dict[str, str] | None = None
    ) -> list[LogSource]:
        home = str(home or Path.home())
        env = dict(env) if env is not None else dict(os.environ)
        claude_roots = [f"{home}/.claude/projects", f"{home}/.config/claude/projects"]
        if env.get("CLAUDE_CONFIG_DIR"):
            claude_roots += [
                f"{d.strip()}/projects" for d in env["CLAUDE_CONFIG_DIR"].split(",") if d.strip()
            ]
        codex_home = env.get("CODEX_HOME") or f"{home}/.codex"
        hosts = ("Code", "Code - Insiders", "Cursor", "Windsurf", "VSCodium", "Kiro")
        return [
            LogSource(
                "claude", "claude", tuple(claude_roots), needles=('"usage"',), file_suffix=".jsonl"
            ),
            LogSource(
                "codex",
                "codex",
                (f"{codex_home}/sessions",),
                needles=('"turn_context"', '"token_count"'),
                file_suffix=".jsonl",
            ),
            LogSource(
                "gemini",
                "gemini",
                (f"{home}/.gemini/tmp",),
                needles=('"tokens"',),
                file_suffix=".jsonl",
            ),
            LogSource(
                "cline",
                "cline",
                tuple(
                    f"{home}/Library/Application Support/{h}/User/"
                    f"globalStorage/saoudrizwan.claude-dev/tasks"
                    for h in hosts
                ),
                file_suffix="ui_messages.json",
                whole_file=True,
            ),
            LogSource(
                "roo",
                "cline",
                tuple(
                    f"{home}/Library/Application Support/{h}/User/"
                    f"globalStorage/rooveterinaryinc.roo-cline/tasks"
                    for h in hosts
                ),
                file_suffix="ui_messages.json",
                whole_file=True,
            ),
        ]


_CHUNK = 8 << 20  # 8MB


class LogScanner:
    """읽기 전용 증분 스캐너 — 파일별 offset/mtime 마크로 재개."""

    def __init__(
        self,
        sources: list[LogSource] | None = None,
        window_days: int = 35,
        initial_days: int = 7,
        tz: tzinfo | None = None,
    ) -> None:
        self.sources = sources if sources is not None else LogSource.standard()
        self.window_days = window_days
        self.initial_days = initial_days
        self.tz = tz or _local_tz()

    def scan(self, ledger: UsageLedger, *, now: datetime | None = None) -> None:
        now = _ensure_aware(now or datetime.now(self.tz))
        if ledger.since is None:
            # since 이전 버전 ledger — 이미 windowDays를 커버했다고 본다.
            ledger.since = (
                _ensure_aware(ledger.scanned_at) - timedelta(days=self.window_days)
                if ledger.scanned_at is not None
                else now - timedelta(days=self.initial_days)
            )
        cutoff_dt = max(_ensure_aware(ledger.since), now - timedelta(days=self.window_days))
        cutoff_ts = cutoff_dt.timestamp()
        seen_set = ledger.seen_set()
        live: set[str] = set()
        for src in self.sources:
            for root in src.roots:
                if not os.path.isdir(root):
                    continue
                for dirpath, dirnames, filenames in os.walk(root):
                    # .skipsHiddenFiles 대응 — 숨김 디렉터리·파일은 건너뛴다.
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    for name in filenames:
                        if name.startswith(".") or not name.endswith(src.file_suffix):
                            continue
                        path = os.path.join(dirpath, name)
                        try:
                            st = os.stat(path)
                        except OSError:
                            continue
                        if not os.path.isfile(path) or st.st_mtime < cutoff_ts:
                            continue
                        live.add(path)
                        size, mtime = st.st_size, st.st_mtime
                        ino = getattr(st, "st_ino", 0) or None
                        mark = ledger.files.get(path) or FileMark()
                        # inode가 바뀌면 같은 size/mtime이라도 내용이 다른 파일.
                        replaced = mark.ino is not None and ino is not None and mark.ino != ino
                        if mark.size == size and mark.mtime == mtime and not replaced:
                            # ino 없는 이전 ledger — 다음 교체를 잡도록 백필만 한다.
                            if mark.ino is None and ino is not None:
                                mark.ino = ino
                                ledger.files[path] = mark
                            continue
                        if size < mark.offset or replaced:
                            mark.offset = 0
                            mark.codex = None  # 교체·절단 — codex 상태 리셋

                        def keep(e: UsageEvent) -> None:
                            if _ensure_aware(e.date).timestamp() >= cutoff_ts:
                                ledger.add(e, tz=self.tz, seen_set=seen_set)

                        if src.whole_file:
                            self._read_whole(path, src, keep)
                            mark.offset = size
                        else:
                            state = (
                                CodexState.from_dict(mark.codex)
                                if mark.codex is not None
                                else CodexState()
                            )
                            mark.offset = self._read_lines(path, mark.offset, src, state, keep)
                            if src.format == "codex":
                                mark.codex = state.to_dict()
                        mark.size = size
                        mark.mtime = mtime
                        mark.ino = ino
                        ledger.files[path] = mark
        ledger.files = {p: m for p, m in ledger.files.items() if p in live}
        ledger.prune(keep_days=max(self.window_days, 60), now=now, tz=self.tz)
        ledger.scanned_at = now

    # -- 내부 ---------------------------------------------------------------

    @staticmethod
    def _emit(
        src: LogSource, obj: dict[str, Any], state: CodexState, emit: Callable[[UsageEvent], None]
    ) -> None:
        if src.format == "claude":
            e = parse_claude(obj)
        elif src.format == "codex":
            e = parse_codex(obj, state)
        elif src.format == "gemini":
            e = parse_gemini(obj)
        else:
            e = None
        if e is not None:
            emit(e)

    def _read_whole(self, path: str, src: LogSource, emit: Callable[[UsageEvent], None]) -> None:
        try:
            data = json.loads(Path(path).read_bytes())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(data, list):
            return
        task_id = Path(path).parent.name
        for e in parse_cline_task(data, src.id, task_id):
            emit(e)

    def _read_lines(
        self,
        path: str,
        start: int,
        src: LogSource,
        state: CodexState,
        emit: Callable[[UsageEvent], None],
    ) -> int:
        """offset 이후의 완결된 라인만 읽는다 — 반환값은 처리한 끝 offset."""
        needles = [n.encode("utf-8") for n in src.needles]
        offset = start
        carry = b""
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                while True:
                    chunk = fh.read(_CHUNK)
                    if not chunk:
                        break
                    carry += chunk
                    last_nl = carry.rfind(b"\n")
                    if last_nl < 0:
                        continue
                    complete = carry[: last_nl + 1]
                    for line in self._matching_lines(complete, needles):
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if not isinstance(obj, dict):
                            continue
                        self._emit(src, obj, state, emit)
                    offset += len(complete)
                    carry = carry[last_nl + 1 :]
        except OSError:
            return start
        return offset

    @staticmethod
    def _matching_lines(buf: bytes, needles: list[bytes]) -> list[bytes]:
        """바늘을 하나라도 포함하는 라인만 — needle이 없으면 전체 라인."""
        lines = buf.split(b"\n")
        if not needles:
            return [ln for ln in lines if ln]
        return [ln for ln in lines if ln and any(n in ln for n in needles)]


# ---------------------------------------------------------------------------
# 영속 상태 + 보고 (T018)
# ---------------------------------------------------------------------------

STATE_DIR = Path.home() / ".agentcenter" / "usage-hud"
LEDGER_FILE = STATE_DIR / "usage-ledger.json"
PRICES_FILE = STATE_DIR / "litellm-prices.json"
LOG_SOURCES = ("claude", "codex", "gemini", "cline", "roo")
REPORT_DAYS = 35
SCAN_MIN_INTERVAL = 600.0  # 10분

_last_scan: dict[str, float] = {}


def state_dir() -> Path:
    return Path(os.environ.get("AGENTCENTER_USAGE_HUD_DIR") or STATE_DIR)


def ledger_path() -> Path:
    return state_dir() / "usage-ledger.json"


def prices_path() -> Path:
    return state_dir() / "litellm-prices.json"


def load_ledger(path: Path | None = None) -> UsageLedger:
    path = path or ledger_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return UsageLedger()
    if not isinstance(data, dict):
        return UsageLedger()
    return UsageLedger.from_dict(data)


def save_ledger(ledger: UsageLedger, path: Path | None = None) -> None:
    path = path or ledger_path()
    core.atomic_write_json(path, ledger.to_dict())


def load_prices(path: Path | None = None, *, refresh: bool = True) -> PriceTable:
    """캐시된 LiteLLM 가격표 — 24h 이상 됐거나 비었으면 재fetch."""
    path = path or prices_path()
    table = PriceTable()
    fresh = False
    try:
        mtime = path.stat().st_mtime
        fresh = (datetime.now().timestamp() - mtime) < 86_400
        if fresh:
            table = PriceTable.from_json(path.read_bytes())
    except Exception:  # noqa: BLE001 — 캐시 깨짐/부재는 fetch로
        fresh = False
    if refresh and (not fresh or table.is_empty):
        fetched = PriceTable.fetch()
        if fetched is not None and not fetched.is_empty:
            table = fetched
            try:
                raw = PriceTable.last_raw or b""
                if raw:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
                    tmp.write_bytes(raw)
                    os.replace(tmp, path)
            except OSError:
                pass
    return table


def scan_if_due(
    *,
    min_interval: float = SCAN_MIN_INTERVAL,
    ledger: UsageLedger | None = None,
    path: Path | None = None,
    scanner: LogScanner | None = None,
    now: datetime | None = None,
) -> UsageLedger:
    """min_interval 이내 재스캔 생략 — ledger 로드→스캔→원자적 저장."""
    key = str(path or ledger_path())
    now_ts = (now or datetime.now()).timestamp()
    last = _last_scan.get(key, 0.0)
    if now_ts - last < min_interval and ledger is None:
        return load_ledger(path)
    _last_scan[key] = now_ts
    led = ledger if ledger is not None else load_ledger(path)
    (scanner or LogScanner()).scan(led, now=now)
    save_ledger(led, path)
    return led


def to_report_rows(
    ledger: UsageLedger,
    *,
    days: int = REPORT_DAYS,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> list[dict[str, Any]]:
    """token_daily[] 행 — 최근 `days`일의 day|source|model 합계."""
    tz = tz or _local_tz()
    now = now or datetime.now(tz)
    cutoff = DayKey.of(_ensure_aware(now) - timedelta(days=days - 1), tz)
    rows: list[dict[str, Any]] = []
    for day in sorted(ledger.days):
        if day < cutoff:
            continue
        for key, u in sorted(ledger.days[day].items()):
            source, _, model = key.partition("|")
            rows.append(
                {
                    "day": day,
                    "source": source,
                    "model": model or "unknown",
                    "input": u.input,
                    "output": u.output,
                    "cache_read": u.cache_read,
                    "cache_write": u.cache_write,
                    "logged_cost": u.logged_cost,
                }
            )
    return rows


def logs_snapshot(
    ledger: UsageLedger,
    prices: PriceTable | None = None,
    *,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    """extra_sources LogUsageSource용 — source별 today/week/month 요약."""
    tz = tz or _local_tz()
    prices = prices if prices is not None else PriceTable()
    out: dict[str, Any] = {"scanned_at": None, "today": {}, "week": {}, "month": {}}
    if ledger.scanned_at is not None:
        out["scanned_at"] = _ensure_aware(ledger.scanned_at).isoformat()
    for src in LOG_SOURCES:
        out["today"][src] = _summary_dict(
            ledger.summary(1, source=src, prices=prices, now=now, tz=tz)
        )
        out["week"][src] = _summary_dict(
            ledger.summary(7, source=src, prices=prices, now=now, tz=tz)
        )
        out["month"][src] = _summary_dict(
            ledger.summary(30, source=src, prices=prices, now=now, tz=tz)
        )
    return out


def _summary_dict(s: Summary) -> dict[str, Any]:
    return {"tokens": s.tokens, "cost": s.cost, "unpriced_tokens": s.unpriced_tokens}


def coverage_days(ledger: UsageLedger, *, now: datetime | None = None) -> float:
    """ledger.since 이후 경과 일수 — Efficiency days(7/30) 선택용."""
    if ledger.since is None:
        return 0.0
    now = now or datetime.now().astimezone()
    return max(0.0, (_ensure_aware(now) - _ensure_aware(ledger.since)).total_seconds() / 86_400)
