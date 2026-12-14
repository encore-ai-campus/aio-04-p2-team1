"""usage_hud DTO — phosphor-hud Model.swift/TokenUsage.swift/Alerts.swift/
Accounts.swift/DevStats.swift의 Python 포팅 (spec 011).

서버 측 표현이라 Swift의 enum 연관값(Measure/ProviderState)은 kind 문자열 +
필드 dataclass로 내린다. JSON 직렬화는 connector 보고 계약과 동일한
snake_case 키를 쓰고, datetime은 ISO8601 문자열로 변환한다.

이 모듈은 순수 데이터/계산만 담당한다 — I/O·DB 접근은 store_mixins.py와
서비스 계층이 담당한다.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .ordering import SparklineSeries


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _dt(value: Any) -> datetime | None:
    """ISO 문자열/datetime → aware datetime. 파싱 실패·None은 None.

    aware가 아닌 naive datetime은 UTC로 간주한다(connector 보고값은
    offset을 포함하지만 로컬 파싱 결과가 naive일 수 있다)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # epoch seconds/millis — Fmt.date 포팅
        n = float(value)
        if n <= 0:
            return None
        if n > 10_000_000_000:
            n /= 1000
        return datetime.fromtimestamp(n, UTC)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        epoch: float | None
        try:
            epoch = float(s)
        except ValueError:
            epoch = None
        if epoch is not None:
            return _dt(epoch)
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return None


def _j(value: Any, default: str = "{}") -> str:
    """dict/list → JSON 문자열. 이미 문자열이면 그대로."""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return default


def _loads(s: Any, default: Any) -> Any:
    if isinstance(s, (dict, list)):
        return s
    if not isinstance(s, str) or not s:
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


# ---- Fmt.amount/compact 포팅 (Model.swift) — 서버 응답의 amount_text용 ----


def _compact(v: float) -> str:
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
    if a == math.floor(a):
        return str(int(v))
    return f"{v:.1f}"


def format_amount(v: float, unit: str, *, bare: bool = False) -> str:
    """Fmt.amount 포팅 — "$4.20", "1.2K tokens" 등."""
    u = (unit or "").strip()
    if u.lower() in ("usd", "$"):
        if v >= 10_000:
            return "$" + _compact(v)
        if v >= 1000:
            return "$" + f"{v:,.0f}"
        return f"${v:.2f}"
    n = _compact(v)
    return n if (bare or not u) else f"{n} {u}"


# ---- Measure / UsageWindow (Model.swift) ----


@dataclass(frozen=True)
class Measure:
    """윈도우가 측정하는 것 — quota(한도 %)/balance(잔량)/meter(사용량, 한도 없음)."""

    kind: str = "quota"  # "quota" | "balance" | "meter"
    left: float | None = None
    total: float | None = None
    unit: str = ""
    used: float | None = None  # meter 전용 — 기간 사용량(한도 없음)

    @classmethod
    def quota_measure(cls) -> Measure:
        return cls(kind="quota")

    @classmethod
    def balance(cls, left: float, total: float | None, unit: str) -> Measure:
        return cls(kind="balance", left=left, total=total, unit=unit)

    @classmethod
    def meter(cls, used: float, unit: str) -> Measure:
        return cls(kind="meter", used=used, unit=unit)

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "balance":
            return {"kind": "balance", "left": self.left, "total": self.total, "unit": self.unit}
        if self.kind == "meter":
            return {"kind": "meter", "used": self.used, "unit": self.unit}
        return {"kind": "quota"}

    @classmethod
    def from_dict(cls, d: Any) -> Measure:
        if not isinstance(d, dict):
            return cls()
        kind = str(d.get("kind") or "quota")
        if kind == "balance":
            return cls(
                kind="balance",
                left=_num(d.get("left")),
                total=_num(d.get("total")),
                unit=str(d.get("unit") or ""),
            )
        if kind == "meter":
            return cls(kind="meter", used=_num(d.get("used")), unit=str(d.get("unit") or ""))
        return cls(kind="quota")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


