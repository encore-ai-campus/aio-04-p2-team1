# Tasks: 승인 기반 변경과 복구 (M3 / G3)

**Input**: Design documents from `/specs/003-change-operations/`

**Prerequisites**: plan.md, spec.md. 선행 마일스톤 완료 전제: M1(인증·커넥터·멱등·outbox 기반, M1.1~M1.5), M2(불변 AssetVersion·scan_reports·inventory_snapshots·capability_records, M2.1~M2.5). 계약 정본: `docs/v1.0.0/04` §1.1·§11, `06` §1~§4, `07` §6·§8, `10` IT-009~016·020~023, `08` UT-017~024·030, `13` UI-010~011·018.

**Tests**: pytest 단위·통합 포함 — docs의 UT/IT ID를 테스트 함수명·마커에 연결한다. UI 자동화(Playwright)는 M6 전 별도 결정이므로 본 tasks 범위에서 제외(UI 케이스는 계약 fixture 수준에서만 참조).

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story.

## Format: `[ID] [P?] [Story] Description`

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: M3 도메인 패키지 골격과 DB 스키마 확장

- [x] T001 `src/agentcenter/` 패키지 골격 생성(api/store/services/adapters 디렉터리, `pyproject.toml` 의존성은 uv로 관리 — FastAPI·psycopg·pytest)
- [x] T002 [P] `src/agentcenter/store/schema_pg.py`에 M3 테이블 추가 — `change_operations`, `operation_targets`, `approvals`, `commands`, `command_write_authorizations` (07_DB_설계서 §6 컬럼·제약 그대로)
- [x] T003 [P] `src/agentcenter/store/schema_pg.py`에 `audit_logs`(append-only, actor_type/actor_id 분리, redacted_details)와 `idempotency_records` 인덱스 확인·보강 (07 §7·§8)
- [x] T004 `src/agentcenter/store/migrations.py`에 M3 마이그레이션 버전 등록·upgrade 경로 작성
- [x] T005 [P] `src/agentcenter/services/idempotency.py` — principal+route+key_hash+body_hash UNIQUE 저장·재생·409 분기 (06 §1.2, UT-020)
- [x] T006 [P] `src/agentcenter/services/audit.py` — 감사 append-only 기록기와 비밀 마스킹(redaction) 유틸 (17 §8, UT-030)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: US1~US3 모두가 의존하는 상태 기계·권한·큐 기반

**⚠️ CRITICAL**: No user story work can begin until this phase is complete

- [x] T007 `src/agentcenter/services/operations.py` — ChangeOperation 상태 전이표 구현(`planned/scanning/awaiting_approval/applying/verifying/completed/blocked/failed/cancelled/partial/rollback_pending/rolled_back`, 허용 전이만, rolled_back 불변) + `plan_hash` 계산(대상·권한·scope·asset hash·expected_configuration_hash·artifact manifest 결합, 17 §4.2) (UT-021)
- [x] T008 `src/agentcenter/services/approvals.py` — 승인 원장: purpose(apply/rollback)·plan_hash·expected_version 결합, pending 생성·decision CAS·만료(기본 24h안)·invalidated 전이 (07 §6, UT-017~019)
- [x] T009 `src/agentcenter/store/outbox.py` — outbox 테이블 쓰기·`SKIP LOCKED` dispatcher·fencing_token 조건부 상태 갱신 (07 §8)
- [x] T010 `src/agentcenter/services/fencing.py` — claim 원자성·lease_expires_at·fencing_token 증가·stale_fence 판정 (UT-024)
- [x] T011 `src/agentcenter/api/routers/operations.py` 골격 + `src/agentcenter/api/app.py` 라우터 등록, 에러 envelope `{error:{code,message,request_id,details}}` 미들웨어 (06 §1.1)
- [x] T012 capability 판정 `src/agentcenter/adapters/capability.py` — `(client,version,os,asset_type,action)` 조회, `verified_auto` 외 쓰기 거부 (UT-004, UT-005)
- [x] T013 [P] `tests/unit/test_state_transitions.py` — UT-021 상태 전이 표 (작성 후 FAIL 확인)
- [x] T014 [P] `tests/unit/test_idempotency.py` — UT-020 멱등 키 (작성 후 FAIL 확인)
- [x] T015 [P] `tests/unit/test_redaction.py` — UT-030 비밀 최소화 (작성 후 FAIL 확인)

