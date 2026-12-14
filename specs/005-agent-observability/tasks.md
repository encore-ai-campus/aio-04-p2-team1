# Tasks: 관제와 이력 (Agent Observability)

**Input**: Design documents from `/specs/005-agent-observability/`

**Prerequisites**: plan.md, spec.md (research.md/data-model.md/contracts/는 본 spec에서 plan.md에 통합 — 필요 시 분리 작성)

**Tests**: 포함 — 설계 문서가 UT/IT/UI 케이스 ID를 명시하므로 테스트 작업을 태스크로 포함한다. 모든 케이스는 작성 시 `미실행` 상태로 기록한다.

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story.

**매핑**: WBS M5.1(에이전트·세션·Run·모델 분리), M5.2(이벤트 정규화·중복 제거·순서), M5.3(heartbeat·연결 상태), M5.4(실측 어댑터 대조), M5.5(SSE 재연결·보존 만료) — 출처 `docs/v1.0.0/03_개발로드맵_v1.0.0.md` §3.6. 검수 ID: UT-025~029·030, IT-017~019, UI-012~015·019·020 (`08/10/13` 문서).

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: 관제 도메인 구현에 필요한 프로젝트 골격

- [x] T001 기존 `src/agentcenter/` 패키지 구조 확인 — foundation 코드(`api/{app,appctx,csrf,pagination,sensitive_fields}.py`, `api/routers/{auth,core}.py`, `store/{db,schema_sqlite,schema_pg,pg_dialect,migrations,identity,platform,util}.py`, `security.py`, `config.py`, `webutil.py`)가 이미 존재함을 확인하고, 관제 도메인에 필요한 모듈(`services/` 도메인 서비스·관제 라우터·관제 store mixin)만 추가한다. `uv`·Python>=3.12·FastAPI·Pydantic·pytest 의존성은 `pyproject.toml`에 이미 존재
- [x] T002 [P] 표준 오류 `{error:{code,message,request_id,details}}`와 코드 enum(`unsupported_capability`, `cursor_expired`, `idempotency_conflict`, `connector_revoked` 등) — 기존 오류 변환 지점(`webutil.py`·api 예외 핸들러)을 확인해 재사용하고, 관제 전용 코드 enum만 추가 — 06_API §1.1
- [x] T003 [P] 기존 `config.py`에 관측 설정 추가 — heartbeat 30/90/300초, 이벤트 보존 30일, batch 크기·속도 상한 플레이스홀더(16 §4, 07_DB §10). UUID·RFC3339 UTC 헬퍼는 기존 공통 유틸을 재사용하고 없으면 추가
- [x] T004 관제 테이블 스키마 추가 — `agents`, `agent_sessions`, `runs`, `events`, `usage_records`를 `store/schema_sqlite.py`와 `store/schema_pg.py` 양쪽에 정의하고 `store/migrations.py`에 기존 DB ALTER 보강 추가(07_DB §7 제약·UNIQUE·CHECK 포함). `connectors`·`audit_logs`·`idempotency_records`는 foundation 테이블 재사용(FOUNDATION_NOTES §7)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: 모든 user story가 의존하는 인증·scope·커넥터 결합·멱등 기반

**⚠️ CRITICAL**: No user story work can begin until this phase is complete

