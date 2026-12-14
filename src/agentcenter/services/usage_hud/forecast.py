"""QuotaForecast 포팅 (phosphor-hud Forecast.swift) — spec 011 US2.

쿼터 윈도우의 used% 시계열에서 최소제곱 기울기(%/h)를 피팅해
"몇 시에 100% 도달" 예측을 만든다. 원본과 동일한 상수·필터 규칙:

- lookback 3600s (윈도우 ≥86400s면 longLookback 21600s)
- minSpan 300s, minRate 0.25 %/h, minSamples 2
- 리셋 주기가 현재 resets_at과 300s 이상 다르면 샘플 제외
- 사용량이 1%p 이상 하락하면 리셋으로 간주해 누적 포인트를 비운다
"""

from __future__ import annotations

from datetime import UTC, datetime

from .models import Forecast, ForecastSample

LOOKBACK: float = 60 * 60
LONG_LOOKBACK: float = 6 * 3600
MIN_SPAN: float = 5 * 60
MIN_RATE: float = 0.25
MIN_SAMPLES: int = 2

_RESET_TOLERANCE: float = 300.0
_LONG_WINDOW_SECONDS: float = 86_400.0
_DROP_RESET_PCT: float = 1.0


def _ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _from_ts(t: float) -> datetime:
    return datetime.fromtimestamp(t, UTC)


def make_forecast(
    *,
    used_percent: float,
    resets_at: datetime | None,
    window_seconds: float | None,
    active_session: bool = True,
    samples: list[ForecastSample] | tuple[ForecastSample, ...] = (),
    now: datetime,
) -> Forecast:
    """burn-rate 예측 생성 — 항상 Forecast를 돌려준다(문구 표시용).

    samples는 과거→현재 순서의 (t,u,r) 시계열. now는 aware/naive 모두
    허용(naive는 UTC 간주)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if not active_session:
        return Forecast(kind="noSession", resets_at=resets_at)
    if used_percent >= 100:
        return Forecast(
            kind="limitReached",
            hits_limit_at=now,
            at_reset=100.0,
            resets_at=resets_at,
        )

    now_t = now.timestamp()
    reset_ts = _ts(resets_at)
    long_window = (window_seconds or 0) >= _LONG_WINDOW_SECONDS
    lookback = LONG_LOOKBACK if long_window else LOOKBACK

    pts: list[ForecastSample] = []
    for s in samples:
        if s.t < now_t - lookback or s.t > now_t + 1:
            continue
        if s.r is not None and reset_ts is not None and abs(s.r - reset_ts) > _RESET_TOLERANCE:
            continue
        if pts and s.u < pts[-1].u - _DROP_RESET_PCT:
            pts = []
        pts.append(s)

    if len(pts) < MIN_SAMPLES or pts[-1].t - pts[0].t < MIN_SPAN:
        return Forecast(
            kind="measuring",
            at_reset=used_percent if resets_at is not None else None,
            resets_at=resets_at,
        )

    first_t = pts[0].t
    xs = [(p.t - first_t) / 3600.0 for p in pts]
    ys = [p.u for p in pts]
    n = float(len(pts))
    mx = sum(xs) / n
    my = sum(ys) / n
    num = 0.0
    den = 0.0
    for x, y in zip(xs, ys, strict=True):
        num += (x - mx) * (y - my)
        den += (x - mx) * (x - mx)
    rate = num / den if den > 0 else 0.0

    if rate < MIN_RATE:
        return Forecast(
            kind="steady",
            at_reset=used_percent if resets_at is not None else None,
            resets_at=resets_at,
        )

    hits = now.timestamp() + (100.0 - used_percent) / rate * 3600.0
    at_reset: float | None = None
    before = True
    if reset_ts is not None:
        before = hits < reset_ts
        at_reset = min(
            100.0,
            used_percent + rate * max(0.0, reset_ts - now.timestamp()) / 3600.0,
        )
    return Forecast(
        kind="rate",
        hits_limit_at=_from_ts(hits),
        rate_per_hour=rate,
        before_reset=before,
        at_reset=at_reset,
        resets_at=resets_at,
    )
