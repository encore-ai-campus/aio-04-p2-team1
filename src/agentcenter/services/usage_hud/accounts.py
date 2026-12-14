"""Accounts.swift의 서버 측 포팅 — ScreenReadings.merge + Staleness (spec 011 US4).

계정 정보 자체는 connector가 provider별 AccountInfo JSON으로 보고한다.
서버는 usage_accounts에 저장하고, billing-screens.json 내용
(usage_billing_screens)과 병합·staleness 판정만 담당한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .models import AccountInfo, CreditInfo, _dt, _num

MAX_AGE_DAYS = 30


def _day_key(d: datetime) -> str:
    return d.strftime("%Y-%m-%d") if d.tzinfo else d.replace(tzinfo=UTC).strftime("%Y-%m-%d")


class Staleness:
    """Billing.swift Staleness — 화면 읽기가 더 이상 믿을 수 없는 이유."""

    @staticmethod
    def reasons(
        next_bill: datetime | None,
        checked_at: datetime | None,
        *,
        now: datetime | None = None,
        max_age_days: int = MAX_AGE_DAYS,
    ) -> list[str]:
        """reason 문자열 목록 — billDatePassed/old/unknownAge 대응."""
        now = now or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        out: list[str] = []
        if next_bill is not None:
            nb = next_bill if next_bill.tzinfo else next_bill.replace(tzinfo=UTC)
            if nb < now:
                out.append(f"billDatePassed:{_day_key(nb)}")
        if checked_at is not None:
            ca = checked_at if checked_at.tzinfo else checked_at.replace(tzinfo=UTC)
            days = int((now - ca).total_seconds() / 86_400)
            if days > max_age_days:
                out.append(f"old:{days}")
        else:
            out.append("unknownAge")
        return out

    @staticmethod
    def reason_text(reason: str) -> str:
        if reason.startswith("billDatePassed:"):
            day = reason.split(":", 1)[1]
            try:
                label = datetime.fromisoformat(day).strftime("%b %d")
            except ValueError:
                label = day
            return f"next bill ({label}) has passed"
        if reason.startswith("old:"):
            return f"read {reason.split(':', 1)[1]} days ago"
        if reason == "unknownAge":
            return "no check date"
        return reason

    @staticmethod
    def summary(reasons: list[str]) -> str | None:
        """ "Needs refresh: …" — 사유가 없으면 None."""
        if not reasons:
            return None
        return "Needs refresh: " + " · ".join(Staleness.reason_text(r) for r in reasons)


def screen_merge(account: AccountInfo, reading: Any, *, now: datetime | None = None) -> AccountInfo:
    """ScreenReadings.merge 포팅 — 화면 읽기값이 API/캐시 미확보분만 채운다.

    reading: billing-screens.json의 provider 항목 dict
    ({checkedAt, source, plan, monthlyPrice, currency, nextBill, credits[],
    override[]}). checkedAt이 없거나 파싱 불가면 병합하지 않는다."""
    now = now or datetime.now(UTC)
    if not isinstance(reading, dict):
        return account
    checked = _dt_screen(reading.get("checkedAt"))
    if checked is None:
        return account
    override = {str(x) for x in reading.get("override") or [] if isinstance(x, str)}
    used = False

    plan = reading.get("plan")
    if (account.plan is None or "plan" in override) and isinstance(plan, str) and plan:
        account.plan = plan
        account.from_screen.add("plan")
        used = True
        if "plan" in override:
            account.plan_overridden = True

    price = _num(reading.get("monthlyPrice"))
    if (account.monthly_price is None or "monthlyPrice" in override) and price is not None:
        account.monthly_price = price
        cur = reading.get("currency")
        account.currency = str(cur).upper() if isinstance(cur, str) and cur else account.currency
        account.from_screen.add("price")
        used = True

    bill = _dt_screen(reading.get("nextBill"))
    if (account.next_bill is None or "nextBill" in override) and bill is not None:
        account.next_bill = bill
        account.from_screen.add("bill")
        used = True

    have = {c.title for c in account.credits}
    for c in reading.get("credits") or []:
        if not isinstance(c, dict):
            continue
        title = c.get("title")
        if not isinstance(title, str) or not title or title in have:
            continue
        expires = _dt_screen(c.get("expires"))
        if expires is not None:
            exp = expires if expires.tzinfo else expires.replace(tzinfo=UTC)
            if exp < now:
                continue  # 이미 지난 크레딧은 표시하지 않는다
        account.credits.append(
            CreditInfo(
                title=title,
                amount=c.get("amount") if isinstance(c.get("amount"), str) else "",
                expires=expires,
            )
        )
        account.from_screen.add("credits")
        used = True

    if used:
        src = reading.get("source")
        account.screen_source = src if isinstance(src, str) else None
        account.screen_checked_at = checked
        # 화면에서 온 날짜만 staleness 판정 — 서비스가 보고한 날짜는 live.
        account.stale_reasons = Staleness.reasons(
            next_bill=account.next_bill if "bill" in account.from_screen else None,
            checked_at=checked,
            now=now,
        )
    return account


def _dt_screen(value: Any) -> datetime | None:
    """ISO date-time 또는 평문 "yyyy-MM-dd"(로컬 자정 → UTC 자정) 파싱."""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if len(s) == 10:
        try:
            return datetime.fromisoformat(s).replace(tzinfo=UTC)
        except ValueError:
            return None
    return _dt(s)


def account_to_api(account: AccountInfo) -> dict[str, Any]:
    """AccountInfo → GET /usage/hud/accounts의 snake_case 행."""
    return {
        "plan": account.plan,
        "plan_note": account.plan_note,
        "monthly_price": account.monthly_price,
        "currency": account.currency,
        "price_note": account.price_note,
        "next_bill": account.next_bill.isoformat() if account.next_bill else None,
        "bill_note": account.bill_note,
        "credits": [
            {
                "title": c.title,
                "amount": c.amount or None,
                "expires": c.expires.isoformat() if c.expires else None,
            }
            for c in account.credits
        ],
        "credits_note": account.credits_note,
        "source": account.source,
        "from_screen": sorted(account.from_screen),
        "plan_overridden": account.plan_overridden,
        "screen_source": account.screen_source,
        "screen_checked_at": (
            account.screen_checked_at.isoformat() if account.screen_checked_at else None
        ),
        "stale_reasons": list(account.stale_reasons),
        "stale_text": Staleness.summary(account.stale_reasons),
    }
