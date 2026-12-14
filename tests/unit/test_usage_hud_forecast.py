"""spec 011 T004 — QuotaForecast 포팅 단위 테스트.

Forecast.swift의 수치 규칙을 그대로 검증한다: lookback 1h/6h, minSpan 300s,
minRate 0.25, minSamples 2, 리셋 주기 불일치 샘플 제외, 사용량 하락 시 윈도우
리셋(포인트 초기화), kind 우선순위 noSession→limitReached→measuring→steady→rate.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agentcenter.services.usage_hud.forecast import (
    LONG_LOOKBACK,
    LOOKBACK,
    MIN_RATE,
    MIN_SPAN,
    make_forecast,
)
from agentcenter.services.usage_hud.models import ForecastSample

NOW = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
NOW_TS = NOW.timestamp()
RESET = NOW + timedelta(hours=5)


def _s(offset_s: float, u: float, r: float | None = None) -> ForecastSample:
    return ForecastSample(t=NOW_TS + offset_s, u=u, r=r)


def test_constants_match_swift() -> None:
    assert LOOKBACK == 3600.0
    assert LONG_LOOKBACK == 21600.0
    assert MIN_SPAN == 300.0
    assert MIN_RATE == 0.25


def test_no_session_wins_over_limit() -> None:
    f = make_forecast(
        used_percent=150.0,
        resets_at=RESET,
        window_seconds=18000.0,
        active_session=False,
        samples=[_s(-600, 50), _s(0, 60)],
        now=NOW,
    )
    assert f.kind == "noSession"
    assert f.resets_at == RESET


def test_limit_reached() -> None:
    f = make_forecast(
        used_percent=100.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[],
        now=NOW,
    )
    assert f.kind == "limitReached"
    assert f.hits_limit_at == NOW
    assert f.at_reset == 100.0


def test_measuring_too_few_samples() -> None:
    f = make_forecast(
        used_percent=10.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[_s(-600, 5.0)],
        now=NOW,
    )
    assert f.kind == "measuring"
    assert f.at_reset == 10.0  # resets_at이 있으면 현재 사용량을 실어 보낸다


def test_measuring_span_too_short() -> None:
    # 샘플은 2개지만 간격이 minSpan(300s) 미만
    f = make_forecast(
        used_percent=10.0,
        resets_at=None,
        window_seconds=18000.0,
        samples=[_s(-60, 5.0), _s(0, 6.0)],
        now=NOW,
    )
    assert f.kind == "measuring"
    assert f.at_reset is None  # resets_at 없으면 at_reset도 None


def test_steady_when_slope_below_min_rate() -> None:
    # 완만한 상승: 1시간에 0.1%p — minRate 0.25 미만
    f = make_forecast(
        used_percent=10.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[_s(-3600, 10.0), _s(-1800, 10.05), _s(0, 10.1)],
        now=NOW,
    )
    assert f.kind == "steady"
    assert f.rate_per_hour == 0.0


def test_rate_linear_samples() -> None:
    # 0 → 10 → 20 over 1h = 20 %/h. used=20, reset까지 5h → hits=+4h < reset.
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[_s(-3600, 0.0), _s(-1800, 10.0), _s(0, 20.0)],
        now=NOW,
    )
    assert f.kind == "rate"
    assert f.rate_per_hour == 20.0
    assert f.hits_limit_at == NOW + timedelta(hours=4)
    assert f.before_reset is True
    assert f.warns_before_reset is True
    assert f.at_reset == 100.0  # 20 + 20*5 = 120 → 100 클램프


def test_rate_hits_after_reset() -> None:
    # 같은 20 %/h인데 리셋이 2h 뒤 → hits(4h 뒤)가 리셋 이후.
    near_reset = NOW + timedelta(hours=2)
    f = make_forecast(
        used_percent=20.0,
        resets_at=near_reset,
        window_seconds=18000.0,
        samples=[_s(-3600, 0.0), _s(-1800, 10.0), _s(0, 20.0)],
        now=NOW,
    )
    assert f.kind == "rate"
    assert f.before_reset is False
    assert f.warns_before_reset is False
    assert f.at_reset == 60.0  # 20 + 20*2


def test_no_resets_at_still_predicts() -> None:
    f = make_forecast(
        used_percent=20.0,
        resets_at=None,
        window_seconds=18000.0,
        samples=[_s(-3600, 0.0), _s(0, 20.0)],
        now=NOW,
    )
    assert f.kind == "rate"
    assert f.before_reset is True  # 리셋 정보 없으면 "전"으로 간주
    assert f.at_reset is None
    assert f.hits_limit_at == NOW + timedelta(hours=4)


def test_samples_outside_lookback_excluded() -> None:
    # lookback(1h) 밖 샘플만 있으면 measuring — 2h 전 샘플은 제외.
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[_s(-7200, 0.0), _s(0, 20.0)],
        now=NOW,
    )
    assert f.kind == "measuring"


def test_long_window_uses_long_lookback() -> None:
    # 주간 윈도우(≥86400s)는 6h lookback — 10000s 전 샘플도 포함.
    samples = [_s(-10000, 0.0), _s(0, 20.0)]
    short = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=samples,
        now=NOW,
    )
    assert short.kind == "measuring"  # 1h lookback → 첫 샘플 제외
    weekly = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=604800.0,
        samples=samples,
        now=NOW,
    )
    # span=10000s, xs 0→2.78h, 0→20 → rate≈7.2 %/h ≥ minRate
    assert weekly.kind == "rate"
    assert weekly.rate_per_hour == 20.0 / (10000.0 / 3600.0)


def test_reset_cycle_mismatch_samples_excluded() -> None:
    # 현재 리셋과 300s 이상 다른 resets_at을 가진 샘플은 제외된다.
    old_reset = RESET.timestamp() - 400
    samples = [
        _s(-3600, 0.0, r=old_reset),
        _s(-1800, 10.0, r=old_reset),
        _s(0, 20.0, r=RESET.timestamp()),
    ]
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=samples,
        now=NOW,
    )
    assert f.kind == "measuring"  # 유효 샘플 1개뿐


def test_reset_cycle_within_tolerance_kept() -> None:
    # 300s 이내 차이는 같은 주기로 본다(abs > 300만 제외).
    near_reset = RESET.timestamp() - 300
    samples = [
        _s(-3600, 0.0, r=near_reset),
        _s(0, 20.0, r=RESET.timestamp()),
    ]
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=samples,
        now=NOW,
    )
    assert f.kind == "rate"


def test_usage_drop_resets_window() -> None:
    # 50→60 상승 후 5로 급락(리셋) → 포인트가 비고 5→10만 남는다.
    samples = [
        _s(-3600, 50.0),
        _s(-2400, 60.0),
        _s(-1200, 5.0),
        _s(0, 10.0),
    ]
    f = make_forecast(
        used_percent=10.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=samples,
        now=NOW,
    )
    # 남은 포인트: t=-1200(u=5), t=0(u=10) → span 1200s, rate = 5/(1/3h)=15 %/h
    assert f.kind == "rate"
    assert f.rate_per_hour == 15.0


def test_future_samples_beyond_one_second_excluded() -> None:
    # now+1s 초과 미래 샘플은 제외 — 시계 오차 허용은 1초.
    samples = [_s(2.0, 30.0), _s(0, 20.0)]
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=samples,
        now=NOW,
    )
    assert f.kind == "measuring"  # 미래 샘플 제외 → 1개뿐


def test_unordered_samples_still_fit() -> None:
    # 원본은 samples 순서를 신뢰한다 — 역순 입력은 span/기울기가 달라진다.
    # (포팅 충실성 확인: 정렬은 호출부 책임)
    f = make_forecast(
        used_percent=20.0,
        resets_at=RESET,
        window_seconds=18000.0,
        samples=[_s(0, 20.0), _s(-3600, 0.0)],
        now=NOW,
    )
    # 첫 포인트 t=now(u=20), 마지막 t=now-3600(u=0) → span 음수 → measuring
    assert f.kind == "measuring"