@dataclass
class UsageWindow:
    """쿼터 윈도우 하나 — "5H"/"7D"/잔액/미터."""

    label: str
    used_percent: float = 0.0
    resets_at: datetime | None = None
    window_seconds: float | None = None
    forecast: Forecast | None = None
    active_session: bool = True
    measure: Measure = field(default_factory=Measure.quota_measure)
    detail: str | None = None
    tags: list[str] = field(default_factory=list)
    sparkline: list[float] = field(default_factory=list)

    @property
    def remaining_percent(self) -> float:
        return max(0.0, 100.0 - self.used_percent)

    @property
    def gauged(self) -> bool:
        """바·알림·예측 대상인 한도가 있는 윈도우인가."""
        if self.measure.kind == "quota":
            return True
        if self.measure.kind == "balance":
            return (self.measure.total or 0) > 0
        return False

    @property
    def is_weekly(self) -> bool:
        return SparklineSeries.is_weekly(self.label, self.window_seconds)

    @property
    def amount_text(self) -> str | None:
        m = self.measure
        if m.kind == "quota":
            return None
        if m.kind == "balance":
            left = m.left or 0.0
            if m.total is not None and m.total > 0:
                return (
                    f"{format_amount(left, m.unit, bare=True)} of "
                    f"{format_amount(m.total, m.unit)} left"
                )
            return f"{format_amount(left, m.unit)} left"
        return format_amount(m.used or 0.0, m.unit)

    @classmethod
    def balance(
        cls,
        label: str,
        left: float,
        total: float | None,
        unit: str,
        *,
        resets_at: datetime | None = None,
        window_seconds: float | None = None,
    ) -> UsageWindow:
        if total is not None and total > 0:
            used = min(100.0, max(0.0, (total - left) / total * 100))
        else:
            used = 0.0
        return cls(
            label=label,
            used_percent=used,
            resets_at=resets_at,
            window_seconds=window_seconds,
            measure=Measure.balance(left, total, unit),
        )

    @classmethod
    def meter(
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
            measure=Measure(kind="meter", used=used, unit=unit),
        )

    def pace_percent(self, now: datetime | None = None) -> float | None:
        """윈도우를 균등 배분했을 때의 기대 사용량(0-100)."""
        if self.resets_at is None or not self.window_seconds or self.window_seconds <= 0:
            return None
        now = now or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        if self.resets_at.tzinfo is None:
            resets_at = self.resets_at.replace(tzinfo=UTC)
        else:
            resets_at = self.resets_at
        remaining = (resets_at - now).total_seconds()
        elapsed = self.window_seconds - remaining
        return min(max(elapsed / self.window_seconds * 100, 0.0), 100.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "used_percent": self.used_percent,
            "resets_at": _iso(self.resets_at),
            "window_seconds": self.window_seconds,
            "active_session": self.active_session,
            "measure": self.measure.to_dict(),
            "detail": self.detail,
            "tags": list(self.tags),
            "sparkline": list(self.sparkline),
        }

    @classmethod
    def from_dict(cls, d: Any) -> UsageWindow | None:
        if not isinstance(d, dict):
            return None
        label = str(d.get("label") or "")
        if not label:
            return None
        forecast = d.get("forecast")
        return cls(
            label=label,
            used_percent=float(d.get("used_percent") or 0.0),
            resets_at=_dt(d.get("resets_at")),
            window_seconds=_num(d.get("window_seconds")),
            forecast=Forecast.from_dict(forecast) if isinstance(forecast, dict) else None,
            active_session=bool(d.get("active_session", True)),
            measure=Measure.from_dict(d.get("measure")),
            detail=d.get("detail") if isinstance(d.get("detail"), str) else None,
            tags=[str(t) for t in d.get("tags") or []],
            sparkline=[float(v) for v in d.get("sparkline") or []],
        )


# ---- Forecast (Forecast.swift) ----


@dataclass(frozen=True)
class ForecastSample:
    """예측 피팅용 샘플 — t는 epoch 초, u는 used %, r은 resets_at epoch."""

    t: float
    u: float
    r: float | None = None


