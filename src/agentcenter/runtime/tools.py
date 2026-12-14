"""ToolRegistry — runtime_tools 로드·스키마 노출·실행 게이트 (deny-by-default).

- agent_definitions.tools allowlist에 있는 tool만 LLM에 노출한다.
  allowlist 항목은 tool id 또는 name 둘 다 허용한다(data-model은 id,
  API 예시는 name — 양쪽을 매칭).
- permission_scope: engine이 넘긴 granted_scopes 집합에 scope가 있거나
  scope가 'runtime:read'이면 실행 허용, 아니면 거부 — v1 런은 조직
  스코프라 baseline read scope만 기본 허용한다.
- requires_approval 또는 side_effect='write' → 실행하지 않고
  needs_approval outcome을 반환 — 실제 승인 행 생성·pause는 engine 책임.
- executor: 'builtin:<fn>'만 v1에서 실행. 'http'/'mcp:*'는 구조화된
  unsupported 오류 outcome을 반환한다(실제 HTTP 호출 없음).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from pydantic import BaseModel, Field

from . import storeio
from .skill_tools import SKILL_TOOL_EXECUTORS

logger = logging.getLogger("agentcenter.runtime.tools")

# v1 baseline scope — 조직 스코프 런에서 read 계열 tool은 기본 허용.
RUNTIME_READ_SCOPE = "runtime:read"


class ToolOutcome(BaseModel):
    """tool 실행 1회의 결과 — engine이 tool 메시지/이벤트로 변환한다."""

    ok: bool = True
    tool: str = ""
    content: str = ""
    error: str = ""
    needs_approval: bool = False
    latency_ms: float = 0.0
    usage: dict[str, int] = Field(default_factory=dict)
    usage_model: str = ""

    @property
    def message_content(self) -> str:
        return self.content if self.content else ("" if self.ok else f"error: {self.error}")


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return []
    return list(value) if isinstance(value, (list, tuple)) else []


def _tool_enabled(row: dict[str, Any]) -> bool:
    v = row.get("enabled", True)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def _tool_requires_approval(row: dict[str, Any]) -> bool:
    v = row.get("requires_approval", False)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def tool_needs_approval(row: dict[str, Any]) -> bool:
    """requires_approval 플래그 또는 side_effect='write' → 승인 필요."""
    return _tool_requires_approval(row) or _tool_side_effect(row) == "write"


def _tool_side_effect(row: dict[str, Any]) -> str:
    return str(row.get("side_effect") or "read").strip().lower()


# ---- 최소 JSON Schema 검증 (jsonschema 미의존 — 객체/타입/required만) ----

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, (list, tuple)),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def validate_arguments(input_schema: dict[str, Any], arguments: Any) -> list[str]:
    """input_schema(object 부분집합)에 대한 수동 검증 — 오류 문자열 목록."""
    errors: list[str] = []
    if not isinstance(input_schema, dict) or not input_schema:
        input_schema = {"type": "object", "properties": {}}
    expected = input_schema.get("type", "object")
    if expected == "object" and not isinstance(arguments, dict):
        return ["arguments must be an object"]
    if not isinstance(arguments, dict):
        return ["arguments must be an object"]

    properties = input_schema.get("properties") or {}
    if not isinstance(properties, dict):
        properties = {}
    for req in input_schema.get("required") or []:
        if req not in arguments:
            errors.append(f"missing required argument: {req}")

    additional = input_schema.get("additionalProperties", True)
    for key, value in arguments.items():
        prop = properties.get(key)
        if prop is None:
            if additional is False:
                errors.append(f"unexpected argument: {key}")
            continue
        if not isinstance(prop, dict):
            continue
        ptype = prop.get("type")
        if isinstance(ptype, list):
            ptype = next((t for t in ptype if t != "null"), None)
        check = _TYPE_CHECKS.get(str(ptype)) if ptype else None
        if check is not None and value is not None and not check(value):
            errors.append(f"argument {key}: expected {ptype}")
        if isinstance(value, str) and "enum" in prop and value not in prop["enum"]:
            errors.append(f"argument {key}: not in enum")
    return errors


class ToolQueryTimeout(TimeoutError):
    """DB 전용 조회 도구의 쿼리가 시간 제한을 넘어 DB가 중단시켰다."""


@contextmanager
def query_time_limit(store: Any, seconds: float) -> Iterator[None]:
    """블록 안 쿼리 한 문장마다 `seconds` 시간 제한을 건다(1212-LG11).

    PG는 연결 하나를 모든 스레드가 잠금으로 나눠 쓴다(`_PGConn`). 그래서
    느린 조회 하나가 다른 요청의 DB 접근까지 막는다. 시간 제한은 트랜잭션
    범위 `SET LOCAL`로 건다. 연결 전체 설정을 바꾸면 다른 스레드 문장에도
    걸린다. 자동 커밋 문장이면 `_PGConn.execute`가 중단 오류를 연결 오류로
    보고 제한 없는 새 연결로 한 번 더 실행하는데, 트랜잭션 안에서는 그
    재시도를 하지 않는다. SQLite는 진행 처리기로 기한이 지나면 중단한다.
    0 이하이거나 실제 Store가 아니면(시험용 가짜) 아무것도 하지 않는다.
    """
    pg = getattr(store, "_pg", None)
    if seconds <= 0 or not isinstance(pg, bool) or not hasattr(store, "tx"):
        yield
        return
    message = (
        f"db_query_timeout: query exceeded {seconds:g}s and was cancelled; "
        "narrow the filters (period, target) and retry"
    )
    if pg:
        try:
            with store.tx() as conn:
                conn.execute(f"SET LOCAL statement_timeout = {max(1, int(seconds * 1000))}")
                yield
        except psycopg.errors.QueryCanceled as e:
            raise ToolQueryTimeout(message) from e
        return
    conn = store._conn
    deadline = time.monotonic() + seconds
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        yield
    except sqlite3.OperationalError as e:
        if "interrupted" in str(e) and time.monotonic() > deadline:
            raise ToolQueryTimeout(message) from e
        raise
    finally:
        conn.set_progress_handler(None, 0)


def _tool_query_timeout() -> float:
    """코드에 박지 않고 설정(AGENTCENTER_RUNTIME_TOOL_QUERY_TIMEOUT_SECONDS)을 따른다."""
    from ..config import get_settings

    return float(get_settings().runtime_tool_query_timeout_seconds)


# SV09-M1 관제 조회 도구 executor → (monitoring.queries 함수 이름, 범위).
_MONITOR_EXECUTORS = {
    f"builtin:monitor_{kind}_{scope}": (fn, scope)
    for kind, fn in (
        ("sessions", "list_sessions"),
        ("runs", "list_runs"),
        ("usage", "usage_summary"),
        ("session_detail", "session_detail"),  # 2026-12-11 세션 하나의 상세
    )
    for scope in ("own", "admin")
}
_MONITOR_EXECUTORS["builtin:org_members_admin"] = ("list_members", "admin")
_MONITOR_EXECUTORS["builtin:monitor_overview_admin"] = ("org_overview", "admin")  # 1213 A2


# 인용을 대조할 원문 칸 — 읽은 턴, 검색의 검증된 인용, 시간순 목록 앞부분(2026-12-13).
_QUOTE_FIELDS = (
    "user_text",
    "final_answer_text",
    "evidence_quote",
    "snippet_user",
    "snippet_answer",
)

class ToolRegistry:
    """조직 tool 목록 + agent allowlist 노출 + 실행 게이트."""

    def __init__(
        self,
        store: Any,
        *,
        organization_id: str,
        agent_def: dict[str, Any],
        granted_scopes: set[str] | None = None,
    ) -> None:
        self._store = store
        self._org = organization_id
        self._agent = agent_def
        self._granted = set(granted_scopes or ())
        self._conversation_search: dict[str, Any] | None = None
        self._conversation_sessions: set[str] = set()
        self._conversation_sources: list[dict[str, Any]] = []
        self._conversation_candidates: dict[str, dict[str, Any]] = {}
        self._last_grounding: dict[str, Any] = {}
        # agent_def의 명시 scope 필드가 있으면 baseline에 합산한다.
        for extra in _as_list(agent_def.get("scopes") or agent_def.get("permission_scopes")):
            self._granted.add(str(extra))

        allow = {str(t) for t in _as_list(agent_def.get("tools"))}
        self._tools: dict[str, dict[str, Any]] = {}
        for row in storeio.list_runtime_tools(store, organization_id):
            if not _tool_enabled(row):
                continue
            # allowlist는 deny-by-default — 비어 있으면 어떤 tool도 노출 안 함.
            if str(row.get("id") or "") not in allow and str(row.get("name") or "") not in allow:
                continue
            name = str(row.get("name") or "")
            if name:
                self._tools[name] = row

    def export_conversation_state(self) -> dict[str, Any]:
        """대화 검색·읽은 원문 상태를 그래프 상태로 내보낸다(JSON으로 저장 가능한 값만).

        단일 챗봇 그래프는 이 값을 상태(`conversation`)에 두고 노드마다 되돌려 넣는다 — 체크포인터로
        재개해도 원문 근거 검사가 이미 읽은 원문을 알게 하려는 것(2026-12-12 1212-LG09)."""
        return {
            "search": self._conversation_search,
            "sessions": sorted(self._conversation_sessions),
            "sources": list(self._conversation_sources),
            "candidates": dict(self._conversation_candidates),
        }

    def load_conversation_state(self, data: dict[str, Any] | None) -> None:
        """export_conversation_state 값을 되돌려 넣는다. 비었으면 초기 상태로 둔다.

        상태 값은 바꾸지 않도록 목록·사전은 복사해 쓴다(읽기 도구가 이어서 추가하므로)."""
        data = data or {}
        search = data.get("search")
        self._conversation_search = search if isinstance(search, dict) else None
        self._conversation_sessions = {str(s) for s in data.get("sessions") or []}
        self._conversation_sources = list(data.get("sources") or [])
        self._conversation_candidates = dict(data.get("candidates") or {})

    def grounding_diagnostics(self) -> dict[str, Any]:
        """Counts and reason codes only: never log a private draft or source text."""
        return dict(getattr(self, "_last_grounding", {}))

    def unread_conversation_candidates(self) -> list[dict[str, Any]]:
        read = {s.get("id") for s in self._conversation_sources}
        return [r for tid, r in getattr(self, "_conversation_candidates", {}).items()
                if tid not in read]

    def conversation_feedback(self, final: bool = False) -> str:
        """원문 검사 실패 안내. final=True는 final_answer 경로(quote 주장), 아니면 글 답 경로.

        어느 인용이 틀렸는지는 위치(몇 번째·세션·턴)만 알린다 — 이 문장은 검증 이벤트에도 남으므로
        인용 글(사용자 대화 내용)은 넣지 않는다(1213-LG26)."""
        info = self.grounding_diagnostics()
        pending = self.unread_conversation_candidates()
        ids = [{"session_id": r["session_id"], "turn_id": r["turn_id"]} for r in pending[:20]]
        where = getattr(self, "_last_bad_citation", None)
        spot = ""
        if where:
            if info.get("reason") == "quote_mismatch":
                why = "그 턴의 원문과 글자 그대로 일치하지 않습니다."
            else:
                why = "이번 실행에서 읽거나 검색된 턴이 아닙니다."
            spot = f" {where[0]}번째 인용(세션 {where[1]} · 턴 {where[2]})이 {why}"
        head = "원문 검사가 통과하지 않았습니다. 사유=" + str(info.get("reason")) + "." + spot
        pool = json.dumps(ids, ensure_ascii=False)
        tail = f" 미조회 후보도 검토한 뒤 근거가 없다고 판단하세요. 미조회 후보={pool}."
        if final:
            if self.quote_options():
                return (head + " final_answer의 quote 주장은 제시된 quote_ref 선택지만 사용하세요. "
                        "quote·session_id·turn_no는 다시 작성하지 마세요. 시험 예시/계획을 "
                        "완료 기록으로 설명하지 말고, 실제 확인 범위만 답하세요." + tail)
            fix = (
                " 틀린 quote 주장은 읽은 원문에서 문장을 그대로 다시 옮기거나, 원문에 없으면 그 "
                "주장과 본문 문장을 빼고 final_answer를 다시 내세요."
            )
            return head + fix + tail
        return (
            head + " 조회한 원문이나 검색 결과의 evidence_quote만 근거로 답하고 "
            + "정확한 인용을 붙이세요." + tail
            + ' 대화 답변은 {"answer":"본문","citations":[{"session_id":"...",'
            + '"turn_no":1,"quote":"원문 그대로"}]} JSON으로도 낼 수 있습니다.'
        )

    def model_message_content(self, content: str) -> str:
        """Keep all candidate identities in valid bounded JSON, rather than cut a pool in half."""
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return content
        if isinstance(data, dict) and isinstance(data.get("turns"), list):
            # Put all bounded source identities/quote handles before potentially long text.
            # Keep valid JSON under the graph's 8000-character tool-message cap.
            turns = data["turns"]
            if any(t.get("quote_refs") for t in turns if isinstance(t, dict)):
                kept = [t for t in turns if isinstance(t, dict)][:3]
                for limit in (900, 400, 0):
                    compact = {**data, "turns": [
                        {"id": t.get("id"), "turn_no": t.get("turn_no"),
                         "quote_refs": t.get("quote_refs", []),
                         "record_kind": t.get("record_kind", "conversation"),
                         "record_kind_is_hint": True,
                         "user_text": str(t.get("user_text") or "")[:limit],
                         "final_answer_text": str(t.get("final_answer_text") or "")[:limit],
                         "text_truncated": any(len(str(t.get(f) or "")) > limit
                                               for f in ("user_text", "final_answer_text"))}
                        for t in kept],
                        "shown": len(kept), "has_more": bool(data.get("has_more"))
                        or len(turns) > len(kept)}
                    text = json.dumps(compact, ensure_ascii=False)
                    if len(text) <= 7900:
                        return text
        if not isinstance(data, dict) or "candidate_pool" not in data:
            return content
        out = {k: data[k] for k in (
            "has_more", "rerank", "candidate_count", "candidate_limit",
            "preprocess_version", "score_scope", "retrieval_status", "error",
        )
               if k in data}
        keys = ("turn_id", "session_id", "turn_no", "score", "occurred_at", "owner",
                "session_title", "session_started_at", "agent", "evidence_quote",
                "evidence_field", "evidence_start", "evidence_end", "evidence_verified",
                "rerank_score", "score_scope", "source_verification_required",
                "snippet_user", "snippet_answer", "lexical_score", "chunk_start", "chunk_end")
        results = [{k: r[k] for k in keys if k in r} for r in data.get("results", [])]
        out["candidate_columns"] = [
            "turn_id", "session_id", "turn_no", "cosine", "user", "answer",
            "session_title", "session_started_at", "agent", "session_title_truncated",
        ]
        pool = data["candidate_pool"][:20]
        for length, title_limit in ((80, 160), (40, 160), (0, 80), (0, 0)):
            out["results"] = []
            for result in results:
                item = dict(result)
                title = str(item.get("session_title") or "")
                item["session_title"] = title[:title_limit]
                item["session_title_truncated"] = len(title) > title_limit
                out["results"].append(item)
            out["candidates"] = [[r["turn_id"], r["session_id"], r["turn_no"], r["score"],
                                  str(r.get("snippet_user", ""))[:length],
                                  str(r.get("snippet_answer", ""))[:length],
                                  str(r.get("session_title") or "")[:title_limit],
                                  str(r.get("session_started_at") or "")[:40],
                                  str(r.get("agent") or "")[:40],
                                  len(str(r.get("session_title") or "")) > title_limit]
                                 for r in pool]
            text = json.dumps(out, ensure_ascii=False)
            if len(text) <= 7900:
                return text
        out["results"] = [{"turn_id": r["turn_id"], "score": r["score"]}
                          for r in data.get("results", [])]
        return json.dumps(out, ensure_ascii=False)

    def quote_options(self) -> dict[str, dict[str, Any]]:
        """Only authorized, already-read server references; never search snippets."""
        options = {}
        for source in self._conversation_sources:
            if (self._conversation_sessions
                    and source["session_id"] not in self._conversation_sessions):
                continue
            for q in source.get("quote_refs", []):
                raw = str(source.get(q["field"]) or "")
                if raw[q["start"]:q["end"]] == q["quote"]:
                    options[q["quote_ref"]] = {
                        **q, "record_kind": source.get("record_kind", "conversation")}
        return options

    @staticmethod
    def _record_kind(turn: dict[str, Any]) -> str:
        """Conservative context hints, never a replacement for semantic verification."""
        user_raw = str(turn.get("user_text") or "")
        user = user_raw[:200] + ("\n" + user_raw[-200:] if len(user_raw) > 200 else "")
        answer = str(turn.get("final_answer_text") or "")[:250]
        if re.search(r"(?:질문|문항)\s*예시|(?:예시|시험|테스트|확인할).{0,12}(?:질문|문항)", user):
            return "question_example"
        if re.search(r"유사도|정답\s*순위|청킹|검색\s*평가", user):
            return "evaluation_discussion"
        if re.search(
            r"마쳤습니다|완료했습니다|수정했습니다|해결했습니다|끝냈습니다|## 끝난 것", answer,
        ):
            return "completion_statement"
        if re.search(r"아직.{0,20}(?:시작|완료|수정).{0,10}(?:않|못)|예정|계획", answer):
            return "plan"
        if re.search(
            r"준비.{0,6}(?:요건|계정|권한|환경)|구현해야|수정\s*방향|완성되면", user + answer,
        ):
            return "plan"
        return "conversation"

    def resolve_quote_claims(
        self, claims: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Resolve only server-issued handles against authorized, already-read raw sources."""
        resolved, problems = [], []
        for claim in claims:
            item = dict(claim)
            ref = item.get("quote_ref")
            # Backward compatibility: an exact literal from a read source can be
            # converted by the server. Paraphrased or fabricated quotations never can.
            if not ref and item.get("kind") == "quote" and item.get("quote"):
                for source in self._conversation_sources:
                    if (source["session_id"] != item.get("session_id")
                            or source["turn_no"] != item.get("turn_no")):
                        continue
                    quote = str(item["quote"])
                    if not 8 <= len(quote.strip()) <= 500:
                        continue
                    for field in ("final_answer_text", "user_text"):
                        raw = str(source.get(field) or "")
                        if quote not in raw:
                            continue
                        start = raw.index(quote)
                        identity = json.dumps([source["session_id"], source["turn_no"],
                                               field, start, quote], ensure_ascii=False)
                        ref = "q:" + hashlib.sha256(identity.encode()).hexdigest()[:24]
                        source.setdefault("quote_refs", []).append({
                            "quote_ref": ref, "quote": quote, "field": field,
                            "start": start, "end": start + len(quote)})
                        item["quote_ref"] = ref
                        break
                    if ref:
                        break
            if ref:
                found = None
                for source in self._conversation_sources:
                    if (self._conversation_sessions
                            and source["session_id"] not in self._conversation_sessions):
                        continue
                    for q in source.get("quote_refs", []):
                        if q.get("quote_ref") != ref:
                            continue
                        raw = str(source.get(q["field"]) or "")
                        if raw[q["start"]:q["end"]] == q["quote"]:
                            found = {"session_id": source["session_id"],
                                     "turn_no": source["turn_no"], "quote": q["quote"]}
                if found is None or any(k in item and item[k] != v for k, v in found.items()):
                    problems.append("unknown_or_conflicting_quote_ref")
                else:
                    item.update(found)
                    kind = self.quote_options().get(ref, {}).get("record_kind")
                    if item.get("evidence_use") == "completion" and kind in {
                        "question_example", "evaluation_discussion", "plan",
                    }:
                        problems.append("example_or_plan_does_not_prove_completion")
            resolved.append(item)
        return resolved, problems

    def _attach_quote_refs(self, result: dict[str, Any]) -> None:
        """Offer up to three exact raw slices, never normalized search-chunk offsets."""
        for turn in result.get("turns", []):
            turn["record_kind"] = self._record_kind(turn)
            turn["record_kind_is_hint"] = True
            field = "final_answer_text" if turn.get("final_answer_text") else "user_text"
            raw = str(turn.get(field) or "")
            starts = [0]
            candidate = self._conversation_candidates.get(turn["id"], {})
            snippet = str(candidate.get("snippet_answer") or "")
            if snippet and snippet in raw:
                starts.append(raw.index(snippet))
            starts.extend(m.start() for m in re.finditer(
                r"(?m)^.*(?:완료|마쳤|수정|결론|해결).*$", raw
            ))
            refs = []
            for start in dict.fromkeys(starts):
                quote = raw[start:start + 160]
                if len(quote.strip()) < 8 and quote.strip() != raw.strip():
                    continue
                if not quote.strip():
                    continue
                end = start + len(quote)
                identity = json.dumps([result["session_id"], turn["id"], turn["turn_no"],
                                       field, start, end, quote], ensure_ascii=False)
                refs.append({"quote_ref": "q:" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                             "field": field, "start": start, "end": end, "quote": quote})
                if len(refs) == 3:
                    break
            turn["quote_refs"] = refs

    def ground_conversation_answer(self, answer: str) -> str:
        """Validate source identity and literal quotations independently of Markdown layout."""
        sources = [s for s in self._conversation_sources if (
            not self._conversation_sessions or s["session_id"] in self._conversation_sessions
        )]
        # 검색 결과의 검증된 인용문(evidence_quote)도 근거로 인정한다(1212-LG16). 세션 이름·시각처럼
        # 검색 결과의 세션 정보로 답할 수 있는 질문은 원문 읽기·교정 없이 끝낼 수 있다.
        # 시간순 목록의 앞부분(원문 처음 160자, 원문을 그대로 자른 글)도 인용 근거로 인정한다
        # (2026-12-13 사용자 결정). 답 전체 요약은 원문 읽기가 필요하다 — 검증 LLM이 본다.
        sources += [
            {"id": c["turn_id"], "session_id": c["session_id"], "turn_no": c["turn_no"],
             "evidence_quote": c["evidence_quote"]}
            for c in self._conversation_candidates.values() if c.get("evidence_quote")
        ]  # fmt: skip
        # 검색 후보의 미리보기는 근거로 쓰지 않는다(읽지 않은 후보 복구 흐름 유지) — 목록 것만.
        # 목록만 보고 시각·제목을 답한 글 답은 지금처럼 원문 검사 대상이 아니다(인용을 붙였을 때만).
        listed = [
            {"id": c["turn_id"], "session_id": c["session_id"], "turn_no": c["turn_no"],
             "snippet_user": c.get("snippet_user") or "",
             "snippet_answer": c.get("snippet_answer") or ""}
            for c in self._conversation_candidates.values() if c.get("listed")
        ]  # fmt: skip
        if listed and (
            sources
            or self._conversation_search is not None
            or re.search(r'"citations"|근거\s*:\s*세션', answer)
        ):
            sources += listed

        self._last_bad_citation: tuple[int, str, str] | None = None

        def finish(reason: str, rendered: str | None = None, checked: int = 0) -> str:
            self._last_grounding = {
                "reason": reason, "valid": rendered is not None, "checked_citations": checked,
                "source_count": len(sources),
                "unread_count": len(self.unread_conversation_candidates()),
            }
            if rendered is not None:
                return rendered
            if self._conversation_search and self._conversation_search.get("error"):
                return "지금은 대화 기록을 검색할 수 없습니다."
            return "질문에 답하는 원문 근거를 확인하지 못해 답변할 수 없습니다."
        if self._conversation_search is None and not sources:
            return finish("not_conversation", answer)
        structured = None
        try:
            value = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip()))
            if isinstance(value, dict) and isinstance(value.get("answer"), str):
                structured = value
        except ValueError:
            pass
        entries = []
        if structured is not None:
            if not isinstance(structured.get("citations"), list):
                return finish("missing_citations")
            for c in structured["citations"]:
                if (not isinstance(c, dict) or not isinstance(c.get("session_id"), str)
                    or type(c.get("turn_no")) is not int or not isinstance(c.get("quote"), str)):
                    return finish("invalid_citation_fields")
                entries.append((c["session_id"], str(c["turn_no"]), c["quote"]))
        else:
            # Formatting around labels, IDs, and a separate quote line carries no source meaning.
            pattern = (r"(?:세션|session(?:_id)?)[`*_\s]*[:：]?[`*_\s]*([A-Za-z0-9_-]+)"
                       r"[`*_\s·,;:/-]*(?:턴|turn(?:_no)?)[`*_\s]*[:：]?[`*_\s]*(\d+)(?!\d)")
            matches = list(re.finditer(pattern, answer))
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(answer)
                quotes = re.findall(r'["“]([^"”]{2,500})["”]', answer[match.end():end])
                if not quotes:
                    return finish("missing_quote")
                entries.extend((match[1], match[2], q) for q in quotes)
        if not entries:
            if sources:
                return finish("missing_citations")
            if self.unread_conversation_candidates():
                return finish("no_read_sources")
            return finish("search_error" if (self._conversation_search or {}).get("error")
                          else "no_candidates")
        fixed = answer
        canonical = []
        for pos, (sid, turn, quote) in enumerate(entries, 1):
            matching = [s for s in sources if s["session_id"] == sid and str(s["turn_no"]) == turn]
            if not matching:
                self._last_bad_citation = (pos, sid, turn)
                return finish("unknown_source")
            literal = None
            for source in matching:
                for field in _QUOTE_FIELDS:
                    text = str(source.get(field) or "")
                    if not quote.strip() or len(quote) > 500:
                        continue
                    if len(quote.strip()) < 8 and quote.strip() != text.strip():
                        continue
                    if quote in text:
                        literal = quote
                        break
                    # 꾸밈 기호와 공백 차이는 출처 의미가 없다: 백틱·굵게(*), 줄바꿈·연속 공백 ↔
                    # 띄어쓰기(1213-LG28 F1), 줄 앞 목록·제목·인용 표시(- 1. # >)(1213-LG28 G1 —
                    # 원문의 "**121 통과**"·"⏎- 아직"을 기호 없이 옮겨 3건 실패).
                    plain = re.sub(r"\s+", " ", re.sub(r"[`*]", "", quote).strip())
                    gap = r"\s+(?:(?:[-*+>]|#{1,6}|\d{1,3}[.)])\s+)?"
                    parts = [gap if c == " " else re.escape(c) for c in plain]
                    found = re.search(r"[`*]*" + r"[`*]*".join(parts) + r"[`*]*", text)
                    if found:
                        literal = found[0]
                        break
                if literal is not None:
                    break
            if literal is None:
                self._last_bad_citation = (pos, sid, turn)
                return finish("quote_mismatch")
            fixed = fixed.replace(quote, literal, 1)
            canonical.append(f'근거: 세션 {sid} · 턴 {turn} · "{literal}"')
        if structured is not None:
            fixed = structured["answer"] + "\n\n" + "\n".join(canonical)
        return finish("ok", fixed, len(entries))

    # ---- LLM 노출 ----

    def schemas(self) -> list[dict[str, Any]]:
        """OpenAI tools 형식 — allowlist ∩ enabled."""
        out: list[dict[str, Any]] = []
        for name, row in sorted(self._tools.items()):
            schema = storeio.loads_json(row.get("input_schema"), {})
            if not isinstance(schema, dict) or not schema:
                schema = {"type": "object", "properties": {}}
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(row.get("description") or ""),
                        "parameters": schema,
                    },
                }
            )
        return out

    def names(self) -> list[str]:
        return sorted(self._tools)

    def get(self, name: str) -> dict[str, Any] | None:
        return self._tools.get(name)

    # ---- 실행 ----

    def _scope_allowed(self, row: dict[str, Any]) -> bool:
        scope = str(row.get("permission_scope") or "").strip()
        if not scope:
            return False  # deny-by-default — scope 없는 tool은 실행 불가
        return scope == RUNTIME_READ_SCOPE or scope in self._granted

    def _needs_approval(self, row: dict[str, Any]) -> bool:
        return tool_needs_approval(row)

    def execute(
        self,
        tool_name: str,
        arguments: Any,
        *,
        run_ctx: dict[str, Any] | None = None,
    ) -> ToolOutcome:
        """tool 1회 실행 — 검증→scope→approval 게이트→executor 순."""
        t0 = time.monotonic()
        row = self._tools.get(tool_name)
        if row is None:
            # allowlist 밖 이름은 LLM이 지어낸 호출일 수 있다 — 실행 없이 오류.
            return ToolOutcome(
                ok=False,
                tool=tool_name,
                error=f"unknown or not allowed tool: {tool_name}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        if not self._scope_allowed(row):
            return ToolOutcome(
                ok=False,
                tool=tool_name,
                error=f"permission denied for scope: {row.get('permission_scope')}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        if self._needs_approval(row):
            return ToolOutcome(
                ok=True,
                tool=tool_name,
                needs_approval=True,
                latency_ms=(time.monotonic() - t0) * 1000,
            )

        schema = storeio.loads_json(row.get("input_schema"), {})
        errors = validate_arguments(schema if isinstance(schema, dict) else {}, arguments)
        if errors:
            return ToolOutcome(
                ok=False,
                tool=tool_name,
                error="; ".join(errors),
                latency_ms=(time.monotonic() - t0) * 1000,
            )

        args = arguments if isinstance(arguments, dict) else {}
        executor = str(row.get("executor") or "")
        try:
            content = self._dispatch(executor, args, row, run_ctx or {})
        except NotImplementedError:
            out = ToolOutcome(
                ok=False,
                tool=tool_name,
                error=f"not_implemented: {executor}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        except Exception as e:  # tool 예외는 모델에 오류 결과로 피드백 — 런을 죽이지 않는다
            logger.warning("runtime tool %s failed: %s", tool_name, e)
            out = ToolOutcome(
                ok=False,
                tool=tool_name,
                error=f"{type(e).__name__}: {e}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        else:
            rerank = (
                content.get("rerank", {}) if isinstance(content, dict)
                and executor in {
                    "builtin:conversation_search_own", "builtin:conversation_search_admin"
                }
                else {}
            )
            text = (
                content
                if isinstance(content, str)
                else json.dumps(content, ensure_ascii=False, default=str)
            )
            out = ToolOutcome(
                ok=not (executor in {"builtin:conversation_search_own",
                                     "builtin:conversation_search_admin"}
                        and isinstance(content, dict) and bool(content.get("error"))),
                tool=tool_name,
                content=text,
                error=str(content.get("error") or "") if isinstance(content, dict) else "",
                latency_ms=(time.monotonic() - t0) * 1000,
                usage=rerank.get("usage", {}),
                usage_model=str(rerank.get("model") or ""),
            )
        return out

    # ---- builtin executors ----

    def _resolve_session_title(self, value: str) -> str:
        """session_id 자리에 세션 제목이 오면 이미 찾은 후보 중 그 제목의 세션 id로 바꾼다.

        모델이 앞 답에 나온 제목("261212_벡터DB작업")을 id로 넣어 헛호출을 반복했다(2026-12-14
        스모크 51번 2회 모두). 허용된 후보 안에서만 바꾸므로 권한 범위는 같다. 후보 id이거나
        제목이 하나로 정해지지 않으면 그대로 둔다(id 형식은 수집 클라이언트마다 다를 수 있다)."""
        rows = list(self._conversation_candidates.values())
        if any(r["session_id"] == value for r in rows):
            return value
        title = " ".join(value.split())
        ids = {r["session_id"] for r in rows
               if " ".join(str(r.get("session_title") or "").split()) == title}  # fmt: skip
        return ids.pop() if len(ids) == 1 else value

    def _dispatch(
        self,
        executor: str,
        args: dict[str, Any],
        row: dict[str, Any],
        run_ctx: dict[str, Any],
    ) -> Any:
        if executor == "builtin:echo":
            return {"echo": args}
        if executor in {"builtin:conversation_read_own", "builtin:conversation_read_admin"}:
            from .conversation.queries import read_conversation

            session_id = self._resolve_session_title(str(args.get("session_id") or ""))
            turn_ids = args.get("turn_ids")
            rows = [
                r for r in self._conversation_candidates.values() if r["session_id"] == session_id
            ]
            candidates = [r["turn_id"] for r in rows]
            if self._conversation_search is not None and not candidates:
                return {"session_id": session_id, "turns": [], "has_more": False}
            if candidates:
                if turn_ids is None:
                    turn_ids = candidates
                else:
                    # 모델이 turn_id 대신 턴 번호("104")를 넣는 실수 — 같은 세션 후보의 턴 번호면
                    # 그 후보의 turn_id로 바꾼다. 이미 허용된 후보 안에서만 바꾸므로 권한은 같다
                    # (1213-LG26, 재시작 확인에서 같은 실패를 5회 반복).
                    by_no = {str(r.get("turn_no")): r["turn_id"] for r in rows}
                    turn_ids = [t if t in candidates else by_no.get(str(t), t) for t in turn_ids]
                    if any(t not in candidates for t in turn_ids):
                        raise ValueError(
                            "read the searched candidate turn_ids only — turn_ids에는 검색·목록 "
                            "결과의 turn_id(32자 id)를 넣으세요"
                        )
            with query_time_limit(self._store, _tool_query_timeout()):
                result = read_conversation(
                    self._store,
                    self._org,
                    str(run_ctx.get("actor") or ""),
                    session_id,
                    admin=executor.endswith("_admin"),
                    turn_ids=turn_ids,
                )
            # 검색 결과에만 걸던 근거 걸러내기를 원문 읽기에도 건다 — 목록·읽기 경로로 들어온 평가
            # 보고 턴을 근거로 썼다(2026-12-14 스모크 50번, 2fede55f). 기준은 검색과 같다:
            # 질문 원문을 담은 턴은 항상, 평가 보고·질문 목록 턴은 다른 턴이 남을 때만 뺀다.
            from .conversation.evidence_filter import filter_sources

            diag: dict[str, Any] = {}
            turns = list(result.get("turns") or [])
            result["turns"] = filter_sources(turns, str(run_ctx.get("question") or ""), diag)
            if diag:
                result["excluded_turns"] = {**diag, "reason": "질문 원문·평가 보고·질문 목록 턴"}
            self._attach_quote_refs(result)
            self._conversation_sources.extend(
                {**turn, "session_id": result["session_id"]} for turn in result.get("turns", [])
            )
            return result
        if executor in {"builtin:conversation_search_own", "builtin:conversation_search_admin"}:
            from ..config import get_settings
            from .conversation.search import search_conversations

            result = search_conversations(
                self._store,
                get_settings(),
                self._org,
                str(run_ctx.get("actor") or ""),
                args,
                admin=executor.endswith("_admin"),
                echo_text=str(run_ctx.get("question") or ""),
            )
            self._conversation_search = result
            for candidate in result.get("candidate_pool", result.get("results", [])):
                kept = self._conversation_candidates.get(candidate["turn_id"]) or {}
                merged = dict(candidate)
                if kept.get("evidence_quote"):  # 앞 검색에서 검증된 인용은 잃지 않는다
                    merged["evidence_quote"] = kept["evidence_quote"]
                self._conversation_candidates[candidate["turn_id"]] = merged
                self._conversation_sessions.add(candidate["session_id"])
            # 재정렬이 낸 인용문은 search.py가 원문에 글자 그대로 있는지 확인한 뒤에만 남는다
            # (`_rerank`의 quote in source). 그래서 원문 읽기 없이도 인용 근거로 쓴다(1212-LG16).
            for r in result.get("results", []):
                quote = str(r.get("evidence_quote") or "")
                if quote:
                    entry = self._conversation_candidates.setdefault(
                        r["turn_id"],
                        {"turn_id": r["turn_id"], "session_id": r["session_id"],
                         "turn_no": r["turn_no"]},
                    )  # fmt: skip
                    entry["evidence_quote"] = quote
                    self._conversation_sessions.add(r["session_id"])
            return result
        if executor in {"builtin:conversation_list_turns_own",
                        "builtin:conversation_list_turns_admin"}:  # fmt: skip
            from .conversation.listing import list_turns

            with query_time_limit(self._store, _tool_query_timeout()):
                listed = list_turns(
                    self._store, self._org, str(run_ctx.get("actor") or ""), args,
                    scope="admin" if executor.endswith("_admin") else "own",
                )  # fmt: skip
            # 목록에 나온 턴은 원문 읽기 대상 후보가 된다(검색 뒤에도 읽을 수 있게).
            for t in listed.get("turns", []):
                entry = self._conversation_candidates.setdefault(
                    t["turn_id"],
                    {"turn_id": t["turn_id"], "session_id": t["session_id"],
                     "turn_no": t["turn_no"]},
                )  # fmt: skip
                entry["listed"] = True
                for k in ("session_title", "occurred_at", "snippet_user", "snippet_answer"):
                    if t.get(k):
                        entry[k] = str(t[k])
                self._conversation_sessions.add(t["session_id"])
            return listed
        if executor in _MONITOR_EXECUTORS:
            from .monitoring import queries as monitoring

            name, scope = _MONITOR_EXECUTORS[executor]
            fn = getattr(monitoring, name)
            actor = str(run_ctx.get("actor") or "")
            with query_time_limit(self._store, _tool_query_timeout()):
                result = fn(self._store, self._org, actor, args, scope=scope)
            if scope == "admin":
                # 1213 — 관제 관리자 도구도 대화 관리자 도구처럼 조회 사실을 남긴다(내용·결과 제외).
                storeio.record_audit(
                    self._store,
                    "monitor_admin_query",
                    organization_id=self._org,
                    actor_id=actor,
                    details={"tool": executor.removeprefix("builtin:"),
                             "owner": str(args.get("owner") or "")},
                )  # fmt: skip
            return result
        if executor in SKILL_TOOL_EXECUTORS:
            from .skill_tools import run as skill_run

            actor = str(run_ctx.get("actor") or "")
            with query_time_limit(self._store, _tool_query_timeout()):
                return skill_run(self._store, self._org, actor, executor, args)
        if executor.startswith("builtin:"):
            raise ValueError(f"unknown builtin executor: {executor}")
        if executor == "http" or executor.startswith("mcp:"):
            raise ValueError(f"unsupported executor in v1: {executor}")
        raise ValueError(f"unknown executor: {executor}")
