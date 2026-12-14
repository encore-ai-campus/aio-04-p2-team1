# Feature Specification: 관제와 이력 (Agent Observability)

**Feature Branch**: `005-agent-observability`

**Created**: 2026-12-02

**Status**: Draft

**Input**: 마일스톤 M5 (게이트 G5), AC-OBS-01(통합 관제) + AC-OBS-02(상태·이력·연결성). 출처: `docs/v1.0.0/04_기능별상세설계서_v1.0.0.md` §9–§10, `03_개발로드맵_v1.0.0.md` §3.6, `06_API_설계서_v1.0.0.md` §5, `07_DB_설계서_v1.0.0.md` §7, `10_통합_test_cases_v1.0.0.md` IT-017~019, `08_단위_test_cases_v1.0.0.md` UT-025~029, `13_UI_자동화_test_cases_v1.0.0.md` UI-012~015/019/020, `19_플랫폼_연동_가이드_v1.0.0.md`

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 커넥터 이벤트 수집·중복 제거·연결 상태 계산 (Priority: P1)

커넥터(로컬 머신 에이전트)가 `POST /heartbeats`와 `POST /events/batch`로 세션·Run 이벤트를 전송하면, 서버는 인증으로 connector·machine·organization을 도출하고 scope를 검증한 뒤, event_id 중복 제거와 원본 epoch/sequence 보존, 수신 cursor 부여를 수행한다. heartbeat 수신 시각(서버 수신 기준)으로 연결 상태 `online/stale/offline/unregistered`를 계산한다(30/90/300초 초기안). Run 상태에는 영향을 주지 않는다.

**Why this priority**: 관제의 모든 읽기 기능은 이 수집 파이프라인의 정규화된 데이터에 의존한다. M5.2·M5.3의 핵심이며 IT-017/UT-025~027의 직접 대상이다.

**Independent Test**: `POST /heartbeats`와 `POST /events/batch`만으로 중복·역순·epoch 변경 이벤트를 주입하고 DB의 events·connectors·runs·usage_records를 조회해 중복 집계 없음·수신 cursor 독립성·연결 상태 전이를 확인한다. `GET /agents`의 연결 상태 필드로도 확인 가능.

**Acceptance Scenarios**:

1. **Given** 유효 connector credential과 미등록 이벤트, **When** `POST /events/batch`로 `{id, occurred_at, session_id, run_id, type, source_sequence, source_epoch, payload}`를 전송, **Then** `(connector_id, event_id)` UNIQUE로 한 번만 저장되고 수신 `receive_cursor`가 원본 `source_sequence`와 별도로 부여된다.
2. **Given** 동일 event_id·동일 payload 재전송, **When** batch 재수신, **Then** 재투영 없이 원 응답이 멱등 반환되고 usage 등 부수효과가 중복 집계되지 않는다.
3. **Given** 동일 event_id·다른 payload, **When** batch 수신, **Then** 정상 재전달로 처리하지 않고 충돌을 감사(audit_logs)에 기록한다.
4. **Given** source_sequence 역전 또는 source_epoch 변경, **When** 이벤트 수신, **Then** 원본 이력은 보존하되 최신 Run 상태를 과거 상태로 되돌리지 않는다.
5. **Given** 마지막 heartbeat 수신 후 경과 시간, **When** 서버 수신 기준 30초 이내/90초 경과/300초 경과, **Then** 연결 상태가 `online`/`stale`/`offline`으로 계산되고 Run 상태는 변경되지 않는다.
6. **Given** connector 철회 후, **When** heartbeat·events·batch 전송, **Then** 신규 수신이 거부되고 연결 상태는 `unregistered`다.
7. **Given** 서버 재시작·커넥터 버퍼 손실·cursor 만료, **When** 재연결 후 이벤트 재전송, **Then** 과거 상태 회귀 없이 수집 지연·공백이 보조 상태로 표시된다.

---

### User Story 2 - Run 상태 투영과 이벤트 이력 (Priority: P1)

수집된 이벤트를 agent_sessions·runs에 투영해 Run 상태(`unknown/idle/queued/running/waiting_input/waiting_approval/completed/failed/cancelled`)와 이력을 제공한다. terminal 상태는 불변이며 정정은 별도 이력으로 남긴다. heartbeat나 프로세스·탭 존재만으로 `running`을 생성하지 않고, 종료 Run의 뒤늦은 이벤트는 상태를 되돌리지 않는다.