@dataclass(frozen=True)
class Forecast:
    """윈도우별 burn-rate 예측 — 항상 생성돼 상태 문구를 표시할 수 있다."""

    kind: str  # rate | steady | measuring | limitReached | noSession
    hits_limit_at: datetime | None = None
    rate_per_hour: float = 0.0
    before_reset: bool = False
    at_reset: float | None = None
    resets_at: datetime | None = None

    @property
    def warns_before_reset(self) -> bool:
        """실제 피팅된 rate가 리셋 전에 100%에 도달 — warn 색상·전투로그 근거."""
        return self.kind == "rate" and self.before_reset and self.hits_limit_at is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "hits_limit_at": _iso(self.hits_limit_at),
            "rate_per_hour": self.rate_per_hour,
            "before_reset": self.before_reset,
            "at_reset": self.at_reset,
            "resets_at": _iso(self.resets_at),
        }

    @classmethod
    def from_dict(cls, d: Any) -> Forecast | None:
        if not isinstance(d, dict):
            return None
        return cls(
            kind=str(d.get("kind") or "measuring"),
            hits_limit_at=_dt(d.get("hits_limit_at")),
            rate_per_hour=float(d.get("rate_per_hour") or 0.0),
            before_reset=bool(d.get("before_reset", False)),
            at_reset=_num(d.get("at_reset")),
            resets_at=_dt(d.get("resets_at")),
        )


# ---- ProviderInfo / ProviderState / ProviderSnapshot (Model.swift) ----


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    name: str = ""
    monogram: str = ""
    color_hex: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "monogram": self.monogram,
            "color_hex": self.color_hex,
        }

    @classmethod
    def from_dict(cls, d: Any) -> ProviderInfo | None:
        if not isinstance(d, dict):
            return None
        pid = str(d.get("id") or "")
        if not pid:
            return None
        return cls(
            id=pid,
            name=str(d.get("name") or ""),
            monogram=str(d.get("monogram") or ""),
            color_hex=str(d.get("color_hex") or ""),
        )


@dataclass
class ProviderState:
    """프로바이더 상태 — kind: loading/ok/idle/unavailable/error."""

    kind: str = "loading"
    message: str = ""
    plan: str | None = None
    windows: list[UsageWindow] = field(default_factory=list)

    @classmethod
    def loading(cls) -> ProviderState:
        return cls(kind="loading")

    @classmethod
    def ok(cls, windows: list[UsageWindow], plan: str | None = None) -> ProviderState:
        return cls(kind="ok", windows=list(windows), plan=plan)

    @classmethod
    def idle(cls, message: str, plan: str | None = None) -> ProviderState:
        return cls(kind="idle", message=message, plan=plan)

    @classmethod
    def unavailable(cls, message: str) -> ProviderState:
        return cls(kind="unavailable", message=message)

    @classmethod
    def error(cls, message: str) -> ProviderState:
        return cls(kind="error", message=message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "plan": self.plan,
            "windows": [w.to_dict() for w in self.windows],
        }

    @classmethod
    def from_dict(cls, d: Any) -> ProviderState:
        if not isinstance(d, dict):
            return cls()
        windows = [w for w in (UsageWindow.from_dict(x) for x in d.get("windows") or []) if w]
        return cls(
            kind=str(d.get("kind") or "loading"),
            message=str(d.get("message") or ""),
            plan=d.get("plan") if isinstance(d.get("plan"), str) else None,
            windows=windows,
        )


@dataclass
class ProviderSnapshot:
    """프로바이더 1행의 최신 스냅샷."""

    info: ProviderInfo
    state: ProviderState = field(default_factory=ProviderState.loading)
    updated_at: datetime | None = None
    plan_override: str | None = None
    stale_note: str | None = None

    @property
    def windows(self) -> list[UsageWindow]:
        if self.state.kind == "ok":
            return self.state.windows
        return []

    @property
    def plan(self) -> str | None:
        if self.plan_override:
            return self.plan_override
        return self.state.plan

    @property
    def needs_sign_in(self) -> bool:
        if self.state.kind == "unavailable":
            return True
        if self.state.kind == "error":
            m = self.state.message
            return "expired" in m or m in ("HTTP 401", "HTTP 403")
        return False

    @property
    def is_available(self) -> bool:
        return self.state.kind != "unavailable"

    @property
    def gauges(self) -> list[UsageWindow]:
        return [w for w in self.windows if w.gauged]

    @property
    def is_connected(self) -> bool:
        return self.state.kind in ("ok", "idle")

    @property
    def max_used(self) -> float:
        return max((w.used_percent for w in self.gauges), default=0.0)


