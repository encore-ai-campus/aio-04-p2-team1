"""스냅샷 데이터 모델 — phosphor Model.swift + PhosphorCore/TokenUsage.swift 포팅.

서버 계약(contracts/usage-hud-api.md)의 ``snapshots`` 섹션 직렬화 형태를
만드는 데 필요한 필드만 유지한다 — forecast·sparkline·UI 전용 필드는
서버가 계산하므로 여기서는 자리만 둔다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from connector.phosphor.catalog import PROVIDER_CATALOG

# ---------------------------------------------------------------------------
# Fmt 포팅 — Model.swift의 Fmt/num 확장
# ---------------------------------------------------------------------------


def num(value: Any) -> float | None:
    """Swift num(_:) — NSNumber/String을 Double로. bool은 제외."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _parse_iso(s: str) -> datetime | None:
    """ISO8601 파싱 — fractional seconds·microseconds·오프셋 변형 허용."""
    from datetime import datetime as _dt

    text = s.strip()
    if not text:
        return None
    # "Z" → "+00:00"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # 마이크로초 이상 소수부는 Python이 6자리까지 파싱 — 더 길면 자른다
    import re

    m = re.search(r"\.\d{7,}(?=[+-]|$)", text)
    if m:
        text = text[: m.start()] + "." + m.group(0)[1:7] + text[m.end() :]
    try:
        dt = _dt.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def date_value(value: Any) -> datetime | None:
    """Swift Fmt.date(_:) — epoch 초/밀리초 또는 ISO 문자열 → aware datetime."""
    if isinstance(value, str):
        n = num(value)
        if n is not None:
            return _epoch(n)
        return _parse_iso(value)
    n = num(value)
    if n is None or n <= 0:
        return None
    return _epoch(n)


def _epoch(n: float) -> datetime:
    # 10^10 초 ≈ 2286년 — 그 이상은 밀리초로 간주
    return datetime.fromtimestamp(n / 1000 if n > 10_000_000_000 else n, UTC)


def window_label(seconds: float | None) -> str:
    """Swift Fmt.windowLabel — 윈도우 길이(초) → "5H"/"7D"/"1D"/"Nd" 등."""
    if seconds is None or seconds <= 0:
        return "LIM"
    s = seconds
    if abs(s - 18000) < 60:
        return "5H"
    if abs(s - 604800) < 600:
        return "7D"
    if abs(s - 86400) < 600:
        return "1D"
    if s >= 86400:
        return f"{round(s / 86400)}D"
    if s >= 3600:
        return f"{round(s / 3600)}H"
    return f"{round(s / 60)}M"


def fmt_compact(v: float) -> str:
    """Swift Fmt.compact — 1234→"1.2K", 4.2→"4.2"."""
    a = abs(v)

    def f(x: float, suffix: str) -> str:
        t = f"{x:.0f}" if x >= 100 else f"{x:.1f}"
        if t.endswith(".0"):
            t = t[:-2]
        return t + suffix

    if a >= 1e9:
        return f(v / 1e9, "B")
    if a >= 1e6:
        return f(v / 1e6, "M")
    if a >= 1e4:
        return f(v / 1e3, "K")
    if a == round(a):
        return str(int(v))
    return f"{v:.1f}"


def fmt_amount(v: float, unit: str, *, bare: bool = False) -> str:
    """Swift Fmt.amount — "$4.20"/"1.2M tokens" 형태."""
    u = unit.strip()
    if u.lower() in ("usd", "$"):
        if v >= 10_000:
            return "$" + fmt_compact(v)
        if v >= 1000:
            return "$" + f"{v:,.0f}"
        return f"${v:.2f}"
    n = fmt_compact(v)
    return n if bare or not u else f"{n} {u}"


def expand_tilde(path: str) -> str:
    """Swift (p as NSString).expandingTildeInPath — ~ 만 홈으로."""
    import os

    return os.path.expanduser(path)