**Why this priority**: G5 종료 증거의 핵심("heartbeat가 Run 종료를 만들지 않음", "terminal 불변")이며 IT-017·UT-027의 직접 대상이다.

**Independent Test**: `running` Run에 heartbeat 중단·늦은 이벤트·중복 batch를 주입해 상태가 유지·불변되는지 확인하고, `GET /runs/{run_id}`로 상태·이력·필드별 출처를 조회한다.

**Acceptance Scenarios**:

1. **Given** `running` 상태 Run과 마지막 heartbeat, **When** 300초 경과 heartbeat 미수신, **Then** 연결 상태는 `offline`이지만 Run 상태는 `running`을 유지한다.
2. **Given** `completed` Run, **When** 뒤늦은 `running` 이벤트 수신, **Then** Run 상태는 `completed` 불변이고 이벤트는 이력에만 추가된다.
3. **Given** 동일 Run의 정정 필요 상황(예: 실제로는 failed였음), **When** 정정 이벤트/이력 기록, **Then** terminal 상태를 덮어쓰지 않고 별도 이력으로 추적된다.
4. **Given** 이벤트가 configured 모델만 포함(response_model=null), **When** Run 투영, **Then** `model_evidence`와 null이 보존되고 0·실측값으로 변환되지 않는다.
5. **Given** 한 세션의 다중 동시 Run과 configured 모델만 있는 Run, **When** `GET /runs` 조회, **Then** 세션·Run이 구분되어 표시되고 미수집 사용량은 null/unknown이다.

---

### User Story 3 - 에이전트 목록·Run 상세 관제 조회와 증거 등급 (Priority: P2)

관제 조회자가 `GET /agents`, `GET /runs`, `GET /runs/{run_id}`로 허가된 프로젝트·머신 범위의 에이전트·세션·Run을 조회한다. 서비스·실제 제공자·요청/응답 모델·OS·장치·실행 형태가 정규화되어 있고, 각 필드에 증거 등급(`observed/configured/manual/inferred/unknown`)과 수집 시각이 표시된다. 설정 모델과 응답 모델을 분리하고 모바일 조회 기기를 실행 머신으로 표시하지 않는다.

**Why this priority**: AC-OBS-01의 사용자-facing 산출물. IT-019·UT-028·UI-013의 대상이며 US1/US2 데이터가 있어야 의미가 있다.

**Independent Test**: 수집·투영된 데이터를 포함한 fixture로 `GET /agents`·`GET /runs/{id}`를 호출해 필드별 evidence·출처·확인 시각, scope 필터(타 조직 404), null≠0 표시를 검증한다.

**Acceptance Scenarios**:

1. **Given** observed/configured/manual/inferred/unknown 증거가 섞인 에이전트·Run, **When** `GET /agents`·`GET /runs/{run_id}` 조회, **Then** 각 필드의 evidence·수집 시각·출처가 구분 표시되고 요청 모델과 응답 모델이 별도 필드다.
2. **Given** response_model·토큰 미수집, **When** 사용량 합계·상세 조회, **Then** null/unknown으로 표시되고 0으로 집계되지 않는다.
3. **Given** 타 조직 또는 미허가 머신의 agent/run ID, **When** 상세 조회, **Then** 404로 존재를 공개하지 않는다.
4. **Given** 커넥터 payload에 org_id 주장 포함, **When** 조회, **Then** 서버는 인증·소유 관계에서 scope를 도출하고 payload 주장을 권한 근거로 사용하지 않는다.
5. **Given** 모바일 기기에서 조회, **When** 에이전트 상세 표시, **Then** 조회 기기 위치를 에이전트 실행 머신으로 표시하지 않는다.

---

### User Story 4 - 수동 에이전트 등록·수정 (ChatGPT/Gemini 웹 등) (Priority: P2)

