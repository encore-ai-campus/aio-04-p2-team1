"""챗봇 사례 평가 — 공통 사례 파일로 실제 그래프를 돌리고, 저장된 실행 기록으로 G 항목을 채점한다.

1213-LG29 시험 분리 전략: 단위 시험(가짜 AI)은 pytest, 그래프·프롬프트를 바꾸면 스모크(대표 5문항),
마일스톤·병합 전에만 전체(15문항). 채점 기준만 바꿨으면 rescore로 저장된 기록을 다시 채점한다.

실행(저장소 루트. run은 API·데모 워커가 떠 있어야 함):
    python scripts/eval_assistant_cases.py run --smoke --repeat 2 \\
        --operator-token <operator 토큰 파일> --viewer-token <viewer 토큰 파일>
    python scripts/eval_assistant_cases.py run --full --operator-token ... --viewer-token ...
    python scripts/eval_assistant_cases.py rescore logs/eval/assistant_cases_<시각>.json
    python scripts/eval_assistant_cases.py rescore --runs <1번 실행 ID>,<2번 실행 ID>,...

- run은 사례마다 실제 AI를 부른다(스모크 5문항 ≈ AI 9~14회). rescore는 AI를 부르지 않는다.
- 같은 `session` 글자의 사례는 한 대화 세션에서 차례대로 묻는다(반복마다 새 세션).
- 채점(28번 §3.1): G1 근거 표시·G6 근거 출처·G8 도구 선택·G10 정직한 실패는 코드 판정,
  G11 시간·AI 호출은 기록(잠정 기준 초과만 표시), G2·G4·G5는 '사람 확인'.
- DB는 읽기 전용 연결(Store 초기화·자동 마이그레이션 없음). 출력은 요약표와 실패 문항만이고
  답 전문은 결과 JSON(`logs/eval/`, 저장소에 올리지 않음)에만 둔다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from scripts.eval_assistant_graph import KST, TERMINAL, Api  # noqa: E402

CASES = REPO / "scripts" / "eval_cases" / "assistant_15_cases.json"
OUT_DIR = REPO / "logs" / "eval"
CITE_HEAD = "\n근거\n"
CLARIFY_MARK = "알려 주세요"
NOT_FOUND = ("찾지 못", "확인하지 못", "언급된 적이 없", "기록이 없", "없습니다")
AI_LIMIT = {"answer": 2, "not_found": 2, "followup": 4, "clarify": 0}  # G11 잠정(28번 §3.1)
_QUOTE = re.compile(r'· "(.{12,}?)"?$')
_ID = re.compile(r'"(?:turn_id|id)":\s*"([0-9a-f]{32})"')


# ---- 사례 ----


def load_cases(path: Path, *, smoke: bool, only: str = "") -> list[dict[str, Any]]:
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    if only:
        wanted = {int(x) for x in only.split(",") if x.strip()}
        return [c for c in cases if c["n"] in wanted]
    return [c for c in cases if c.get("smoke")] if smoke else cases


# ---- 실행(실제 AI) ----


def ask(api: Api, agent_id: str, task: str, session_id: str, timeout: float = 240) -> dict:
    body: dict[str, Any] = {"agent_id": agent_id, "task": task}
    if session_id:
        body["session_id"] = session_id
    st, res = api.call("viewer", "POST", "/runtime/runs", body)
    run_id = str(res.get("run_id") or "")
    t0 = time.time()
    while run_id and time.time() - t0 < timeout:
        _, run = api.call("viewer", "GET", f"/runtime/runs/{run_id}")
        if run.get("status") in TERMINAL:
            break
        time.sleep(2)
    return {"start_status": st, "run_id": run_id, "session_id": str(res.get("session_id") or "")}


def run_cases(api: Api, agent_id: str, cases: list[dict], repeat: int) -> list[dict]:
    rows = []
    for rep in range(1, repeat + 1):
        sessions: dict[str, str] = {}
        for case in cases:
            group = str(case.get("session") or case["n"])
            got = ask(api, agent_id, case["question"], sessions.get(group, ""))
            sessions.setdefault(group, got["session_id"])
            rows.append({"n": case["n"], "repeat": rep, **got})
            print(f"  {rep}회 {case['n']:>2}번 run={got['run_id'][:8]}", flush=True)
    return rows


# ---- 실행 기록 읽기(DB 읽기 전용) ----


def connect() -> Any:
    import psycopg

    from agentcenter.config import Settings, database_dsn

    conn = psycopg.connect(database_dsn(Settings()))
    conn.execute("SET default_transaction_read_only = on")
    return conn


def _payload(p: Any) -> dict[str, Any]:
    return p if isinstance(p, dict) else json.loads(p or "{}")


def fetch_run(conn: Any, run_id: str) -> dict[str, Any]:
    run = conn.execute(
        "select created_at, updated_at, status from runs where id=%s", (run_id,)
    ).fetchone()
    if run is None:
        return {"run_id": run_id, "status": "missing"}
    secs = (datetime.fromisoformat(str(run[1])) - datetime.fromisoformat(str(run[0]))).seconds
    events = conn.execute(
        "select type, payload from events where resolved_run_id=%s order by created_at", (run_id,)
    ).fetchall()
    tools, agent_ai, verify_ai, seen = [], 0, 0, set()
    for ty, raw in events:
        p = _payload(raw)
        if ty == "runtime.tool_call":
            tools.append(str(p.get("tool") or ""))
        elif ty == "runtime.llm_call":
            agent_ai += p.get("stage") == "agent"
            verify_ai += p.get("stage") != "agent"
        elif ty == "runtime.tool_result" and str(p.get("tool", "")).startswith("conversation_"):
            seen.update(_ID.findall(str(p.get("result_excerpt") or "")))
    answer = conn.execute(
        "select content from runtime_messages where run_id=%s and role='assistant' "
        "and content<>'' order by seq desc limit 1",
        (run_id,),
    ).fetchone()
    text = str(answer[0]) if answer else ""
    return {
        "run_id": run_id, "status": run[2], "secs": secs, "tools": tools,
        "agent_ai": agent_ai, "verify_ai": verify_ai, "answer": text,
        "cited": cited_turns(conn, text, seen), "seen": sorted(seen),
    }  # fmt: skip


def cited_turns(conn: Any, answer: str, seen: set[str] | None = None) -> list[dict[str, Any]]:
    """근거 줄의 인용 문장으로 원문 턴을 찾는다(턴 ID는 답에 없다).

    같은 내용이 세션 ID 2개로 수집된 경우가 있어, 이번 실행이 읽은 턴을 먼저 고른다."""
    out = []
    for line in answer.partition(CITE_HEAD)[2].splitlines():
        m = _QUOTE.search(line.strip())
        if not m:
            continue
        snippet = " ".join(m.group(1).split())[:50]
        rows = conn.execute(
            "select id, user_text, final_answer_text from conversation_turns "
            "where strpos(regexp_replace(final_answer_text, '\\s+', ' ', 'g'), %s) > 0 limit 5",
            (snippet,),
        ).fetchall()
        row = next((r for r in rows if r[0] in (seen or set())), rows[0] if rows else None)
        out.append(
            {"turn_id": row[0], "user_text": row[1], "final_answer_text": row[2]}
            if row
            else {"turn_id": "", "snippet": snippet}
        )
    return out


# ---- 채점(순수 함수) ----


def score(case: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
    """한 실행의 G 항목 판정 — 통과·실패·해당 없음·사람 확인. 필수 코드 항목이 모두 통과면 pass."""
    from agentcenter.runtime.conversation.evidence_filter import is_eval_report, is_question_list

    expected = str(case.get("expected") or "answer")
    answer, tools = str(rec.get("answer") or ""), list(rec.get("tools") or [])
    cited = list(rec.get("cited") or [])
    has_cite = CITE_HEAD in answer
    g: dict[str, str] = {}
    why: list[str] = []
    if expected == "clarify":
        ok = not tools and CLARIFY_MARK in answer
        g["G10"] = "통과" if ok else "실패"
        g["G1"] = g["G6"] = "해당 없음"
        if not ok:
            why.append("되묻지 않음")
    elif expected == "not_found":
        ok = any(m in answer for m in NOT_FOUND) and not has_cite
        g["G10"] = "통과" if ok else "실패"
        g["G1"] = "해당 없음"
        if not ok:
            why.append("없는 내용을 '있음'으로 답하거나 근거를 붙임")
    else:
        g["G1"] = "통과" if has_cite or any(m in answer for m in NOT_FOUND) else "실패"
        g["G10"] = "해당 없음"
        if g["G1"] == "실패":
            why.append("근거 줄 없음")
    if expected != "clarify":
        bad = {str(t) for t in case.get("forbidden_turn_ids") or []}
        banned = [c["turn_id"][:8] for c in cited if c.get("turn_id") and (
            c["turn_id"] in bad or is_question_list(c) or is_eval_report(c))]  # fmt: skip
        refs = {str(t) for t in case.get("reference_turn_ids") or []}
        if banned:
            g["G6"] = "실패"
            why.append("금지 근거 " + ",".join(banned))
        elif refs and cited:
            hit = any(c.get("turn_id") in refs for c in cited)
            confirmed = case.get("gold_status") == "confirmed"
            # 사용자가 확정한 정답 턴이 아니면 놓친 것만으로 실패라 하지 않는다(임시 참조)
            g["G6"] = "통과" if hit else ("실패" if confirmed else "사람 확인")
            if not hit and confirmed:
                why.append("확정 정답 근거를 쓰지 않음")
        else:
            g["G6"] = "사람 확인" if cited else "해당 없음"
    prefixes = tuple(case.get("forbidden_tools") or [])
    wrong = [t for t in tools if prefixes and t.startswith(prefixes)]
    if expected == "clarify" and tools:
        wrong = tools
    g["G8"] = "실패" if wrong else "통과"
    if wrong:
        why.append("불필요한 도구 " + ",".join(sorted(set(wrong))))
    over = int(rec.get("agent_ai") or 0) > AI_LIMIT.get(expected, 4)
    g["G11"] = f"{rec.get('secs', 0)}초·AI {rec.get('agent_ai', 0)}+{rec.get('verify_ai', 0)}회" + (
        " (초과)" if over else ""
    )
    for k in ("G2", "G4", "G5"):
        g[k] = "사람 확인"
    machine = [g[k] for k in ("G1", "G6", "G8", "G10")]
    status_ok = rec.get("status") == "completed"
    return {"pass": status_ok and "실패" not in machine, "g": g, "why": why}


def summarize(cases: list[dict], scored: list[dict]) -> list[str]:
    by_n: dict[int, list[dict]] = defaultdict(list)
    for s in scored:
        by_n[s["n"]].append(s)
    lines = [
        "| # | 통과/반복 | G1 | G6 | G8 | G10 | G11 | 실패 이유 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for case in cases:
        rows = by_n.get(case["n"], [])
        if not rows:
            continue
        last = rows[-1]
        reasons = sorted({w for r in rows for w in r["why"]})
        g = last["g"]
        lines.append(
            f"| {case['n']} | {sum(r['pass'] for r in rows)}/{len(rows)} | {g['G1']} | {g['G6']} | "
            f"{g['G8']} | {g['G10']} | {g['G11']} | {'; '.join(reasons)} |"
        )
    total = len(scored)
    passed = sum(s["pass"] for s in scored)
    secs = sorted(int(s.get("secs") or 0) for s in scored)
    ai = [int(s.get("agent_ai") or 0) for s in scored]
    if total:
        lines.append(
            f"\n코드 항목 통과 {passed}/{total} ({passed * 100 // total}%) · 시간 중앙값 "
            f"{secs[len(secs) // 2]}초 · 에이전트 AI 평균 {sum(ai) / total:.1f}회 · "
            "G2·G4·G5는 사람 확인"
        )
    return lines


def score_rows(conn: Any, cases: list[dict], rows: list[dict]) -> list[dict]:
    by_n = {c["n"]: c for c in cases}
    scored = []
    for row in rows:
        rec = fetch_run(conn, row["run_id"])
        scored.append({**row, **rec, **score(by_n[row["n"]], rec)})
    return scored


# ---- 진입점 ----


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    size = run.add_mutually_exclusive_group(required=True)
    size.add_argument("--smoke", action="store_true")
    size.add_argument("--full", action="store_true")
    size.add_argument("--only", default="", help="사례 번호 쉼표 목록")
    run.add_argument("--repeat", type=int, default=1)
    run.add_argument("--base", default="http://127.0.0.1:8000")
    run.add_argument("--agent-id", default="", help="생략하면 operator로 단일 에이전트 확인")
    run.add_argument("--operator-token", required=True)
    run.add_argument("--viewer-token", required=True)
    re_ = sub.add_parser("rescore")
    re_.add_argument("result", nargs="?", default="")
    re_.add_argument("--runs", default="", help="실행 ID 쉼표 목록(사례 1번부터 순서대로)")
    for p in (run, re_):
        p.add_argument("--cases", default=str(CASES))
    args = ap.parse_args(argv)

    if args.cmd == "run":
        cases = load_cases(Path(args.cases), smoke=args.smoke, only=args.only)
        api = Api(args.base, token_files={
            "operator": Path(args.operator_token), "viewer": Path(args.viewer_token)})  # fmt: skip
        agent_id = args.agent_id
        if not agent_id:
            _, ens = api.call("operator", "POST", "/runtime/conversation-agents/ensure", {})
            agent_id = str(ens["assistant"]["id"])
        rows = run_cases(api, agent_id, cases, max(1, args.repeat))
        time.sleep(3)  # 마지막 이벤트 저장 대기
    else:
        cases = load_cases(Path(args.cases), smoke=False)
        if args.result:
            rows = json.loads(Path(args.result).read_text(encoding="utf-8"))["rows"]
        else:
            ids = [x.strip() for x in args.runs.split(",") if x.strip()]
            pairs = zip(cases, ids, strict=False)
            rows = [{"n": c["n"], "repeat": 1, "run_id": r} for c, r in pairs]
        cases = [c for c in cases if c["n"] in {r["n"] for r in rows}]
    with connect() as conn:
        scored = score_rows(conn, cases, rows)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"assistant_cases_{datetime.now(KST):%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps({"cases": args.cases, "rows": scored}, ensure_ascii=False, indent=1),
                   encoding="utf-8")  # fmt: skip
    print("\n".join(summarize(cases, scored)))
    print(f"결과(답 전문 포함, 저장소 밖): {out.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
