"""AlertEngine 포팅 (phosphor-hud Alerts.swift) — spec 011 US5.

AlertSettings/AlertMemory/QuotaReading/BillingReading/UsageAlert DTO는
models.py에 이미 있다. 여기서는 evaluate 규칙과 alerts.json 의미의
설정 인코딩만 담당한다.

- kind: warning/critical(critical 발화 시 warn 억제)/reset/bill/creditExpiry
- key에 리셋 버킷(시간 단위) 포함 → 리셋 주기마다 재발화
- reset 감지: prev.used ≥ resetFrom 이고 (리셋 시각 경과 || ≥40%p 급락&&used≤10)
- 메모리 sent는 40일 보존
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .models import (
    AccountInfo,
    AlertMemory,
    AlertSettings,
    BillingCredit,
    BillingReading,
    QuotaReading,
    UsageAlert,
)

# DB kind는 snake_case(data-model.md), UsageAlert.kind는 Swift camelCase.
_KIND_TO_DB = {"creditExpiry": "credit_expiry"}
_KIND_FROM_DB = {"credit_expiry": "creditExpiry"}


def db_kind(kind: str) -> str:
    return _KIND_TO_DB.get(kind, kind)


def api_kind(kind: str) -> str:
    return _KIND_FROM_DB.get(kind, kind)


def _bucket(dt: datetime | None) -> str:
    """리셋 버킷 — epoch hour 문자열 또는 "x"."""
    if dt is None:
        return "x"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return str(int(dt.timestamp() / 3600))


def _countdown(d: datetime, now: datetime) -> str:
    s = max(0, int((d - now).total_seconds()))
    days, rem = divmod(s, 86_400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if days > 0:
        return f"{days}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _day_key(d: datetime) -> str:
    """DayKey.of 포팅 — 서버는 UTC 기준 yyyy-MM-dd."""
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    else:
        d = d.astimezone(UTC)
    return d.strftime("%Y-%m-%d")


def _relative_day(d: datetime, now: datetime) -> str:
    """relativeDay 포팅 — UTC 날짜 차이 기준 today/tomorrow/in N days."""
    dd = _day_key(d)
    nd = _day_key(now)
    try:
        from datetime import date

        delta = (date.fromisoformat(dd) - date.fromisoformat(nd)).days
    except ValueError:
        delta = 0
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    return f"in {delta} days"


def evaluate(
    quotas: list[QuotaReading],
    bills: list[BillingReading],
    settings: AlertSettings,
    memory: AlertMemory,
    *,
    now: datetime | None = None,
) -> list[UsageAlert]:
    """AlertEngine.evaluate 포팅 — 발화된 알림 목록을 반환하고 memory를 갱신."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    out: list[UsageAlert] = []

    def fire(alert: UsageAlert) -> None:
        if alert.key in memory.sent:
            return
        memory.sent[alert.key] = now
        out.append(alert)

    for q in quotas:
        prev = memory.last.get(q.key)
        cycle = _bucket(q.resets_at)
        reset_in = f" Resets in {_countdown(q.resets_at, now)}." if q.resets_at is not None else ""
        if settings.critical_enabled and q.used >= settings.critical_at:
            fire(
                UsageAlert(
                    kind="critical",
                    key=f"crit.{q.key}.{cycle}",
                    title=f"{q.provider_name} {q.window} at {int(q.used)}%",
                    body=f"Critical (≥{int(settings.critical_at)}%).{reset_in}",
                )
            )
            # critical 발화 시 같은 사이클의 warn은 억제
            memory.sent.setdefault(f"warn.{q.key}.{cycle}", now)
        elif settings.warn_enabled and q.used >= settings.warn_at:
            fire(
                UsageAlert(
                    kind="warning",
                    key=f"warn.{q.key}.{cycle}",
                    title=f"{q.provider_name} {q.window} at {int(q.used)}%",
                    body=f"Passed {int(settings.warn_at)}%.{reset_in}",
                )
            )
        if (
            settings.reset_enabled
            and prev is not None
            and prev.used >= settings.reset_from
            and q.used < prev.used
        ):
            passed_reset = prev.resets_at is not None and now >= prev.resets_at
            big_drop = prev.used - q.used >= 40 and q.used <= 10
            if passed_reset or big_drop:
                fire(
                    UsageAlert(
                        kind="reset",
                        key=(f"reset.{q.key}.{_bucket(prev.resets_at)}.{int(prev.used)}"),
                        title=f"{q.provider_name} {q.window} reset",
                        body=f"Back to {int(q.used)}% used (was {int(prev.used)}%).",
                    )
                )
        memory.last[q.key] = q

    for b in bills:
        if settings.bill_enabled and b.next_bill is not None:
            left = (b.next_bill - now).total_seconds()
            if 0 < left <= settings.bill_days_before * 86_400:
                fire(
                    UsageAlert(
                        kind="bill",
                        key=f"bill.{b.provider}.{_day_key(b.next_bill)}",
                        title=f"{b.provider_name} bills {_relative_day(b.next_bill, now)}",
                        body=(f"Renews at {b.price}." if b.price else "Subscription renews."),
                    )
                )
        if not settings.credit_enabled:
            continue
        for c in b.credits:
            if c.expires is None:
                continue
            left = (c.expires - now).total_seconds()
            if 0 < left <= settings.credit_days_before * 86_400:
                fire(
                    UsageAlert(
                        kind="creditExpiry",
                        key=(f"credit.{b.provider}.{c.title}.{_day_key(c.expires)}"),
                        title=(
                            f"{b.provider_name}: {c.title}"
                            f"{(' ' + c.amount) if c.amount else ''}"
                            f" expires {_relative_day(c.expires, now)}"
                        ),
                        body=f"Use it before {_countdown(c.expires, now)} runs out.",
                    )
                )

    horizon = now.timestamp() - 40 * 86_400
    memory.sent = {k: v for k, v in memory.sent.items() if v.timestamp() >= horizon}
    return out