**Checkpoint**: Foundation ready — user story implementation can now begin in parallel

---

## Phase 3: User Story 1 - 승인 기반 단일 대상 변경 수명주기 (Priority: P1) 🎯 MVP

**Goal**: `POST /operations` → scan → approval-request → decision → apply → claim → authorize-write → results → `completed`/`partial`까지의 전체 원장이 fake connector로 재현된다.

**Independent Test**: fake connector + `verified_auto` 모형 조합으로 IT-009·IT-010·IT-012·IT-021을 수행하고 각 단계 API·원장·감사가 연결됨을 확인한다.

### Tests for User Story 1 (OPTIONAL - only if tests requested) ⚠️

- [x] T016 [P] [US1] `tests/integration/test_operation_lifecycle.py` — IT-009 planned→completed 전체 수명 (M3.1~M3.3)
- [x] T017 [P] [US1] `tests/integration/test_hash_drift_block.py` — IT-010 승인 후 plan/artifact/configuration 변조 차단·쓰기 0회 (M3.2)
- [x] T018 [P] [US1] `tests/integration/test_command_claim_lease.py` — IT-012 동시 claim·lease 만료·stale fence·중복 결과 (M3.3)
- [x] T019 [P] [US1] `tests/unit/test_approval_binding.py` — UT-017 승인 해시 결합·UT-018 만료/거절·UT-019 CAS (M3.2)

### Implementation for User Story 1

- [x] T020 [US1] `src/agentcenter/api/routers/operations.py` — `POST /operations`(action enum·targets·expected_snapshot_id·merge_proposal_id, 201 planned+plan_hash+version), `GET /operations`, `GET /operations/{id}` scope 필터 (06 §4.1)
- [x] T021 [US1] `src/agentcenter/api/routers/operations.py` — `POST /operations/{id}/scan`(planned→scanning, 202), `POST /operations/{id}/approval-requests`(검사 완료·계획 고정 확인 후 purpose·plan_hash 결합 pending, 201) (M3.1, M3.2)
- [x] T022 [US1] `src/agentcenter/api/routers/approvals.py` — `POST /approvals/{id}/decisions`(approve/reject, plan_hash, expected_version CAS → approved/rejected, 만료 스케줄) (M3.2)
- [x] T023 [US1] `src/agentcenter/services/dispatch.py` — apply 권한 원장 + 상태 CAS + command 생성 + outbox를 **단일 트랜잭션**으로 커밋; 재검사 항목: 승인 유효·purpose=apply·plan_hash·capability verified_auto·snapshot·scope·철회 (M3.3, 07 §6)
- [x] T024 [US1] `src/agentcenter/api/routers/commands.py` — `GET /connectors/{id}/commands`, `POST /commands/{id}/claim`, `POST /commands/{id}/results`(fence·단계 결과·전후 해시·재조회 증거·duplicate key 허용) (06 §4.2)
- [x] T025 [US1] `src/agentcenter/services/writegrants.py` — `POST /commands/{id}/authorize-write`: fencing_token·plan_hash·purpose·step_key·expected_configuration_hash·recovery_epoch 검증 → `command_write_authorizations`에 단일 단계 grant 기록·`{grant_id, write_grant, expires_at}` 반환; 완료 단계 재발급 금지·미실행 재발급 CAS+재검증; grant TTL·step_key 스코프·grant-수행 시각 감사 연결 (M3.3, 04 §1.1)
- [x] T026 [US1] `src/agentcenter/services/results.py` — 결과 검증: 서버가 예상한 대상·해시·명령 버전·실행 주체 확인, 재조회 일치 시에만 verifying→completed, 대상별 result/before_ref/after_ref 저장 (04 §11)
- [x] T027 [US1] `src/agentcenter/api/routers/audit.py` — `GET /audit-logs`(운영자/감사 조회자, 행위자·작업·결정·결과·request_id, scope 필터, append-only) (06 §5)
- [x] T028 [US1] 승인→apply→claim→grant→result 전 구간 감사 이벤트 기록 연결(actor 분리: 요청자/결정자/수행 커넥터) + `tests/integration/test_audit_trail.py` (IT-021, UT-030)

