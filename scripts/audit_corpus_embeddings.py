"""corpus_chunks 임베딩 현황 집계 — 읽기 전용 (SV05-DB 사전 조사, D9).

pgvector `vector(1536)` 전환 전에 기존 행을 변환만 할 수 있는지, 재임베딩이
필요한 행이 얼마인지 센다. 쓰기·DDL을 하지 않으며 출력에 본문·벡터 값·DSN을
싣지 않는다(건수와 모델명·차원만).

사용:
  python scripts/audit_corpus_embeddings.py --sqlite data/agentcenter.db
  AGENTCENTER_DATABASE_URL=postgresql://... python scripts/audit_corpus_embeddings.py --pg

판정(D9): 모델이 TARGET_MODEL이고 차원이 TARGET_DIM이면 변환만, 그 외·빈 값·
파싱 불가는 재임베딩 대상.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from typing import Any

TARGET_MODEL = "text-embedding-3-small"
TARGET_DIM = 1536
_SQL = "SELECT organization_id, embedding FROM corpus_chunks"


def classify(raw: Any) -> tuple[str, str, int]:
    """(구분, 모델, 차원). 구분: empty | invalid | convert | reembed."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "empty", "", 0
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return "invalid", "", 0
    model = ""
    if isinstance(data, dict):
        model = str(data.get("model") or "")
        data = data.get("vector")
    if not isinstance(data, (list, tuple)) or not data:
        return "invalid", model, 0
    try:
        [float(x) for x in data]
    except (TypeError, ValueError):
        return "invalid", model, 0
    dim = len(data)
    if model == TARGET_MODEL and dim == TARGET_DIM:
        return "convert", model, dim
    return "reembed", model, dim


def _rows_sqlite(path: str) -> Any:
    # 읽기 전용 URI — 파일을 만들거나 수정하지 못한다.
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        yield from conn.execute(_SQL)
    finally:
        conn.close()


def _rows_pg(dsn: str) -> Any:
    import psycopg

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(_SQL)
            yield from cur


def audit(rows: Any) -> dict[str, Any]:
    kinds: Counter[str] = Counter()
    models: Counter[str] = Counter()
    dims: Counter[int] = Counter()
    orgs: Counter[str] = Counter()
    total = 0
    for org, raw in rows:
        total += 1
        kind, model, dim = classify(raw)
        kinds[kind] += 1
        orgs[str(org or "")] += 1
        if kind in {"convert", "reembed"}:
            models[model or "(model 없음)"] += 1
            dims[dim] += 1
    return {
        "total_chunks": total,
        "convert_only": kinds["convert"],
        "need_reembed": kinds["reembed"] + kinds["empty"] + kinds["invalid"],
        "detail": {
            "convert": kinds["convert"],
            "reembed_other_model_or_dim": kinds["reembed"],
            "empty": kinds["empty"],
            "invalid": kinds["invalid"],
        },
        "models": dict(models),
        "dimensions": {str(k): v for k, v in dims.items()},
        "organizations": len(orgs),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sqlite", help="SQLite DB 파일 경로(읽기 전용으로 연다)")
    g.add_argument("--pg", action="store_true", help="AGENTCENTER_DATABASE_URL의 PostgreSQL")
    args = ap.parse_args(argv)
    try:
        if args.sqlite:
            if not os.path.isfile(args.sqlite):
                print("error: sqlite file not found", file=sys.stderr)
                return 2
            result = audit(_rows_sqlite(args.sqlite))
        else:
            dsn = os.environ.get("AGENTCENTER_DATABASE_URL", "")
            if not dsn:
                print("error: AGENTCENTER_DATABASE_URL is empty", file=sys.stderr)
                return 2
            result = audit(_rows_pg(dsn))
    except Exception as e:  # DSN·경로가 메시지에 섞이지 않게 예외 형식만 출력
        print(f"error: {type(e).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
