# Tasks: 플랫폼 기반 — 인증·조직·커넥터 (M1 / 게이트 G1)

**Input**: Design documents from `/specs/001-platform-foundation/`

**Prerequisites**: plan.md, spec.md. 세부 계약 정본: `docs/v1.0.0/06_API_설계서_v1.0.0.md` §1~§2, `docs/v1.0.0/07_DB_설계서_v1.0.0.md` §1~§3·§8, `docs/v1.0.0/04_기능별상세설계서_v1.0.0.md` §1~§2.

**Tests**: 문서상 모든 케이스는 미실행 상태이며, 구현 시 `08_단위_test_cases`(UT)·`10_통합_test_cases`(IT) ID에 연결한다. 테스트 태스크는 spec이 요구하는 계약 검증이므로 포함한다.

**구현 상태 참고 (FOUNDATION_NOTES.md §7~9)**: 저장소 루트는 `src/agentcenter/` + `tests/`이며 기반 인프라 상당 부분이 이미 구현되어 있다 — OIDC 세션 인증(`services/oidc.py`, `api/routers/auth.py`), 세션 쿠키·CSRF(`api/csrf.py`), 오류 봉투·접근 로그·헬스(`api/app.py`, `appctx.py`), `organizations`~`capability_records`·`audit_logs`·`jobs`·`outbox`·`idempotency_records` 스키마(`store/schema_sqlite.py`·`schema_pg.py`)와 store mixin(`store/identity.py`·`platform.py`). 따라서 인증·감사·멱등·헬스 관련 태스크는 신규 greenfield가 아니라 **기존 구현의 재사용·검증·갭 보완**으로 수행한다. 단, 실제 레이아웃은 `store/schema.sql` 단일 파일이 아니라 `schema_sqlite.py`/`schema_pg.py` 이중 스키마 + `migrations.py`이고, `store/repos/`·`workers/`·`artifacts/` 디렉터리는 아직 없다 — 아래 태스크의 경로는 이 실제 구조에 맞춰 해석한다(신규 모듈 분리는 구현 시 결정).

**Organization**: 사용자 스토리(US1~US4)별 그룹화. 각 스토리는 독립 구현·검증 가능.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: 병렬 가능(서로 다른 파일·의존 없음)
- **[Story]**: US1~US4. F=Foundational

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: 프로젝트 초기화와 기본 구조

- [X] T001 `pyproject.toml` 생성 — Python >=3.12, `uv` 관리, FastAPI·psycopg·pytest·ruff·mypy 의존성 선언 (WBS M1.1~M1.5 공통 기반)
- [X] T002 [P] `src/agentcenter/` 패키지 골격 생성 — `api/`, `auth/`, `store/`, `services/`, `artifacts/`, `workers/` 디렉터리와 `__init__.py` (plan.md 구조)
- [X] T003 [P] `tests/unit/`, `tests/contract/`, `tests/integration/` 디렉터리와 공통 fixture(테스트 DB·가짜 시계·OIDC 모형 provider) 생성
- [X] T004 [P] `ruff`·`mypy`·`pytest` 설정을 `pyproject.toml`에 추가하고 `uv run ruff check src/agentcenter tests` 통과 확인
- [X] T005 `.env.example` 작성 — DATABASE_URL·OIDC issuer/client·artifact root·한도 상한 등. 비밀 원문 커밋 금지 (`.gitignore` 확인)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: 모든 스토리가 의존하는 공통 계약·인프라

**⚠️ CRITICAL**: 이 단계 완료 전 사용자 스토리 작업 불가

