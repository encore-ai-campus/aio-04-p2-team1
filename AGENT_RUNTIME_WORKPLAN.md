# Agent Runtime 작업 내역 (Spec 012)

> Spec Kit 산출물: `specs/012-agent-runtime/` (spec.md, plan.md, research.md, data-model.md, contracts/runtime-api.md, quickstart.md, tasks.md)
> 목표: ai4_section02 수업 커리큘럼을 agentcenter에 에이전트 런타임 모듈로 이식 — tool-calling loop, 세션 메모리, RAG, LangGraph 상태그래프, 승인 게이트, 자체 관측 파이프라인 연동.
> 상태 기준일: 2026-12-09

## 진행 현황

| # | 작업 | 상태 |
|---|------|------|
| 1 | Spec Kit 설계 산출물 작성 | ✅ 완료 |
| 2 | Phase 1–2 + US1 병렬 구현 (llm/store/engine/api) | ✅ 완료 (1430 tests green) |
| 3 | 통합 수정 — 인터페이스 정합성 + 전체 테스트 | ✅ 완료 |
| 4 | US2 관측성 집계·연결 (usage_records 연동 포함) | ✅ 완료 |
| 5 | US3 세션 메모리 (compaction) | ✅ 완료 (test_memory 20 passed) |
| 6 | US4 RAG/코퍼스/faithfulness | ✅ 완료 (test_rag green — 전체 스위트 포함) |
| 7 | US5 LangGraph + approval 게이트 | ✅ 완료 (test_graph 7 passed — seq 충돌 수정) |
| 7b | 런타임 프론트엔드 최소 페이지 | ✅ 완료 (web/src/features/runtime — tsc 클린) |
| 8 | Phase 8 마무리 (docs, graphify, 리뷰) | 🔄 진행 중 (docs·T036 검증·graphify 완료 — 잔여: 커밋 전 적대적 리뷰) |

---

## 1. 설계 산출물 (완료)

- `specs/012-agent-runtime/spec.md` — 5개 User Story (US1 run 실행 P1, US2 관측 P1, US3 메모리 P2, US4 RAG P2, US5 그래프+승인 P3), FR-001~014, SC-001~007
- `plan.md` — 재사용 결정표, 구조, 데이터 흐름, 리스크
- `data-model.md` — 신규 테이블 6종 + `runs.origin` 컬럼
- `contracts/runtime-api.md` — `/api/v1/runtime/*` 엔드포인트 + 이벤트 payload 규약
- `tasks.md` — T001~T037, Phase 1~8

## 2. Phase 1–2 + US1 병렬 구현 (완료)

4개 백그라운드 서브에이전트로 분할:

| 에이전트 | 범위 | 상태 |
|---|---|---|
| llm tool-calling | `llm/client.py` `complete_with_tools()` + `ToolCall`/`ToolCallResult`, `llm/provider.py` `AgentProvider`/`OpenAICompatAgentProvider`/`FakeAgentProvider`, `tests/unit/llm/test_tool_client.py` | ✅ 완료 (8 tests pass) |
| store schema+domain | `store/schema_sqlite.py`+`schema_pg.py` 6테이블+`runs.origin`, `store/migrations.py` migration 10, `store/runtime_domain.py` mixin, `store/db.py` 등록, `tests/unit/store/test_runtime_domain.py` | ✅ 완료 (6 tests pass) |
| engine+tools+service | `runtime/models.py`, `runtime/tools.py`(registry/executor/scope), `runtime/engine.py`(tool-loop), `runtime/storeio.py`, `runtime/service.py`, `tests/unit/runtime/` | ✅ 완료 (test_engine/test_tools/test_e2e green) |
| api router | `api/routers/runtime.py` 전체 엔드포인트, `api/app.py` 등록, `tests/unit/test_runtime_api.py` | ✅ 완료 (11 tests pass) |

## 3. 통합 수정 (완료)

- `llm/__init__.py`에 `ToolCall`/`ToolCallResult`/`AgentProvider`/`FakeAgentProvider` re-export 여부 확인
- `runtime/service.py` ↔ `api/routers/runtime.py` 인터페이스 정합성 — 라우터는 service 메서드들을 가정하고 작성됨(모듈 docstring에 명세). 이름/시그니처 불일치 시 통합 수정
- 라우터의 인라인 Pydantic 모델 ↔ `runtime/models.py` 중복 정리 (re-export로 통일)
- `storeio` 래퍼 ↔ `runtime_domain` mixin 실제 메서드명 정합성
- `create_runtime_run`의 job enqueue 경로 확인 — dispatcher `runtime_run` kind 핸들러가 service/engine을 호출하도록 연결 (workers/jobs.py)
- 전체 `pytest tests/unit -x` + `ruff check src/` 통과 확인