# ---- alerts.json 의미의 설정 코덱 (prefs alert_settings와 AlertEngine 사이) ----
#
# 저장 형태는 AlertSettings.to_dict()(Swift alerts.json camelCase).
# 웹 prefs는 snake_case 키(warn_at/bill_days/credit_days)를 쓰므로
# GET/PUT 경계에서 변환한다.

_SNAKE_TO_CAMEL = {
    "warn_enabled": "warnEnabled",
    "warn_at": "warnAt",
    "critical_enabled": "criticalEnabled",
    "critical_at": "criticalAt",
    "reset_enabled": "resetEnabled",
    "reset_from": "resetFrom",
    "bill_enabled": "billEnabled",
    "bill_days": "billDaysBefore",
    "bill_days_before": "billDaysBefore",
    "credit_enabled": "creditEnabled",
    "credit_days": "creditDaysBefore",
    "credit_days_before": "creditDaysBefore",
}

_CAMEL_TO_SNAKE = {
    "warnEnabled": "warn_enabled",
    "warnAt": "warn_at",
    "criticalEnabled": "critical_enabled",
    "criticalAt": "critical_at",
    "resetEnabled": "reset_enabled",
    "resetFrom": "reset_from",
    "billEnabled": "bill_enabled",
    "billDaysBefore": "bill_days",
    "creditEnabled": "credit_enabled",
    "creditDaysBefore": "credit_days",
}


def alert_settings_from_prefs(value: Any) -> AlertSettings:
    """prefs alert_settings dict → AlertSettings.

    snake_case(웹)·camelCase(alerts.json) 어느 키든 받는다."""
    if not isinstance(value, dict):
        return AlertSettings()
    camel: dict[str, Any] = {}
    for k, v in value.items():
        key = str(k)
        camel[_SNAKE_TO_CAMEL.get(key, key)] = v
    return AlertSettings.from_dict(camel)


def alert_settings_to_prefs(settings: AlertSettings) -> dict[str, Any]:
    """AlertSettings → 웹 prefs의 snake_case 표현."""
    raw = settings.to_dict()
    return {_CAMEL_TO_SNAKE.get(k, k): v for k, v in raw.items()}


# ---- 평가 입력 조립 ----


def quota_readings(
    snapshots: list[dict[str, Any]],
    *,
    windows_of: Any,
    provider_name: Any,
) -> list[QuotaReading]:
    """스냅샷 행 목록 → QuotaReading (stale_note 있는 행 제외 —
    Swift checkAlerts의 snapshots.filter { $0.staleNote == nil } 포팅)."""
    out: list[QuotaReading] = []
    for row in snapshots:
        if row.get("stale_note"):
            continue
        instance = str(row.get("instance") or row.get("provider_instance") or "")
        if not instance:
            continue
        name = provider_name(instance)
        for w in windows_of(row):
            if not w.gauged:
                continue
            out.append(
                QuotaReading(
                    provider=instance,
                    provider_name=name,
                    window=w.label,
                    used=w.used_percent,
                    resets_at=w.resets_at,
                )
            )
    return out


def billing_readings(
    accounts: list[tuple[str, AccountInfo]],
    *,
    provider_name: Any,
    now: datetime | None = None,
) -> list[BillingReading]:
    """(instance, AccountInfo) 목록 → BillingReading.

    staleReasons가 있으면 nextBill을 평가 입력에서 제외한다
    (오래된 화면 값으로 청구 알림을 울리지 않는다 — Store.checkAlerts 포팅).
    """
    now = now or datetime.now(UTC)
    out: list[BillingReading] = []
    for instance, a in accounts:
        credits = [
            BillingCredit(title=c.title, amount=c.amount or None, expires=c.expires)
            for c in a.credits
            if c.expires is not None
        ]
        price = None
        if a.monthly_price is not None:
            # Fmt.money 포팅 — 대략 "$20" / "₩290,000" 형태.
            sym = {"USD": "$", "KRW": "₩"}.get(a.currency.upper(), a.currency + " ")
            v = a.monthly_price
            if a.currency.upper() == "KRW":
                price = f"{sym}{int(round(v)):,}"
            elif v == int(v):
                price = f"{sym}{int(v)}"
            else:
                price = f"{sym}{v:.2f}"
        out.append(
            BillingReading(
                provider=instance,
                provider_name=provider_name(instance),
                next_bill=a.next_bill if not a.stale_reasons else None,
                price=price,
                credits=credits,
            )
        )
    return out