- [X] T006 `src/agentcenter/store/db.py` — 커넥션·tx 생명주기. **이미 구현됨**(SQLite/PG 이중 방언, `pg_dialect.py`·`migrations.py`) — 검증과 부족분 보완만 수행 (WBS M1.4)
- [X] T007 스키마 — `client_installations`·`capability_records`·`audit_logs`·`jobs`·`outbox`·`idempotency_records` 포함 `07_DB_설계서` §3·§4(artifact_refs)·§7·§8·§9 테이블이 `store/schema_sqlite.py`·`store/schema_pg.py`에 이미 존재 — 커버리지 검증 후 누락분(예: `artifact_refs`)만 `migrations.py`로 추가 (WBS M1.1~M1.5). `client_installations` 행 생성 경로는 spec.md Assumptions의 [NEEDS CLARIFICATION] 항목 참조 — 생성 API 없이 스키마만 포함
- [X] T008 `src/agentcenter/api/errors.py` — `{error:{code,message,request_id,details}}` 변환·상태 코드 매핑(401/403/404/422/409/410/429/503), 오류 코드 enum(`unsupported_capability`, `idempotency_conflict`, `connector_revoked` 등 `06_API_설계서` §1.1) (WBS M1.1)
- [X] T009 `src/agentcenter/api/appctx.py` + `src/agentcenter/auth/principals.py` — 요청 컨텍스트(request_id·인증 주체·조직 scope) 클로저와 웹/커넥터 principal 모델 (WBS M1.1)
- [X] T010 `src/agentcenter/api/deps.py` — 웹 세션 인증·커넥터 Bearer 인증 Depends, 조직·프로젝트·머신 scope 교집합 검사 헬퍼(조회 404/행위 403/미인증 401 분기) (WBS M1.1~M1.3)
- [X] T011 [P] `src/agentcenter/api/idempotency.py` — `Idempotency-Key` 필수 검사·`(principal,route,key_hash)` UNIQUE·body hash 비교·원 응답 재생 의존성 (WBS M1.4, `06_API_설계서` §1.2)
- [X] T012 [P] `src/agentcenter/api/csrf.py` + 세션 쿠키 정책 — HttpOnly·Secure·SameSite, 쓰기 요청 CSRF 토큰 검증 (WBS M1.1, `06_API_설계서` §1)
- [X] T013 [P] `src/agentcenter/services/audit.py` + `logging_conf.py` — append-only 감사 기록(request_id·행위자·결정), 접근/에러/인증 로그, 토큰·비밀 마스킹 필터 (`17_운영_보안_가이드` §8, UT-030) (WBS M1.1)
- [X] T014 [P] `src/agentcenter/api/app.py` — create_app 조합(미들웨어 순서: request_id→접근 로그→인증→라우터), `/health/live`·`/health/ready` 등록 (`02_시스템상세설계서` §8)
- [X] T015 `src/agentcenter/store/` — organizations/users/memberships/projects/machines/connectors/enrollments/jobs/outbox/idempotency는 `identity.py`·`platform.py` mixin에 **이미 구현됨** — `client_installations`·`capability_records` repo 메서드와 `artifact_refs` 저장·`audit_logs` append-only 조회 경로의 갭만 보완 (WBS M1.1~M1.5)
- [X] T016 `tests/contract/test_error_contract.py` — 오류 형식·상태 코드 표가 `06_API_설계서` §1.1과 일치하는지 계약 테스트 (IT-001 연결)

**Checkpoint**: 인증·scope·멱등·오류 계약이 모두 작동하는 빈 API 골격. 이후 스토리 병렬 가능.

---

## Phase 3: User Story 1 - 조직·계정·프로젝트·머신 등록과 scope 집행 (Priority: P1) 🎯 MVP

**Goal**: OIDC 로그인→`/me`→프로젝트·머신 등록·조회가 조직 격리 하에 동작

**Independent Test**: `IT-001`(로그인·CSRF·역할), `IT-002`(조직 격리), `UT-001`(조직 접근 판정), `UT-002`(프로젝트·머신 범위) 통과

### Tests for User Story 1

- [X] T017 [P] [US1] `tests/unit/test_tenancy_policy.py` — UT-001·UT-002 조직/project/machine scope 판정 단위 테스트 (먼저 FAIL 확인)
- [X] T018 [P] [US1] `tests/integration/test_auth_isolation.py` — IT-001·IT-002: 세션 없음 401, CSRF 누락 403, 조회자 승인 시도 403, 교차 조직 404·목록 제외