- [x] T005 [P] [FOUND] 커넥터 Bearer 인증·웹 세션(OIDC·CSRF) dependency **검증·재사용** — foundation에 `connectors.credential_hash` SHA-256 조회·`revoked_at IS NULL` 검사·조직/머신 서버 도출이 이미 구현됨(FOUNDATION_NOTES §8). 관제 경로에서 connector_id·organization_id·machine_id 도출과 payload 주장 불신뢰(06 §1, 17 §3)를 확인하는 테스트만 추가하고, 필요 시 `api/` 의존성 헬퍼로 관제 라우터에 연결
- [x] T006 [P] [FOUND] `idempotency_records` 조회·기록 헬퍼 **검증·재사용** — foundation 테이블(UNIQUE(principal,route,key_hash), 같은 body는 기존 응답·다른 body는 409)이 이미 존재(FOUNDATION_NOTES §7). 관제 라우터(batch·manual-agents POST)에 연결하고 credential 원문 캐시 금지(06 §1.2, 07 §8) 동작을 검증
- [x] T007 [P] [FOUND] scope 검증 **검증·확장** — foundation의 조직 scope 검사(`_request_org_id`, 멤버십 기반)를 확인하고, 관제 조회 경로의 조직·프로젝트·머신 교집합 검사·타 조직 404/금지 행위 403 구분(17 §2)을 `GET /events`·SSE 포함 동일 적용(06 §6)하도록 확장
- [x] T008 [P] [FOUND] 공통 페이지네이션 **검증·재사용** — `api/pagination.py`의 cursor·limit(기본50·최대200)·`items`/`next_cursor` 계약을 확인하고 관제 목록 응답에 적용 — 06 §1
- [x] T009 [FOUND] `api/app.py` 라우터 등록·로깅 **검증·확장** — `/api/v1` 라우터 등록 골격·`request_id` 컨텍스트·접근·에러 로그 미들웨어(민감값 마스킹)는 foundation에 이미 존재(FOUNDATION_NOTES §9). 관제 라우터(`observability`, `manual_agents`)를 등록하고 관제 경로 로깅을 확인 — 로그 절대 원칙 준수
- [x] T010 [FOUND] append-only 감사 기록 헬퍼 **검증·재사용** — `audit_logs` 테이블과 기록 경로가 foundation에 존재(FOUNDATION_NOTES §7). actor_type/id·action·decision·request_id·redacted_details 계약을 확인하고 이벤트 충돌·수동 확인·접속 감사에 재사용(07 §7)

**Checkpoint**: Foundation ready — 커넥터 인증·멱등·scope·감사가 동작하면 user story 병렬 착수 가능

---

## Phase 3: User Story 1 - 커넥터 이벤트 수집·중복 제거·연결 상태 계산 (Priority: P1) 🎯 MVP

**Goal**: `POST /heartbeats`, `POST /events/batch`로 정규화 이벤트를 수집하고 event_id dedup·epoch/sequence·receive_cursor·연결 상태를 계산한다 (M5.2·M5.3, AC-OBS-02)

**Independent Test**: 중복·역순·epoch 변경·heartbeat 중단/재전송을 주입해 events·connectors·runs 테이블과 연결 상태를 조회한다 (IT-017)

### Tests for User Story 1 ⚠️

- [x] T011 [P] [US1] 단위 테스트 작성 `tests/unit/test_ingestion.py` — UT-026(이벤트 중복: 동일 event_id 재전송 멱등, 다른 payload 충돌 감사), UT-027(역순·종료: source_sequence 역전·epoch 변경 시 상태 미회귀)
- [x] T012 [P] [US1] 단위 테스트 작성 `tests/unit/test_connection.py` — UT-025(heartbeat 연결 시간: fake clock으로 30/90/300초 경계, heartbeat가 run 상태 미변경)
- [x] T013 [P] [US1] 통합 테스트 작성 `tests/integration/test_observability_ingest.py` — IT-017(중복 batch·늦은 running 이벤트·서버/원본 시계 차이·단절·재연결, 외부 쓰기 없이 상태 검증)

### Implementation for User Story 1

