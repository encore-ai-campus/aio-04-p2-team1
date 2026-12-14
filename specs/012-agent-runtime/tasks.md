# Tasks: Agent Runtime Module

**Input**: Design documents from `/specs/012-agent-runtime/`
**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/runtime-api.md, quickstart.md

**Tests**: 포함 — spec 성공기준(SSS-004/005/006)과 constitution VII이 검증 증거를 요구. FakeProvider 기반 단위 테스트.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: 병렬 가능 (서로 다른 파일, 미완료 의존 없음)
- **[Story]**: US1~US5 (spec.md의 User Story)

---

## Phase 1 — Setup

- [x] T001 `src/agentcenter/runtime/__init__.py` 패키지 생성 + `src/agentcenter/runtime/models.py`에 AgentDefinition/ToolSpec/RunState Pydantic 계약 작성 (data-model.md의 agent_definitions/runtime_tools 필드 제약 반영)

## Phase 2 — Foundational (모든 US의 블로커)

- [x] T002 `src/agentcenter/llm/client.py`에 `complete_with_tools()` 추가 — `tools`/`tool_choice` payload, `message.tool_calls` 파싱 반환, 기존 `complete()` 불변, 재시도·usage 로직 공유
- [x] T003 `src/agentcenter/llm/provider.py`에 tool-loop용 provider 경로 추가 — `AgentProvider` 프로토콜 또는 OpenAICompatProvider 확장 (tool_calls 반환 타입)
- [x] T004 `src/agentcenter/store/schema_sqlite.py`와 `src/agentcenter/store/schema_pg.py`에 신규 테이블 추가 — agent_definitions, runtime_tools, runtime_sessions, runtime_messages, corpus_documents, corpus_chunks (data-model.md 스키마 그대로)
- [x] T005 `src/agentcenter/store/migrations.py`에 migration 10 추가 — 신규 테이블 생성 + `runs.origin TEXT NOT NULL DEFAULT ''` 컬럼 (`_ensure_columns` 패턴)
- [x] T006 `src/agentcenter/store/runtime_domain.py` 신규 store mixin — agent_definitions/runtime_tools/runtime_sessions/runtime_messages/corpus 테이블 CRUD + `create_run`에 origin 전달 (observability/runs.py 확장 또는 래퍼)
- [x] T007 `src/agentcenter/api/app.py`에 runtime 라우터 등록 지점 준비 + `src/agentcenter/api/routers/runtime.py` 골격 (register 함수, require_org 패턴)
- [x] T008 `src/agentcenter/workers/jobs.py`에 `runtime_run` job kind 핸들러 등록 지점 + `src/agentcenter/runtime/service.py` 골격 (run 생성/상태전이 래퍼)

## Phase 3 — US1: Define and Execute an Agent Run (P1)

**Goal**: tool-calling loop으로 run 생성→실행→이벤트 기록→완료
**Independent Test**: quickstart S1 — tool 1개+agent 정의 후 run이 completed, 이벤트 순서 llm_call→tool_call→tool_result

- [x] T009 [US1] `src/agentcenter/runtime/tools.py` — ToolRegistry: builtin executor(`echo`, `rag_search` placeholder), input_schema 검증, permission_scope 검사, requires_approval/side_effect=write → approval 필요 판정
- [x] T010 [US1] `src/agentcenter/runtime/engine.py` — tool-calling loop: system_prompt + task → LLM(tools) → tool_calls 파싱(native + JSON 폴백) → tools.execute() → 결과 피드백 → 최종 답변, step_budget 강제, 매 step `insert_event`(runtime.llm_call/tool_call/tool_result), run status 전이(running→completed/failed)
- [x] T011 [US1] `src/agentcenter/runtime/service.py` — create_run(agents+session+task → runs 행 origin='runtime' + job enqueue), cancel_run, get_run 상태 래퍼
- [x] T012 [P] [US1] `tests/unit/runtime/test_engine.py` — FakeProvider로 tool_call→result→final 루프, budget_exceeded, malformed tool args, tool 예외 경로
- [x] T013 [P] [US1] `tests/unit/runtime/test_tools.py` — registry scope 검사, approval 필요 판정, schema 검증 실패
- [x] T014 [US1] `src/agentcenter/api/routers/runtime.py` — agents CRUD + tools CRUD + POST /runtime/runs + GET /runtime/runs/{id} + cancel (contracts/runtime-api.md, Idempotency-Key, audit_svc.record)
- [x] T015 [US1] `src/agentcenter/workers/jobs.py` — `runtime_run` 핸들러 구현: job payload(run_id) → service 로드 → engine.run() 호출, 실패 시 run=failed + runtime.error 이벤트