조직 관리 권한을 가진 운영자가 `POST /manual-agents`, `PATCH /manual-agents/{agent_id}`로 커넥터가 없는 클라이언트(ChatGPT 앱·웹, Gemini 앱·웹, Claude 앱·웹 등)를 수동 등록·수정한다. 서버가 `evidence=manual`, `registration_mode=manual`, `confirmed_by`, `last_confirmed_at`을 기록하고 `response_model=null`을 유지한다. 수동 등록·수정은 Run이나 실측 이벤트를 자동 생성하지 않으며, 수동 상태를 실시간 관측으로 승격시키지 않는다.

**Why this priority**: 공식 수집 경로가 없는 서비스의 유일한 관제 수단(19_플랫폼_연동_가이드 §6–§7). IT-019·UI-020의 직접 대상이다.

**Independent Test**: `POST /manual-agents`로 등록 후 `GET /agents` 재조회해 evidence=manual·confirmed_by·last_confirmed_at·response_model=null을 확인하고, runs 테이블에 신규 Run이 없음을 확인한다. PATCH는 expected_version CAS로 검증한다.

**Acceptance Scenarios**:

1. **Given** 조직 관리 권한과 유효 machine_id, **When** `POST /manual-agents`에 `machine_id/client_name/provider_family/surface/model_label/reported_work_status` 전송, **Then** 201로 생성되고 서버가 `evidence=manual`·`confirmed_by`(인증 사용자)·`last_confirmed_at`(서버 시각)·`response_model=null`을 기록한다.
2. **Given** 클라이언트가 confirmed_by/last_confirmed_at/evidence=observed를 body에 포함, **When** 등록 요청, **Then** 서버가 provenance를 덮어쓰고 manual 외 값을 허용하지 않는다.
3. **Given** 기존 manual agent, **When** `PATCH /manual-agents/{agent_id}`에 expected_version 포함 수정, **Then** version CAS로 갱신되고 확인 이력이 감사에 남는다. 버전 불일치 시 409.
4. **Given** 수동 등록 완료, **When** runs/events 조회, **Then** 자동 생성된 Run·실측 이벤트가 없고 `GET /agents`는 수동 신고 상태와 출처·확인 시각을 명시한다.
5. **Given** 수동 등록된 agent에 이후 connector 연결, **When** 실측 이벤트 수신, **Then** 이전 수동 확인 기록은 보존되고 실측 evidence가 별도로 누적된다.

---

### User Story 5 - SSE 실시간 스트림 재연결·보존 만료 복구 (Priority: P3)

웹 조회자가 `GET /events/stream`으로 권한 필터된 SSE 스트림을 구독한다. `Last-Event-ID`로 재연결 시 이후 cursor만 수신하고, 보존 cursor 만료 시 410(`cursor_expired`)으로 알린 뒤 목록 재조회로 재동기화한다. 재연결·스냅샷 병합 시 화면에 중복 행·카운트가 생기지 않는다.

**Why this priority**: 실시간 UX 가치가 크지만 REST 폴링으로도 이력 조회는 가능해 P3. IT-018·UI-014/015의 대상이다.

**Independent Test**: 이벤트를 생성한 뒤 `Last-Event-ID`로 재연결해 이후 이벤트만 수신하는지, 만료 cursor로 410 수신 후 `GET /events` 재조회→재구독 시 중복 없이 이어지는지 확인한다.

**Acceptance Scenarios**:

1. **Given** 수신된 SSE 이벤트와 cursor, **When** `Last-Event-ID` 헤더로 재연결, **Then** 해당 cursor 이후 이벤트만 스트림에 포함된다.
2. **Given** 보존 기간이 지난 cursor, **When** `Last-Event-ID`로 재연결, **Then** 410 `cursor_expired`가 반환되고 클라이언트는 `GET /events`로 권한 범위 스냅샷을 재조회한 뒤 재구독한다.
3. **Given** 재동기화 중 지연·역순 이벤트, **When** 스트림 재개, **Then** UI는 재동기화 중임을 표시하고 허위 최신 상태를 표시하지 않으며 행·카운트 중복이 없다.
4. **Given** 타 조직 scope의 SSE 구독, **When** 스트림 연결, **Then** 권한 필터가 적용되어 타 조직 이벤트가 노출되지 않는다.

---

### User Story 6 - 실제 이벤트 어댑터 대조 (Priority: P3)