### Implementation for User Story 1

- [X] T019 [US1] `src/agentcenter/auth/oidc.py` — OIDC 인증 흐름(issuer/subject 검증, 세션 발급). 제공자 미정이므로 issuer·client를 설정 주입 가능한 어댑터로 구현하고 테스트는 모형 provider 사용 (`03_개발로드맵` §6)
- [X] T020 [US1] `src/agentcenter/auth/session.py` — HttpOnly·Secure·SameSite 세션 쿠키 발급·검증·만료 (WBS M1.1)
- [X] T021 [P] [US1] `src/agentcenter/services/tenancy.py` — 멤버십·프로젝트·머신 scope 해석·교집합 평가, 본문 organization_id 주장 무시 (WBS M1.1~M1.2)
- [X] T022 [US1] `src/agentcenter/api/routers/core.py` — `GET /api/v1/me`(회원·조직·역할·허용 범위) + `/health` 외 헬스 경로 (`06_API_설계서` §2)
- [X] T023 [US1] `src/agentcenter/api/routers/projects.py` — `GET/POST /projects`, 목록 cursor 계약 (WBS M1.2)
- [X] T024 [US1] `src/agentcenter/api/routers/machines.py` — `GET/POST /machines`, `GET/PATCH /machines/{id}`; payload `name/os/os_version/device_type/project_ids`, version CAS·409 (WBS M1.2)
- [X] T025 [US1] 감사 로그 연결 — 로그인 성공/실패·권한 거부·머신 등록/변경을 `services/audit.py`로 기록(request_id 포함, 비밀 없음) (WBS M1.1, `17` §8)
- [X] T026 [US1] US1 검증 — T017·T018 전부 통과 확인 후 커밋

**Checkpoint**: US1 독립 검증 가능. 로그인→조직 확인→머신 등록 흐름 시연 가능.

---

## Phase 4: User Story 2 - 일회성 커넥터 등록·연결·철회 (Priority: P2)

**Goal**: 10분 일회용 등록 토큰→커넥터 enroll→credential 해시 저장→revoke 차단

**Independent Test**: `IT-003`(일회 등록·철회), `UT-003`(커넥터 바인딩) 통과

### Tests for User Story 2

- [X] T027 [P] [US2] `tests/unit/test_connector_binding.py` — UT-003 바인딩 위조 거부 단위 테스트
- [X] T028 [P] [US2] `tests/integration/test_enrollment_lifecycle.py` — IT-003: 등록 재사용·만료·revoke 후 poll/heartbeat/event/result 차단, 응답 유실 복구(새 등록+이전 철회)

### Implementation for User Story 2

- [X] T029 [US2] `src/agentcenter/services/connectors.py` — 등록 토큰 발급(머신 결합·10분 만료·해시 저장)·원자적 1회 소비 CAS·credential 발급(원문 1회 반환, 해시만 저장)·회전·철회 (WBS M1.3, `04` §2). credential 회전의 겹침 기간·폐기 시각 기록은 문서 계약이 아닌 설계 결정(spec.md Edge Cases 참조) — 구현 시 config/정책 값으로 분리
- [X] T030 [US2] `src/agentcenter/api/routers/enrollments.py` — `POST /connector-enrollments`(운영자), `POST /connectors/enroll`(등록 토큰 인증, Idempotency-Key 예외: credential 원문 비저장) (`06_API_설계서` §1.2·§2)
- [X] T031 [US2] `src/agentcenter/api/routers/connectors.py` — `POST /connectors/{id}/revoke`(운영자): 철회·대기 명령 차단 표시·감사 기록 (`04` §2, `17` §3)
- [X] T032 [US2] 커넥터 Bearer 인증 연결 — `deps.py`의 커넥터 principal이 credential 해시 검증→connector_id/org_id/machine_id 도출→revoked_at/만료/recovery_epoch 확인, payload 주장 불신 (`17` §3)
- [X] T033 [US2] US2 검증 — T027·T028 통과, 등록→수집→철회→재전송 차단 시나리오 확인 후 커밋