## 4. US2 — 관측성 집계·연결 (T016~T019)

- `runtime/engine.py`: step별 tokens/latency → usage 집계 (`store/observability/usage.py` 패턴)
- `api/routers/runtime.py`: `GET /runtime/runs/{id}/events`, `GET /runtime/sessions/{id}/messages` 완성
- `runtime/service.py`: `resume_run` (waiting_approval → queued + job 재enqueue), agent_definition version 스냅샷을 run에 기록 (FR-014)
- `tests/unit/runtime/test_observability.py`: origin='runtime', SSE 커서 조회, audit_logs 기록 검증

## 5. US3 — 세션 메모리 (T020~T023) — US1 이후 병렬 가능

- `runtime/memory.py`: runtime_messages seq 관리, 이력→LLM messages 변환, 토큰 초과 시 compaction (`mark_runtime_messages_compacted` 활용)
- `runtime/engine.py`: memory_policy='session' 연동
- API: sessions/messages 엔드포인트 완성
- `tests/unit/runtime/test_memory.py`

## 6. US4 — RAG/코퍼스 (T024~T028) — US1 이후 병렬 가능

- `runtime/rag.py`: chunker(~1000자/200 overlap), `llm/embed.py` 호출, 코사인 retrieve(top_k+threshold), content_hash 드리프트
- `runtime/tools.py`: `builtin:rag_search` executor 구현
- `runtime/engine.py`: retrieval 결과 untrusted 래핑 주입 + run에 retrieval_results 기록
- API: corpus documents CRUD + `POST /runtime/runs/{id}/evaluate` (eval/judge.faithfulness_score 재사용)
- `tests/unit/runtime/test_rag.py`

## 7. US5 — LangGraph + 승인 게이트 (T029~T032) — US1 이후 병렬 가능

- `runtime/graph.py`: graph JSON → LangGraph StateGraph (node: llm/tool/condition/approval), 조건부 엣지, max_iterations, state checkpoint
- approval 연동: `approvals` 테이블 `purpose='runtime_tool'`, run `waiting_approval` ↔ resume
- `tests/unit/runtime/test_graph.py`: 분기, 반복 상한, pause/resume, rejected/expired 경로
- API: `POST /runtime/runs/{id}/resume` + approval decision → resume 연결

## 8. Phase 8 — 마무리 (T033~T037)

- `docs/v1.0.5/` 계약 문서 갱신 (constitution I — docs-as-contract): API 설계/DB 설계에 runtime 반영
- `specs/README.md`에 012 행 추가
- `web/src/features/runtime/` 최소 페이지 (agent 목록/run 시작/상태 폴링) + `App.tsx` view 등록
- 전체 검증: pytest + ruff + sqlite/pg 마이그레이션 확인
- graphify update + 커밋 전 적대적 리뷰 (cloudflare-security-audit + claude-bughunter 로드, codex-mcp ask_codex 기본 리뷰어)

---

## 의존성·병렬 전략

```text
Phase1-2+US1 (현재 4-에이전트 병렬)
   └→ 통합 수정
        ├→ US2 (관측 — US1 직후)
        ├→ US3 (메모리)  ┐
        ├→ US4 (RAG)     ├─ US1 이후 3-way 병렬
        └→ US5 (그래프)  ┘
             └→ Phase 8
```

## 주요 설계 결정 요약

1. tool-calling은 `complete_with_tools()` 신규 메서드 — 기존 `complete()` 불변
2. 실행은 `runtime_run` job kind → 기존 dispatcher/lease/fencing 재사용 (동기 HTTP 실행 안 함)
3. pgvector 미도입 — JSON 벡터 TEXT + Python 코사인 (asset_versions.embedding 패턴)
4. 메모리는 `runtime_messages` 전용 테이블 — agent_sessions는 관측용으로 유지
5. graph는 선택적 — 정의 없으면 engine 선형 루프, 있으면 LangGraph (이미 dep)
6. approval은 기존 approvals 테이블/ CAS state machine 재사용
7. UI는 최소 — 관측은 기존 뷰, 전용 페이지 1개만

## 리스크

- tool-calling 미지원 모델 → JSON-in-content 폴백 경로 (engine에 구현 예정)
- 컨텍스트 폭발 → memory compaction
- 프롬프트 인젝션 → untrusted 래핑 (eval/judge 패턴)
- 승인-실행 레이스 → resume 시 run 상태 CAS 재검증
- `runtime_messages.seq` UNIQUE 없음 (PG 동시 append 이론적 중복 가능 — docstring 플래그됨)
