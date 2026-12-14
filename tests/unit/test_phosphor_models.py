"""phosphor models 포팅 검증 — window_label/date_value/Measure/ProviderError."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from connector.phosphor.models import (
    DayKey,
    ProviderError,
    ProviderInfo,
    ProviderSnapshot,
    TokenUsage,
    UsageEvent,
    UsageWindow,
    date_value,
    fmt_amount,
    fmt_compact,
    num,
    window_label,
)


def test_window_label() -> None:
    assert window_label(18000) == "5H"
    assert window_label(604800) == "7D"
    assert window_label(86400) == "1D"
    assert window_label(3600 * 48) == "2D"
    assert window_label(7200) == "2H"
    assert window_label(300) == "5M"
    assert window_label(None) == "LIM"
    assert window_label(0) == "LIM"


def test_num() -> None:
    assert num(3) == 3.0
    assert num("2.5") == 2.5
    assert num("x") is None
    assert num(True) is None
    assert num(None) is None


def test_date_value_epoch_and_iso() -> None:
    dt = date_value(1_700_000_000)
    assert dt is not None and dt.tzinfo is not None
    # 밀리초도 epoch 초로 환산
    dt2 = date_value(1_700_000_000_000)
    assert dt2 is not None and abs((dt2 - dt).total_seconds()) < 1
    dt3 = date_value("2026-01-02T03:04:05Z")
    assert dt3 is not None and dt3.year == 2026
    assert date_value("not a date") is None
    assert date_value(-5) is None


def test_measure_gauged_and_amount_text() -> None:
    q = UsageWindow(label="5H", used_percent=40)
    assert q.gauged and q.amount_text is None

    bal = UsageWindow.balance_window("BAL", left=300, total=1000, unit="credits")
    assert bal.gauged and bal.used_percent == pytest.approx(70.0)
    assert bal.amount_text is not None and "300" in bal.amount_text

    bal_no_total = UsageWindow.balance_window("BAL", left=5, total=None, unit="USD")
    assert not bal_no_total.gauged
    assert bal_no_total.amount_text is not None and "left" in bal_no_total.amount_text

    meter = UsageWindow.meter_window("7D", used=820_000, unit="tokens")
    assert not meter.gauged
    assert meter.amount_text is not None and "tokens" in meter.amount_text


def test_fmt() -> None:
    # Swift compact: K는 1e4 이상부터 — 1234는 "1234"
    assert fmt_compact(1234) == "1234"
    assert fmt_compact(12_345) == "12.3K"
    assert fmt_compact(2_500_000) == "2.5M"
    assert fmt_compact(4.0) == "4"
    assert fmt_amount(4.2, "usd") == "$4.20"
    assert fmt_amount(15_000, "tokens") == "15K tokens"
    assert fmt_amount(15_000, "", bare=True) == "15K"


def test_pace_percent() -> None:
    now = datetime.now(UTC)
    w = UsageWindow(label="5H", resets_at=now + timedelta(seconds=9000),
                    window_seconds=18000)
    pace = w.pace_percent
    assert pace is not None and 40 < pace < 60
    assert UsageWindow(label="X").pace_percent is None


def test_is_weekly() -> None:
    assert UsageWindow(label="7D", window_seconds=604800).is_weekly
    assert UsageWindow(label="WEEKLY").is_weekly
    assert not UsageWindow(label="5H", window_seconds=18000).is_weekly


def test_provider_error_state_mapping() -> None:
    e = ProviderError.not_configured("no cli")
    assert e.state == ("unavailable", "no cli")
    e = ProviderError.idle("waiting")
    assert e.state == ("idle", "waiting")
    e = ProviderError.http(429)
    assert e.state == ("error", "HTTP 429")
    e = ProviderError.parse("bad")
    assert e.state == ("error", "parse: bad")
    e = ProviderError.expired()
    assert e.state == ("error", "login expired")


def test_provider_info_lookup() -> None:
    info = ProviderInfo.lookup("claude")
    assert info.name == "Claude Code" and info.monogram == "C"
    # @profile — 알려진 프로바이더의 두 번째 계정
    prof = ProviderInfo.lookup("codex@work")
    assert prof.name == "Codex · work" and prof.monogram == "Cx"
    # 알 수 없는 id — 생성된 모노그램/색
    custom = ProviderInfo.lookup("mytool", name="My Tool")
    assert custom.name == "My Tool" and custom.monogram == "My"


def test_snapshot_to_dict() -> None:
    info = ProviderInfo.lookup("claude")
    w = UsageWindow(label="5H", used_percent=62,
                    resets_at=datetime(2026, 1, 1, tzinfo=UTC),
                    window_seconds=18000)
    snap = ProviderSnapshot(info=info, state="ok", windows=[w], plan="Max 5x",
                            updated_at=datetime(2026, 1, 1, tzinfo=UTC))
    d = snap.to_dict()
    assert d["instance"] == "claude" and d["provider"] == "claude"
    assert d["state"] == "ok" and d["plan"] == "Max 5x"
    assert d["windows"][0]["label"] == "5H"
    assert d["windows"][0]["kind"] == "quota"
    assert d["windows"][0]["used_percent"] == pytest.approx(62)
    json.dumps(d)  # 직렬화 가능해야 한다


def test_token_usage() -> None:
    a = TokenUsage(input=10, output=5, cache_read=100, cache_write=2)
    b = TokenUsage(input=1, output=1, logged_cost=0.5)
    c = a + b
    assert c.input == 11 and c.output == 6 and c.cache_read == 100
    assert c.total == 119
    assert c.logged_cost == pytest.approx(0.5)
    assert TokenUsage().is_zero
    assert not a.is_zero


def test_usage_event_and_daykey() -> None:
    ev = UsageEvent(source="claude", model="opus", date=datetime.now(UTC),
                    usage=TokenUsage(input=1), dedupe_key="k")
    assert ev.dedupe_key == "k"
    assert DayKey.of(datetime(2026, 3, 4, 12, tzinfo=UTC)) == "2026-03-04"
    back = DayKey.date("2026-03-04")
    assert back is not None and back.month == 3
    assert DayKey.date("bad") is None