def read_json_file(path: Any) -> dict[str, Any] | None:
    """JSON 파일을 dict로 — 없거나 깨지면 None."""
    import json
    from pathlib import Path

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Measure / UsageWindow — Model.swift
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Measure:
    """윈도우가 재는 것 — quota(한도 대비 %), balance(남은 양), meter(사용량만)."""

    kind: str  # "quota" | "balance" | "meter"
    left: float | None = None
    total: float | None = None
    unit: str = ""
    used: float | None = None

    @staticmethod
    def quota() -> Measure:
        return Measure("quota")

    @staticmethod
    def balance(left: float, total: float | None, unit: str) -> Measure:
        return Measure("balance", left=left, total=total, unit=unit)

    @staticmethod
    def meter(used: float, unit: str) -> Measure:
        return Measure("meter", used=used, unit=unit)


@dataclass
class UsageWindow:
    """사용량 윈도우 1개 — "5H", "7D", 잔액, 7일 토큰 등."""

    label: str
    used_percent: float = 0.0
    resets_at: datetime | None = None
    window_seconds: float | None = None
    forecast: Any | None = None  # 서버가 계산 — connector는 자리만 유지
    active_session: bool = True
    measure: Measure = field(default_factory=Measure.quota)
    detail: str | None = None
    tags: list[str] = field(default_factory=list)
    sparkline: list[float] = field(default_factory=list)

    @property
    def remaining_percent(self) -> float:
        return max(0.0, 100.0 - self.used_percent)

    @property
    def gauged(self) -> bool:
        """바를 그릴 한도가 있는가 — quota이거나 total을 아는 balance."""
        if self.measure.kind == "quota":
            return True
        if self.measure.kind == "balance":
            return (self.measure.total or 0) > 0
        return False

    @property
    def is_weekly(self) -> bool:
        """SparklineSeries.isWeekly 포팅."""
        u = self.label.upper()
        if "7D" in u or "WEEK" in u or "주간" in u or "WEEKLY" in u:
            return True
        w = self.window_seconds
        return w is not None and 6 * 86400 <= w <= 8 * 86400

    @property
    def amount_text(self) -> str | None:
        """"1.2M of 5M credits left"/"$4.20 left"/"820K tokens" — quota면 None."""
        m = self.measure
        if m.kind == "balance":
            left = m.left or 0.0
            total = m.total
            unit = m.unit or ""
            if total is not None and total > 0:
                return (
                    f"{fmt_amount(left, unit, bare=True)} of "
                    f"{fmt_amount(total, unit)} left"
                )
            return f"{fmt_amount(left, unit)} left"
        if m.kind == "meter":
            return fmt_amount(m.used or 0.0, m.unit or "")
        return None

    @classmethod
    def balance_window(
        cls,
        label: str,
        left: float,
        total: float | None,
        unit: str,
        *,
        resets_at: datetime | None = None,
        window_seconds: float | None = None,
    ) -> UsageWindow:
        used = 0.0
        if total is not None and total > 0:
            used = min(100.0, max(0.0, (total - left) / total * 100))
        return cls(
            label=label,
            used_percent=used,
            resets_at=resets_at,
            window_seconds=window_seconds,
            measure=Measure.balance(left, total, unit),
        )

    @classmethod
    def meter_window(
        cls,
        label: str,
        used: float,
        unit: str,
        *,
        resets_at: datetime | None = None,
        window_seconds: float | None = None,
    ) -> UsageWindow:
        return cls(
            label=label,
            used_percent=0.0,
            resets_at=resets_at,
            window_seconds=window_seconds,
            measure=Measure.meter(used, unit),
        )

    @property
    def pace_percent(self) -> float | None:
        """균등 사용 가정 시 "지금쯤" 위치(0~100) — Swift pacePercent."""
        if self.resets_at is None or self.window_seconds is None or self.window_seconds <= 0:
            return None
        now = datetime.now(UTC)
        reset = self.resets_at
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=UTC)
        elapsed = self.window_seconds - (reset - now).total_seconds()
        return min(max(elapsed / self.window_seconds * 100, 0.0), 100.0)

    def to_dict(self) -> dict[str, Any]:
        """계약 snapshots[].windows[] 행."""
        m = self.measure
        out: dict[str, Any] = {
            "label": self.label,
            "kind": m.kind,
            "used_percent": round(self.used_percent, 4),
            "resets_at": self.resets_at.isoformat() if self.resets_at else None,
            "window_seconds": self.window_seconds,
            "active_session": self.active_session,
            "detail": self.detail,
            "tags": list(self.tags),
        }
        if m.kind == "balance":
            out["left"] = m.left
            out["total"] = m.total
            out["unit"] = m.unit
        elif m.kind == "meter":
            out["used"] = m.used
            out["unit"] = m.unit
        return out