- [x] T014 [P] [US1] 관제 테이블 저장소 매핑 — T004의 `agents`, `runs`, `agent_sessions`, `events`, `usage_records` 스키마에 대한 store mixin/쿼리 함수 추가(07_DB §7 제약: UNIQUE(connector_id,event_id), runs 상태 CHECK, FK 복합 참조). `connectors`·`idempotency_records`·`audit_logs`는 foundation 테이블 재사용
- [x] T015 [US1] `services/ingestion.py` 구현 — batch 스키마 검증(허용 필드·크기 상한), `(connector_id,event_id)` dedup, 동일 id·다른 payload 충돌 감사 기록, source_epoch/sequence 보존, receive_cursor 부여(원본 순서와 독립), 멱등 응답(T006 활용)
- [x] T016 [US1] `services/run_projection.py` 구현 — 이벤트→Run 상태 투영기. terminal 상태 불변 가드, 정정은 별도 이력, 늦은 이벤트는 이력 추가만, `model_evidence`·null 보존, usage_records에 null≠0·evidence 기록
- [x] T017 [US1] `services/connection.py` 구현 — 서버 수신 시각 기준 online/stale/offline/unregistered 계산(30/90/300초 초기안, config 주입 가능), heartbeat는 last_seen_at만 갱신, 철회 connector 수신 차단
- [x] T018 [US1] `api/routers/observability.py`에 `POST /heartbeats`, `POST /events/batch` 엔드포인트 — connector 인증(T005), Idempotency-Key(T006), 허용 스키마·크기 검증, request_id 로깅
- [x] T019 [US1] events 조회용 `GET /events` 기본 구현(cursor·run·machine·type 필터, cursor 페이지네이션) — US1 수집 데이터의 최소 조회 경로
- [x] T020 [US1] `tests/integration` fixture — connector 등록·credential 발급 헬퍼, fake clock, 이벤트 batch 생성기(중복·역순·epoch 변경 시나리오)

**Checkpoint**: US1 독립 검증 — IT-017 통과 시 수집 파이프라인 MVP 확정

---

## Phase 4: User Story 2 - Run 상태 투영과 이벤트 이력 (Priority: P1)

**Goal**: 수집 이벤트를 agent_sessions·runs에 투영해 9종 Run 상태·이력·필드별 출처를 제공한다 (M5.1 일부, AC-OBS-02)

**Independent Test**: running Run에 heartbeat 중단·늦은 이벤트·중복 batch를 주입하고 `GET /runs/{run_id}`로 상태·이력·출처를 확인한다

### Tests for User Story 2 ⚠️

- [x] T021 [P] [US2] 단위 테스트 작성 `tests/unit/test_run_projection.py` — UT-027 보강(terminal 불변·정정 이력·waiting_input/waiting_approval 전이 규칙), UT-028(관측 근거·누락: null/unknown 보존, configured만 있는 Run)
- [x] T022 [P] [US2] 통합 테스트 작성 `tests/integration/test_runs_projection.py` — 다중 세션·동시 Run·종료 Run 뒤늦은 이벤트 시나리오, `runs` 상태·`last_source_epoch/sequence` 검증

### Implementation for User Story 2

- [x] T023 [US2] `services/run_projection.py` 확장 — 세션/Run 생성·업데이트 규칙(external_run_id upsert, snapshot_id 결합), 상태 전이표 구현, 정정 이력 기록 방식 결정·구현(문서상 "별도 이력" — audit_logs 또는 전용 이력 테이블, plan.md 데이터 모델 참조)
- [x] T024 [US2] `services/usage.py` — usage_records 집계 시 null≠0, 공급자 청구액/추정 분리, evidence 전파(미수집 토큰 0 집계 금지 — 17 §8)
- [x] T025 [US2] `api/routers/observability.py`에 `GET /runs`, `GET /runs/{run_id}` 구현 — 필터(세션·프로젝트·모델·상태·시간), 필드별 evidence·수집 시각·requested_model/response_model 분리 응답, scope 검증(T007)
- [x] T026 [US2] 이벤트 type ↔ Run 상태 전이 매핑표 문서화 — `docs/` 내 어댑터 계약 초안 또는 코드 내 상수 + 주석(Edge Cases의 NEEDS CLARIFICATION 해소 산출물)

**Checkpoint**: US1+US2 — 관제 읽기 MVP(이력·상태 정확성) 확정

---

## Phase 5: User Story 3 - 에이전트 목록·Run 상세 관제 조회와 증거 등급 (Priority: P2)

**Goal**: `GET /agents` 등 관제 조회 API와 증거 5등급·출처·확인 시각 표시 (M5.1, AC-OBS-01)

**Independent Test**: 수집·투영 fixture로 `GET /agents`·`GET /runs/{id}`를 호출해 evidence·출처·null 표시·scope 404를 검증한다 (IT-019 일부)

