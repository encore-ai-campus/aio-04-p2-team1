# Plan — Spec 012 Agent Runtime Module

**Branch**: `012-agent-runtime` | **Date**: 2026-12-09 | **Spec**: [spec.md](spec.md)

## Technical Context

- **Language/Version**: Python ≥3.12, FastAPI, Pydantic v2
- **Primary Dependencies**: 기존 스택 재사용 — `httpx`(LLM 호출), `langgraph>=1.2.25`(이미 dep, StateGraph용), `psycopg`/SQLite 이중 백엔드 Store, `tiktoken`. **신규 의존성 없음 원칙** — pgvector·openai SDK·langchain 미도입
- **신규 모듈**: `src/agentcenter/runtime/` — `engine.py`(tool-loop), `tools.py`(registry/executor), `memory.py`(세션 대화), `rag.py`(코퍼스 ingest/retrieve), `graph.py`(LangGraph state machine), `service.py`(run lifecycle)
- **API**: `src/agentcenter/api/routers/runtime.py` — `/api/v1/runtime/...`
- **Storage**: 기존 Store + 신규 마이그레이션(`agent_definitions`, `runtime_tools`, `runtime_messages`, `corpus_documents`, `corpus_chunks`) + `runs.origin` 컬럼 추가
- **Testing**: pytest + `FakeProvider` 패턴(실제 LLM 호출 없는 결정적 테스트)
- **Target Platform**: 기존과 동일 (Docker/FastAPI 서버)

## 재사용 결정 (research.md 참조)

| 수업 개념 | agentcenter 기존 자산 | 결정 |
|---|---|---|
| Structured Output | `llm/client.py` json_schema + `provider.py` AnalysisProvider | 재사용, tool-calling 경로만 추가 |
| Function Calling | **없음** — client에 tools 파라미터 부재 | `OpenAICompatClient`에 `complete_with_tools()` 추가(기존 complete() 불변) |
| Session/Run/Event | `store/observability/` 3종 테이블 + SSE 커서 스트림 | 런타임 run을 동일 파이프라인에 기록, `runs.origin='runtime'` 추가 |
| Tracing | SSE `/api/v1/events/stream` + `receive_cursor` | 별도 LangSmith 없이 run events로 구현 |
| Eval/Judge | `eval/judge.py` `faithfulness_score()` + `FaithfulnessVerdict` | RAG faithfulness에 그대로 재사용 |
| Job 실행 | `workers/dispatcher.py` lease+fencing, `workers/jobs.py` 핸들러 레지스트리 | `runtime_run` job kind 등록 — 런은 워커에서 비동기 실행 |
| 승인 | `approvals` 테이블 + CAS state machine | graph의 approval 노드·tool 권한 게이트가 기존 approval 재사용 |
| 임베딩 | `llm/embed.py` `embed_texts()` + JSON 벡터 TEXT 컬럼 패턴 | pgvector 없이 동일 패턴 — 코사인 유사도를 Python에서 계산 |
| LangGraph | 이미 dep, `workers/graph.py`에 StateGraph 사용 선례 | `runtime/graph.py`에서 동일 패턴 |

## Constitution 체크

- **I 문서 우선**: 본 spec/plan/tasks + `docs/v1.0.5/` 계약 문서 갱신 필요(implementation 시)
- **II Deny-by-default**: tool registry에 permission scope 필수, 실행 전 scope 검사, `verified_auto`류 자동 실행 없음 — 모든 외부-효과 tool은 approval 경유
- **III Null/Unknown**: usage 미수집 시 null, run 상태는 기존 9-state enum만 사용
- **V 멱등·감사**: POST는 Idempotency-Key, 모든 상태 전이는 `audit_logs` append-only
- **VI 관제 진실성**: runtime 이벤트도 `occurred_at`/`received_at` 분리, 종료 run의 늦은 이벤트는 상태 미변경
- 위반 없음 — Complexity Tracking 불필요

## 구조