한 개 이상의 클라이언트·버전·OS 조합에서 실제 이벤트를 수집해 필드별 확인 가능한 값을 원본 증거와 대조하고, capability 증거로 기록한다. 나머지 조합은 `manual`/`unknown`으로 표시한다. fake adapter 계약 테스트 성공만으로 `verified_auto`를 부여하지 않는다.

**Why this priority**: M5.4의 검증 활동으로 기능 코드보다 검증 절차 성격이 강하다. G5의 "실측 대조" 종료 증거다.

**Independent Test**: 실제(또는 동의된 임시) 환경에서 한 조합의 이벤트를 수집·대조해 evidence_ref를 남기고, 미검증 조합이 manual/unknown으로 표시되는지 확인한다.

**Acceptance Scenarios**:

1. **Given** 검증 대상 조합(예: Claude Code CLI + Windows + 특정 버전), **When** 실제 이벤트 수집 후 `GET /runs/{id}` 필드 대조, **Then** 확인 가능한 필드마다 원본 증거(evidence_ref)·확인 시각이 기록된다.
2. **Given** 미검증 조합(ChatGPT 웹, Gemini 앱 등), **When** 관제 조회, **Then** 해당 필드가 `manual`/`unknown`으로 표시되고 실측으로 승격되지 않는다.
3. **Given** fake adapter로만 검증된 조합, **When** capability·evidence 판정, **Then** `verified_auto`가 부여되지 않는다(12_test_guide §6, IT-022와 구분).

---

### Edge Cases

- heartbeat 30/90/300초 경계 직전·직후의 상태 판정(서버 수신 시각 기준, 기기 시계 무관).
- 절전·네트워크 단절로 인한 수집 공백: 마지막 확인 이후 실행 결과 미확인으로 표시.
- 서버 시계와 원본 `occurred_at` 차이: 원본 시각과 수신 시각을 분리 보존.
- 커넥터 재시작으로 source_epoch 변경: 같은 실행의 종료 상태를 초기화하지 않음.
- batch 일부 이벤트가 스키마 위반: 허용 스키마·크기 검증 후 유효분만 처리할지 전체 거부할지 — [NEEDS CLARIFICATION: 부분 수용 정책은 API 계약에 명시 없음, 구현 시 결정]
- 수동 등록 agent와 실측 agent가 동일 머신·클라이언트에 공존: registration_mode로 구분, 병합 금지.
- `waiting_input`/`waiting_approval` 상태를 만드는 이벤트 type의 정확한 enum: [NEEDS CLARIFICATION: 이벤트 type ↔ Run 상태 전이 매핑표가 문서에 없음, 구현 시 어댑터 계약으로 확정]
- 대량 이벤트 버퍼 재전송 시 rate limit·batch 크기 상한: [NEEDS CLARIFICATION: /events/batch의 크기·속도 상한 수치 미확정 — 06_API_설계서 §6]
- 보존 기간(정규화 이벤트 30일 초기안) 경과 후의 `GET /events` 커서 의미와 410 판정 기준 커서.

## Requirements *(mandatory)*

### Functional Requirements

**수집·정규화 (AC-OBS-02, M5.2·M5.3)**

- **FR-OBS-001**: `POST /heartbeats`는 connector 전용이며 클라이언트별 연결·수집 상태를 보고한다. 서버는 인증으로 connector_id·organization_id·machine_id를 도출하고 payload의 조직·머신 주장을 신뢰하지 않는다.
- **FR-OBS-002**: `POST /events/batch`는 `{id, occurred_at, session_id, run_id, type, source_sequence, source_epoch, payload}` 형식을 검증하고 `(connector_id, event_id)` UNIQUE로 중복 제거한다. Idempotency-Key를 요구한다.
- **FR-OBS-003**: 동일 event_id·동일 payload 재전송은 재투영 없이 멱등 응답하고, 동일 event_id·다른 payload는 충돌을 감사에 기록한다.
- **FR-OBS-004**: 수신 cursor(receive_cursor)는 원본 source_epoch·source_sequence와 독립적으로 부여하며 SSE 이어받기와 이벤트 조회의 기준이 된다.
- **FR-OBS-005**: 연결 상태 `online/stale/offline/unregistered`는 서버 수신 heartbeat 시각으로 계산한다(30/90/300초 초기안, 절전 정책에 따라 조정 가능). heartbeat는 last_seen_at만 갱신하고 Run 상태를 변경하지 않는다.
- **FR-OBS-006**: Run 상태는 `unknown/idle/queued/running/waiting_input/waiting_approval/completed/failed/cancelled`이며 terminal 상태는 불변이다. 정정은 별도 이력으로 남긴다.
- **FR-OBS-007**: 순서 역전·늦은 이벤트는 이력을 보존하되 최신 상태를 과거로 되돌리지 않는다. source_epoch 변경은 종료 상태 초기화 근거가 아니다.
- **FR-OBS-008**: 수집하지 못한 토큰·비용·모델은 null/unknown으로 저장하고 0으로 집계하지 않는다(usage_records.evidence 분리).