### Tests for User Story 3 ⚠️

- [x] T027 [P] [US3] 단위 테스트 작성 `tests/unit/test_agents_query.py` — UT-028(증거 등급 매핑, null/unknown 표현, 별칭≠응답모델)
- [x] T028 [P] [US3] 통합 테스트 작성 `tests/integration/test_agents_scope.py` — IT-002(AC-AUTH-01 교차 절단 케이스) 범위의 관제 조회 부분(타 조직 agent/run 404, 목록 제외) + IT-019의 커넥터 이벤트→runs/agents 조회 부분

### Implementation for User Story 3

- [x] T029 [P] [US3] `services/agents.py` — agents 목록 쿼리 서비스: 서비스·실제 제공자(provider_family)·요청/응답 모델·OS·장치·실행 형태 정규화 필드 조립, evidence/configured_at 집계
- [x] T030 [P] [US3] Agent·Run·Event 응답 Pydantic 스키마 확정(`api/` 라우터 인접 또는 `services/` 하위 — 기존 코드의 모델 배치 관례를 따름) — 필드별 `{value, evidence, observed_at}` 구조(또는 동등 표현), UI 계약과 정합(18_화면설계서 참조)
- [x] T031 [US3] `api/routers/observability.py`에 `GET /agents` 구현 — AI 서비스·머신·클라이언트·연결 상태 필터, cursor 페이지네이션, scope 필터(T007)
- [x] T032 [US3] Run 상세 응답에 snapshot_id·configuration_hash·실행 당시 구성 연결 필드 포함 — G3 구성 해시 계약과 결합(03 §2 주의사항)
- [x] T033 [US3] 조회 로그·감사 — 관제 조회 행위 audit_logs 기록(17 §8, 행위자·대상·request_id), 비밀 마스킹 검증(UT-030 — AC-AUTH-01 교차 절단 케이스)

**Checkpoint**: US3 — AC-OBS-01 조회 계약 완성

---

## Phase 6: User Story 4 - 수동 에이전트 등록·수정 (Priority: P2)

**Goal**: `POST /manual-agents`, `PATCH /manual-agents/{agent_id}`로 비커넥터 클라이언트 수동 등록 (M5.1, AC-OBS-01)

**Independent Test**: 등록→`GET /agents` 재조회→evidence=manual·confirmed_by·last_confirmed_at·response_model=null 확인, runs 미생성 확인, PATCH CAS 검증 (IT-019)

### Tests for User Story 4 ⚠️

- [x] T034 [P] [US4] 단위 테스트 작성 `tests/unit/test_manual_agents.py` — evidence=manual 강제, confirmed_by/last_confirmed_at 서버 기록, response_model=null 강제, 위조 필드 거부
- [x] T035 [P] [US4] 통합 테스트 작성 `tests/integration/test_manual_agents.py` — IT-019 전체(POST/PATCH/GET 재조회, Run·실측 이벤트 미생성, expected_version 409, 클라이언트 확인자·시각 위조 불신)

### Implementation for User Story 4

- [x] T036 [P] [US4] `services/manual_agents.py` 구현 — agents+client_installations 동일 조직·머신 범위 생성, `registration_mode=manual`·`evidence=manual`·`confirmed_by`(인증 사용자)·`last_confirmed_at`(서버 시각) 서버측 기록, response_model=null 강제, Run/이벤트 자동 생성 금지
- [x] T037 [P] [US4] `api/routers/manual_agents.py`에 `POST /manual-agents`(201), `PATCH /manual-agents/{agent_id}`(expected_version CAS→200/409) 구현 — 조직 관리 권한·머신 scope 확인(T007), Idempotency-Key(T006), 감사 기록(T010)
- [x] T038 [US4] `GET /agents` 응답에 수동 신고 상태·출처·확인 시각 명시 필드 포함 — US3 응답 스키마 확장(수동 항목 구분 표시)
- [x] T039 [US4] connector 연결 시 수동 확인 기록 보존 로직 — 실측 evidence 누적과 manual 이력 공존 검증(IT-019 시나리오)

