"""usage_hud tokens 뷰 — 일별 토큰/비용 집계와 today/week7/month30 요약."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .formatting import cost_usd_str, now_utc
from .models import TokenUsage, _num
from .pricing import PRICE_TABLE_KEY, load_price_table

TOKEN_PAGE_SIZE = 50000


def build_tokens_view(
    store: Any,
    *,
    organization_id: str,
    days: int = 14,
    now: datetime | None = None,
) -> dict[str, Any]:
    """GET /usage/hud/tokens — 일별 토큰+비용 + today/week7/month30 요약."""
    now = now or now_utc()
    days = max(1, min(int(days or 14), 90))
    # 가격표 갱신은 app.py의 백그라운드 poll loop이 담당 — 요청 경로에서
    # 외부 fetch(최대 30s)를 하면 GitHub 장애 시 뷰어 요청이 전부 묶인다.
    table = load_price_table(store)
    # month30 버킷은 days와 무관하게 30일을 봐야 한다 — 요청 윈도우(기본 14일)만
    # 읽으면 15~30일 전 사용량이 조용히 빠진다. 30일보다 긴 요청은 그만큼 읽는다.
    since = (now - timedelta(days=max(days, 30) - 1)).strftime("%Y-%m-%d")
    daily_since = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    # (day,source,model) 합산 — connector 무관 org 전체.
    # 5만 행을 넘는 조직도 최신 행을 버리지 않도록 day/source/model 순서로
    # 페이지를 이어 읽는다.
    agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    page_size = TOKEN_PAGE_SIZE
    # 페이지 사이 삽입이 OFFSET을 밀어 중복 집계하지 않도록 마지막 키 뒤부터
    # 이어 읽는다(키셋 페이지네이션).
    after: tuple[str, str, str, str] | None = None
    while True:
        rows = store.list_token_daily(
            organization_id, since_day=since, limit=page_size, after=after
        )
        for r in rows:
            key = (
                str(r.get("day") or ""),
                str(r.get("source") or ""),
                str(r.get("model") or ""),
            )
            cur = agg.setdefault(
                key,
                {"tokens": 0, "cost": 0.0, "unpriced": 0, "priced": 0},
            )
            u = TokenUsage(
                input=int(r.get("input_tokens") or 0),
                output=int(r.get("output_tokens") or 0),
                cache_read=int(r.get("cache_read_tokens") or 0),
                cache_write=int(r.get("cache_write_tokens") or 0),
                logged_cost=_num(r.get("logged_cost")),
            )
            cur["tokens"] += u.total
            c = table.cost(u, key[2])
            if c is None:
                cur["unpriced"] += u.total
            else:
                cur["cost"] += c
                cur["priced"] += 1
        if len(rows) < page_size:
            break
        last = rows[-1]
        after = (
            str(last.get("day") or ""),
            str(last.get("source") or ""),
            str(last.get("model") or ""),
            str(last.get("connector_id") or ""),
        )

    # 가격이 없어 unpriced로만 계산된 행은 "0"이 아니라 null — 웹 차트가
    # null을 제외하므로 미가격 토큰이 $0으로 과소 합산되지 않는다.
    daily = [
        {
            "day": k[0],
            "source": k[1],
            "model": k[2],
            "tokens": v["tokens"],
            "cost_usd": cost_usd_str(v["cost"]) if v["priced"] or not v["unpriced"] else None,
            "unpriced_tokens": v["unpriced"],
        }
        for k, v in sorted(agg.items())
        if k[0] >= daily_since
    ]

    def bucket(n_days: int) -> dict[str, Any]:
        cutoff = (now - timedelta(days=n_days - 1)).strftime("%Y-%m-%d")
        today_key = now.strftime("%Y-%m-%d")
        tokens = 0
        cost = 0.0
        unpriced = 0
        priced = 0
        for (day, _s, _m), v in agg.items():
            if day < cutoff or day > today_key:
                continue
            tokens += v["tokens"]
            cost += v["cost"]
            unpriced += v["unpriced"]
            priced += v["priced"]
        return {
            "tokens": tokens,
            "cost_usd": cost_usd_str(cost) if priced or not unpriced else None,
            "unpriced_tokens": unpriced,
        }

    price_row = store.get_price_table(PRICE_TABLE_KEY)
    return {
        "daily": daily,
        "summary": {
            "today": bucket(1),
            "week7": bucket(7),
            "month30": bucket(30),
        },
        "prices_fetched_at": (price_row or {}).get("fetched_at"),
    }