# ---- TokenUsage / UsageInfo (TokenUsage.swift + usage_token_daily 행) ----


@dataclass
class TokenUsage:
    """도구 간 정규화된 토큰 수 — input은 cached를 포함하지 않는다."""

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
            cost = (self.logged_cost or 0) + (other.logged_cost or 0)
        return TokenUsage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            logged_cost=cost,
        )


@dataclass(frozen=True)
class UsageInfo:
    """usage_token_daily 한 행 — (org,connector,day,source,model) 집계."""

    day: str
    source: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    logged_cost: str | None = None

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


# ---- Alerts (Alerts.swift) ----


@dataclass
class AlertSettings:
    """알림 설정 — alerts.json 포팅. 빠진 키는 기본값 유지."""

    warn_enabled: bool = True
    warn_at: float = 70.0
    critical_enabled: bool = True
    critical_at: float = 90.0
    reset_enabled: bool = True
    reset_from: float = 50.0
    bill_enabled: bool = True
    bill_days_before: int = 1
    credit_enabled: bool = True
    credit_days_before: int = 3

    @classmethod
    def from_dict(cls, d: Any) -> AlertSettings:
        """누락 키는 기본값 — 손으로 쓴/구버전 JSON도 로드된다."""
        s = cls()
        if not isinstance(d, dict):
            return s

        def b(key: str, attr: str) -> None:
            v = d.get(key)
            if isinstance(v, bool):
                setattr(s, attr, v)

        def f(key: str, attr: str) -> None:
            v = d.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(s, attr, float(v))

        def i(key: str, attr: str) -> None:
            v = d.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(s, attr, int(v))

        b("warnEnabled", "warn_enabled")
        f("warnAt", "warn_at")
        b("criticalEnabled", "critical_enabled")
        f("criticalAt", "critical_at")
        b("resetEnabled", "reset_enabled")
        f("resetFrom", "reset_from")
        b("billEnabled", "bill_enabled")
        i("billDaysBefore", "bill_days_before")
        b("creditEnabled", "credit_enabled")
        i("creditDaysBefore", "credit_days_before")
        return s

    def to_dict(self) -> dict[str, Any]:
        return {
            "warnEnabled": self.warn_enabled,
            "warnAt": self.warn_at,
            "criticalEnabled": self.critical_enabled,
            "criticalAt": self.critical_at,
            "resetEnabled": self.reset_enabled,
            "resetFrom": self.reset_from,
            "billEnabled": self.bill_enabled,
            "billDaysBefore": self.bill_days_before,
            "creditEnabled": self.credit_enabled,
            "creditDaysBefore": self.credit_days_before,
        }


@dataclass
class QuotaReading:
    """AlertEngine 평가 입력 — provider.window 단위의 최신 읽기."""

    provider: str
    provider_name: str
    window: str
    used: float
    resets_at: datetime | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}.{self.window}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "providerName": self.provider_name,
            "window": self.window,
            "used": self.used,
            "resetsAt": _iso(self.resets_at),
        }

    @classmethod
    def from_dict(cls, d: Any) -> QuotaReading | None:
        if not isinstance(d, dict):
            return None
        provider = str(d.get("provider") or "")
        window = str(d.get("window") or "")
        if not provider or not window:
            return None
        return cls(
            provider=provider,
            provider_name=str(d.get("providerName") or d.get("provider_name") or ""),
            window=window,
            used=float(d.get("used") or 0.0),
            resets_at=_dt(d.get("resetsAt") or d.get("resets_at")),
        )


@dataclass
class BillingCredit:
    """서비스가 보고한 리셋/리필 크레딧 1개."""

    title: str
    amount: str | None = None
    expires: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "amount": self.amount, "expires": _iso(self.expires)}

    @classmethod
    def from_dict(cls, d: Any) -> BillingCredit | None:
        if not isinstance(d, dict):
            return None
        title = str(d.get("title") or "")
        if not title:
            return None
        return cls(
            title=title,
            amount=d.get("amount") if isinstance(d.get("amount"), str) else None,
            expires=_dt(d.get("expires")),
        )