**관제 조회 (AC-OBS-01, M5.1)**

- **FR-OBS-009**: `GET /agents`는 AI 서비스·머신·클라이언트·연결 상태 필터를 제공하고, `GET /runs`는 세션·프로젝트·모델·작업 상태·시간 범위 필터를 제공한다. 목록은 cursor 페이지네이션(limit 기본 50·최대 200)이다.
- **FR-OBS-010**: `GET /runs/{run_id}`는 요청/응답 모델과 필드별 출처(evidence)·구성 버전·이력을 반환한다. 설정 모델(requested_model)과 응답 모델(response_model)을 분리한다.
- **FR-OBS-011**: 증거 등급은 `observed/configured/manual/inferred/unknown`이며 각 필드에 수집 시각을 보관한다. 커넥터 payload의 org_id를 서버 권한 근거로 사용하지 않는다.
- **FR-OBS-012**: 모든 조회·SSE·목록에서 조직·프로젝트·머신 scope를 동일하게 검증하고, 타 조직 자원은 404로 존재를 공개하지 않는다.
- **FR-OBS-013**: 모바일 조회 기기와 에이전트 실행 머신을 구분하고, 클라이언트의 모델 제공자 클라우드 머신을 사용자 머신으로 표시하지 않는다.

**수동 등록**

- **FR-OBS-014**: `POST /manual-agents`는 조직 관리 권한과 머신 scope를 확인한 뒤 `agents`와 `client_installations`를 같은 조직·머신 범위에서 생성한다(201). body: `machine_id, client_name, client_version, provider_family, surface, model_label, reported_work_status, expected_version`.
- **FR-OBS-015**: 서버는 `registration_mode=manual`, `evidence=manual`, `confirmed_by`(인증 사용자), `last_confirmed_at`(서버 시각)을 기록하고 `response_model=null`을 유지한다. 클라이언트가 observed·확인자·시각을 위조하도록 허용하지 않는다.
- **FR-OBS-016**: `PATCH /manual-agents/{agent_id}`는 expected_version CAS로 수정·재확인하고 확인 이력을 감사에 남긴다(200, 충돌 409). 수동 등록·수정은 Run이나 실측 이벤트를 자동 생성하지 않는다.
- **FR-OBS-017**: `GET /agents`는 수동 신고 상태·출처·확인 시각을 명시하고, 별도 connector 연결이 생겨도 이전 수동 확인 기록을 보존한다.

**SSE·이벤트 조회**

- **FR-OBS-018**: `GET /events`는 cursor·run·machine·유형 필터를 제공하고, `GET /events/stream`은 권한 필터된 SSE를 제공한다. `Last-Event-ID`로 재연결 시 이후 cursor만 수신한다.
- **FR-OBS-019**: 보존 cursor 만료 시 SSE는 410(`cursor_expired`)으로 응답하고, 클라이언트는 `GET /events` 목록 재조회로 재동기화한 뒤 재구독한다. 빈 이벤트를 정상 완료로 표시하지 않는다.
- **FR-OBS-020**: 이벤트·batch 요청은 Idempotency-Key를 요구하고(heartbeat 적용 여부는 06_API §1.2에 명시 없음 — [NEEDS CLARIFICATION: heartbeat의 Idempotency-Key 요구 여부는 계약 확정 필요, 확정 전 선택 적용]), 철회된 connector의 신규 수신을 차단한다. 감사 로그는 append-only이며 비밀을 마스킹한다.

**실측 대조 (M5.4)**

