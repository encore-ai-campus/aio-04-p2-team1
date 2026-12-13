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

import json
import logging
import re
import time
from typing import Any

from pydantic import BaseModel, Field

from . import storeio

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
        return self.content if self.ok else f"error: {self.error}"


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

    def grounding_diagnostics(self) -> dict[str, Any]:
        """Counts and reason codes only: never log a private draft or source text."""
        return dict(getattr(self, "_last_grounding", {}))

    def unread_conversation_candidates(self) -> list[dict[str, Any]]:
        read = {s.get("id") for s in self._conversation_sources}
        return [r for tid, r in getattr(self, "_conversation_candidates", {}).items()
                if tid not in read]

    def conversation_feedback(self) -> str:
        info = self.grounding_diagnostics()
        pending = self.unread_conversation_candidates()
        ids = [{"session_id": r["session_id"], "turn_id": r["turn_id"]} for r in pending[:20]]
        return (
            "원문 검사가 통과하지 않았습니다. 사유=" + str(info.get("reason"))
            + ". 조회한 원문만 근거로 답하고 정확한 인용을 붙이세요. "
            + "미조회 후보도 검토한 뒤 근거가 없다고 판단하세요. 미조회 후보="
            + json.dumps(ids, ensure_ascii=False)
            + '. 대화 답변은 {"answer":"본문","citations":[{"session_id":"...",'
            + '"turn_no":1,"quote":"원문 그대로"}]} JSON으로도 낼 수 있습니다.'
        )

    def model_message_content(self, content: str) -> str:
        """Keep all candidate identities in valid bounded JSON, rather than cut a pool in half."""
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return content
        if not isinstance(data, dict) or "candidate_pool" not in data:
            return content
        out = {k: data[k] for k in ("has_more", "rerank", "candidate_count", "candidate_limit")
               if k in data}
        keys = ("turn_id", "session_id", "turn_no", "score", "occurred_at", "owner",
                "session_title", "snippet_user", "snippet_answer")
        out["results"] = [{k: r[k] for k in keys if k in r} for r in data.get("results", [])]
        out["candidate_columns"] = [
            "turn_id", "session_id", "turn_no", "cosine", "user", "answer"
        ]
        pool = data["candidate_pool"][:20]
        for length in (80, 40, 0):
            out["candidates"] = [[r["turn_id"], r["session_id"], r["turn_no"], r["score"],
                                  str(r.get("snippet_user", ""))[:length],
                                  str(r.get("snippet_answer", ""))[:length]] for r in pool]
            text = json.dumps(out, ensure_ascii=False)
            if len(text) <= 7900:
                return text
        out["results"] = [{"turn_id": r["turn_id"], "score": r["score"]}
                          for r in data.get("results", [])]
        return json.dumps(out, ensure_ascii=False)

    def ground_conversation_answer(self, answer: str) -> str:
        """Validate source identity and literal quotations independently of Markdown layout."""
        sources = [s for s in self._conversation_sources if (
            not self._conversation_sessions or s["session_id"] in self._conversation_sessions
        )]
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
        for sid, turn, quote in entries:
            matching = [s for s in sources if s["session_id"] == sid and str(s["turn_no"]) == turn]
            if not matching:
                return finish("unknown_source")
            literal = None
            for source in matching:
                for field in ("user_text", "final_answer_text"):
                    text = str(source.get(field) or "")
                    if not quote.strip() or len(quote) > 500:
                        continue
                    if len(quote.strip()) < 8 and quote.strip() != text.strip():
                        continue
                    if quote in text:
                        literal = quote
                        break
                    plain = quote.replace("`", "")
                    found = re.search(r"`*" + r"`*".join(re.escape(c) for c in plain) + r"`*", text)
                    if found:
                        literal = found[0]
                        break
                if literal is not None:
                    break
            if literal is None:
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
                ok=True,
                tool=tool_name,
                content=text,
                latency_ms=(time.monotonic() - t0) * 1000,
                usage=rerank.get("usage", {}),
                usage_model=str(rerank.get("model") or ""),
            )
        return out

    # ---- builtin executors ----

    def _dispatch(
        self,
        executor: str,
        args: dict[str, Any],
        row: dict[str, Any],
        run_ctx: dict[str, Any],
    ) -> Any:
        if executor == "builtin:echo":
            return {"echo": args}
        if executor == "builtin:rag_search":
            return self._rag_search(args, run_ctx)
        if executor in {"builtin:conversation_read_own", "builtin:conversation_read_admin"}:
            from .conversation.queries import read_conversation

            session_id = str(args.get("session_id") or "")
            turn_ids = args.get("turn_ids")
            candidates = [r["turn_id"] for r in self._conversation_candidates.values()
                          if r["session_id"] == session_id]
            if self._conversation_search is not None and not candidates:
                return {"session_id": session_id, "turns": [], "has_more": False}
            if candidates:
                if turn_ids is None:
                    turn_ids = candidates
                elif any(t not in candidates for t in turn_ids):
                    raise ValueError("read the searched candidate turn_ids only")
            result = read_conversation(
                self._store,
                self._org,
                str(run_ctx.get("actor") or ""),
                session_id,
                admin=executor.endswith("_admin"),
                turn_ids=turn_ids,
            )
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
            )
            self._conversation_search = result
            for candidate in result.get("candidate_pool", result.get("results", [])):
                self._conversation_candidates[candidate["turn_id"]] = candidate
                self._conversation_sessions.add(candidate["session_id"])
            return result
        if executor in _MONITOR_EXECUTORS:
            from .monitoring import queries as monitoring

            name, scope = _MONITOR_EXECUTORS[executor]
            fn = getattr(monitoring, name)
            return fn(self._store, self._org, str(run_ctx.get("actor") or ""), args, scope=scope)
        from . import skill_tools  # 지연 import — 서비스 모듈과의 순환을 피한다

        if executor in skill_tools.SKILL_TOOL_EXECUTORS:
            return skill_tools.run(
                self._store, self._org, str(run_ctx.get("actor") or ""), executor, args
            )
        if executor.startswith("builtin:"):
            raise ValueError(f"unknown builtin executor: {executor}")
        if executor == "http" or executor.startswith("mcp:"):
            raise ValueError(f"unsupported executor in v1: {executor}")
        raise ValueError(f"unknown executor: {executor}")

    def _rag_search(
        self, args: dict[str, Any], run_ctx: dict[str, Any]
    ) -> dict[str, Any]:
        """builtin:rag_search — 쿼리 임베딩 → 코사인 검색 → top-k.

        임베딩/검색 실패는 빈 results로 degrade — 도구 자체는 ok=True를
        반환해 모델이 '근거 없음'으로 답할 수 있게 한다."""
        from . import rag

        query = str(
            args.get("query") or args.get("q") or args.get("text") or ""
        ).strip()
        if not query:
            return {"query": "", "results": []}
        try:
            top_k = int(args.get("top_k") or args.get("k") or rag.DEFAULT_TOP_K)
        except (TypeError, ValueError):
            top_k = rag.DEFAULT_TOP_K
        try:
            threshold = float(args.get("threshold") or 0.0)
        except (TypeError, ValueError):
            threshold = 0.0
        org = str((run_ctx or {}).get("organization_id") or self._org)
        vec = rag.embed_query(query)
        hits = (
            rag.search_corpus(
                self._store, org, vec, top_k=max(0, top_k), threshold=threshold
            )
            if vec
            else []
        )
        return {
            "query": query,
            "results": [
                {
                    "chunk_id": h["chunk_id"],
                    "document_id": h["document_id"],
                    "score": h["score"],
                    "text": str(h.get("content") or "")[: rag.SNIPPET_LEN],
                }
                for h in hits
            ],
        }
