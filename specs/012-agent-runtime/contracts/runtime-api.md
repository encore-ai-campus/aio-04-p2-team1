# Contracts — Spec 012 Agent Runtime Module

모든 엔드포인트 `/api/v1` 접두사, 세션 인증(`require_org`, min_role 명시), 에러 형식 `{error:{code,message,request_id,details}}`, 변경 POST는 `Idempotency-Key` 필수. 조회는 cursor 페이지네이션(`limit`/`cursor`).

## Agent Definitions

### POST /runtime/agents

요청:
```json
{
  "name": "support-agent",
  "description": "고객 지원 에이전트",
  "system_prompt": "당신은 ...",
  "model": "gpt-4o-mini",
  "tools": ["search_docs", "get_ticket"],
  "step_budget": 10,
  "memory_policy": "session",
  "graph": null
}
```
응답 `201`: 생성된 agent definition (version=1). `Idempotency-Key` 필수, operator+.

### GET /runtime/agents

`?org_id=&enabled=` → `{items: [...], next_cursor}` viewer+.

### GET /runtime/agents/{id}

단건 조회. viewer+.

### PATCH /runtime/agents/{id}

부분 수정 — 변경 시 `version` 증가, 기존 run은 생성 시점 version 스냅샷 사용. operator+. `Idempotency-Key` 필수.

### DELETE /runtime/agents/{id}

soft delete(`enabled=false` + deleted 마킹 없이 비활성). operator+.

## Tools

### POST /runtime/tools

```json
{
  "name": "search_docs",
  "description": "코퍼스에서 문서 검색",
  "input_schema": {"type":"object","properties":{"query":{"type":"string"}},"required":["query"]},
  "executor": "builtin:rag_search",
  "permission_scope": "corpus:read",
  "requires_approval": false,
  "side_effect": "read"
}
```
응답 `201`. `side_effect=write`이면 `requires_approval` 강제 true. operator+.

### GET /runtime/tools — 목록 (viewer+)
### PATCH /runtime/tools/{id} — 수정 (operator+, version 불필요 — tool은 참조만)

## Sessions & Runs

### POST /runtime/sessions

```json
{"agent_id": "...", "title": "..."}
```
응답 `201`: `{id, agent_id, ...}`. `Idempotency-Key` 필수.

### GET /runtime/sessions — 목록, `GET /runtime/sessions/{id}/messages` — 메시지 히스토리 (viewer+)

### POST /runtime/runs

```json
{
  "agent_id": "...",
  "session_id": "...",          // 선택 — 없으면 새 세션 생성
  "task": "사용자 요청 텍스트",
  "runtime_session_id": "..."   // session_id와 택1 관계 정리: session_id=runtime_sessions.id
}
```
응답 `202`: `{run_id, session_id, status:"queued"}` — 실제 실행은 worker job.
`Idempotency-Key` 필수. run은 `runs` 테이블에 `origin='runtime'`로 생성돼 기존 observability 조회/SSE에 노출.

### GET /runtime/runs/{id}

`{id, status, agent_definition_version, model, step_count, token_usage, error, created_at, ...}` viewer+.

### GET /runtime/runs/{id}/events

run의 step events (llm_call/tool_call/tool_result/approval_request/state_transition). viewer+. 기존 `/observability` 이벤트 조회와 동일 스키마.

### POST /runtime/runs/{id}/cancel

`queued/running/waiting_approval` → `cancelled`. operator+. `Idempotency-Key`.

### POST /runtime/runs/{id}/resume

`waiting_approval` 상태에서 승인 결정 후 호출 — 재개 job enqueue. 실제로는 approval decision webhook/폴링으로 자동 재개될 수 있으나 명시 엔드포인트 제공. operator+.

## Corpus (RAG)

### POST /runtime/corpus/documents

```json
{"title": "...", "source_ref": "...", "content": "전체 텍스트"}
```
서버가 chunking(기본 ~1000자/200 overlap) + embedding + `corpus_documents`/`corpus_chunks` 적재. 응답 `201` `{id, chunk_count}`. `Idempotency-Key` 필수. `content_hash`로 동일 source_ref 재업로드 시 덮어쓰기+재임베딩.

### GET /runtime/corpus/documents — 목록 (viewer+)
### DELETE /runtime/corpus/documents/{id} — 문서+청크 삭제 (operator+)

## Faithfulness Eval

### POST /runtime/runs/{id}/evaluate

해당 run의 답변과 retrieval context로 `eval/judge.py`를 실행한다. operator+.

- `faithfulness_score` — 응답 `{score, supported_lines, unsupported_lines, reason}`
- `rubric_score`(멀티루브릭) — 응답에 `rubric` 추가:
  `{criteria: {correctness, completeness, clarity, format_compliance}, weighted_score, passed, weakest, feedback, critical_fail}`
  가중치(correctness 0.4 / completeness 0.25 / clarity 0.2 / format_compliance 0.15)와 과락(correctness < 7)은 **서버 코드에서 결정적으로 계산**한다. rubric 실패는 요청 실패가 아니라 `rubric: {error}`로 보고한다.

## 사용자 피드백

### POST /runtime/runs/{id}/feedback — viewer+

본문 `{rating: 1|-1, message_id?, reason?, comment?, latency_ms?}`. `rating`이 1/-1이 아니면 `422 validation_failed`. 동일 `(organization_id, run_id, message_id)` 재전송은 **upsert**(중복 클릭 안전, `Idempotency-Key` 불필요). 응답 200 `runtime_feedback` 행.

### GET /runtime/feedback — operator+

쿼리 `run_id?`, `rating?`, `limit?`(기본 50). 응답 `{items: [...], next_cursor: null}` — 커서 페이지네이션은 v2(현재 `next_cursor` 항상 null).

## Event payload 규약 (runs/events)

| type | payload 핵심 필드 |
|---|---|
| `runtime.llm_call` | step, model, tokens_in/out, latency_ms, finish_reason |
| `runtime.tool_call` | tool, args(hash), requires_approval |
| `runtime.tool_result` | tool, ok, result_excerpt, latency_ms, approval_id? |
| `runtime.approval_request` | approval_id, tool, args_summary |
| `runtime.state_transition` | from, to, reason |
| `runtime.error` | step, code, message |

`connector_id`는 `runtime` 상수, `event_id`는 `run_id:seq` 형태로 dedupe.