- **FR-OBS-021**: 한 개 이상의 (client, version, OS, asset/event type) 조합에서 실제 수집 필드를 원본 증거와 대조해 evidence_ref·확인 시각을 기록한다. 나머지 조합은 manual/unknown으로 표시한다. fake adapter 성공만으로 `verified_auto`를 부여하지 않는다(실제 플랫폼 검수는 IT-022 범위와 구분).

### Key Entities *(include if feature involves data)*

- **agents**: 관제 대상 에이전트. organization_id, machine_id, client_id, display_name, provider_family, registration_mode(manual/connector), model_label, reported_work_status, evidence, confirmed_by, last_confirmed_at, connection_state, last_seen_at, version. 수동 등록과 실측을 구분하고 접속 상태와 실행 상태를 분리한다.
- **agent_sessions**: 에이전트의 세션. organization_id, agent 범위의 external_session_id UNIQUE, project_id, started_at/ended_at.
- **runs**: 세션 하위 실행 단위. organization_id, session_id, external_run_id(UNIQUE per session), snapshot_id, requested_model, response_model(null 허용), model_evidence, status(9종 enum), last_source_epoch, last_source_sequence, last_observed_at, version. terminal 변경 차단.
- **events**: 정규화 이벤트. organization_id, connector_id, event_id, session_id, run_id, type, occurred_at(원본), received_at(서버), source_epoch, source_sequence, payload, receive_cursor. UNIQUE(connector_id, event_id).
- **usage_records**: Run별 사용량. organization_id, input/output/cached_tokens, estimated_cost, currency, pricing_version, evidence. null≠0.
- **connectors**: 커넥터 인증·연결. credential_hash, machine_id 결합, recovery_epoch, revoked_at, last_seen_at. 연결 상태 계산의 기준.
- **audit_logs**: append-only 감사. actor_type/id, operation_id, action, decision, reason, request_id, redacted_details. 이벤트 충돌·수동 등록 확인 이력 포함.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 동일 event_id 재전송 시 중복 집계·중복 Run 상태 변경이 0건이다(IT-017).
- **SC-002**: heartbeat 300초 경과 단절 시 Run 상태 변경 0건, 연결 상태만 `offline`으로 전이한다(UT-025, UI-012).
- **SC-003**: `completed` Run에 늦은 `running` 이벤트를 보내도 상태 불변, 이력 추가만 발생한다(UT-027, UI-014).
- **SC-004**: `GET /agents`·`GET /runs/{id}` 응답의 모든 관측 필드에 evidence 등급과 수집 시각이 존재하고, 미수집 필드는 null/unknown이다(UT-028, UI-013).
- **SC-005**: 수동 등록된 agent는 `evidence=manual`·`response_model=null`로 표시되고 신규 Run 생성 0건이다(IT-019, UI-020).
- **SC-006**: SSE `Last-Event-ID` 재연결 시 중복 행·카운트 0건, 보존 만료 시 410→재동기화→cursor 연속성 유지(IT-018, UI-015).
- **SC-007**: G5 종료 증거로 "프로세스·탭·heartbeat만으로 `running`을 생성하지 않음"과 "종료 Run의 뒤늦은 이벤트는 상태를 되돌리지 않음"을 검수 기록으로 확인한다(03_개발로드맵 §3.6).

## Assumptions

- 커넥터 credential·machine·organization 결합은 AC-AUTH-01(M1)에서 이미 구현된 것으로 가정한다.
- 30/90/300초 heartbeat·stale·offline 수치는 초기안이며 절전 정책에 따라 운영 설정으로 조정 가능하다(04 §10, 16 §8).
- 정규화 이벤트 보존 30일·임시 원문 7일·감사 90일은 초기 운영안이며 법무·보안 검토 후 확정한다(07_DB §10, 15 §5).
- 실제 이벤트 어댑터 대조는 동의된 임시 환경에서 수행하며 운영 사용자 머신의 실설치를 포함하지 않는다(12_test_guide §6).
- SSE는 조회 전용이며 명령·승인 경로가 아니다.
- 이벤트 type ↔ Run 상태 전이 매핑과 /events/batch 크기·속도 상한은 구현 단계에서 어댑터 계약과 함께 확정한다(Edge Cases 참조).