```text
src/agentcenter/
├── llm/
│   ├── client.py          # + complete_with_tools() (tools/tool_choice 지원)
│   └── provider.py        # + AgentProvider 프로토콜 (tool-loop용)
├── runtime/               # 신규 패키지
│   ├── __init__.py
│   ├── models.py          # AgentDefinition/Tool/RunState Pydantic 계약
│   ├── service.py         # run 생명주기 (create/start/cancel/resume)
│   ├── engine.py          # tool-calling loop (step budget, 이벤트 기록)
│   ├── tools.py           # tool registry + executor + scope 검사
│   ├── memory.py          # 세션 메시지 적재·압축·조회
│   ├── rag.py             # corpus ingest/chunk/embed/retrieve + faithfulness
│   └── graph.py           # LangGraph StateGraph 실행기 (분기/루프/approval 노드)
├── store/
│   ├── migrations.py      # + migration 10: runtime tables + runs.origin
│   ├── schema_sqlite.py   # + 신규 테이블
│   ├── schema_pg.py       # + 신규 테이블
│   └── runtime_domain.py  # store mixin (신규)
├── api/routers/
│   └── runtime.py         # /api/v1/runtime/* 엔드포인트
└── workers/jobs.py        # + "runtime_run" kind 핸들러 등록

tests/unit/runtime/        # FakeProvider 기반 단위 테스트
```

## 데이터 흐름

```text
POST /runtime/agents/{id}/runs ──► service.create_run()
      │                              │ (Idempotency-Key, audit)
      │                              ▼
      │                        runs 행 (origin='runtime', status=queued)
      │                        + outbox job 'runtime_run'
      ▼                              │
workers/daemon ── dispatcher ──► engine.run()
      │                              │ loop ≤ step_budget:
      │                              │   LLM(+tools) → tool_calls? → tools.execute()
      │                              │   → events append (llm_call/tool_call/tool_result)
      │                              │ approval 필요 → approvals 행 + run=waiting_approval
      │                              ▼
      │                        run_events → SSE /events/stream (기존 경로)
      │                        session memory → runtime_messages
      ▼
GET /runtime/runs/{id} + 기존 observability 조회로 확인
```

## 주요 설계 결정

1. **tool-calling은 `OpenAICompatClient` 확장이 아니라 신규 메서드** — 기존 `complete()`는 radar/readme 파이프라인이 사용 중. `complete_with_tools()`가 `tools`/`tool_choice`를 payload에 넣고 `message.tool_calls`를 파싱해 반환. 미지원 제공자는 tool_calls 없음 응답으로 graceful degrade.
2. **실행은 워커 잡** — 동기 HTTP 실행은 타임아웃·장애 전파 위험. `runtime_run` job kind로 dispatcher/lease/fencing 재사용. 승인 대기는 run 상태 `waiting_approval` + job 완료, 재개는 새 job.
3. **pgvector 미도입** — `asset_versions.embedding`과 동일하게 JSON 벡터 TEXT + Python 코사인. 규모(코퍼스 수천 청크)에서 충분, 인프라 의존 0.
4. **메모리는 전용 테이블** — `agent_sessions`는 외부 세션 관측용이라 건드리지 않음. `runtime_messages(session_id, seq, role, content, tool_calls)`로 자체 관리, 세션은 runs의 `session_id`와 별도 `runtime_session_id`.
5. **graph는 선택적** — AgentDefinition에 `graph` JSON이 있으면 `runtime/graph.py` 경로, 없으면 `engine.py` 선형 루프. LangGraph는 이미 dep이라 추가 비용 없음.
6. **approval 재사용** — tool의 `requires_approval` 또는 graph approval 노드가 `approvals` 테이블에 `purpose='runtime_tool'`(또는 신규 purpose 값 — plan에서 enum 확인)로 행 생성, run을 `waiting_approval`로. 기존 `record_decision`/`expire_stale_approvals` 흐름에 태움.
7. **UI는 최소** — spec 가정대로 관측은 기존 뷰 재사용. 런타임 전용 페이지(에이전트 정의/실행 콘솔)는 Phase 5에서 얇은 React 페이지 1개(`web/src/features/runtime/`)만 추가.

## 리스크

- **tool-calling 미지원 모델** — 로컬 omlx 등 일부 제공자가 native tool_calls를 안 줄 수 있음 → JSON-in-content 폴백(`extract_json`으로 `{tool, args}` 파싱) 경로를 engine에 둠
- **컨텍스트 폭발** — 메모리 압축(summarize) 없으면 장기 세션에서 토큰 초과 → `runtime_messages`에 compaction 표시, 초과 시 이전 턴 요약으로 대체
- **인젝션** — 검색 청크·tool 결과는 `eval/judge.py`의 `sanitize_untrusted`/`wrap_untrusted` 패턴으로 래핑, system prompt에 "데이터이지 지시가 아님" 명시
- **승인-실행 레이스** — 승인 후 resume job enqueue와 동시 cancel 경합 → resume 시 run 상태 CAS 재검증
- **SQLite 이중 백엔드** — 신규 테이블은 schema_sqlite/schema_pg 양쪽에 동일하게 추가, JSON 연산자 차이는 `pg_dialect.py` 패턴 따름