# ---------------------------------------------------------------------------
# ProviderInfo — Model.swift 카탈로그 + lookup
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    name: str
    monogram: str
    color_hex: str
    category: str = ""

    @staticmethod
    def catalog() -> dict[str, ProviderInfo]:
        """내장 카탈로그 — Model.swift 목록 + ProviderCatalog.all 병합."""
        listing = [
            ("claude", "Claude Code", "C", "#D97757"),
            ("codex", "Codex", "Cx", "#10A37F"),
            ("gemini", "Gemini CLI", "G", "#4796E3"),
            ("cursor", "Cursor", "Cu", "#9CA3AF"),
            ("copilot", "Copilot", "Co", "#8B5CF6"),
            ("grok", "Grok CLI", "X", "#E5E7EB"),
            ("grokbot", "Grok Bot", "GB", "#7DD3FC"),
            ("perplexity", "Perplexity", "P", "#20B8CD"),
            ("muse", "Muse Code", "M", "#0866FF"),
            ("kimi", "Kimi", "K", "#6366F1"),
            ("z.ai", "z.ai", "Z", "#3B82F6"),
            ("openrouter", "OpenRouter", "OR", "#94A3B8"),
            ("minimax", "MiniMax", "Mm", "#F43F5E"),
            ("deepseek", "DeepSeek", "D", "#4D6BFE"),
            ("mistral", "Mistral", "Mi", "#FA520F"),
            ("warp", "Warp", "W", "#01A4FF"),
            ("antigravity", "Antigravity", "A", "#34A853"),
            ("factory", "Droid", "Dr", "#F97316"),
            ("amp", "Amp", "Am", "#EF4444"),
        ]
        merged: dict[str, ProviderInfo] = {}
        for pid, name, mono, color in listing:
            merged[pid] = ProviderInfo(id=pid, name=name, monogram=mono, color_hex=color)
        for s in PROVIDER_CATALOG:
            # 목록에 이미 있는 id는 위 항목이 우선(Swift uniquingKeysWith: first)
            merged.setdefault(
                s.id,
                ProviderInfo(
                    id=s.id, name=s.name, monogram=s.monogram,
                    color_hex=s.color_hex, category=str(s.category),
                ),
            )
        return merged

    _CATALOG: dict[str, ProviderInfo] | None = None

    @classmethod
    def lookup(
        cls, provider_id: str, name: str | None = None, color_hex: str | None = None
    ) -> ProviderInfo:
        if cls._CATALOG is None:
            cls._CATALOG = cls.catalog()
        cat = cls._CATALOG
        # "codex@work": 알려진 프로바이더의 두 번째 계정(accounts.json)
        if "@" in provider_id:
            base_id, _, profile = provider_id.partition("@")
            base = cat.get(base_id.lower())
            if base is not None:
                return ProviderInfo(
                    id=provider_id,
                    name=name or f"{base.name} · {profile}",
                    monogram=base.monogram,
                    color_hex=color_hex or base.color_hex,
                )
        known = cat.get(provider_id.lower())
        if known is not None:
            return ProviderInfo(
                id=known.id,
                name=name or known.name,
                monogram=known.monogram,
                color_hex=color_hex or known.color_hex,
                category=known.category,
            )
        display = name or provider_id.capitalize()
        mono = display[:2]
        palette = ["#F59E0B", "#22D3EE", "#A3E635", "#F472B6", "#60A5FA", "#C084FC"]
        idx = sum(ord(c) for c in provider_id) % len(palette)
        return ProviderInfo(id=provider_id, name=display, monogram=mono,
                            color_hex=color_hex or palette[idx])


# ---------------------------------------------------------------------------
# ProviderError / ProviderSnapshot — Model.swift
# ---------------------------------------------------------------------------