@dataclass
class BillingReading:
    """청구일/크레딧 알림 평가 입력."""

    provider: str
    provider_name: str
    next_bill: datetime | None = None
    price: str | None = None
    credits: list[BillingCredit] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "providerName": self.provider_name,
            "nextBill": _iso(self.next_bill),
            "price": self.price,
            "credits": [c.to_dict() for c in self.credits],
        }


@dataclass
class UsageAlert:
    """발화된 알림 1건."""

    kind: str  # warning | critical | reset | bill | creditExpiry
    key: str
    title: str
    body: str = ""
    fired_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "title": self.title,
            "body": self.body,
            "firedAt": _iso(self.fired_at),
        }


@dataclass
class AlertMemory:
    """AlertEngine 메모리 — sent[key]=발화시각, last[key]=직전 QuotaReading."""

    sent: dict[str, datetime] = field(default_factory=dict)
    last: dict[str, QuotaReading] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sent": {k: _iso(v) for k, v in self.sent.items()},
            "last": {k: v.to_dict() for k, v in self.last.items()},
        }

    @classmethod
    def from_dict(cls, d: Any) -> AlertMemory:
        m = cls()
        if not isinstance(d, dict):
            return m
        sent = d.get("sent")
        if isinstance(sent, dict):
            for k, v in sent.items():
                dt = _dt(v)
                if dt is not None:
                    m.sent[str(k)] = dt
        last = d.get("last")
        if isinstance(last, dict):
            for k, v in last.items():
                q = QuotaReading.from_dict(v)
                if q is not None:
                    m.last[str(k)] = q
        return m


# ---- Accounts (Accounts.swift) ----


@dataclass
class CreditInfo:
    """구독 크레딧 1개 — 리셋/리필/추가 사용량."""

    title: str
    amount: str | None = None
    expires: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "amount": self.amount, "expires": _iso(self.expires)}

    @classmethod
    def from_dict(cls, d: Any) -> CreditInfo | None:
        if not isinstance(d, dict):
            return None
        title = str(d.get("title") or "")
        if not title:
            return None
        return cls(
            title=title,
            amount=d.get("amount") if isinstance(d.get("amount"), str) else None,
            expires=_dt(d.get("expires")),
        )


@dataclass
class AccountInfo:
    """프로바이더 구독 정보 — 값은 서비스 자체에서 읽은 것만."""

    source: str
    plan: str | None = None
    plan_note: str | None = None
    monthly_price: float | None = None
    currency: str = "USD"
    price_note: str | None = None
    next_bill: datetime | None = None
    bill_note: str | None = None
    credits: list[CreditInfo] = field(default_factory=list)
    credits_note: str | None = None
    from_screen: set[str] = field(default_factory=set)
    plan_overridden: bool = False
    screen_source: str | None = None
    screen_checked_at: datetime | None = None
    stale_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "planNote": self.plan_note,
            "monthlyPrice": self.monthly_price,
            "currency": self.currency,
            "priceNote": self.price_note,
            "nextBill": _iso(self.next_bill),
            "billNote": self.bill_note,
            "credits": [c.to_dict() for c in self.credits],
            "creditsNote": self.credits_note,
            "source": self.source,
            "fromScreen": sorted(self.from_screen),
            "planOverridden": self.plan_overridden,
            "screenSource": self.screen_source,
            "screenCheckedAt": _iso(self.screen_checked_at),
            "staleReasons": list(self.stale_reasons),
        }

    @classmethod
    def from_dict(cls, d: Any) -> AccountInfo | None:
        if not isinstance(d, dict):
            return None
        source = str(d.get("source") or "")
        credits = [c for c in (CreditInfo.from_dict(x) for x in d.get("credits") or []) if c]
        from_screen = d.get("fromScreen") or d.get("from_screen") or []
        stale = d.get("staleReasons") or d.get("stale_reasons") or []
        return cls(
            source=source,
            plan=d.get("plan") if isinstance(d.get("plan"), str) else None,
            plan_note=d.get("planNote") if isinstance(d.get("planNote"), str) else None,
            monthly_price=_num(d.get("monthlyPrice")),
            currency=str(d.get("currency") or "USD"),
            price_note=d.get("priceNote") if isinstance(d.get("priceNote"), str) else None,
            next_bill=_dt(d.get("nextBill")),
            bill_note=d.get("billNote") if isinstance(d.get("billNote"), str) else None,
            credits=credits,
            credits_note=d.get("creditsNote") if isinstance(d.get("creditsNote"), str) else None,
            from_screen={str(x) for x in from_screen} if isinstance(from_screen, list) else set(),
            plan_overridden=bool(d.get("planOverridden", False)),
            screen_source=d.get("screenSource") if isinstance(d.get("screenSource"), str) else None,
            screen_checked_at=_dt(d.get("screenCheckedAt")),
            stale_reasons=[str(x) for x in stale] if isinstance(stale, list) else [],
        )