**Checkpoint**: US1 완성 — fake connector로 전체 수명주기·중복/드리프트 차단 검증 가능

---

## Phase 4: User Story 2 - 취소·부분 실패·복구 (Priority: P2)

**Goal**: 쓰기 전/후 취소 분류, 다중 대상 부분 실패 보존, rollback prepare/execute 승인 경계, recovery_epoch 복원 차단.

**Independent Test**: M1 성공·M2 실패·M3 미실행 fixture로 IT-014·IT-015·IT-016과 IT-023 시나리오를 수행한다.

### Tests for User Story 2 (OPTIONAL - only if tests requested) ⚠️

- [x] T029 [P] [US2] `tests/integration/test_partial_failure.py` — IT-014 다중 대상 부분 실패·대상별 결과·shared_dependency (M3.6, M4.5 전 단계)
- [x] T030 [P] [US2] `tests/integration/test_cancel_retry.py` — IT-015 적용 전/중 취소·재시도 parent_operation_id (M3.6)
- [x] T031 [P] [US2] `tests/integration/test_rollback_flow.py` — IT-016 prepare(쓰기 0)→승인→execute→재조회→rolled_back·복구 실패 증거 (M3.6)
- [x] T032 [P] [US2] `tests/integration/test_recovery_epoch.py` — IT-023 격리 복원 후 과거 승인·명령·멱등·버퍼 재생 시 외부 쓰기 0회 (M3.6)
- [x] T033 [P] [US2] `tests/unit/test_rollback_approval.py` — UT-022 적용 중 취소·UT-023 복구 승인 경계 (M3.6)

### Implementation for User Story 2

- [x] T034 [US2] `src/agentcenter/api/routers/operations.py` — `POST /operations/{id}/cancel`: 쓰기 전 cancelled·미발행 명령 회수, 쓰기 후 재조회 기반 partial/rollback_pending/failed 분류(은폐 금지) (M3.6)
- [x] T035 [US2] `src/agentcenter/services/operations.py` — 재시도: `parent_operation_id` 연결 새 operation 생성·기존 승인 invalidated·종료 기록 불변 (M3.6, IT-015)
- [x] T036 [US2] `src/agentcenter/services/recovery.py` — `POST /operations/{id}/rollback mode=prepare`: 대상별 before_ref·현재 구성 해시 고정 복원 계획 artifact·`rollback_plan_hash` 생성·purpose=rollback pending 승인 결합·원 작업 rollback_pending·외부 쓰기 0회 (M3.6, 07 §6)
- [x] T037 [US2] `src/agentcenter/services/recovery.py` — `mode=execute`: 별도 Idempotency-Key·approval_id·plan_hash·expected_version 검증 후 복원 command 발행; 사전 승인 제한 복구 범위 검증; snapshot 만료·누락 시 복원 불가 명시 (M3.6, 06 §4.1)
- [x] T038 [US2] `src/agentcenter/services/writegrants.py` — `recovery_epoch` 검증 경로: 운영 설정의 현재 epoch와 credential·command·grant 비교, 불일치 거부; 복원 후 재발급 금지 (07 §6, IT-023)
- [x] T039 [US2] 공유 의존성 차단 — operation_targets result 반영 시 `shared_dependency` 409(잔존 의존성 있는 remove/disconnect) + `tests/unit` 케이스 (IT-020 일부, 06 §4.2)

**Checkpoint**: US1+US2 — 승인·적용·취소·복구 전 주기 검증 가능

---

## Phase 5: User Story 3 - Windows Skill 어댑터와 MCP·플러그인 capability 실험 (Priority: P3)

**Goal**: `verified_auto` 조합의 Skill install/remove가 재조회 일치로 완료되고, 비검증 조합은 안내만 제공되며, capability 실험 기록 경로가 마련된다.

**Independent Test**: fake adapter로 계약 검증(UT-004·UT-005·IT-020) 후, 별도 승인된 Windows 임시 대상에서 IT-022 opt-in 실험 절차를 수행한다.

### Tests for User Story 3 (OPTIONAL - only if tests requested) ⚠️

- [x] T040 [P] [US3] `tests/integration/test_shared_mcp_preserved.py` — IT-020 공유 MCP·P2 인증 보존·disconnect 의미 구분 (M3.5)
- [x] T041 [P] [US3] `tests/unit/test_capability_gate.py` — UT-004 조합별 판정·UT-005 안내/수동 분리 (M3.5)

