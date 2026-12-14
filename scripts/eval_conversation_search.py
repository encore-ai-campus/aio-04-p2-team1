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
    # 모델/DB 없이 공용 고정 사례의 검색 후보 후처리만 평가:
    .venv\\Scripts\\python scripts\\eval_conversation_search.py --offline-rubric
    # 아래 기존 방식은 실제 DB 조회 + 질문 임베딩 API 호출:
    .venv\\Scripts\\python scripts\\eval_conversation_search.py
    .venv\\Scripts\\python scripts\\eval_conversation_search.py --repeat 2 --top-k 5

결과: 화면 요약 + `logs/eval/conversation_search_<시각>.json`
(질문·상위 세션 제목 포함, 저장소에 올리지 않음).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentcenter.config import Settings, database_dsn  # noqa: E402
from agentcenter.runtime.conversation import search as srch  # noqa: E402
from agentcenter.services.conversation_embedding import CHUNK_VERSION  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402
from agentcenter.store.pg_dialect import _PGConn  # noqa: E402

CASES = ROOT / "scripts" / "eval_cases" / "conversation_search_cases.json"
RUBRIC_CASES = ROOT / "scripts/eval_cases/assistant_15_cases.json"


def load_shared_cases(path: Path) -> tuple[dict[str, Any], bytes]:
    seen = set()
    while path.resolve() not in seen:
        seen.add(path.resolve())
        raw = path.read_bytes()
        suite = json.loads(raw)
        if "moved_to" not in suite:
            # Claude keeps flat, human-editable gold/session fields. Normalize for R consumers only.
            suite = dict(suite)
            suite["cases"] = [
                {
                    **case,
                    "expected_behavior": (
                        "answer"
                        if case.get("expected") == "followup"
                        else case.get("expected", "answer")
                    ),
                    "gold": {
                        "status": case.get("gold_status", suite.get("status", "provisional")),
                        "confirmed_by_user": case.get("confirmed_by_user", False),
                        "summary": case.get("gold") or case.get("gold_proposal", ""),
                        "turn_ids": case.get("reference_turn_ids", []),
                        "forbidden_turn_ids": case.get("forbidden_turn_ids", []),
                    },
                }
                if not isinstance(case.get("gold"), dict)
                else case
                for case in suite["cases"]
            ]
            return suite, raw
        path = path.parent / suite["moved_to"]
    raise ValueError("Case redirect cycle")


def _source_key(row: dict[str, Any]) -> tuple[str, ...]:
    """Independent R8 identity: preserve event time, owner and all non-newline whitespace."""
    if row.get("content_fingerprint"):
        return (
            str(row.get("owner_user_id") or ""),
            str(row.get("occurred_at") or ""),
            str(row["content_fingerprint"]),
        )
    return tuple(
        str(row.get(k) or "").replace("\r\n", "\n").replace("\r", "\n")
        for k in ("owner_user_id", "occurred_at", "user_text", "final_answer_text")
    )