# ---- DevStats (DevStats.swift) ----


@dataclass
class DevCounts:
    """GitHub 검색+로컬 git 활동 집계."""

    login: str
    merged_today: int = 0
    merged_7: int = 0
    merged_30: int = 0
    opened_today: int = 0
    opened_7: int = 0
    opened_30: int = 0
    commits_today: int = 0
    commits_7: int = 0
    commits_30: int = 0
    merged_weeks: list[int] = field(default_factory=list)
    commit_weeks: list[int] = field(default_factory=list)
    local_commits_7: int | None = None
    local_commits_30: int | None = None
    local_repos: int | None = None
    fetched_at: datetime | None = None

    @property
    def prs_per_week(self) -> float:
        return self.merged_30 / (30.0 / 7.0)

    @property
    def commits_per_week(self) -> float:
        return self.commits_30 / (30.0 / 7.0)

    @staticmethod
    def trend(weeks: list[int]) -> tuple[int, float, float | None] | None:
        """이번 주 vs 이전 3주 평균 — (current, previousAverage, change)."""
        if not weeks or len(weeks) < 2:
            return None
        cur = weeks[0]
        prev = weeks[1:]
        avg = sum(prev) / len(prev)
        change = (cur - avg) / avg if avg > 0 else None
        return (cur, avg, change)

    def to_dict(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "mergedToday": self.merged_today,
            "merged7": self.merged_7,
            "merged30": self.merged_30,
            "openedToday": self.opened_today,
            "opened7": self.opened_7,
            "opened30": self.opened_30,
            "commitsToday": self.commits_today,
            "commits7": self.commits_7,
            "commits30": self.commits_30,
            "mergedWeeks": list(self.merged_weeks),
            "commitWeeks": list(self.commit_weeks),
            "localCommits7": self.local_commits_7,
            "localCommits30": self.local_commits_30,
            "localRepos": self.local_repos,
            "fetchedAt": _iso(self.fetched_at),
        }

    @classmethod
    def from_dict(cls, d: Any) -> DevCounts | None:
        if not isinstance(d, dict):
            return None
        login = str(d.get("login") or "")
        if not login:
            return None

        def i(key: str) -> int:
            v = d.get(key)
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0

        def in_(key: str) -> int | None:
            v = d.get(key)
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        weeks = d.get("mergedWeeks") or d.get("merged_weeks") or []
        cweeks = d.get("commitWeeks") or d.get("commit_weeks") or []
        return cls(
            login=login,
            merged_today=i("mergedToday"),
            merged_7=i("merged7"),
            merged_30=i("merged30"),
            opened_today=i("openedToday"),
            opened_7=i("opened7"),
            opened_30=i("opened30"),
            commits_today=i("commitsToday"),
            commits_7=i("commits7"),
            commits_30=i("commits30"),
            merged_weeks=[int(x) for x in weeks] if isinstance(weeks, list) else [],
            commit_weeks=[int(x) for x in cweeks] if isinstance(cweeks, list) else [],
            local_commits_7=in_("localCommits7"),
            local_commits_30=in_("localCommits30"),
            local_repos=in_("localRepos"),
            fetched_at=_dt(d.get("fetchedAt")),
        )
