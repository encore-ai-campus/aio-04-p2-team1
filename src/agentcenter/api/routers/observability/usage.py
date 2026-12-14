"""GET /api/v1/usage/summary — 토큰 사용량 집계 (viewer+). days=1..90(기본 30).

usage_records를 Python에서 집계한다 — estimated_cost가 TEXT
십진 문자열이고 통화가 섞일 수 있어 SQL SUM이 아닌 코드 집계가
정직하다(null≠0 원칙 유지: 미수집 토큰은 0이 아니라 집계 제외).
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import MAX_PREC, Decimal, InvalidOperation, Overflow, localcontext
from typing import Any

from fastapi import FastAPI, Request

from ....services.usage_hud.models import TokenUsage
from ....services.usage_hud.pricing import load_price_table
from ...deps import require_org
from ...pagination import (
    query_param as _q,
)

_MODEL_PROVIDER_LABELS: dict[str, str] = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "cognition": "Cognition",
}


_PRICE_TABLE_CACHE: tuple[float, Any] | None = None
_PRICE_TABLE_TTL_SECONDS = 600.0


def _cached_price_table(store: Any) -> Any:
    global _PRICE_TABLE_CACHE
    now = time.monotonic()
    if _PRICE_TABLE_CACHE is not None and (now - _PRICE_TABLE_CACHE[0]) < _PRICE_TABLE_TTL_SECONDS:
        return _PRICE_TABLE_CACHE[1]
    pt = load_price_table(store)
    _PRICE_TABLE_CACHE = (now, pt)
    return pt


def _infer_model_provider(model_key: str, fallback_family: str) -> str:
    raw = model_key.strip().lower()
    if raw.startswith(("claude", "anthropic/")):
        return "anthropic"
    if raw.startswith(("gpt-", "o1", "o3", "o4", "codex", "openai/")):
        return "openai"
    if raw.startswith(("gemini", "google/")):
        return "google"
    if raw.startswith("devin"):
        return "cognition"
    return fallback_family.strip().lower() or ""


def _token_total(
    input_tokens: int | None, output_tokens: int | None, cached_tokens: int | None
) -> int | None:
    """usage_records 3필드의 총 토큰.

    cached_tokens는 input_tokens의 부분집합이다 — 수집기가 캐시
    읽기를 포함한 전체 입력을 input_tokens로 보내므로 다시 더하면
    중복 계산이다. 입력·출력이 모두 미수집이면 캐시 단독 측정값을
    폴백으로 사용한다."""
    parts = [v for v in (input_tokens, output_tokens) if v is not None]
    if parts:
        return sum(parts)
    return cached_tokens


def _server_local_day(created_at: Any, tz: tzinfo | None = None) -> str:
    """저장된 UTC 시각을 서버 현지 시간대 날짜(YYYY-MM-DD)로 바꾼다.

    저장은 UTC 그대로 두고 일별 경계만 서버 시간대를 따른다(대시보드 표시·계산 기준).
    시간대 정보가 없는 값은 UTC로 해석하고, 해석할 수 없는 값은 앞 10자를 그대로 쓴다."""
    text = str(created_at or "")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(tz).strftime("%Y-%m-%d")  # tz=None이면 서버 시간대


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/usage/summary")
    def usage_summary(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        if "days" in request.query_params:
            try:
                days = int(_q(request, "days", 8))
            except ValueError:
                days = -1
        else:
            days = 30
        if not 1 <= days <= 90:
            return ctx.err(
                422, "validation_failed", "days must be an integer between 1 and 90", request
            )
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        rows = store.list_usage_since(scope.org_id, since)

        def _cost(value: Any) -> Decimal | None:
            if value in (None, ""):
                return None
            try:
                d = Decimal(str(value))
            except InvalidOperation:
                return None
            # NaN/Infinity는 합산 시 InvalidOperation을 유발한다.
            return d if d.is_finite() else None

        token_keys = ("input_tokens", "output_tokens", "cached_tokens")

        def _bucket() -> dict[str, Any]:
            # 토큰 필드는 미수집(NULL)이면 None 유지 — 0으로 변환 금지(null≠0).
            return {
                "records": 0,
                "input_tokens": None,
                "output_tokens": None,
                "cached_tokens": None,
                "cost_by_currency": {},
            }

        def _add_cost(costs: dict[str, Decimal], cur: str, cost: Decimal) -> None:
            try:
                # 기본 context 정밀도(28자리)는 유효한 고정밀 비용을 조용히
                # 반올림한다 — 정밀도를 최대치로 올려 정확히 합산. 지수
                # 한계(Emax)를 넘는 값은 Overflow — 해당 버킷만 건너뛴다.
                with localcontext() as lc:
                    lc.prec = MAX_PREC
                    costs[cur] = costs.get(cur, Decimal(0)) + cost
            except (InvalidOperation, Overflow):
                pass

        def _acc(bucket: dict[str, Any], r: dict[str, Any]) -> None:
            bucket["records"] += 1
            for key in token_keys:
                v = r.get(key)
                if v is not None:
                    bucket[key] = (bucket[key] or 0) + int(v)

        daily: dict[str, dict[str, Any]] = {}
        prov_groups: dict[str, dict[str, Any]] = {}
        model_prov_groups: dict[str, dict[str, Any]] = {}
        model_groups: dict[str, dict[str, Any]] = {}
        day_prov: dict[tuple[str, str], int] = {}
        totals: dict[str, Any] = {"records": 0, **{k: None for k in token_keys}}
        cost_by_currency: dict[str, Decimal] = {}
        # 수집 품질 메타 — 조인 미해석(빈 키)·비용 미수집·마지막 수집 시각.
        # LEFT JOIN 실패는 provider_key/model_key가 ''가 되고, 비용은
        # estimated_cost가 None이면 "미수집"이다(0이 아님 — null≠0).
        missing_model = 0
        missing_provider = 0
        missing_cost = 0
        price_table = _cached_price_table(store)
        model_price_cache: dict[str, Any] = {}
        last_collected_at: str | None = None
        for r in rows:
            created = str(r.get("created_at") or "")
            if created and (last_collected_at is None or created > last_collected_at):
                last_collected_at = created
            if not str(r.get("model_key") or ""):
                missing_model += 1
            if not str(r.get("provider_key") or ""):
                missing_provider += 1
            if r.get("estimated_cost") in (None, ""):
                missing_cost += 1
            day = _server_local_day(r.get("created_at"))
            # 미해석(LEFT JOIN 실패)은 빈 키 — 실제 "unknown" 이름의
            # provider/model과 충돌하지 않도록 구분한다.
            pkey = str(r.get("provider_key") or "")
            mkey = str(r.get("model_key") or "")

            d = daily.setdefault(day, {"date": day, **_bucket()})
            pg = prov_groups.setdefault(
                pkey,
                {
                    **_bucket(),
                    "key": pkey,
                    "label": (str(r.get("provider_label") or "") or pkey or "미확인"),
                    "family": str(r.get("provider_family") or ""),
                },
            )
            mg = model_groups.setdefault(mkey, {**_bucket(), "key": mkey})
            mp_key = _infer_model_provider(mkey, str(r.get("provider_family") or ""))
            mpg = model_prov_groups.setdefault(
                mp_key,
                {
                    **_bucket(),
                    "key": mp_key,
                    "label": _MODEL_PROVIDER_LABELS.get(mp_key, mp_key or "미확인"),
                    "family": mp_key,
                },
            )
            for b in (d, pg, mg, mpg):
                _acc(b, r)
            totals["records"] += 1
            for key in token_keys:
                v = r.get(key)
                if v is not None:
                    totals[key] = (totals[key] or 0) + int(v)

            # 차트용 일별 프로바이더 토큰 — 측정된 값만 합산(미수집은 제외).
            # cached_tokens는 input_tokens의 부분집합이라 더하지 않는다. 캐시만
            # 담은 델타 행(Codex 캐시 보정 등)은 합계에 기여하지 않는다.
            measured = [
                int(r[k]) for k in ("input_tokens", "output_tokens") if r.get(k) is not None
            ]
            if measured:
                day_prov[(day, pkey)] = day_prov.get((day, pkey), 0) + sum(measured)

            cost = _cost(r.get("estimated_cost"))
            cur = str(r.get("currency") or "")
            if cost is None and price_table is not None and mkey:
                if mkey not in model_price_cache:
                    model_price_cache[mkey] = price_table.price(mkey)
                if model_price_cache[mkey] is not None:
                    inp_v = int(r.get("input_tokens") or 0)
                    cached_v = int(r.get("cached_tokens") or 0)
                    out_v = int(r.get("output_tokens") or 0)
                    est = price_table.cost(
                        TokenUsage(
                            input=max(0, inp_v - cached_v),
                            output=out_v,
                            cache_read=cached_v,
                        ),
                        mkey,
                    )
                    if est is not None:
                        cost = Decimal(str(est))
                        cur = "USD"
            if cost is not None:
                for costs in (
                    d["cost_by_currency"],
                    pg["cost_by_currency"],
                    mg["cost_by_currency"],
                    mpg["cost_by_currency"],
                    cost_by_currency,
                ):
                    _add_cost(costs, cur, cost)

        grand_tokens = _token_total(
            totals["input_tokens"], totals["output_tokens"], totals["cached_tokens"]
        )

        def _group_out(g: dict[str, Any]) -> dict[str, Any]:
            total = _token_total(g["input_tokens"], g["output_tokens"], g["cached_tokens"])
            out = {
                "key": g["key"],
                "records": g["records"],
                **{k: g[k] for k in token_keys},
                "total_tokens": total,
                "share": (
                    round(total / grand_tokens, 4) if total is not None and grand_tokens else None
                ),
                # Decimal을 문자열로 반환 — float 변환은 정밀도 손실과
                # 1e10000급 값의 inf→JSON 직렬화 500을 유발한다.
                "cost_by_currency": {k: str(v) for k, v in g["cost_by_currency"].items()},
            }
            if "label" in g:
                out["label"] = g["label"]
                out["family"] = g["family"]
            return out

        by_provider = sorted(
            (_group_out(g) for g in prov_groups.values()),
            key=lambda x: (x["total_tokens"] is None, -(x["total_tokens"] or 0)),
        )
        by_model_provider = sorted(
            (_group_out(g) for g in model_prov_groups.values()),
            key=lambda x: (x["total_tokens"] is None, -(x["total_tokens"] or 0)),
        )
        by_model = sorted(
            (_group_out(g) for g in model_groups.values()),
            key=lambda x: (x["total_tokens"] is None, -(x["total_tokens"] or 0)),
        )

        # 일별 × 프로바이더 토큰 — 상위 5개 + 기타로 묶어 스택 차트용.
        top_keys = [g["key"] for g in by_provider[:5]]
        providers_daily: dict[str, dict[str, Any]] = {}
        for (day, pkey), tok in day_prov.items():
            pd = providers_daily.setdefault(day, {"date": day, "tokens": {}, "other": 0})
            if pkey in top_keys:
                pd["tokens"][pkey] = pd["tokens"].get(pkey, 0) + tok
            else:
                pd["other"] += tok

        # 페이스 추정 — phosphor-hud의 burn rate에 대응: 최근 7개 관측일
        # 평균을 전주 같은 길이와 비교한다(쿼터 %가 아닌 토큰량 기준).
        dates = sorted(daily)
        recent, prev = dates[-7:], dates[-14:-7]

        def _day_tokens(dd: dict[str, Any]) -> int:
            return (
                _token_total(dd["input_tokens"], dd["output_tokens"], dd["cached_tokens"])
                or 0
            )

        last7 = sum(_day_tokens(daily[x]) for x in recent)
        prev7 = sum(_day_tokens(daily[x]) for x in prev)
        # 서로 다른 길이의 창을 비교하지 않도록 일평균으로 정규화한다 —
        # 관측일이 7일 미만이면 있는 만큼만 평균을 낸다.
        last_avg = round(last7 / len(recent), 1) if recent else None
        prev_avg = round(prev7 / len(prev), 1) if prev else None
        trend = {
            "window": 7,
            "observed_days": len(dates),
            "last_days": len(recent),
            "prev_days": len(prev),
            "last_tokens": last7,
            "prev_tokens": prev7 if prev else None,
            "last_avg": last_avg,
            "prev_avg": prev_avg,
            "delta_pct": (
                round((last_avg - prev_avg) / prev_avg * 100, 1)
                if last_avg is not None and prev_avg
                else None
            ),
            "daily_avg": last_avg,
            "month_projection": (round(last_avg * 30) if last_avg is not None else None),
        }

        def _day_out(d: dict[str, Any]) -> dict[str, Any]:
            return {
                "date": d["date"],
                "records": d["records"],
                "input_tokens": d["input_tokens"],
                "output_tokens": d["output_tokens"],
                "cached_tokens": d["cached_tokens"],
                "cost_by_currency": {k: str(v) for k, v in d["cost_by_currency"].items()},
            }

        return {
            "days": days,
            "since": since[:10],
            "totals": {
                **totals,
                "total_tokens": grand_tokens,
                "cost_by_currency": {k: str(v) for k, v in cost_by_currency.items()},
            },
            "daily": [_day_out(d) for d in daily.values()],
            "by_provider": by_provider,
            "by_model_provider": by_model_provider,
            "by_model": by_model,
            "providers_daily": [providers_daily[x] for x in sorted(providers_daily)],
            "trend": trend,
            # 수집 범위·누락 메타 — 이 엔드포인트는 기간 내 전체 행을
            # 집계하므로 truncated는 항상 False다(건수 상한 없음).
            "meta": {
                "days": days,
                "since": since[:10],
                "record_count": totals["records"],
                "missing_model_count": missing_model,
                "missing_provider_count": missing_provider,
                "missing_cost_count": missing_cost,
                "last_collected_at": last_collected_at,
                "truncated": False,
            },
        }