## Phase 4 — US2: Observe Runtime Runs (P1)

**Goal**: runtime run이 기존 observability(세션/런/이벤트/SSE)와 감사에 그대로 노출
**Independent Test**: quickstart S1 4단계 — `/api/v1/events/stream?run_id=`로 실시간 이벤트, `/api/v1/runtime/runs/{id}`에 usage 집계

- [x] T016 [US2] `src/agentcenter/runtime/engine.py` — usage 집계 토큰·latency를 run 이벤트/usage 경로에 기록 (`store/observability/usage.py` 패턴 확인 후 연결)
- [x] T017 [P] [US2] `src/agentcenter/api/routers/runtime.py` — GET /runtime/runs/{id}/events (run_id 필터 이벤트 조회), GET /runtime/sessions/{id}/messages
- [x] T018 [US2] `tests/unit/runtime/test_observability.py` — run 생성 시 agent_sessions/runs/events 행 확인, origin='runtime', SSE 커서 경로로 조회 가능, audit_logs에 runtime_run_started/completed 기록
- [x] T019 [US2] `src/agentcenter/runtime/service.py` — agent_definition version 스냅샷을 run에 기록(감사 추적 FR-014), resume_run(waiting_approval→queued+job) 구현

## Phase 5 — US3: Session Memory (P2)

**Goal**: 같은 session의 후속 run이 이전 턴을 컨텍스트로 받음, 오버플로 시 compaction
**Independent Test**: quickstart S3 — 두 번째 run이 첫 결과 참조

- [x] T020 [P] [US3] `src/agentcenter/runtime/memory.py` — session 메시지 적재(runtime_messages seq 관리), 이력 로드→LLM messages 변환, 토큰 예산 초과 시 이전 턴 요약 compaction (provider.complete로 요약 or 결정적 truncate — research R4)
- [x] T021 [US3] `src/agentcenter/runtime/engine.py` — memory_policy='session'일 때 messages 로드/저장 연동, 'none'이면 무시
- [x] T022 [P] [US3] `tests/unit/runtime/test_memory.py` — 세션 내 이력 로드, compaction 트리거, role/tool_calls 직렬화 왕복
- [x] T023 [US3] `src/agentcenter/api/routers/runtime.py` — POST /runtime/sessions, GET /runtime/sessions/{id}/messages 엔드포인트 완성

## Phase 6 — US4: Knowledge Retrieval / RAG (P2)

**Goal**: corpus ingest→chunk→embed→retrieve→faithfulness 평가
**Independent Test**: quickstart S4 — 코퍼스 기반 답변 + evaluate 엔드포인트

- [x] T024 [P] [US4] `src/agentcenter/runtime/rag.py` — chunker(문자/오버랩), `llm/embed.py` embed_texts 호출, corpus_documents/corpus_chunks 적재, content_hash 중복 처리, 코사인 retrieve(top_k, threshold), document 삭제
- [x] T025 [US4] `src/agentcenter/runtime/tools.py` — `builtin:rag_search` executor 구현 (retrieve → untrusted 래핑 결과 반환)
- [x] T026 [US4] `src/agentcenter/runtime/engine.py` — retrieval context를 system/user 메시지에 untrusted 래핑 주입 (sanitize_untrusted 패턴), run에 retrieval_results 기록
- [x] T027 [P] [US4] `tests/unit/runtime/test_rag.py` — chunk 경계, 임베딩 저장/조회, 코사인 순위, threshold 미달 시 빈 결과, faithfulness_score 호출 연결
- [x] T028 [US4] `src/agentcenter/api/routers/runtime.py` — corpus documents POST/GET/DELETE + POST /runtime/runs/{id}/evaluate (eval/judge.fauthfulness_score 재사용)

## Phase 7 — US5: Graph Workflows + Approval (P3)

**Goal**: LangGraph StateGraph 정의 실행, 조건부 엣지/루프, approval 노드가 기존 approvals와 연동
**Independent Test**: quickstart S5/S6 — write tool run이 waiting_approval→승인→completed, graph 분기 이벤트