def _saved_searches(run: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read search calls/results only. Do not grade or copy final assistant answers."""
    calls, results = [], []
    for message in run["messages"]:
        for item in message.get("tool_calls") or []:
            function = item.get("function", {})
            if str(function.get("name", "")).startswith("conversation_search_"):
                calls.append(
                    {"tool": function["name"], "arguments": json.loads(function["arguments"])}
                )
        if message["role"] != "tool":
            continue
        try:
            data = json.loads(message["content"])
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and "candidate_pool" in data:
            results.append(data)
    if len(calls) != len(results):
        raise ValueError("Saved search call/result count differs; no partial grading")
    return calls, results


def _candidate_metrics(
    rows: list[dict[str, Any]],
    references: set[tuple[str, ...]],
    forbidden: set[tuple[str, ...]],
    floor: float,
) -> dict[str, Any]:
    first = next((n for n, row in enumerate(rows, 1) if _source_key(row) in references), None)
    return {
        "candidates": len(rows),
        "reference_rank": first,
        "reference_hit1": first == 1 if references else None,
        "reference_hit5": first <= 5 if first else False if references else None,
        "reference_hit20": first <= 20 if first else False if references else None,
        "forbidden_ids": [r["id"] for r in rows if _source_key(r) in forbidden],
        "top5_duplicate_slots": len(rows[:5]) - len({_source_key(r) for r in rows[:5]}),
        "low_or_missing_score": sum(r.get("score") is None or r["score"] <= floor for r in rows),
        "scores": [
            {
                k: r.get(k)
                for k in (
                    "id",
                    "score",
                    "lexical_score",
                    "score_scope",
                    "keyword_match_count",
                    "cosine_rank",
                )
            }
            for r in rows
        ],
    }


def _rubric_totals(rows: list[dict[str, Any]], stage: str) -> dict[str, Any]:
    positive = [r for r in rows if r[stage]["reference_hit5"] is not None]
    confirmed = [r for r in positive if r["gold_confirmed"]]
    return {
        "searches": len(rows),
        "top5_duplicate_searches": sum(r[stage]["top5_duplicate_slots"] > 0 for r in rows),
        "top5_duplicate_slots": sum(r[stage]["top5_duplicate_slots"] for r in rows),
        "confirmed_forbidden_candidates": sum(len(r[stage]["forbidden_ids"]) for r in rows),
        "low_or_missing_score_candidates": sum(r[stage]["low_or_missing_score"] for r in rows),
        "reference_searches": len(positive),
        "provisional_reference_hits5": sum(
            bool(r[stage]["reference_hit5"]) for r in positive if not r["gold_confirmed"]
        ),
        "provisional_reference_hits20": sum(
            bool(r[stage]["reference_hit20"]) for r in positive if not r["gold_confirmed"]
        ),
        "confirmed_gold_searches": len(confirmed),
        "formal_hit5": (
            sum(bool(r[stage]["reference_hit5"]) for r in confirmed) / len(confirmed)
            if confirmed
            else None
        ),
    }


def evaluate_offline_rubric(snapshot: dict[str, Any], suite: dict[str, Any]) -> dict[str, Any]:
    """Reapply the current evidence filter + dedup; not an ANN/SQL or answer replay."""
    cases = suite["cases"]
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Duplicate case IDs")
    by_run = {r["id"]: r for r in snapshot["runs"]}
    sources = {s["id"]: s for s in snapshot["sources"]}
    rows, case_results = [], []
    limit = suite["policy"]["candidate_limit"]
    if limit != srch.CANDIDATE_LIMIT:
        raise ValueError("Case candidate limit differs from current engine")
    for case in cases:
        run = by_run[case["run_id"]]
        calls, searches = _saved_searches(run)
        if calls != case["search_calls"]:
            raise ValueError(f"Search arguments changed for {case['id']}")
        owner = str(run["created_by"]).removeprefix("user:")
        references = set()
        for sid in case["gold"]["turn_ids"]:
            if sid not in sources:
                raise ValueError(f"Missing reference source {sid}")
            references.add(_source_key({**sources[sid], "owner_user_id": owner}))
        confirmed = (
            case["gold"]["status"] == "confirmed" and case["gold"].get("confirmed_by_user") is True
        )
        for index, data in enumerate(searches, 1):
            if data.get("search_diagnostics", {}).get("scope") != "own":
                raise ValueError("This frozen export has no per-source admin ownership proof")
            pool = [
                {**sources[c["turn_id"]], **c, "id": c["turn_id"], "owner_user_id": owner}
                for c in data["candidate_pool"]
            ]
            immutable = json.dumps(pool, ensure_ascii=False, sort_keys=True)
            diag: dict[str, Any] = {}
            filtered = srch.filter_sources(pool, case["question"], diag)
            deduped, removed = srch._deduplicate_sources(filtered)
            after = deduped[:limit]
            if immutable != json.dumps(pool, ensure_ascii=False, sort_keys=True):
                raise ValueError("Post-filter mutated original candidate data")
            forbidden = {
                _source_key({**sources[sid], "owner_user_id": owner})
                for sid in case["gold"]["forbidden_turn_ids"]
            }
            floor = suite["policy"]["strict_vector_floor"]
            rows.append(
                {
                    "case_id": case["id"],
                    "n": case["n"],
                    "run_id": run["id"],
                    "search": index,
                    "gold_confirmed": confirmed,
                    "historical_input_review": case["historical_input_review"],
                    "before": _candidate_metrics(pool, references, forbidden, floor),
                    "after": _candidate_metrics(after, references, forbidden, floor),
                    "filter_diagnostics": diag,
                    "content_duplicates_excluded": removed,
                    "before_ids": [r["id"] for r in pool],
                    "after_ids": [r["id"] for r in after],
                    "historical_status": data.get("retrieval_status"),
                    "historical_timings_ms": data.get("search_diagnostics", {}).get("timings_ms"),
                    "r2_historical_eligibility": "unverified",
                    "r5_final_answer_use": "not_evaluated",
                    "r7_current_search_latency": "not_measured",
                }
            )
        case_results.append(
            {
                "id": case["id"],
                "run_id": run["id"],
                "searches": len(searches),
                "expected_behavior": case["expected_behavior"],
                "gold_confirmed": confirmed,
            }
        )
    return {
        "mode": "offline_postfilter_only",
        "suite_id": suite["suite_id"],
        "summary": {
            "cases": len(cases),
            "before": _rubric_totals(rows, "before"),
            "after": _rubric_totals(rows, "after"),
        },
        "case_results": case_results,
        "searches": rows,
        "rubric_coverage": {
            "R1": "Historical input annotation; current graph not rerun",
            "R2": "Historical corpus eligibility unverified; no database access",
            "R3": "Saved-candidate reference rank; confirmed gold only for formal hit5",
            "R4": "Reviewed forbidden content and equivalent copies",
            "R5": "Final answer/source handoff not replayed",
            "R6": "Cosine and lexical scores separate; low-score candidates counted",
            "R7": "Historical timing retained, current SQL/embedding latency unmeasured",
            "R8": "Same-owner/time/full-text duplicate slots",
        },
        "provisional_reference_losses": [
            {
                "case_id": r["case_id"],
                "search": r["search"],
                "before_rank": r["before"]["reference_rank"],
            }
            for r in rows
            if not r["gold_confirmed"]
            and r["before"]["reference_hit20"]
            and not r["after"]["reference_hit20"]
        ],
        "model_calls": 0,
        "embedding_calls": 0,
        "database_calls": 0,
        "fresh_searches": 0,
        "limitations": [
            "Saved <=20 post-filter candidates, not fresh retrieval of up to96",
            "Unconfirmed gold excluded from formal accuracy",
            "R2/R5/full R1 and fresh R7 need other evidence; no final-answer grading",
        ],
    }


def run_offline_rubric(args: argparse.Namespace) -> int:
    source_paths = (
        "src/agentcenter/runtime/conversation/search.py",
        "src/agentcenter/runtime/conversation/evidence_filter.py",
        "scripts/eval_conversation_search.py",
    )
    source_hashes = {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in source_paths
    }
    case_path = Path(args.cases or RUBRIC_CASES)
    suite, case_bytes = load_shared_cases(case_path)
    snapshot_path = Path(args.snapshot or ROOT / suite["snapshot"]["path"])
    snapshot_bytes = snapshot_path.read_bytes()
    if hashlib.sha256(snapshot_bytes).hexdigest() != suite["snapshot"]["sha256"]:
        raise ValueError("Frozen snapshot hash differs from shared cases; do not compare")
    report = evaluate_offline_rubric(json.loads(snapshot_bytes), suite)
    report["cases_sha256"] = hashlib.sha256(case_bytes).hexdigest()
    report["snapshot_sha256"] = suite["snapshot"]["sha256"]
    if source_hashes != {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in source_paths
    }:
        raise ValueError("Evaluation source changed during grading; retry a fresh process")
    report["source_sha256"] = source_hashes
    regressions = []
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        for field in ("cases_sha256", "snapshot_sha256"):
            if baseline[field] != report[field]:
                raise ValueError("Baseline uses different cases/snapshot; comparison refused")
        previous, current = baseline["summary"]["after"], report["summary"]["after"]
        for metric in ("top5_duplicate_slots", "confirmed_forbidden_candidates"):
            if current[metric] > previous[metric]:
                regressions.append(metric)
        old_rows = {(r["case_id"], r["search"]): r for r in baseline["searches"]}
        for row in report["searches"]:
            old = old_rows[(row["case_id"], row["search"])]
            if row["gold_confirmed"]:
                for metric in ("reference_hit5", "reference_hit20"):
                    if old["after"][metric] and not row["after"][metric]:
                        regressions.append(f"{row['case_id']}/{row['search']}:{metric}")
        if current["formal_hit5"] is not None and previous["formal_hit5"] is not None:
            if current["formal_hit5"] < previous["formal_hit5"]:
                regressions.append("formal_hit5")
        report["comparison"] = {
            "baseline": str(args.baseline),
            "previous_after": previous,
            "current_after": current,
            "regressions": regressions,
        }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"retrieval_rubric_{datetime.now():%Y%m%dT%H%M%S%f}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False))
    print("결과 파일:", path)
    return 1 if regressions and args.fail_on_regression else 0


def read_only_store(dsn: str) -> Store:
    """마이그레이션 없이 읽기 전용 Store — Store.__init__은 스키마·마이그레이션을 실행한다."""
    store = Store.__new__(Store)
    store._pg = True
    store._lock = threading.RLock()
    store._local = threading.local()
    store._sqlite_conns = {}
    store._closed = False
    # The option survives _PGConn reconnects; SET alone would apply only to the first connection.
    options = str(conninfo_to_dict(dsn).get("options") or "")
    options = (options + " -c default_transaction_read_only=on").strip()
    store._pg_conn = _PGConn(make_conninfo(dsn, options=options))
    store._pg_conn.execute("SET default_transaction_read_only = on")
    return store


class QueryVectorCache:
    """Private persistent query vectors; neither credentials nor question strings are stored."""

    def __init__(self, path: Path, owner: str, original: Any) -> None:
        self.path, self.owner, self.original = path, owner, original
        self.vectors = (
            json.loads(path.read_text(encoding="utf-8"))["vectors"] if path.exists() else {}
        )
        self.embedding_attempts = 0
        self.cache_hits = 0

    def __call__(self, base: str, key: str, model: str, org: str, query: str) -> Any:
        cache_key = hashlib.sha256(
            json.dumps([base, model, org, self.owner, query]).encode()
        ).hexdigest()
        vector = self.vectors.get(cache_key)
        if vector is not None:
            if len(vector) != 1536 or not all(math.isfinite(float(v)) for v in vector):
                raise ValueError("Invalid cached query vector")
            self.cache_hits += 1
            return vector, True
        vector, hit = self.original(base, key, model, org, query)
        self.embedding_attempts += int(not hit)
        if vector is not None:
            if len(vector) != 1536 or not all(math.isfinite(float(v)) for v in vector):
                raise ValueError("Query embedding dimension/value mismatch")
            self.vectors[cache_key] = vector
        return vector, hit

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f"{self.path.name}.{time.time_ns()}.tmp")
        temp.write_text(json.dumps({"format": 1, "vectors": self.vectors}), encoding="utf-8")
        temp.replace(self.path)


def _replay_source_metadata(
    store: Store,
    org: str,
    owner: str,
    ids: set[str],
    model: str,
    filters: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Only fingerprints/eligibility leave the DB; no full original text is exported."""
    if not ids:
        return {}
    since = (filters or {}).get("since") or None
    until = (filters or {}).get("until") or None
    rows = store._conn.execute(
        "SELECT t.id,t.occurred_at,t.content_hash,m.owner_user_id,"
        "md5(jsonb_build_array("
        "replace(replace(coalesce(t.user_text,''),chr(13)||chr(10),chr(10)),chr(13),chr(10)),"
        "replace(replace(coalesce(t.final_answer_text,''),chr(13)||chr(10),chr(10)),chr(13),chr(10))"
        ")::text) AS content_fingerprint,"
        "(SELECT count(*) FROM conversation_search_chunks k WHERE k.turn_id=t.id"
        " AND k.content_hash=t.content_hash AND k.model=? AND k.chunk_version=?) AS eligible_chunks"
        " FROM conversation_turns t JOIN connectors c ON c.id=t.connector_id"
        " AND c.organization_id=t.organization_id JOIN machines m ON m.id=c.machine_id"
        " AND m.organization_id=t.organization_id WHERE t.organization_id=?"
        " AND m.owner_user_id=? AND t.id=ANY(?::text[]) AND t.status='complete'"
        " AND t.expires_at::timestamptz>now()"
        " AND (?::text IS NULL OR t.occurred_at>=?)"
        " AND (?::text IS NULL OR t.occurred_at<?)",
        (model, CHUNK_VERSION, org, owner, sorted(ids), since, since, until, until),
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _corpus_marker(store: Store, org: str, owner: str, model: str) -> dict[str, Any]:
    row = store._conn.execute(
        "SELECT count(*) AS chunks,md5(string_agg(k.turn_id||':'||k.content_hash||':'||"
        "k.chunk_index::text,',' ORDER BY k.turn_id,k.chunk_index)) AS fingerprint"
        " FROM conversation_search_chunks k JOIN conversation_turns t ON t.id=k.turn_id"
        " JOIN connectors c ON c.id=t.connector_id AND c.organization_id=t.organization_id"
        " JOIN machines m ON m.id=c.machine_id AND m.organization_id=t.organization_id"
        " WHERE t.organization_id=? AND m.owner_user_id=? AND k.model=? AND k.chunk_version=?"
        " AND k.content_hash=t.content_hash AND t.status='complete'"
        " AND t.expires_at::timestamptz>now()",
        (org, owner, model, CHUNK_VERSION),
    ).fetchone()
    return dict(row)


def _score_live_search(
    case: dict[str, Any],
    result: dict[str, Any],
    metadata: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    candidates = result.get("candidate_pool", result.get("results", []))
    missing = [r["turn_id"] for r in candidates if r["turn_id"] not in metadata]
    rows = [
        {**metadata[r["turn_id"]], **r, "id": r["turn_id"]}
        for r in candidates
        if r["turn_id"] in metadata
    ]
    references = {_source_key(metadata[sid]) for sid in case["gold"]["turn_ids"] if sid in metadata}
    forbidden = {
        _source_key(metadata[sid]) for sid in case["gold"]["forbidden_turn_ids"] if sid in metadata
    }
    metrics = _candidate_metrics(rows, references, forbidden, 0.4)
    if case["gold"]["turn_ids"] and not references:
        # Unavailable gold is a miss, never an excuse to shrink the positive denominator.
        metrics.update(reference_hit1=False, reference_hit5=False, reference_hit20=False)
    confirmed = (
        case["gold"]["status"] == "confirmed" and case["gold"].get("confirmed_by_user") is True
    )
    diag = result.get("search_diagnostics") or {}
    times = diag.get("timings_ms") or {}
    eligible = [
        sid
        for sid in case["gold"]["turn_ids"]
        if sid in metadata and metadata[sid]["eligible_chunks"] > 0
    ]
    rubric = {
        "R1": "fail" if result.get("error") == "invalid_argument" else "pass",
        "R2": "fail" if missing else "pass" if eligible else "unverified",
        "R3": "pass" if metrics["reference_hit5"] else "fail" if confirmed else "unverified",
        "R4": "fail" if metrics["forbidden_ids"] else "pass" if forbidden else "unverified",
        "R5": "fail" if missing else "unverified",  # Final answer never executed.
        "R6": "fail" if metrics["low_or_missing_score"] else "pass",
        "R7": "pass"
        if result.get("retrieval_status") == "complete"
        and not result.get("error")
        and times.get("db_phase_ms", float("inf")) <= 4000
        else "fail",
        "R8": "unverified" if missing else "fail" if metrics["top5_duplicate_slots"] else "pass",
    }
    reasons = [key for key, state in rubric.items() if state == "fail"]
    if references and not metrics["reference_hit5"] and not confirmed:
        reasons.append("provisional_reference_not_top5")
    return {
        "case_id": case["id"],
        "n": case["n"],
        "rubric": rubric,
        "metrics": metrics,
        "eligible_reference_ids": eligible,
        "source_missing_ids": missing,
        "candidate_ids": [r["turn_id"] for r in candidates],
        "reasons": reasons,
        "error": result.get("error"),
        "error_reason": result.get("reason"),
        "retrieval_status": result.get("retrieval_status"),
        "diagnostics": diag,
        "gold_confirmed": confirmed,
        "handoff_ready": bool(rows) and not missing,
        "final_answer_use": "not_evaluated",
        "within_total_4s": times.get("total_ms", 1e9) <= 4000,
    }


def run_search_replay(args: argparse.Namespace) -> int:
    if not args.org or not args.user:
        raise ValueError(
            "Search replay requires explicit --org and --user; never pick another user"
        )
    suite, case_bytes = load_shared_cases(Path(args.cases or RUBRIC_CASES))
    if suite.get("schema_version") != 2:
        raise ValueError("Search replay requires the shared assistant-15 schema v2")
    wanted = set(args.case or [])
    cases = [c for c in suite["cases"] if not wanted or c["n"] in wanted]
    if wanted - {c["n"] for c in cases}:
        raise ValueError("Unknown case number")
    if any("day_offset" in c["search_replay"]["args"] for c in cases):
        raise ValueError("Fixed replay dates must use since/until, not a moving day_offset")
    settings = Settings().model_copy(
        update={
            "conversation_chunk_search_enabled": True,
            "conversation_chunk_rerank_enabled": False,
        }
    )
    dsn = database_dsn(settings)
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise ValueError("Search replay requires PostgreSQL")
    source_paths = (
        "src/agentcenter/runtime/conversation/search.py",
        "src/agentcenter/runtime/conversation/evidence_filter.py",
        "scripts/eval_conversation_search.py",
    )
    source_hashes = {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in source_paths}
    store = read_only_store(dsn)
    if (
        store._conn.execute("SELECT current_setting('transaction_read_only') AS ro").fetchone()[
            "ro"
        ]
        != "on"
    ):
        store.close()
        raise ValueError("Replay database is not read-only")
    original_audit, original_vector = srch._audit, srch._chunk_query_vector
    cache = QueryVectorCache(Path(args.embedding_cache), args.user, original_vector)
    rows = []
    try:
        srch._audit = lambda *a, **k: None
        srch._chunk_query_vector = cache.__call__
        corpus_before = _corpus_marker(store, args.org, args.user, settings.llm_embedding_model)
        for repeat in range(max(1, args.repeat)):
            for case in cases:
                replay = case["search_replay"]
                if not replay["enabled"]:
                    continue
                query_args = {"query": replay["query"], **replay["args"]}
                result = srch.search_conversations(
                    store,
                    settings,
                    args.org,
                    "user:" + args.user,
                    query_args,
                    admin=False,
                    echo_text=case["question"],
                )
                ids = {r["turn_id"] for r in result.get("candidate_pool", [])}
                ids.update(case["gold"]["turn_ids"])
                ids.update(case["gold"]["forbidden_turn_ids"])
                metadata = _replay_source_metadata(
                    store, args.org, args.user, ids, settings.llm_embedding_model, query_args
                )
                scored = _score_live_search(case, result, metadata)
                scored["repeat"] = repeat + 1
                scored["query_args_sha256"] = hashlib.sha256(
                    json.dumps(query_args, sort_keys=True).encode()
                ).hexdigest()
                rows.append(scored)
        corpus_after = _corpus_marker(store, args.org, args.user, settings.llm_embedding_model)
    finally:
        srch._audit, srch._chunk_query_vector = original_audit, original_vector
        store.close()
        cache.save()
    summary = {
        f"R{i}": {
            status: sum(r["rubric"][f"R{i}"] == status for r in rows)
            for status in ("pass", "fail", "unverified")
        }
        for i in range(1, 9)
    }
    confirmed = [
        r for r in rows if r["gold_confirmed"] and r["metrics"]["reference_hit5"] is not None
    ]
    report = {
        "mode": "search_replay",
        "cases_sha256": hashlib.sha256(case_bytes).hexdigest(),
        "rows": rows,
        "summary": summary,
        "searches": len(rows),
        "disabled_cases": [c["n"] for c in cases if not c["search_replay"]["enabled"]],
        "formal_hit5": sum(bool(r["metrics"]["reference_hit5"]) for r in confirmed) / len(confirmed)
        if confirmed
        else None,
        "corpus_before": corpus_before,
        "corpus_after": corpus_after,
        "corpus_stable_within_run": corpus_before == corpus_after,
        "embedding_attempts": cache.embedding_attempts,
        "embedding_cache_hits": cache.cache_hits,
        "agent_model_calls": 0,
        "rerank_model_calls": 0,
        "database_writes": 0,
        "source_sha256": source_hashes,
        "identity_sha256": hashlib.sha256(json.dumps([args.org, args.user]).encode()).hexdigest(),
        "engine_config": {
            "chunk_version": CHUNK_VERSION,
            "embedding_model": settings.llm_embedding_model,
            "search_budget_seconds": settings.conversation_search_target_seconds,
            "chunk_rerank_enabled": False,
        },
    }
    if source_hashes != {
        p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in source_paths
    }:
        raise ValueError(
            "Search/filter source changed during replay; retry with the saved query cache"
        )
    _, final_case_bytes = load_shared_cases(Path(args.cases or RUBRIC_CASES))
    if hashlib.sha256(final_case_bytes).hexdigest() != report["cases_sha256"]:
        raise ValueError("Shared cases changed during replay; retry with the saved query cache")
    regressions = []
    if args.baseline:
        old = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        if old.get("mode") != "search_replay" or old["cases_sha256"] != report["cases_sha256"]:
            raise ValueError("Search baseline mode/cases differ")
        if old["identity_sha256"] != report["identity_sha256"]:
            raise ValueError("Search baseline identity differs")
        comparable = (
            old["corpus_stable_within_run"]
            and report["corpus_stable_within_run"]
            and old["corpus_before"] == report["corpus_before"]
        )
        old_rows = {(r["case_id"], r["repeat"]): r for r in old["rows"]}
        if set(old_rows) != {(r["case_id"], r["repeat"]) for r in rows}:
            raise ValueError("Search baseline selected cases/repeats differ")
        for row in rows:
            previous = old_rows.get((row["case_id"], row["repeat"]))
            if previous is None or previous["query_args_sha256"] != row["query_args_sha256"]:
                raise ValueError("Search baseline case/query/repeat differs")
            if comparable:
                for metric in ("top5_duplicate_slots", "low_or_missing_score"):
                    if row["metrics"][metric] > previous["metrics"][metric]:
                        regressions.append(f"{row['n']}:{metric}")
                if row["gold_confirmed"] and previous["metrics"]["reference_hit5"]:
                    if not row["metrics"]["reference_hit5"]:
                        regressions.append(f"{row['n']}:formal_hit5")
        report["comparison"] = {
            "baseline": str(args.baseline),
            "same_corpus": comparable,
            "regressions": regressions,
            "note": "Corpus changes prevent causal before/after claims",
        }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"search_replay_{datetime.now():%Y%m%dT%H%M%S%f}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("| 항목 | 통과 | 실패 | 미확인 |\n|---|---:|---:|---:|")
    for name, counts in summary.items():
        print(f"| {name} | {counts['pass']} | {counts['fail']} | {counts['unverified']} |")
    for row in rows:
        if row["reasons"]:
            print(f"#{row['n']} / {row['repeat']}: " + ", ".join(row["reasons"]))
    print(f"검색{len(rows)}회 / 임베딩시도{cache.embedding_attempts} / 에이전트AI0 / 결과: {path}")
    return 1 if regressions and args.fail_on_regression else 0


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
    ap.add_argument("--cases", default="")
    ap.add_argument(
        "--offline-rubric",
        action="store_true",
        help="저장 후보에 현재 근거 필터/중복 제거만 적용; DB/모델 호출 없음",
    )
    ap.add_argument(
        "--replay-search",
        action="store_true",
        help="공용 사례 고정 검색어로 실제 검색만 재생; 에이전트AI0·질문 임베딩만",
    )
    ap.add_argument("--case", nargs="+", type=int, default=[])
    ap.add_argument(
        "--embedding-cache", default=str(ROOT / "data/eval-preprocessing/search-query-cache.json")
    )
    ap.add_argument("--snapshot", default="", help="공용 사례 해시와 일치하는 로컬 고정 로그")
    ap.add_argument("--baseline", default="", help="동일 사례/로그의 이전 offline 보고서")
    ap.add_argument("--fail-on-regression", action="store_true")
    ap.add_argument("--org", default="")
    ap.add_argument("--user", default="", help="소유자 user_id(기본: 청크가 가장 많은 사용자)")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--repeat", type=int, default=1, help="같은 질문 반복 횟수(시간 편차 확인)")
    ap.add_argument("--out", default=str(ROOT / "logs" / "eval"))
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.offline_rubric and args.replay_search:
        ap.error("Choose one of --offline-rubric/--replay-search")
    if args.replay_search:
        return run_search_replay(args)
    if args.case:
        ap.error("--case requires --replay-search")
    if args.offline_rubric:
        return run_offline_rubric(args)
    if args.snapshot or args.baseline or args.fail_on_regression:
        ap.error("--snapshot/--baseline/--fail-on-regression require --offline-rubric")

    settings = Settings()
    dsn = database_dsn(settings)
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise SystemExit("PostgreSQL 연결 정보가 필요합니다(AGENTCENTER_DATABASE_URL)")
    store = read_only_store(dsn)
    srch._audit = lambda *a, **k: None  # 평가 검색은 감사 기록을 남기지 않는다
    org, uid = (args.org, args.user) if args.org and args.user else pick_user(store)
    cases = json.loads(Path(args.cases or CASES).read_text(encoding="utf-8"))["cases"]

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