**Checkpoint**: US4 — ChatGPT/Gemini 웹 등 수동 관제 경로 완성

---

## Phase 7: User Story 5 - SSE 실시간 스트림 재연결·보존 만료 복구 (Priority: P3)

**Goal**: `GET /events/stream` SSE + Last-Event-ID 재개 + 410 cursor_expired 재동기화 (M5.5, AC-OBS-02)

**Independent Test**: 이벤트 생성→Last-Event-ID 재연결→이후 cursor만 수신, 만료 cursor→410→GET /events 재조회→재구독 시 중복 없음 (IT-018)

### Tests for User Story 5 ⚠️

- [x] T040 [P] [US5] 단위 테스트 작성 `tests/unit/test_sse_cursor.py` — UT-029(SSE cursor 의미: receive_cursor 순서·Last-Event-ID 매핑·만료 판정 기준)
- [x] T041 [P] [US5] 통합 테스트 작성 `tests/integration/test_sse_resume.py` — IT-018(정상 재개·410 후 권한 범위 snapshot 재동기화·중복 방지·스트림 권한 필터)

### Implementation for User Story 5

- [x] T042 [US5] `services/sse.py` 구현 — 권한 필터된 이벤트 스트림(organization/project/machine scope 적용), receive_cursor 기반 Last-Event-ID 파싱·재개, 보존 기간 경과 cursor에 410 `cursor_expired` 반환, 빈 이벤트≠완료 원칙
- [x] T043 [US5] `api/routers/observability.py`에 `GET /events/stream` 엔드포인트 — SSE 응답, scope 검증(T007), 연결·재연결 로깅(request_id, 민감값 없음), proxy timeout 고려(16 §7)
- [x] T044 [P] [US5] `frontend/src/hooks/useEventStream.ts` — EventSource/Last-Event-ID 관리, 410 수신 시 GET /events 재조회→재구독 플로우, 재동기화 중 표시 상태
- [x] T045 [P] [US5] UI 계약 대조 — UI-014(중복·역순), UI-015(만료 복구), UI-019(키보드·색상 독립) 시나리오를 `tests/ui/` 행동 명세로 문서화(실행은 Playwright 선택 확정 후)

**Checkpoint**: US5 — 실시간 관제 완성

---

## Phase 8: User Story 6 - 실제 이벤트 어댑터 대조 (Priority: P3)

**Goal**: 한 조합 이상 실제 이벤트 수집 필드를 원본 증거와 대조하고 나머지를 manual/unknown으로 표시 (M5.4)

**Independent Test**: 동의된 임시 환경에서 실측 이벤트→필드 대조→evidence_ref 기록, 미검증 조합 manual/unknown 표시 확인

### Tasks for User Story 6

- [x] T046 [US6] `connector/adapters/`에 최소 1개 클라이언트 어댑터 구현 — 후보: Claude Code CLI 모니터링 경로(19 §5.1) 또는 Gemini CLI telemetry(19 §7.1). 공식 문서 확인 결과에 따라 선택, 공식 경로만 사용
- [x] T047 [US6] 어댑터 계약 테스트 — fake adapter로 이벤트 스키마·필드 매핑 검증(실제 플랫폼 검수와 분리, 12 §6)
- [x] T048 [US6] 실측 대조 절차 실행 — 별도 동의된 임시 환경에서 이벤트 수집→`GET /runs/{id}` 필드별 원본 증거 대조→evidence_ref·확인 시각 기록. 결과를 `docs/v1.0.0/` 갱신 없이 별도 검수 기록으로 남김(문서 수정 금지 조건 준수 — 검수 증거는 spec 외부 산출물)
- [x] T049 [US6] 미검증 조합 표시 검증 — ChatGPT 앱·웹, Gemini 앱·웹, 미확인 버전이 manual/unknown으로 표시되고 `verified_auto` 미부여 확인
- [x] T050 [US6] capability·evidence 연결 — 대조 결과를 capability_records.evidence_ref와 연결하되 fake 성공만으로 verified_auto 부여 금지 로직 검증(12 §9)

**Checkpoint**: US6 — G5 "실측 대조" 종료 증거 확보

