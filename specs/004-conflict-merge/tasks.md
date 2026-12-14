# Tasks: 중복·상충·통합 (M4 / G4)

**Input**: Design documents from `/specs/004-conflict-merge/`

**Prerequisites**: plan.md, spec.md. 선행 마일스톤 완료 전제: M2(assets·asset_versions·inventory_snapshots·scan_reports·분석 job 인프라), M3(operations·approvals·dispatch·rollback — `action:merge_apply`가 이 파이프라인을 재사용). 계약 정본: `docs/v1.0.0/04` §7~§8, `06` §3~§4, `07` §5, `10` IT-007·IT-008(+IT-014 패턴), `08` UT-006~009·UT-031, `13` UI-007·UI-008.

**Tests**: pytest 단위·통합 포함 — UT/IT ID를 테스트 함수명·마커에 연결. UI 자동화(Playwright)는 M6 전 별도 결정으로 범위 제외.

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story.

## Format: `[ID] [P?] [Story] Description`

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: M4 도메인 스키마·job 핸들러 골격

- [ ] T001 `src/agentcenter/store/schema_pg.py`에 M4 테이블 추가 — `conflict_checks`, `conflicts`, `merge_proposals` (07_DB_설계서 §5 컬럼·상태 그대로)
- [ ] T002 `src/agentcenter/store/migrations.py`에 M4 마이그레이션 버전 등록
- [ ] T003 [P] `src/agentcenter/api/routers/conflicts.py` 라우터 골격 + `src/agentcenter/api/app.py` 등록
- [ ] T004 [P] `src/agentcenter/analysis/` job 핸들러 디스패치 골격(M2 job 인프라 재사용, kind=`conflict_check`/`merge_proposal`)
- [ ] T005 [P] `tests/unit/test_conflict_rules.py` 골격 — endpoint 정규화·인증 identity 비교 순수 함수 대상 (작성 후 FAIL 확인)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: US1~US3 공통 — 비교 규칙·분류 정책·후보 상태 기반

**⚠️ CRITICAL**: No user story work can begin until this phase is complete

- [ ] T006 `src/agentcenter/services/conflict_rules.py` — 정규화 연결 키(endpoint 정규화는 표시·비교 목적, 인증 경계 합치지 않음)·`auth_binding_ref`/scope/client/사용자 비교·exact_duplicate 판정(source_ref+content_hash) (07 §4, UT-006·UT-008)
- [ ] T007 `src/agentcenter/services/conflict_rules.py` — config/policy/dependency 상충 규칙: 명령명 충돌·공유 MCP 참조·반대 승인 지시·삭제 영향 역참조 (UT-009)
- [ ] T008 `src/agentcenter/services/similarity.py` — 의미 유사 권고 레이어: 규칙 1차 + 선택적 LLM 보조, 점수는 권고로만 출력·삭제/적용 호출 없음 (UT-007)
- [ ] T009 `src/agentcenter/services/merge_proposals.py` — proposal 상태·revision 증가 규칙·expected_version CAS·diff_ref/rationale 보존 골격 (07 §5, UT-031)
- [ ] T010 [P] `tests/unit/test_similarity_is_advisory.py` — UT-007 유사 권고만·부수효과 0 (작성 후 FAIL 확인)
- [ ] T011 [P] `tests/unit/test_merge_revision.py` — UT-031 PATCH→새 revision·재검사 요구 (작성 후 FAIL 확인)

**Checkpoint**: Foundation ready — user story implementation can now begin

---

## Phase 3: User Story 1 - 정확 중복·의미 유사·상충 분류 검사 (Priority: P1) 🎯 MVP

**Goal**: `POST /conflict-checks` → 비동기 분석 → `GET /conflict-checks/{id}`로 exact_duplicate/semantic_similar/config/policy/dependency 분류와 판정 한계가 조회된다.

**Independent Test**: IT-007 fixture(동일 해시·동명·유사 Skill·동일 URL 다른 인증·공유 플러그인·스냅샷 드리프트)로 분류 정확성과 한계 표시를 검증한다.

### Tests for User Story 1 (OPTIONAL - only if tests requested) ⚠️

- [ ] T012 [P] [US1] `tests/unit/test_exact_duplicate.py` — UT-006 동명만 병합 금지·동일 출처/해시만 exact_duplicate
- [ ] T013 [P] [US1] `tests/unit/test_mcp_identity.py` — UT-008 동일 endpoint 상이 인증/scope 별개 보존·토큰 공유 없음
- [ ] T014 [P] [US1] `tests/unit/test_conflict_kinds.py` — UT-009 명령명 충돌·공유 참조·삭제 영향 역참조
- [ ] T015 [P] [US1] `tests/integration/test_conflict_check_api.py` — IT-007 202→job→결과 조회·한계 표시·교차 조직 비밀 비노출

