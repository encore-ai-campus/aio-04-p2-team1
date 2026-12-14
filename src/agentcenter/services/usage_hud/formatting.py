"""usage_hud 공통 포맷·시간 헬퍼 — 표시 문자열과 UTC 시각 유틸."""

from __future__ import annotations

from datetime import UTC, datetime


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def day_key(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%d")


def today() -> str:
    return day_key(now_utc())


def money(v: float, currency: str) -> str:
    """Fmt.money 포팅 — "$20" / "₩290,000" / "EUR 12.50"."""
    cur = (currency or "USD").upper()
    if cur == "KRW":
        return f"₩{int(round(v)):,}"
    if cur == "USD":
        if v == int(v):
            return f"${int(v)}"
        return f"${v:,.2f}"
    if v == int(v):
        return f"{cur} {int(v):,}"
    return f"{cur} {v:,.2f}"


def compact(v: float) -> str:
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.0f}B" if v / 1e9 >= 100 else f"{v / 1e9:.1f}B"
    if a >= 1e6:
        return f"{v / 1e6:.0f}M" if v / 1e6 >= 100 else f"{v / 1e6:.1f}M"
    if a >= 1e4:
        return f"{v / 1e3:.0f}K" if v / 1e3 >= 100 else f"{v / 1e3:.1f}K"
    if v == int(v):
        return str(int(v))
    return f"{v:.1f}"


def cost_usd_str(cost: float | None) -> str | None:
    if cost is None:
        return None
    s = f"{cost:.6f}".rstrip("0").rstrip(".")
    return s if s else "0"