**Checkpoint**: US1+US2 독립 검증 가능. 실제 커넥터 바이너리는 범위 외(서버 계약만).

---

## Phase 5: User Story 3 - PostgreSQL 작업 큐·outbox·멱등 기록 (Priority: P3)

**Goal**: SKIP LOCKED lease·fencing job 큐와 outbox 원자 커밋, 멱등 미들웨어

**Independent Test**: `UT-020`(멱등 키), `UT-024`(lease fencing), `IT-011`(dispatch 원자성·재시작), `IT-012`(claim 경쟁·lease)

### Tests for User Story 3

- [X] T034 [P] [US3] `tests/unit/test_idempotency.py` — UT-020 동일 본문 재사용·다른 본문 409·권한 재검사
- [X] T035 [P] [US3] `tests/unit/test_queue_lease.py` — UT-024 fence 증가·구 fence 거부
- [X] T036 [P] [US3] `tests/integration/test_queue_dispatch.py` — IT-011 커밋 전후 중단 재기동, IT-012 동시 claim·만료·중복 결과

### Implementation for User Story 3

- [X] T037 [US3] `src/agentcenter/store/queue.py` — `jobs` SKIP LOCKED claim·lease_until·fencing_token 증가·상태 CAS, `FOR UPDATE` 기반 outbox 조회·published_at 갱신 (WBS M1.4, `07` §8~§9)
- [X] T038 [US3] `src/agentcenter/workers/dispatcher.py` — outbox 발행 루프와 job claim 워커 골격(도메인 kind는 후속 스펙이 등록) (`02` §7)
- [X] T039 [US3] `src/agentcenter/store/repos/idempotency.py` — idempotency_records 조회·기록·만료 정리, body hash 정규화 (WBS M1.4)
- [X] T040 [US3] `src/agentcenter/api/routers/jobs.py` — `GET /jobs/{job_id}` 상태 조회(queued/running/completed/failed/cancelled + 도메인 결과 ID) (`06_API_설계서` §3)
- [X] T041 [US3] US3 검증 — T034~T036 통과 후 커밋

**Checkpoint**: US1~US3 독립 검증 가능. 멱등·큐 기반이 후속 비동기 API의 전제.

---

## Phase 6: User Story 4 - 접근 제한 artifact 저장소 인터페이스 (Priority: P3)

**Goal**: 해시 검증·조직 격리·경로 탈출 차단을 갖춘 ArtifactStore

**Independent Test**: `tests/unit/test_artifact_store.py` — put/get/delete·sha256 검증·교차 조직 404·경로 탈출 거부

### Tests for User Story 4

- [X] T042 [P] [US4] `tests/unit/test_artifact_store.py` — 저장·조회·해시 불일치·경로 탈출(`../`·절대·symlink)·조직 간 접근 차단·삭제 표식

### Implementation for User Story 4

- [X] T043 [US4] `src/agentcenter/artifacts/base.py` — `ArtifactStore` 프로토콜(put/get/delete/head/verify), `artifact_refs` 메타데이터 연동 인터페이스 (`07` §4, `02` §1)
- [X] T044 [US4] `src/agentcenter/artifacts/local.py` — 로컬 FS 구현: storage_key 정규화·승인 루트 제한·링크/재분석 지점 검사·sha256 검증·retention/deleted_at 적용 (`17` §6)
- [X] T045 [US4] 다운로드/내부 조회 경로 — 공개 URL 없이 권한 검증 후 스트리밍, request_id·감사 기록 (WBS M1.5)
- [X] T046 [US4] US4 검증 — T042 통과 후 커밋

---

## Phase 7: Polish & Cross-Cutting Concerns

**Purpose**: G1 게이트 검수와 공통 마감

