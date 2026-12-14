# Data Model — Spec 012 Agent Runtime Module

## 신규 테이블 (migration 10)

### agent_definitions

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | uuid |
| organization_id | TEXT NOT NULL | tenant |
| name | TEXT NOT NULL | 표시명 |
| description | TEXT DEFAULT '' | |
| system_prompt | TEXT NOT NULL | |
| model | TEXT NOT NULL | ModelConfig.model |
| tools | TEXT NOT NULL DEFAULT '[]' | tool id JSON 배열 (allowlist) |
| step_budget | INTEGER NOT NULL DEFAULT 10 | 최대 LLM↔tool 루프 횟수 |
| memory_policy | TEXT NOT NULL DEFAULT 'session' | none/session |
| graph | TEXT NOT NULL DEFAULT '' | StateGraph JSON 정의 (선택) |
| enabled | INTEGER/TEXT NOT NULL DEFAULT true | 비활성화 시 run 생성 거부 |
| version | INTEGER NOT NULL DEFAULT 1 | 정의 변경 시 증가 — run이 참조 |
| created_at/updated_at | TEXT NOT NULL | ISO8601 UTC |

인덱스: `(organization_id, name)`

### runtime_tools

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | |
| organization_id | TEXT NOT NULL | |
| name | TEXT NOT NULL | LLM에 노출되는 tool 이름 |
| description | TEXT NOT NULL | |
| input_schema | TEXT NOT NULL | JSON Schema (object) |
| executor | TEXT NOT NULL | `builtin:<fn>` / `http` / `mcp:<capability_id>` |
| executor_config | TEXT NOT NULL DEFAULT '{}' | endpoint/url 등 |
| permission_scope | TEXT NOT NULL | 실행에 필요한 scope (deny-by-default) |
| requires_approval | INTEGER NOT NULL DEFAULT 0 | true면 실행 전 approval 생성 |
| side_effect | TEXT NOT NULL DEFAULT 'read' | read/write — write는 approval 강제 |
| enabled | INTEGER/TEXT NOT NULL DEFAULT true | |
| created_at/updated_at | TEXT NOT NULL | |

UNIQUE `(organization_id, name)`

### runtime_sessions

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | |
| organization_id | TEXT NOT NULL | |
| agent_id | TEXT NOT NULL | agent_definitions.id |
| title | TEXT DEFAULT '' | |
| created_at/updated_at | TEXT NOT NULL | |

### runtime_messages

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | |
| session_id | TEXT NOT NULL | runtime_sessions.id |
| run_id | TEXT NOT NULL DEFAULT '' | 생성 run |
| seq | INTEGER NOT NULL | 세션 내 단조 증가 |
| role | TEXT NOT NULL | system/user/assistant/tool |
| content | TEXT NOT NULL DEFAULT '' | |
| tool_calls | TEXT NOT NULL DEFAULT '[]' | assistant의 호출 목록 JSON |
| tool_call_id | TEXT NOT NULL DEFAULT '' | tool role 메시지의 대응 id |
| compacted | INTEGER NOT NULL DEFAULT 0 | 요약으로 대체됐는지 |
| created_at | TEXT NOT NULL | |

인덱스: `(session_id, seq)`

### corpus_documents

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | |
| organization_id | TEXT NOT NULL | |
| title | TEXT NOT NULL | |
| source_ref | TEXT NOT NULL DEFAULT '' | 출처 (constitution IV) |
| content_hash | TEXT NOT NULL | sha256 — 드리프트 탐지 |
| chunk_count | INTEGER NOT NULL DEFAULT 0 | |
| created_at/updated_at | TEXT NOT NULL | |

UNIQUE `(organization_id, source_ref)` when source_ref != ''

### corpus_chunks

| 컬럼 | 타입 | 비고 |
|---|---|---|
| id | TEXT PK | |
| document_id | TEXT NOT NULL | corpus_documents.id |
| organization_id | TEXT NOT NULL | |
| chunk_index | INTEGER NOT NULL | |
| content | TEXT NOT NULL | |
| embedding | TEXT NOT NULL DEFAULT '' | `{"model","vector"}` JSON |
| created_at | TEXT NOT NULL | |