### Implementation for User Story 1

- [ ] T016 [US1] `src/agentcenter/api/routers/conflicts.py` — `POST /conflict-checks {snapshot_id, asset_version_id}`(202 check_id·job_id), `GET /conflict-checks/{id}` (06 §3)
- [ ] T017 [US1] `src/agentcenter/analysis/conflict_job.py` — 비교 오케스트레이션: 입력 고정(snapshot·asset_version·하위 구성·scope·인증 참조·의존성) → 4단계 분류 → `conflicts` 행 기록 (04 §7, 07 §5)
- [ ] T018 [US1] `src/agentcenter/services/conflict_check.py` — 권한: 대상 인벤토리+비교 자산 모두 읽기 scope 교집합, 다른 프로젝트 비밀 근거 비노출·판정 한계 필드(list_incomplete/auth_scope_unknown/stale_snapshot) (04 §7)
- [ ] T019 [US1] `src/agentcenter/services/conflict_check.py` — 결과 조립: conflicts(kind·left_ref·right_ref·evidence·severity·review_status) + 검사 기준 스냅샷 참조 + 설정 변경 시 재검사 요구 표시
- [ ] T020 [US1] `tests/integration/test_conflict_drift.py` — 스냅샷 드리프트·목록 불완전 시 무충돌 확정 금지 케이스 추가 (04 §7 실패 경로)

**Checkpoint**: US1 — 분류 API·분석 job·한계 표시 완성, IT-007 통과

---

## Phase 4: User Story 2 - Skill 파생 후보와 출처 계보·revision 관리 (Priority: P2)

**Goal**: `POST /merge-proposals`로 원본 보존 파생 후보·계보·diff가 생성되고, PATCH 시 새 revision·재검사·재승인이 강제된다.

**Independent Test**: IT-008 전반(POST→GET→PATCH→재스캔 요구)과 UT-031로 원본 불변·revision 증가·승인 재사용 차단을 검증한다.

### Tests for User Story 2 (OPTIONAL - only if tests requested) ⚠️

- [ ] T021 [P] [US2] `tests/integration/test_merge_proposal_lifecycle.py` — IT-008 POST 202→후보·diff·원본 계보 조회
- [ ] T022 [P] [US2] `tests/integration/test_merge_patch_revision.py` — UT-031 PATCH→revision+1·옛 승인/스캔 무효·409 CAS

### Implementation for User Story 2

- [ ] T023 [US2] `src/agentcenter/api/routers/conflicts.py` — `POST /merge-proposals {source_version_ids, snapshot_id}`(202 proposal_id·job_id), `GET /merge-proposals/{id}`, `PATCH /merge-proposals/{id}`(expected_version CAS) (06 §3)
- [ ] T024 [US2] `src/agentcenter/analysis/merge_proposal_job.py` — 원본 보존 검증(소유권·라이선스·존재) → Skill 파생 후보 생성 → 새 `asset_versions` candidate 행(content_hash 구분)·diff_ref·rationale·제약 추적 (04 §8, 07 §5)
- [ ] T025 [US2] `src/agentcenter/services/merge_proposals.py` — revision 관리: PATCH마다 revision+1·새 후보 hash·status 전이·관련 scan_reports·승인 무효화 연결 (UT-031)
- [ ] T026 [US2] `src/agentcenter/services/merge_proposals.py` — 후보 품질 게이트: 라이선스 불일치·제한 문구 누락·검사 불완전·원본 드리프트 시 적용 차단/재검토 상태 표시 [NEEDS CLARIFICATION: 승인 전이표는 spec 참조]
- [ ] T027 [US2] `src/agentcenter/services/audit.py` 연계 — 후보 생성·수정·검사 재요구 감사 이벤트(actor 분리) 기록 확인

**Checkpoint**: US2 — 후보 생성·계보·revision·재검사 강제 완성, IT-008 전반 통과

---

## Phase 5: User Story 3 - merge_apply 다중 대상 적용·부분 실패·복구 연계 (Priority: P3)

**Goal**: 승인된 merge_proposal이 `action:merge_apply` operation으로 M3 파이프라인을 타고, 문서·설정 diff만 적용되며 대상별 부분 결과·공유 의존성 보존·rollback이 동작한다.

**Independent Test**: merge_apply operation이 scan→승인→apply→대상별 결과→partial→rollback prepare/execute를 M3와 동일하게 통과하는지, 토큰 공유·코드 자동 병합 경로가 없음을 검증한다(IT-008 후반, IT-014 패턴).

### Tests for User Story 3 (OPTIONAL - only if tests requested) ⚠️