class ProviderError(Exception):
    """소스 오류 — kind가 스냅샷 state로 매핑된다(Swift ProviderError.state)."""

    def __init__(self, kind: str, message: str = "") -> None:
        self.kind = kind  # not_configured | expired | idle | http | parse
        self.message = message or kind
        super().__init__(self.message)

    @classmethod
    def not_configured(cls, message: str) -> ProviderError:
        return cls("not_configured", message)

    @classmethod
    def expired(cls, message: str = "login expired") -> ProviderError:
        return cls("expired", message)

    @classmethod
    def idle(cls, message: str) -> ProviderError:
        return cls("idle", message)

    @classmethod
    def http(cls, code: int) -> ProviderError:
        return cls("http", f"HTTP {code}")

    @classmethod
    def parse(cls, message: str) -> ProviderError:
        return cls("parse", message)

    @property
    def description(self) -> str:
        if self.kind == "http":
            return self.message or "HTTP error"
        if self.kind == "parse":
            return f"parse: {self.message}"
        return self.message

    @property
    def state(self) -> tuple[str, str | None]:
        """(state, state_message) — Swift ProviderError.state 대응."""
        if self.kind == "not_configured":
            return ("unavailable", self.message)
        if self.kind == "idle":
            return ("idle", self.message)
        return ("error", self.description)


@dataclass
class ProviderSnapshot:
    """프로바이더 1개의 최신 상태 — 계약 snapshots[] 행의 원천."""

    info: ProviderInfo
    state: str = "loading"  # loading | ok | idle | unavailable | error
    state_message: str | None = None
    windows: list[UsageWindow] = field(default_factory=list)
    plan: str | None = None
    plan_override: str | None = None
    stale_note: str | None = None
    updated_at: datetime | None = None

    @property
    def effective_plan(self) -> str | None:
        if self.plan_override:
            return self.plan_override
        return self.plan

    @property
    def needs_sign_in(self) -> bool:
        if self.state == "unavailable":
            return True
        if self.state == "error" and self.state_message:
            m = self.state_message
            return "expired" in m or m in ("HTTP 401", "HTTP 403")
        return False

    @property
    def is_available(self) -> bool:
        return self.state != "unavailable"

    @property
    def gauges(self) -> list[UsageWindow]:
        return [w for w in self.windows if w.gauged]

    @property
    def is_connected(self) -> bool:
        return self.state in ("ok", "idle")

    @property
    def max_used(self) -> float:
        return max((w.used_percent for w in self.gauges), default=0.0)

    def to_dict(self) -> dict[str, Any]:
        """계약 snapshots[] 행 — instance/provider/state/windows 등."""
        return {
            "instance": self.info.id,
            "provider": self.info.id.split("@", 1)[0],
            "state": self.state,
            "state_message": self.state_message,
            "plan": self.effective_plan,
            "windows": [w.to_dict() for w in self.windows],
            "stale_note": self.stale_note,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


# ---------------------------------------------------------------------------
# TokenUsage / UsageEvent / DayKey — PhosphorCore/TokenUsage.swift
# ---------------------------------------------------------------------------


@dataclass
class TokenUsage:
    """정규화된 토큰 카운트 — input은 캐시 토큰을 포함하지 않는다."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    logged_cost: float | None = None  # 도구가 기록한 USD 비용 — 있으면 가격표보다 우선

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


@dataclass
class UsageEvent:
    """로그 1행에서 뽑은 사용 기록 — logscanner(T017)용."""

    source: str
    model: str
    date: datetime
    usage: TokenUsage
    dedupe_key: str | None = None


class DayKey:
    """"yyyy-MM-dd" 일 버킷 키 — 로컬 타임존 기본(Swift DayKey)."""

    @staticmethod
    def of(dt: datetime, tz: Any = None) -> str:
        if tz is not None:
            dt = dt.astimezone(tz)
        return dt.strftime("%Y-%m-%d")

    @staticmethod
    def date(key: str, tz: Any = None) -> datetime | None:
        parts = key.split("-")
        if len(parts) != 3:
            return None
        try:
            y, m, d = (int(p) for p in parts)
        except ValueError:
            return None
        try:
            dt = datetime(y, m, d, tzinfo=tz or UTC)
        except ValueError:
            return None
        return dt