---

## Phase 9: Polish & Cross-Cutting Concerns

**Purpose**: G5 게이트 마감·교차 검수

- [x] T051 [P] 관제 조회·SSE의 비밀 마스킹 검증 — 토큰·원문 대화·개인 경로·홈 경로가 응답·로그에 없음을 canary로 확인(UT-030, IT-021 일부, UI-018 — 모두 AC-AUTH-01/AC-AUDIT-01 교차 절단 케이스이며 관제 경로에 동일 적용)
- [x] T052 [P] `graphify update .` — 코드 반영 후 지식 그래프 갱신(저장소 AGENTS 규칙 해당 시)
- [x] T053 G5 종료 증거 체크리스트 작성 — 03 §3.6 검수 항목(실측 대조 1조합+, 중복·역순·단절·재연결 검증, heartbeat≠running, terminal 불변)과 IT-017~019·UT-025~029·UI-012~015 결과를 `미실행/통과/실패/blocked` 상태로 기록
- [x] T054 관제 성능·한도 검토 — batch 크기·페이지·SSE 동시 연결 상한을 운영 설정으로 확정하고 문서화(12 §9 "목표 지연·대량 이벤트 규모는 파일럿 기준선 후 확정")
- [x] T055 UI-019 접근성 검수 — 키보드 탐색·색상 독립·초점 복원·읽기 순서(13 UI-019)

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: 즉시 시작 가능
- **Foundational (Phase 2)**: Setup 완료 후 — 모든 story 차단
- **User Stories (Phase 3~8)**: Foundational 완료 후 병렬 가능. US1→US2는 같은 파일(`run_projection.py`, `observability.py`)을 공유하므로 순차 권장. US3·US4·US5는 US1/US2 완료 후 병렬 가능
- **Polish (Phase 9)**: 모든 story 완료 후

### User Story Dependencies

- **US1 (P1)**: Foundational만 의존 — 독립 테스트 가능
- **US2 (P1)**: US1의 ingestion/run_projection 기반 필요(사실상 US1과 동시 개발 권장)
- **US3 (P2)**: US1·US2 데이터 필요 — 조회 계층만 추가
- **US4 (P2)**: Foundational만 의존 가능하나 `GET /agents` 응답 확장은 US3와 조율
- **US5 (P3)**: US1의 receive_cursor·events 조회 필요
- **US6 (P3)**: US1·US3 파이프라인 필요 + 실제 환경 승인

### Parallel Opportunities

- T011~T013(US1 테스트), T027~T028(US3), T034~T035(US4), T040~T041(US5) 테스트는 Foundational 후 병렬 작성 가능
- T029/T030(US3 스키마), T036/T037(US4 서비스·라우터), T044/T045(US5 프런트)는 파일이 달라 병렬 가능
- T046~T050(US6)은 커넥터 측 독립 작업으로 백엔드와 병렬 가능

---

## Implementation Strategy

### MVP First (US1+US2)

1. Phase 1+2 완료 → 커넥터 인증·멱등·scope 기반
2. Phase 3(US1)+Phase 4(US2) → 수집·투영·조회 MVP
3. **STOP and VALIDATE**: IT-017·UT-025~027 검증

### Incremental Delivery

1. US1+US2 → 관제 데이터 정확성 MVP
2. US3 → AC-OBS-01 조회 계약
3. US4 → 수동 등록 경로
4. US5 → SSE 실시간
5. US6 → 실측 대조·G5 마감

---

## Notes

- 모든 테스트 케이스는 작성 시 `미실행`으로 기록하고 통과로 집계하지 않는다(12 §8).
- `[P]` = 다른 파일·무의존. `[US#]` = user story 추적.
- 커밋은 태스크 또는 논리 단위마다.
- IT-022(실제 플랫폼 옵트인)는 본 spec 범위 밖 — US6은 관제 필드 대조만 수행.
- Edge Cases의 NEEDS CLARIFICATION 3건(batch 부분 수용, 이벤트 type↔상태 매핑, batch 상한)은 T026·T003·T015에서 해소한다.
