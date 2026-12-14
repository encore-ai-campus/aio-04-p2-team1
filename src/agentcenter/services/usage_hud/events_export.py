"""EventsExport + BillingReading 입력 조립 (phosphor-hud Billing.swift).

~/.config/phosphor/events-export.json에 해당하던 "다가오는 청구·크레딧
만료" 이벤트 목록을 서버에서 JSON으로 생성한다 — 캘린더 앱용 export.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .accounts import Staleness
from .models import AccountInfo

FILE_NAME = "events-export.json"


@dataclass
class ExportCredit:
    title: str
    amount: str | None = None
    expires: datetime | None = None


@dataclass
class ExportInput:
    provider: str
    provider_name: str
    next_bill: datetime | None = None
    price: str | None = None
    credits: list[ExportCredit] = field(default_factory=list)
    source: str | None = None
    checked_at: datetime | None = None


def _iso(d: datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC).isoformat()


def _day_key(d: datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    else:
        d = d.astimezone(UTC)
    return d.strftime("%Y-%m-%d")


def build_events_export(
    inputs: list[ExportInput], *, now: datetime | None = None
) -> dict[str, Any]:
    """EventsExport.build 포팅 — 과거 날짜 제외, soonest first 정렬."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    events: list[tuple[datetime, dict[str, Any]]] = []
    for i in inputs:
        checked = i.checked_at
        if checked is not None and checked.tzinfo is None:
            checked = checked.replace(tzinfo=UTC)
        stale = bool(Staleness.reasons(next_bill=None, checked_at=checked, now=now))
        checked_s = _iso(checked) if checked is not None else None
        bill = i.next_bill
        if bill is not None and bill.tzinfo is None:
            bill = bill.replace(tzinfo=UTC)
        if bill is not None and bill.timestamp() >= now.timestamp() - 86_400:
            events.append(
                (
                    bill,
                    {
                        "id": f"phosphor.bill.{i.provider}.{_day_key(bill)}",
                        "kind": "bill",
                        "provider": i.provider,
                        "providerName": i.provider_name,
                        "title": f"{i.provider_name} renews" + (f" · {i.price}" if i.price else ""),
                        "date": _iso(bill),
                        "allDay": True,
                        "amount": i.price,
                        "source": i.source,
                        "checkedAt": checked_s,
                        "stale": stale,
                    },
                )
            )
        for c in i.credits:
            exp = c.expires
            if exp is None:
                continue
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp < now:
                continue
            events.append(
                (
                    exp,
                    {
                        "id": (f"phosphor.credit.{i.provider}.{c.title}.{_day_key(exp)}"),
                        "kind": "credit-expiry",
                        "provider": i.provider,
                        "providerName": i.provider_name,
                        "title": f"{i.provider_name}: {c.title}"
                        + (f" {c.amount}" if c.amount else "")
                        + " expires",
                        "date": _iso(exp),
                        "allDay": False,
                        "amount": c.amount,
                        "source": i.source,
                        "checkedAt": checked_s,
                        "stale": stale,
                    },
                )
            )
    events.sort(key=lambda kv: (kv[0].timestamp(), kv[1]["id"]))
    return {
        "version": 1,
        "generator": "agentcenter",
        "generatedAt": _iso(now),
        "events": [e for _, e in events],
    }


def export_inputs_from_accounts(
    accounts: list[tuple[str, AccountInfo, str]],
    *,
    provider_name: Any,
    money: Any,
) -> list[ExportInput]:
    """(instance, AccountInfo, source_label) → EventsExport.Input.

    nextBill·credits가 모두 없는 계정은 제외한다(Store.writeEventsExport 포팅).
    price는 Fmt.money 상당의 통화 표기 문자열."""
    out: list[ExportInput] = []
    for instance, a, source in accounts:
        credits = [
            ExportCredit(title=c.title, amount=c.amount or None, expires=c.expires)
            for c in a.credits
            if c.expires is not None
        ]
        if a.next_bill is None and not credits:
            continue
        price = money(a.monthly_price, a.currency) if a.monthly_price is not None else None
        out.append(
            ExportInput(
                provider=instance,
                provider_name=provider_name(instance),
                next_bill=a.next_bill,
                price=price,
                credits=credits,
                source=a.screen_source or source,
                checked_at=a.screen_checked_at,
            )
        )
    return out


def dumps_export(export: dict[str, Any]) -> str:
    return json.dumps(export, ensure_ascii=False, indent=2, sort_keys=True)
