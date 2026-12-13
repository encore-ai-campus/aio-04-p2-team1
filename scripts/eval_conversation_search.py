"""대화 검색 평가 — AI 없이 검색 도구만 돌려 정답 세션이 상위에 오는지 잰다(1213-LG28 1단계 D).

채팅 확인은 '검색이 못 찾았는지, AI가 잘못 골랐는지, 답 검사가 막았는지'를 가를 수 없다.
이 스크립트는 실제 검색 함수(search_conversations)를 질문마다 직접 불러 아래를 숫자로 남긴다.

- hit@1·hit@5: 정답 세션 제목(일부 일치)이 1위·상위 5개 안에 있는 비율
- 빈 결과가 맞는 질문(expect_empty)에서 결과를 내지 않은 비율
- 검색 시간(전체·DB 단계·임베딩), 일부 결과(partial)·오류 비율, 실패 단계

운영 DB에는 읽기 전용으로만 붙는다: Store 생성(마이그레이션 실행)을 거치지 않고 연결만 만든 뒤
`default_transaction_read_only`를 켠다. 검색 감사 기록도 남기지 않는다. 질문 임베딩은 서비스와 같은
OpenAI 호환 API를 부른다.

사용:
    .venv\\Scripts\\python scripts\\eval_conversation_search.py
    .venv\\Scripts\\python scripts\\eval_conversation_search.py --repeat 2 --top-k 5

결과: 화면 요약 + `logs/eval/conversation_search_<시각>.json`
(질문·상위 세션 제목 포함, 저장소에 올리지 않음).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentcenter.config import Settings, database_dsn  # noqa: E402
from agentcenter.runtime.conversation import search as srch  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402
from agentcenter.store.pg_dialect import _PGConn  # noqa: E402

CASES = ROOT / "scripts" / "eval_cases" / "conversation_search_cases.json"


def read_only_store(dsn: str) -> Store:
    """마이그레이션 없이 읽기 전용 Store — Store.__init__은 스키마·마이그레이션을 실행한다."""
    store = Store.__new__(Store)
    store._pg = True
    store._lock = threading.RLock()
    store._local = threading.local()
    store._sqlite_conns = {}
    store._closed = False
    store._pg_conn = _PGConn(dsn)
    store._pg_conn.execute("SET default_transaction_read_only = on")
    return store


def pick_user(store: Store) -> tuple[str, str]:
    """청크가 가장 많은 (조직, 소유자) — 인자로 주지 않았을 때 쓴다."""
    row = store._conn.execute(
        "SELECT t.organization_id AS org, m.owner_user_id AS uid, count(*) AS n"
        " FROM conversation_search_chunks k JOIN conversation_turns t ON t.id=k.turn_id"
        " JOIN connectors c ON c.id=t.connector_id JOIN machines m ON m.id=c.machine_id"
        " GROUP BY 1,2 ORDER BY 3 DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise SystemExit("대화 청크가 없습니다")
    return str(row["org"]), str(row["uid"])


def run_case(store: Store, settings: Any, org: str, uid: str, case: dict[str, Any],
             query: str, top_k: int) -> dict[str, Any]:  # fmt: skip
    args = {"query": query, "top_k": top_k, **(case.get("args") or {})}
    t0 = time.monotonic()
    out = srch.search_conversations(store, settings, org, "user:" + uid, args, admin=False)
    wall = round((time.monotonic() - t0) * 1000)
    diag = out.get("search_diagnostics") or {}
    titles = [str(r.get("session_title") or "") for r in out.get("results") or []]
    expected = case.get("expected_titles_any") or []

    def hit(k: int) -> bool:
        return any(e in t for t in titles[:k] for e in expected)

    if case.get("expect_empty"):
        correct_1 = correct_k = not titles
    else:
        correct_1, correct_k = hit(1), hit(top_k)
    timings = diag.get("timings_ms") or {}
    return {
        "case": case["id"], "query": query, "args": case.get("args") or {},
        "expect_empty": bool(case.get("expect_empty")),
        "hit1": correct_1, "hitk": correct_k, "titles": titles,
        "scores": [r.get("score") for r in out.get("results") or []],
        "status": "error" if out.get("error") else str(out.get("retrieval_status") or ""),
        "error": out.get("error") or "", "wall_ms": wall,
        "total_ms": timings.get("total_ms"), "db_phase_ms": timings.get("db_phase_ms"),
        "embedding_ms": timings.get("embedding_ms"),
        "failed_stage": diag.get("database_error_stage") or "",
        "vector_strategy": diag.get("vector_strategy") or "",
        "retried": bool(diag.get("retried_after_timeout")),
    }  # fmt: skip


def summarize(rows: list[dict[str, Any]], top_k: int) -> dict[str, Any]:
    pos = [r for r in rows if not r["expect_empty"]]
    neg = [r for r in rows if r["expect_empty"]]
    walls = sorted(r["wall_ms"] for r in rows)
    dbs = sorted(r["db_phase_ms"] for r in rows if r["db_phase_ms"] is not None)

    def pct(xs: list[Any], q: float) -> Any:
        return xs[min(len(xs) - 1, int(len(xs) * q))] if xs else None

    def rate(xs: list[dict[str, Any]], key: str) -> float | None:
        return round(sum(1 for r in xs if r[key]) / len(xs), 3) if xs else None

    return {
        "queries": len(rows), "hit@1": rate(pos, "hit1"), f"hit@{top_k}": rate(pos, "hitk"),
        "empty_correct": rate(neg, "hitk"),
        "partial_rate": round(sum(r["status"].startswith("partial") for r in rows) / len(rows), 3),
        "error_rate": round(sum(r["status"] == "error" for r in rows) / len(rows), 3),
        "retry_rate": round(sum(r["retried"] for r in rows) / len(rows), 3),
        "wall_ms_p50": pct(walls, .5), "wall_ms_p90": pct(walls, .9),
        "db_phase_ms_p50": pct(dbs, .5), "db_phase_ms_p90": pct(dbs, .9),
        "wall_ms_mean": round(statistics.mean(walls)) if walls else None,
    }  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", default=str(CASES))
    ap.add_argument("--org", default="")
    ap.add_argument("--user", default="", help="소유자 user_id(기본: 청크가 가장 많은 사용자)")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--repeat", type=int, default=1, help="같은 질문 반복 횟수(시간 편차 확인)")
    ap.add_argument("--out", default=str(ROOT / "logs" / "eval"))
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    settings = Settings()
    dsn = database_dsn(settings)
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise SystemExit("PostgreSQL 연결 정보가 필요합니다(AGENTCENTER_DATABASE_URL)")
    store = read_only_store(dsn)
    srch._audit = lambda *a, **k: None  # 평가 검색은 감사 기록을 남기지 않는다
    org, uid = (args.org, args.user) if args.org and args.user else pick_user(store)
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]

    rows: list[dict[str, Any]] = []
    for _ in range(max(1, args.repeat)):
        for case in cases:
            for q in case["queries"]:
                r = run_case(store, settings, org, uid, case, q, args.top_k)
                rows.append(r)
                mark = "O" if r["hitk"] else "X"
                print(f"{mark} {r['case']:<26} {r['wall_ms']:>5}ms {r['status']:<24} "
                      f"{(r['titles'][:1] or ['(없음)'])[0][:30]} | {q}")  # fmt: skip
    summary = summarize(rows, args.top_k)
    print("\n요약:", json.dumps(summary, ensure_ascii=False))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"conversation_search_{datetime.now():%Y%m%dT%H%M%S}.json"
    path.write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print("결과 파일:", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