- [ ] T028 [P] [US3] `tests/integration/test_merge_apply_operation.py` — IT-008 후반 merge_apply 생성→M3 수명주기 연계·plan_hash에 proposal 결합
- [ ] T029 [P] [US3] `tests/integration/test_merge_apply_partial.py` — 다중 대상 부분 실패·shared_dependency·rollback 연계 (IT-014 패턴, M4.5)
- [ ] T030 [P] [US3] `tests/unit/test_merge_apply_scope.py` — merge_apply payload가 문서·설정 diff만 포함·토큰 공유/코드 병합 필드 거부

### Implementation for User Story 3

- [ ] T031 [US3] `src/agentcenter/services/merge_apply.py` — `action:merge_apply` operation 생성: merge_proposal_id·revision·후보 diff·targets를 plan_hash에 결합, M3 planned 진입 (04 §8, 06 §4.1)
- [ ] T032 [US3] `src/agentcenter/services/merge_apply.py` — 적용 내용 제한 검증: 문서·설정 diff만 허용, MCP 토큰 공유·원격 서버 코드·플러그인 실행 코드 자동 병합 페이로드 거부 (03 §3.5, 17 §7)
- [ ] T033 [US3] `src/agentcenter/api/routers/operations.py` — operations 생성 시 merge_proposal_id 참조 검증·후보 revision과 승인 범위 일치 확인 분기 추가 (M3 라우터 확장)
- [ ] T034 [US3] `src/agentcenter/services/merge_apply.py` — 대상별 결과 반영: operation_targets.result에 성공·실패·미실행 구분·공유 의존성 보존·shared_dependency 409 재사용 (M4.5 → M3 operation_targets)
- [ ] T035 [US3] rollback 연계 확인 — merge_apply partial/failed 시 M3 rollback prepare/execute(purpose=rollback)가 후보 diff 기준으로 동작하는지 통합 테스트 보강

**Checkpoint**: US3 — merge_apply 전 주기·부분 실패·복구 검증 완성, IT-008 전체 통과

---

## Phase 6: Polish & Cross-Cutting Concerns

**Purpose**: Improvements that affect multiple user stories

- [ ] T036 [P] `tests/contract/` — 06_API_설계서 §3 conflict-checks/merge-proposals 경로·enum·오류 코드·202 응답 계약 대조
- [ ] T037 [P] `graphify update .`로 graphify-out 갱신(프로젝트 규칙)
- [ ] T038 G4 게이트 검수 정리 — IT-007·IT-008·UT-006~009·UT-031 실행 결과표, 미실행/blocked 집계 분리(03 §4), 원본 보존·재검사·대상별 결과 증거 링크
- [ ] T039 로그 점검 — 분석 job·승인·적용·복구 감사 기록, 토큰·비밀 마스킹 확인
- [ ] T040 [P] spec.md NEEDS CLARIFICATION 3건(유사 판정 기준·proposal 승인 전이·라이선스 매트릭스) 구현 중 결정 내역을 docs 변경 제안 또는 후속 spec에 기록

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: 즉시 시작 가능(M2·M3 완료 전제)
- **Foundational (Phase 2)**: Setup 완료 후 — ALL user stories 차단
- **User Stories (Phase 3~5)**: Foundational 후 병렬 가능. US3는 US2의 merge_proposals 완료에 의존(실무상 US2 선행 권장)
- **Polish (Phase 6)**: 전체 완료 후

### User Story Dependencies

- **US1 (P1)**: Foundational만 — MVP
- **US2 (P2)**: Foundational + US1의 conflict-check 결과를 후보 입력으로 참조 가능(강한 결합은 아님)
- **US3 (P3)**: US2(merge_proposals) + M3 파이프라인 필수

### Within Each User Story

- 테스트 먼저 작성·FAIL 확인 → 서비스 → 라우터/워커 → 통합 검증
- 커밋은 task 또는 논리 단위로

### Parallel Opportunities

- T001~T004·T005 병렬, T010·T011 병렬
- US1의 T012~T014 테스트 병렬, US2·US3 일부 태스크 병렬
- Foundational 완료 후 US1 독립 진행, US2/US3는 인력 배정에 따라 순차/병렬

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. Phase 1+2 → US1(conflict-checks) → IT-007·UT-006~009 통과 → "중복·상충을 안전하게 분류" 가치 단독 제공
2. US2 추가 → 파생 후보·revision·재검사(IT-008 전반)
3. US3 추가 → merge_apply 실제 반영(IT-008 후반·부분 실패)

### Notes

- [P] tasks = different files, no dependencies
- [Story] label maps task to specific user story for traceability
- `docs/v1.0.0/` 수정 금지 — 계약 변경은 별도 문서 버전 관리
- LLM 보조 판정은 결정적 규칙 결과를 대체하지 않음(12_test_guide §3)
- merge_proposal 승인 전이표 등 NEEDS CLARIFICATION은 구현 착수 시 spec/plan에 결정 기록 후 진행