- [X] T047 `tests/contract/` OpenAPI 스키마가 `06_API_설계서` 경로·enum·오류 예제와 일치하는지 검증 추가 (`06` §6)
- [X] T048 G1 게이트 체크리스트 실행 — `03_개발로드맵` §2 G1 종료 증거(인증·등록·철회·교차 조직 차단 검증 기록) 대응, `04` §2 통합 검사 항목(등록→수집→철회→재전송 차단, 두 조직 동일 경로) 확인
- [X] T049 [P] `17_운영_보안_가이드` 필수 로그 체크리스트 대조 — 접근·에러·인증·감사 로그가 request_id와 함께 기록되고 비밀 마스킹 확인 (UT-030, IT-021)
- [X] T050 [P] `uv run pytest`, `uv run ruff check src/agentcenter tests`, `uv run mypy src/agentcenter` 전체 통과 확인
- [X] T051 마이그레이션·시드 스크립트 — `store/schema.sql` 적용 절차와 개발용 fixture 조직/사용자 시드 문서화

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: 즉시 시작 가능
- **Foundational (Phase 2)**: Setup 완료 후 필수 — 모든 스토리 차단
- **US1 (Phase 3)**: Foundational 후. US2~US4와 병렬 가능하나 US1의 scope 검사가 선행 권장
- **US2 (Phase 4)**: Foundational 후. US1의 machines/repos에 의존(T029~T031은 T023·T024 완료 권장)
- **US3 (Phase 5)**: Foundational 후 독립. 단 US2의 커넥터 인증과 jobs 조회가 통합되려면 US1~US2 완료 권장
- **US4 (Phase 6)**: Foundational 후 독립. US3의 비동기 job이 artifact를 쓰려면 US4 인터페이스 필요
- **Polish (Phase 7)**: 원하는 스토리 완료 후

### User Story Dependencies

- US1: Foundational만 의존 — MVP 단독 가능
- US2: Foundational + US1(machines·scope) — 커넥터 없이도 계약 테스트 가능
- US3: Foundational — 큐 자체는 독립, 도메인 연동은 후속
- US4: Foundational — 저장소 인터페이스 독립

### Parallel Opportunities

- T002~T005, T011~T014, T017~T018, T027~T028, T034~T036, T042, T049~T050은 [P] 병렬 가능
- Foundational 완료 후 US1~US4는 파일 충돌 없는 한 병렬 진행 가능(US2는 machines 라우터 파일 미수정)

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. Phase 1 Setup → Phase 2 Foundational 완료
2. Phase 3 US1 완료 → IT-001·IT-002·UT-001·UT-002 검증 → G1 부분 충족(인증·조직 격리)

### Incremental Delivery

1. Setup + Foundational → 공통 계약 기반
2. US1 → 조직·머신 관리 MVP
3. US2 → 커넥터 등록·철회 (G1 핵심 증거 완성)
4. US3 → 비동기 기반 (후속 스펙 전제)
5. US4 → artifact 저장소 (M2 전제)
6. Polish → G1 게이트 검수

### G1 Gate Mapping

| G1 종료 증거 (`03` §2) | 대응 태스크/테스트 |
|---|---|
| 인증·등록·철회 검증 기록 | T019~T033, IT-001·IT-003 |
| 교차 조직 차단 | T010·T021, IT-002, UT-001 |
| 웹 세션/커넥터 Bearer 권한 분리 | T010·T032, UT-003 |
| 커넥터 범용 원격 셸 부재 | T032(허용 작업만) + 설계 검토 |

---

## Notes

- 모든 테스트는 구현 전 FAIL 상태를 먼저 확인한다(contracts-first).
- 계약 변경이 필요하면 `docs/v1.0.0` 정본 문서와 spec/plan/tasks를 함께 갱신한다(`03` §7).
- OIDC 제공자·artifact 저장소 백엔드·한도 수치는 미정 항목으로 config 주입 가능하게 두고 하드코딩하지 않는다.
- 커밋은 태스크 또는 논리 단위로 수행한다.