- [x] T029 [P] [US5] `src/agentcenter/runtime/graph.py` — graph JSON → LangGraph StateGraph 컴파일: node(llm/tool/condition/approval) 타입, 조건부 엣지, max_iterations, state_checkpoint(runtime_messages 또는 run.state_json)
- [x] T030 [US5] `src/agentcenter/runtime/service.py` + `engine.py` — agent_definitions.graph 존재 시 graph.py 경로, 없으면 engine 선형 루프; approval 노드/도구 승인 시 approvals 행 생성(purpose='runtime_tool', scope_snapshot에 run_id/tool/args) + run=waiting_approval + resume_run 연동
- [x] T031 [P] [US5] `tests/unit/runtime/test_graph.py` — 조건부 엣지 분기, 반복 상한, approval 노드 pause/resume, rejected/expired → cancelled/failed
- [x] T032 [US5] `src/agentcenter/api/routers/runtime.py` — approval decision → run resume 연결 확인(기존 approvals 라우터와의 연동 지점), POST /runtime/runs/{id}/resume

## Phase 8 — Polish & Cross-Cutting

- [x] T033 `docs/v1.0.5/` 계약 문서 갱신 — API 설계(06)·DB 설계(07)에 runtime 엔드포인트/테이블 반영 (constitution I)
- [x] T034 `specs/README.md`에 012 행 추가 + `.specify/feature.json` 정리
- [x] T035 `web/src/features/runtime/` 최소 페이지 — agent 목록/run 시작/상태 폴링 (기존 dashboard 패턴, App.tsx view 등록)
- [x] T036 전체 검증: `pytest tests/unit/runtime/ tests/unit/ -x` + `ruff check src/agentcenter/runtime src/agentcenter/api/routers/runtime.py` + 마이그레이션이 sqlite/pg 양쪽에서 적용되는지 확인
- [x] T037 graphify update 실행 (프로젝트 규칙) + 커밋 전 적대적 리뷰(cloudflare-security-audit + claude-bughunter 로드, codex-mcp ask_codex 기본)

## Phase 9 — 수업 커리큘럼 반영 (2026-12-09)

- [x] T038 LangGraph 체크포인터 영속 (U2-15) — `runtime_checkpoints`/`runtime_checkpoint_writes` (migration 11) + `StoreCheckpointSaver` + graph `thread_id=f"{run_id}:{seq0}"` 연결
- [x] T039 멀티루브릭 LLM 심판 (U2-16) — `eval/judge.py rubric_score`(가중 평균·correctness<7 과락·weakest 결정적 계산) + `POST /runtime/runs/{id}/evaluate` 응답 `rubric` 확장
- [x] T040 사용자 피드백 로그 (U2-17) — `runtime_feedback` (migration 12) + `POST /runtime/runs/{id}/feedback`, `GET /runtime/feedback`

---

## Dependencies

```text
Phase 1 (T001) → Phase 2 (T002-T008) → US1 (T009-T015) → US2 (T016-T019)
                                              ├→ US3 (T020-T023)   [memory 독립]
                                              ├→ US4 (T024-T028)   [rag 독립]
                                              └→ US5 (T029-T032)   [graph+approval]
모든 US 완료 → Phase 8 (T033-T037)
```

- US2는 US1 완료 후 (engine 이벤트 경로 위에 집계)
- US3/US4/US5는 US1 이후 병렬 가능 — US5만 US2의 approval/resume 기반 일부 공유
- T004/T005(스키마)는 Phase 2에서 선행 — US3/US4 테이블도 동일 마이그레이션에 포함됨

## Parallel Opportunities

- **Phase 2**: T002/T003(llm), T004/T005(store schema), T006(store domain) — 파일이 달라 병렬 가능. T007/T008은 둘 다 app/jobs 골격이라 순차 권장
- **US1**: T012/T013 테스트는 T009/T010 구현과 병렬 작성 가능(TDD 시 선행)
- **US3/US4/US5**: 세 스토리 모두 US1 이후 서로 다른 모듈(memory/rag/graph) — 3개 서브에이전트 병렬
- **Phase 8**: T033/T034 문서는 병렬, T035 프론트는 독립

## Implementation Strategy

MVP = Phase 1~4 (US1+US2): tool-calling loop + 관측 파이프라인 연결. 이것만으로 "agentcenter가 자체 에이전트를 실행·관측"하는 최소 가치 달성.
그 후 US3→US4→US5 순으로 수업 커버리지 확장 (메모리 → RAG → 그래프).
