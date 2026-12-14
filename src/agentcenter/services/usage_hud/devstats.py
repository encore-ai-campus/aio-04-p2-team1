"""DevStats 서버 측 포팅 (phosphor-hud DevStats.swift Efficiency/PRBenchmark/ROI).

수집(gh api·git·FX)은 connector 책임 — 서버는 usage_devstats에 보고된
DevCounts+fx를 저장하고, Efficiency(로그 커버리지·apiValue·spend·ROI·
PR당 지표)와 PRBenchmark 티어만 계산한다.
"""

from __future__ import annotations

from typing import Any

from .models import DevCounts, TokenUsage, _num


class PRBenchmark:
    """LinearB 티어 — 보고서 구간을 그대로 쓴다(추정 명시)."""

    SOURCE = (
        "LinearB 2026 Software Engineering Benchmarks Report (8.1M PRs, "
        "4,800+ teams, 42 countries): Merge Frequency per dev/week — "
        "Elite > 2.0 (top 10%), Good 1.2–2.0 (top 30%), Fair 0.66–1.2 "
        "(top 60%), Needs focus < 0.66 (bottom 40%). Team-level rate; "
        "an individual estimate is approximate."
    )
    URL = "https://linearb.io/resources/engineering-benchmarks"

    # (PRs/week, top %) 앵커 — 오름차순.
    _ANCHORS: tuple[tuple[float, float], ...] = (
        (0.0, 100.0),
        (0.66, 60.0),
        (1.2, 30.0),
        (2.0, 10.0),
    )

    @staticmethod
    def place(prs_per_week: float) -> dict[str, Any]:
        r = prs_per_week
        if r > 2.0:
            return {"tier": "Elite", "top_percent": None, "label": "Elite · Top 10%"}
        top = 100.0
        anchors = PRBenchmark._ANCHORS
        for (a0, a1), (b0, b1) in zip(anchors, anchors[1:], strict=True):
            if a0 <= r <= b0:
                top = a1 + (b1 - a1) * (r - a0) / (b0 - a0)
                break
        tier = "Good" if r >= 1.2 else ("Fair" if r >= 0.66 else "Needs focus")
        pct = int(top + 0.5)  # Swift rounded() — .5 올림
        return {"tier": tier, "top_percent": pct, "label": f"{tier} · est. Top {pct}%"}


class ROI:
    """구독료 대비 API 환산 가치."""

    @staticmethod
    def usd(amounts: dict[str, float], units_per_usd: dict[str, float]) -> float | None:
        """{"KRW": 290000, "USD": 20} → USD. 환율 없으면 None."""
        total = 0.0
        for cur, v in amounts.items():
            if cur.upper() == "USD":
                total += v
                continue
            rate = units_per_usd.get(cur.upper())
            if rate is None or rate <= 0:
                return None
            total += v / rate
        return total

    @staticmethod
    def ratio(api_value_usd: float, spend_usd: float) -> float | None:
        return api_value_usd / spend_usd if spend_usd > 0 and api_value_usd > 0 else None

    @staticmethod
    def per_pr(value: float, merged: int) -> float | None:
        return value / merged if merged > 0 else None


def _fx_rates(fx: Any) -> dict[str, float]:
    """fx_json {rates:{...}, date} → {CUR: units per USD}."""
    if not isinstance(fx, dict):
        return {}
    rates = fx.get("rates")
    if not isinstance(rates, dict):
        return {}
    return {
        str(k).upper(): float(v)
        for k, v in rates.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    }


def efficiency(
    counts: DevCounts,
    *,
    token_rows: list[dict[str, Any]],
    price_table: Any,
    monthly_sums: dict[str, float],
    fx: Any,
    today: str,
) -> dict[str, Any]:
    """Efficiency 포팅 — usage_token_daily 행으로 apiValue·tokens 계산.

    token_rows: (day,source,model,input,output,cache_read,cache_write,
    logged_cost) dict 리스트 — days 윈도우는 호출부에서 자른다.
    coverage: token_daily의 가장 오래된 day가 29.5일 이상이면 30, 아니면 7.
    """
    days_in_db = sorted({str(r.get("day") or "") for r in token_rows if r.get("day")})
    coverage_days = 0.0
    if days_in_db:
        try:
            from datetime import date

            first = date.fromisoformat(days_in_db[0])
            last = date.fromisoformat(today)
            coverage_days = (last - first).days
        except ValueError:
            coverage_days = 0.0
    days = 30 if coverage_days >= 29.5 else 7

    # days 윈도우 — today 포함 최근 days일 (DayKey 문자열 비교, UTC).
    from datetime import UTC, datetime, timedelta

    try:
        today_d = datetime.fromisoformat(today).replace(tzinfo=UTC)
    except ValueError:
        today_d = datetime.now(UTC)
    cutoff = (today_d - timedelta(days=days - 1)).strftime("%Y-%m-%d")

    api_value = 0.0
    tokens = 0
    for r in token_rows:
        day = str(r.get("day") or "")
        if not day or day < cutoff or day > today:
            continue
        usage = TokenUsage(
            input=int(r.get("input_tokens") or 0),
            output=int(r.get("output_tokens") or 0),
            cache_read=int(r.get("cache_read_tokens") or 0),
            cache_write=int(r.get("cache_write_tokens") or 0),
            logged_cost=_num(r.get("logged_cost")),
        )
        tokens += usage.total
        cost = price_table.cost(usage, str(r.get("model") or ""))
        if cost is not None:
            api_value += cost

    merged = counts.merged_30 if days == 30 else counts.merged_7
    spend_usd = ROI.usd(monthly_sums, _fx_rates(fx)) if monthly_sums else None
    # 양쪽 같은 기간: 구독료를 days/30으로 안분해 ROI 비교.
    roi = ROI.ratio(api_value, spend_usd * days / 30.0) if spend_usd is not None else None
    return {
        "days": days,
        "api_value_usd": api_value,
        "tokens": tokens,
        "merged": merged,
        "spend_usd": spend_usd,
        "roi": roi,
        "cost_per_pr": ROI.per_pr(spend_usd, counts.merged_30) if spend_usd is not None else None,
        "tokens_per_pr": ROI.per_pr(float(tokens), merged),
        "value_per_pr": ROI.per_pr(api_value, merged),
    }