### Implementation for User Story 3

- [x] T042 [US3] `src/agentcenter/adapters/windows_skill.py` — fake 우선: 허용 바이너리·인자 구성(셸 문자열 보간 금지)·적용 전 백업·현재 해시 비교·경로/링크 우회 거부·재조회 증거 수집 인터페이스 (M3.4, 02 §5.2)
- [x] T043 [US3] `src/agentcenter/adapters/` — MCP·플러그인/확장 관리 어댑터 골격: disconnect(연결 해제만)·조합별 capability 기록; 토큰 공유·코드 자동 병합 경로 없음 명시 (M3.5, 19 §6.2)
- [x] T044 [US3] capability 검증표 기록 경로 — 19_플랫폼_연동_가이드 §8 형식 필드(서비스·버전·OS·asset_type·action·공식 근거·증거·결론)를 capability_records evidence에 연결; 문서 확인만으로 verified_auto 부여 금지 (M3.5)
- [x] T045 [US3] `docs/` 또는 experiments 노트에 IT-022 opt-in 실험 절차·기록 양식 정리(실제 설치는 별도 승인·임시 대상 — 본 tasks는 절차 문서화까지) (M3.4, IT-022)

**Checkpoint**: US3 — capability 게이트·공유 의존성 보존·실험 기록 경로 완성

---

## Phase 6: Polish & Cross-Cutting Concerns

**Purpose**: Improvements that affect multiple user stories

- [x] T046 [P] OpenAPI/계약 대조 — 06_API_설계서 경로·enum·오류 코드·예제를 구현 응답과 대조하는 contract test 추가 (`tests/contract/`)
- [x] T047 [P] `graphify update .`로 graphify-out 갱신(프로젝트 규칙)
- [x] T048 G3 게이트 검수 정리 — IT-009~016·020~023·UT-017~024·030 실행 결과표 작성, 미실행/blocked를 통과로 집계하지 않음(03 §4), capability 실측 레코드 공란 명시 → `gate-review.md`
- [x] T049 로그 점검 — 접근·인증·감사·에러 로그에 request_id 연결, 토큰·개인정보 마스킹 확인(17 §8, 로그 절대 원칙)

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: No dependencies — can start immediately (M1·M2 완료 전제하에 스키마는 독립 작성 가능)
- **Foundational (Phase 2)**: Depends on Setup — BLOCKS all user stories
- **User Stories (Phase 3~5)**: Foundational 완료 후 병렬 가능. US1→US2는 recovery가 US1의 command/승인 원장을 재사용하므로 실무상 US1 완료 후 US2 권장. US3는 독립 병렬 가능
- **Polish (Phase 6)**: 전체 완료 후

### User Story Dependencies

- **US1 (P1)**: Foundational만 필요 — MVP
- **US2 (P2)**: US1의 approvals/commands/dispatch 재사용 — 독립 테스트는 가능하나 구현 의존
- **US3 (P3)**: capability(T012)만 의존 — 가장 독립적

### Within Each User Story

- 테스트(있으면) 먼저 작성·FAIL 확인 → 모델/서비스 → 라우터 → 통합 검증
- 커밋은 task 또는 논리 단위로

### Parallel Opportunities

- T002·T003·T005·T006 병렬, T013~T015 병렬
- US3 전체(T040~T045)는 US1/US2와 병렬 가능
- Phase 3 내 T016~T019 테스트 병렬, T020~T022 라우터 일부 병렬(파일 분리 시)

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. Phase 1+2 완료 → US1 구현 → IT-009·IT-010·IT-012·IT-021 통과 확인 → G3 부분 증거(중복 방지·승인 경계)
2. US2 추가 → 취소·복구·IT-023 증거
3. US3 추가 → capability 게이트·실험 기록(실제 Windows 실험은 별도 일정)

### Notes

- [P] tasks = different files, no dependencies
- [Story] label maps task to specific user story for traceability
- `docs/v1.0.0/`는 수정 금지 — 계약 변경 필요 시 별도 문서 버전 관리(03 §7)
- 모든 통합 테스트는 fake connector/모형 시계 사용, 실제 플랫폼 실험(IT-022)과 분리
