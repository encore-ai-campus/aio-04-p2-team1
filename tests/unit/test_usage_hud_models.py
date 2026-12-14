"""spec 011 T004 — usage_hud models.py DTO/직렬화/파생 속성 테스트."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.services.usage_hud.models import (
    AccountInfo,
    AlertMemory,
    AlertSettings,
    BillingCredit,
    BillingReading,
    CreditInfo,
    DevCounts,
    Forecast,
    Measure,
    ProviderInfo,
    ProviderSnapshot,
    ProviderState,
    QuotaReading,
    TokenUsage,
    UsageAlert,
    UsageInfo,
    UsageWindow,
    format_amount,
)

NOW = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)


# ---------- Measure / UsageWindow ----------


def test_window_gauged() -> None:
    assert UsageWindow(label="5H").gauged is True  # quota
    assert UsageWindow.balance("CR", 3.0, 5.0, "USD").gauged is True
    assert UsageWindow.balance("CR", 3.0, None, "USD").gauged is False
    assert UsageWindow.balance("CR", 3.0, 0.0, "USD").gauged is False
    assert UsageWindow.meter("TOK", 100.0, "tokens").gauged is False


def test_window_balance_used_percent() -> None:
    w = UsageWindow.balance("CR", 3.0, 5.0, "USD")
    assert w.used_percent == 40.0
    assert w.remaining_percent == 60.0


def test_window_amount_text() -> None:
    assert UsageWindow(label="5H").amount_text is None
    bal = UsageWindow.balance("CR", 2500.0, 5000.0, "tokens")
    assert bal.amount_text == "2500 of 5000 tokens left"
    bal_no_total = UsageWindow.balance("CR", 4.2, None, "USD")
    assert bal_no_total.amount_text == "$4.20 left"
    meter = UsageWindow.meter("7D TOK", 820_000.0, "tokens")
    assert meter.amount_text == "820K tokens"


def test_window_is_weekly() -> None:
    assert UsageWindow(label="7D").is_weekly is True
    assert UsageWindow(label="5H", window_seconds=18000.0).is_weekly is False
    assert UsageWindow(label="X", window_seconds=604800.0).is_weekly is True


def test_window_pace_percent() -> None:
    w = UsageWindow(
        label="5H",
        resets_at=NOW + timedelta(seconds=1800),
        window_seconds=3600.0,
    )
    assert w.pace_percent(now=NOW) == 50.0
    # 리셋이 미래인데 윈도우 절반 지남 → 50%
    w2 = UsageWindow(label="5H", resets_at=NOW - timedelta(seconds=1), window_seconds=3600.0)
    assert w2.pace_percent(now=NOW) == 100.0  # 경과>윈도우 → 클램프
    assert UsageWindow(label="X").pace_percent(now=NOW) is None


def test_window_roundtrip_dict() -> None:
    w = UsageWindow.balance(
        "CR",
        3.0,
        5.0,
        "USD",
        resets_at=NOW + timedelta(hours=1),
        window_seconds=3600.0,
    )
    w.detail = "sub"
    w.tags = ["a", "b"]
    d = w.to_dict()
    # 직렬화는 JSON 호환이어야 한다
    json.dumps(d)
    w2 = UsageWindow.from_dict(d)
    assert w2 is not None
    assert w2.label == "CR"
    assert w2.measure.kind == "balance"
    assert w2.measure.left == 3.0
    assert w2.measure.total == 5.0
    assert w2.resets_at == NOW + timedelta(hours=1)
    assert w2.tags == ["a", "b"]


def test_meter_measure_roundtrip() -> None:
    w = UsageWindow.meter("TOK", 1234.0, "tokens")
    w2 = UsageWindow.from_dict(w.to_dict())
    assert w2 is not None
    assert w2.measure.kind == "meter"
    assert w2.measure.used == 1234.0


# ---------- Forecast ----------


def test_forecast_warns_before_reset() -> None:
    f = Forecast(kind="rate", hits_limit_at=NOW, before_reset=True)
    assert f.warns_before_reset is True
    assert Forecast(kind="rate", hits_limit_at=NOW, before_reset=False).warns_before_reset is False
    assert Forecast(kind="steady", before_reset=True).warns_before_reset is False
    assert Forecast(kind="rate", before_reset=True).warns_before_reset is False  # hits 없음


def test_forecast_roundtrip() -> None:
    f = Forecast(
        kind="rate",
        hits_limit_at=NOW,
        rate_per_hour=12.5,
        before_reset=True,
        at_reset=80.0,
        resets_at=NOW + timedelta(hours=3),
    )
    f2 = Forecast.from_dict(f.to_dict())
    assert f2 == f


# ---------- ProviderSnapshot ----------


def _snapshot(state: ProviderState) -> ProviderSnapshot:
    return ProviderSnapshot(info=ProviderInfo(id="claude", name="Claude"), state=state)


def test_snapshot_plan_and_windows() -> None:
    w = UsageWindow(label="5H", used_percent=42.0)
    s = _snapshot(ProviderState.ok([w], plan="Max"))
    assert s.plan == "Max"
    assert s.windows == [w]
    assert s.gauges == [w]
    assert s.max_used == 42.0
    assert s.is_connected is True
    assert s.is_available is True
    assert s.needs_sign_in is False


def test_snapshot_plan_override_wins() -> None:
    s = _snapshot(ProviderState.ok([], plan="Pro"))
    s.plan_override = "Max 20x"
    assert s.plan == "Max 20x"


def test_snapshot_states() -> None:
    assert _snapshot(ProviderState.unavailable("not installed")).is_available is False
    assert _snapshot(ProviderState.unavailable("x")).needs_sign_in is True
    assert _snapshot(ProviderState.error("HTTP 401")).needs_sign_in is True
    assert _snapshot(ProviderState.error("HTTP 500")).needs_sign_in is False
    assert _snapshot(ProviderState.idle("waiting", plan="Pro")).is_connected is True
    assert _snapshot(ProviderState.loading()).windows == []


# ---------- Alerts ----------


def test_alert_settings_partial_decode() -> None:
    s = AlertSettings.from_dict({"warnAt": 80.0, "criticalEnabled": False})
    assert s.warn_at == 80.0
    assert s.critical_enabled is False
    assert s.warn_enabled is True  # 기본값 유지
    assert s.bill_days_before == 1
    # 비dict/쓰레기 입력 → 전체 기본값
    assert AlertSettings.from_dict("junk").warn_at == 70.0
    assert AlertSettings.from_dict({"warnAt": "x"}).warn_at == 70.0


def test_quota_reading_key_and_roundtrip() -> None:
    q = QuotaReading(
        provider="claude",
        provider_name="Claude",
        window="5H",
        used=55.0,
        resets_at=NOW,
    )
    assert q.key == "claude.5H"
    q2 = QuotaReading.from_dict(q.to_dict())
    assert q2 == q


def test_alert_memory_roundtrip() -> None:
    m = AlertMemory()
    m.sent["warn.claude.5H.123"] = NOW
    m.last["claude.5H"] = QuotaReading("claude", "Claude", "5H", 60.0, NOW)
    d = m.to_dict()
    json.dumps(d)
    m2 = AlertMemory.from_dict(d)
    assert m2.sent == m.sent
    assert m2.last["claude.5H"].used == 60.0
    assert AlertMemory.from_dict("junk").sent == {}


def test_usage_alert_to_dict() -> None:
    a = UsageAlert(kind="warning", key="k", title="t", body="b", fired_at=NOW)
    d = a.to_dict()
    assert d["kind"] == "warning"
    assert d["firedAt"] is not None


def test_billing_reading_credits() -> None:
    b = BillingReading(
        provider="claude",
        provider_name="Claude",
        next_bill=NOW,
        price="$200",
        credits=[BillingCredit(title="Full reset", amount="×1", expires=NOW)],
    )
    d = b.to_dict()
    assert d["credits"][0]["title"] == "Full reset"
    json.dumps(d)


# ---------- Accounts ----------


def test_account_info_roundtrip() -> None:
    a = AccountInfo(
        source="claude.json",
        plan="Max 20x",
        monthly_price=200.0,
        currency="USD",
        next_bill=NOW + timedelta(days=10),
        credits=[CreditInfo(title="Extra", amount="$1.00", expires=NOW)],
        from_screen={"plan"},
        screen_source="billing",
        screen_checked_at=NOW,
        stale_reasons=["nextBillPassed"],
    )
    d = a.to_dict()
    json.dumps(d)
    a2 = AccountInfo.from_dict(d)
    assert a2 is not None
    assert a2.plan == "Max 20x"
    assert a2.monthly_price == 200.0
    assert a2.from_screen == {"plan"}
    assert a2.credits[0].title == "Extra"
    assert a2.stale_reasons == ["nextBillPassed"]
    assert AccountInfo.from_dict({}) is not None  # source 없어도 객체 생성
    assert AccountInfo.from_dict("junk") is None


# ---------- DevCounts / TokenUsage / UsageInfo ----------


def test_dev_counts_trend_and_rates() -> None:
    d = DevCounts(login="octocat", merged_30=60, commits_30=140)
    assert d.prs_per_week == pytest.approx(14.0)
    assert d.commits_per_week == pytest.approx(32.666, abs=0.01)
    t = DevCounts.trend([10, 5, 5, 0])
    assert t is not None
    cur, avg, change = t
    assert cur == 10
    assert avg == pytest.approx(10 / 3)
    assert change == pytest.approx((10 - 10 / 3) / (10 / 3))
    assert DevCounts.trend([5]) is None
    assert DevCounts.trend([]) is None
    # 평균 0 → change None
    assert DevCounts.trend([3, 0, 0, 0]) == (3, 0.0, None)


def test_dev_counts_roundtrip() -> None:
    d = DevCounts(
        login="octocat",
        merged_today=1,
        merged_weeks=[4, 3, 2, 1],
        local_commits_7=12,
        fetched_at=NOW,
    )
    d2 = DevCounts.from_dict(d.to_dict())
    assert d2 is not None
    assert d2.login == "octocat"
    assert d2.merged_weeks == [4, 3, 2, 1]
    assert d2.local_commits_7 == 12
    assert DevCounts.from_dict({"noLogin": 1}) is None


def test_token_usage() -> None:
    a = TokenUsage(input=100, output=50, cache_read=10, cache_write=5)
    b = TokenUsage(input=1, output=1, logged_cost=0.5)
    c = a + b
    assert c.input == 101
    assert c.output == 51
    assert c.cache_read == 10
    assert c.total == 167
    assert c.logged_cost == 0.5
    assert TokenUsage().is_zero is True
    assert TokenUsage(output=1).is_zero is False
    # 양쪽 logged_cost None → None 유지
    assert (a + TokenUsage(input=1)).logged_cost is None


def test_usage_info_totals() -> None:
    u = UsageInfo(
        day="2025-01-01",
        source="claude",
        model="opus",
        input_tokens=10,
        output_tokens=20,
        cache_read_tokens=30,
        cache_write_tokens=40,
    )
    assert u.total_tokens == 100


# ---------- format_amount ----------


def test_format_amount() -> None:
    assert format_amount(4.2, "USD") == "$4.20"
    assert format_amount(1500.0, "USD") == "$1,500"
    assert format_amount(25000.0, "USD") == "$25K"
    assert format_amount(1_500_000.0, "tokens") == "1.5M tokens"
    assert format_amount(500.0, "tokens", bare=True) == "500"
    assert format_amount(500.0, "") == "500"


# ---------- Measure ----------


def test_measure_from_dict_unknown_kind() -> None:
    assert Measure.from_dict({"kind": "weird"}).kind == "quota"
    assert Measure.from_dict("junk").kind == "quota"
    assert Measure.from_dict(None).kind == "quota"