인덱스: `(document_id, chunk_index)`, `(organization_id)`

## 신규 테이블 (migration 11 — LangGraph 체크포인터)

### runtime_checkpoints

| 컬럼 | 타입 | 설명 |
|---|---|---|
| thread_id | TEXT NOT NULL | `{run_id}:{seq0}` — 재개 시도별 분리(재개는 START→정지노드 재컴파일이라 동일 thread면 messages add 리듀서가 중복) |
| checkpoint_ns | TEXT NOT NULL DEFAULT '' | LangGraph 네임스페이스 |
| checkpoint_id | TEXT NOT NULL | LangGraph 체크포인트 id |
| parent_checkpoint_id | TEXT NOT NULL DEFAULT '' | 체크포인트 체인 |
| organization_id / run_id | TEXT NOT NULL DEFAULT '' | 감사·조회용 (테넌트 격리) |
| step | INTEGER NOT NULL DEFAULT 0 | Super-step |
| metadata | TEXT NOT NULL DEFAULT '{}' | CheckpointMetadata JSON |
| checkpoint_type / checkpoint_data | TEXT / BLOB(BYTEA) | serde(JsonPlusSerializer) typed blob |
| channel_versions | TEXT NOT NULL DEFAULT '{}' | 채널 버전 JSON |
| created_at | TEXT NOT NULL | — |

`PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id)`, `INDEX(run_id, step)`.

### runtime_checkpoint_writes

`(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)` PK, `channel`, `value_type`, `value_data`, `task_path`. `(task_id, idx)` 재호출은 upsert.

런타임 의존 객체(`store/settings/provider/registry/model_cfg/run_ctx`)는 직렬화에서 제외한다 — 재개 상태는 여전히 `runtime_messages`로 복원하므로 영향 없음.

## 신규 테이블 (migration 12 — 사용자 피드백)

### runtime_feedback

| 컬럼 | 타입 | 설명 |
|---|---|---|
| id | TEXT PRIMARY KEY | — |
| organization_id | TEXT NOT NULL | 테넌트 |
| run_id / session_id / message_id | TEXT NOT NULL DEFAULT '' | 메시지 단위 피드백 키 |
| rating | INTEGER NOT NULL DEFAULT 0 | `1` 좋아요 / `-1` 싫어요 |
| reason / comment | TEXT NOT NULL DEFAULT '' | 사유 카테고리·상세 |
| latency_ms | INTEGER NOT NULL DEFAULT 0 | 응답 지연 |
| actor | TEXT NOT NULL DEFAULT '' | 기록자 |
| created_at / updated_at | TEXT NOT NULL | upsert 시 created_at 보존 |

`UNIQUE(organization_id, run_id, message_id)` — 동일 실행/메시지 재평가는 갱신. `INDEX(organization_id, created_at)`.

## 기존 테이블 변경

### runs — 컬럼 추가

| 컬럼 | 타입 | 기본값 | 비고 |
|---|---|---|---|
| origin | TEXT NOT NULL DEFAULT '' | '' | `collector`/`manual`/`runtime` — 기존 행은 '' 유지(unknown 정직성) |

`_ensure_columns` 패턴으로 추가 (destructive migration 불필요).

## 상태 전이

### AgentRun (runs.status 재사용)

`queued → running → completed | failed | cancelled | waiting_approval → running(재개) → ...`

- `waiting_approval`: tool `requires_approval` 또는 graph approval 노드 도달 시. 승인/거부/만료는 기존 approvals 흐름.
- `budget_exceeded`는 status가 아니라 `failed` + events의 `error` payload에 사유 기록 (status enum 확장 금지 — constitution III).

## 관계

```text
agent_definitions 1─* runs (run이 정의 version 스냅샷 참조)
runtime_tools     *─* agent_definitions (tools JSON allowlist)
runtime_sessions  1─* runtime_messages
corpus_documents  1─* corpus_chunks
runs.origin='runtime' → observability sessions/events에 그대로 노출
```
