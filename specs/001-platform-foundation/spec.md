# Feature Specification: 플랫폼 기반 — 인증·조직·커넥터 (M1 / 게이트 G1)

**Feature Branch**: `001-platform-foundation`

**Created**: 2026-12-02

**Status**: Draft

**Input**: `docs/v1.0.0/` 설계 문서 세트 기준. 기능 ID `AC-AUTH-01`, 로드맵 마일스톤 M1·게이트 G1(`03_개발로드맵_v1.0.0.md` §3.2). 세부 계약은 `04_기능별상세설계서_v1.0.0.md` §1~§2, `06_API_설계서_v1.0.0.md` §1~§2, `07_DB_설계서_v1.0.0.md` §1~§3·§8을 따른다.

## User Scenarios & Testing *(mandatory)*

이 기능은 agentcenter의 모든 후속 도메인(자산 관리·관제·변경)이 의존하는 신뢰 경계다. 웹 사용자(OIDC 세션)와 로컬 커넥터(Bearer credential)의 권한을 분리하고, 조직·프로젝트·머신 scope를 서버에서 집행한다.

### User Story 1 - 조직·계정·프로젝트·머신 등록과 scope 집행 (Priority: P1)

조직 운영자가 OIDC로 로그인해 `/me`로 자신의 조직·역할·허용 범위를 확인하고, 프로젝트와 머신을 등록한다. 조회자는 허가된 프로젝트·머신만 조회하고, 타 조직 자원은 존재를 드러내지 않는다(404). 모든 요청의 조직·머신 scope는 인증 주체와 소유 관계에서 서버가 도출하며, 본문의 organization_id·machine_id 주장은 신뢰하지 않는다.

**Why this priority**: G1의 핵심 종료 증거가 "인증·등록·철회·교차 조직 차단"이다. 테넌트 격리 없이 어떤 자산·관제 기능도 안전하게 올릴 수 없다. 이것만으로도 로그인→조직 확인→머신 등록이라는 MVP 흐름이 성립한다.

**Independent Test**: OIDC 모형 제공자와 두 조직 fixture로 `GET /me`, `GET/POST /projects`, `GET/POST /machines`, `GET/PATCH /machines/{id}`를 호출해 401/403/404 분기와 scope 필터를 검증한다(`IT-001`, `IT-002`, `UT-001`, `UT-002`).

**Acceptance Scenarios**:

1. **Given** 유효한 OIDC 세션을 가진 조직-A 사용자, **When** 조직-B의 자산·머신 ID로 상세 조회, **Then** 404가 반환되고 객체 정보가 응답에 포함되지 않는다.
2. **Given** P1 프로젝트·M1 머신에 대한 권한만 가진 사용자, **When** P2 또는 M2에 대한 쓰기 요청, **Then** 403으로 거부된다.
3. **Given** 세션 쿠키 없이 요청, **When** `GET /api/v1/me` 호출, **Then** 401이 반환된다.
4. **Given** 쓰기 요청(POST/PATCH)에서 CSRF 토큰 누락, **When** 요청 전송, **Then** 403으로 거부된다.
5. **Given** 운영자 역할 사용자, **When** `POST /projects`, `POST /machines`로 `name/os/os_version/device_type/project_ids` 등록, **Then** 201과 함께 서버가 부여한 scope가 조회에 반영된다.
6. **Given** 등록된 머신, **When** 운영자가 `PATCH /machines/{machine_id}`로 별칭·상태·허용 프로젝트 변경, **Then** version CAS 충돌 시 409, 성공 시 갱신된 scope가 이후 요청에 적용된다.

---

### User Story 2 - 일회성 커넥터 등록·연결·철회 (Priority: P2)

운영자가 특정 머신에 결합된 10분 만료 일회용 등록 토큰을 발급(`POST /connector-enrollments`)하고, 사용자가 그 머신에서 커넥터를 실행해 `POST /connectors/enroll`로 소비하면 머신에 결합된 connector 자격증명이 발급된다. 서버는 자격증명 원문 대신 검증용 해시와 회전·철회 상태를 저장한다. 운영자는 `POST /connectors/{connector_id}/revoke`로 철회하며, 철회 후 heartbeat·events·command 조회·결과 제출이 모두 거부된다.

**Why this priority**: 커넥터는 자산 수집과 변경 실행의 유일한 로컬 진입점이다. 등록·철회가 검증되어야 G2 이후의 인벤토리 수집과 변경 명령이 신뢰 경계를 가진다. US1의 조직·머신 등록만으로는 실제 머신 연결이 성립하지 않는다.

**Independent Test**: 모형 커넥터로 등록→토큰 재사용·만료·다른 머신 등록 시도→정상 enroll→revoke→재전송 차단을 검증한다(`IT-003`, `UT-003`). 등록 응답 유실 시 새 등록+이전 credential 철회 복구 경로도 확인한다.

**Acceptance Scenarios**:

1. **Given** 운영자가 머신 M1에 대해 enrollment 발급, **When** 커넥터가 10분 이내에 `POST /connectors/enroll`, **Then** 1회 소비되고 M1에 결합된 자격증명이 반환되며 서버에는 해시만 저장된다.
2. **Given** 이미 소비된 등록 토큰, **When** 동일 토큰으로 재등록 시도, **Then** 거부되고 자격증명 원문이 멱등 응답 캐시에 남지 않는다.
3. **Given** 등록 토큰 유효기간(초기 10분) 경과, **When** enroll 시도, **Then** 거부된다.
4. **Given** M1에 발급된 자격증명, **When** payload에 다른 머신·조직 ID를 주장하며 요청, **Then** 서버가 credential 바인딩에서 식별해 위조를 거부한다.
5. **Given** 활성 connector, **When** 운영자가 `POST /connectors/{id}/revoke`, **Then** 이후 heartbeat·events·command claim·results가 모두 401/거부되고 감사 로그에 기록된다.
6. **Given** enroll 응답을 받지 못한 커넥터, **When** 복구 시도, **Then** 등록 토큰 재조회 기능 없이 새 등록 절차로 회복하고 이전 발급 자격증명을 철회한다.

---

### User Story 3 - PostgreSQL 작업 큐·outbox·멱등 기록 기반 (Priority: P3)

분석·변경 작업을 수용하는 공통 인프라다. `jobs` 테이블은 `FOR UPDATE SKIP LOCKED` lease와 fencing token으로 워커가 안전하게 claim하고, 상태 변화와 outbox 발행은 같은 트랜잭션으로 커밋된다. 상태를 만드는 POST·승인·커넥터 결과 요청은 `Idempotency-Key`를 요구하며, 동일 키·동일 본문의 재전송은 원 응답을, 동일 키·다른 본문은 409를 반환한다.

**Why this priority**: 후속 모든 비동기 기능(자산 import·분석·스캔·변경)의 안전한 기반이지만, 단독으로는 사용자에게 보이는 가치가 없다. US1·US2의 동기 API만으로도 등록 흐름은 동작한다.

**Independent Test**: 가짜 워커 두 개로 claim 경쟁·lease 만료·fence 증가를 검증하고(`UT-024`, `IT-012`), 동일 Idempotency-Key 재전송 시 부수효과 1회·다른 본문 409를 확인한다(`UT-020`).

**Acceptance Scenarios**:

1. **Given** queued 상태의 job 2건과 워커 2개, **When** 동시 claim, **Then** SKIP LOCKED로 각 1건씩만 claim되고 fencing_token이 발급된다.
2. **Given** lease가 만료된 이전 claim의 fencing_token=5, 새 claim의 fencing_token=6, **When** 이전 워커가 결과 제출·상태 갱신 시도, **Then** 거부된다.
3. **Given** 상태 변경과 outbox 레코드, **When** DB 커밋, **Then** 둘이 원자적으로 저장되고 dispatcher가 재전달할 수 있다.
4. **Given** `Idempotency-Key: K`와 body hash H로 접수된 POST, **When** 동일 K·동일 본문 재전송, **Then** 첫 응답이 재사용되고 부수효과는 1회다.
5. **Given** 동일 키 K에 다른 본문, **When** 재전송, **Then** 409 `idempotency_conflict`다.
6. **Given** 멱등 응답 재생 요청, **When** 현재 인증·조직 권한이 회수된 상태, **Then** 권한 검사가 재생 응답보다 먼저 수행되어 거부된다.

---

### User Story 4 - 접근 제한 artifact 저장소 인터페이스 (Priority: P3)

패키지 원본·diff·구성 백업·검사 증거를 보관하는 저장소 계층이다. DB는 `artifact_refs`에 소유권·sha256·size·media_type·retention·삭제 상태만 관리하고, 파일 자체는 공개 URL 없이 접근 제한 경로로만 제공한다. 경로 탈출·심볼릭 링크 우회·다른 조직 객체 접근을 차단한다.

**Why this priority**: 자산 import·스캔·변경(M2 이후)이 실제 파일을 다루려면 필요하지만, 인터페이스 정의만으로는 독립 사용자 가치를 만들지 못한다. 저장소가 없어도 US1~US3의 계약 검증은 진행 가능하다.

**Independent Test**: 임시 디렉터리 기반 저장소 구현으로 put/get/delete·해시 검증·조직 간 접근 차단·경로 탈출 시도를 검증한다. 로컬 파일시스템 구현과 추후 S3 호환 구현을 같은 인터페이스로 교체 가능함을 확인한다.

**Acceptance Scenarios**:

1. **Given** 조직-A 소유 artifact 업로드, **When** 조직-B 주체가 다운로드 시도, **Then** 404로 존재를 공개하지 않는다.
2. **Given** 저장된 artifact, **When** sha256 재계산, **Then** `artifact_refs.sha256`과 일치하지 않으면 무결성 오류로 처리된다.
3. **Given** `../`·절대 경로·심볼릭 링크를 포함한 storage_key 요청, **When** 접근, **Then** 거부된다.
4. **Given** 보존 기간 경과 또는 삭제 표식된 artifact, **When** 접근, **Then** 정책에 따라 차단되고 감사 로그에 기록된다.

---

### Edge Cases

- OIDC 제공자가 미정인 상태에서 개발·테스트는 모형 provider로 수행하고, 무인증 운영 모드는 허용하지 않는다(`03_개발로드맵` §6).
- 멤버십 탈퇴·역할 강등·머신 재할당 직후의 in-flight 요청은 실행 직전 서버 재검사로 거부되어야 한다(캐시된 scope로 허용 금지).
- 등록 토큰 소비와 자격증명 발급 사이의 응답 유실: 멱등 재생이 아니라 새 등록+이전 credential 철회로만 복구한다(`06_API_설계서` §1.2).
- 커넥터 credential 회전 시 겹침 기간과 폐기 시각을 기록하는 방안은 설계 결정(assumption)이며 `docs/v1.0.0`에 명시 계약이 없다 — 문서는 회전·철회 상태 저장(`07_DB_설계서` §3)만 규정한다. 세션 쿠키를 커넥터 자격증명으로 재사용하지 않는다(`17_운영_보안_가이드` §3).
- `Idempotency-Key` 보존 기간보다 외부 부수효과 중복 위험 기간이 길면 도메인 키와 사후 대조를 별도로 사용한다(`06_API_설계서` §6).
- 큐 lease가 외부 클라이언트의 파일 쓰기까지 원자적으로 만들지 않으므로, fencing은 서버 측 원장 보호에만 적용되고 로컬 쓰기 보호는 M3의 authorize-write 계약이 담당한다(`02_시스템상세설계서` §5.2).
- recovery_epoch는 DB 백업과 독립된 운영 설정에서 관리하며, 복원 후 옛 credential·승인·fence·멱등 응답이 재생되지 않아야 한다(`06_API_설계서` §6, `IT-023`).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: 시스템은 모든 API를 `/api/v1` 접두사 아래 UTF-8 JSON으로 제공하고 UUID 식별자·UTC RFC 3339 시각을 사용해야 한다(`06_API_설계서` §1).
- **FR-002**: 웹 요청은 OIDC 기반 HttpOnly·Secure·SameSite 세션과 쓰기 요청 CSRF 검증을 적용하고, 커넥터는 개별 connector에 결합한 Bearer 자격증명을 사용해야 한다. 두 주체 유형의 권한을 분리한다.
- **FR-003**: 시스템은 조직·프로젝트·머신별 접근 범위를 멤버십과 소유 관계에서 서버 측으로 도출·집행해야 하며, 요청 본문의 조직·머신 주장을 권한 근거로 사용하지 않는다.
- **FR-004**: `GET /me`는 회원·조직·역할·허용 범위를 반환해야 한다. `GET/POST /projects`, `GET/POST /machines`, `GET/PATCH /machines/{machine_id}`는 `06_API_설계서` §2의 권한 표를 따라야 한다.
- **FR-005**: 머신 payload는 `name`, `os`, `os_version`, `device_type`, `project_ids`를 사용하고, 수정·승인에는 expected_version CAS를 적용해 충돌 시 409를 반환해야 한다.
- **FR-006**: `POST /connector-enrollments`는 운영자 전용이며 대상 머신에 고정된 10분 만료(초기안) 일회용 등록 토큰을 발급해야 한다. `POST /connectors/enroll`은 토큰을 원자적으로 1회만 소비하고 자격증명을 발급한다.
- **FR-007**: 서버는 커넥터 자격증명 원문을 저장하지 않고 검증용 해시·회전·철회 상태·recovery_epoch·last_seen_at만 저장해야 한다(`07_DB_설계서` §3 connectors).
- **FR-008**: `POST /connectors/{connector_id}/revoke`는 자격증명 철회와 함께 대기 명령 차단·감사를 수행해야 하며, 철회 후 heartbeat·events·command·results 수신을 거부해야 한다.
- **FR-009**: 작업 큐는 PostgreSQL `jobs` 테이블 + `FOR UPDATE SKIP LOCKED` lease + fencing token으로 구현하고, 상태 갱신에는 현재 fencing token 조건을 요구해야 한다(`07_DB_설계서` §8).
- **FR-010**: 상태 변화와 outbox 레코드는 같은 트랜잭션으로 커밋하고 dispatcher가 재전달할 수 있어야 한다.
- **FR-011**: 상태를 만드는 POST·승인·커넥터 결과/batch 요청은 `Idempotency-Key`를 필수로 받고, `(principal, route, key_hash)` UNIQUE와 정규화 body hash로 동일 재전송은 원 응답·다른 본문은 409를 반환해야 한다.
- **FR-012**: 모든 오류 응답은 `{error:{code,message,request_id,details}}` 형식이며, 401(미인증)·403(금지 행위)·404(비인가 scope)·422(입력 오류)·409(동시성·정책 차단)·429(한도)·503(하위 장애)를 구분하고 비밀을 포함하지 않는다.
- **FR-013**: 목록 API는 opaque cursor·limit 기본 50·최대 200·응답 `items`+`next_cursor` 계약을 따라야 한다.
- **FR-014**: artifact 저장소는 접근 제한·sha256 무결성·소유권·보존 메타데이터를 제공하고 공개 직접 URL·경로 탈출을 허용하지 않아야 한다(`07_DB_설계서` §4 artifact_refs).
- **FR-015**: 인증·권한·등록·철회·감사 이벤트는 request_id와 함께 기록하고, 토큰·쿠키·Authorization·비밀 원문은 로그에 남기지 않아야 한다(`17_운영_보안_가이드` §8).
- **FR-016**: `/health/live`·`/health/ready`는 `/api/v1` 외부 헬스 경로로 프로세스 생존과 DB·저장소 준비 상태만 반환하고 비밀·예외 stack을 공개하지 않는다(`02_시스템상세설계서` §8).

### Key Entities *(include if feature involves data)*

- **Organization / Membership / User**: 서비스 조직 단위, OIDC issuer+subject로 식별되는 사용자, 조직별 role(운영자·승인자·조회자)과 status. `07_DB_설계서` §3.
- **Project / Machine**: 조직 범위 프로젝트와 등록 머신. 머신은 os·os_version·device_type·검증된 project_scope 집합을 가지며 version CAS를 적용한다.
- **ClientInstallation / Connector / ConnectorEnrollment**: 머신에 설치된 클라이언트 표면과, 머신에 결합된 connector 자격증명(해시만 저장)·일회성 등록 토큰(해시·만료·소비 시각).
- **Job / Outbox / IdempotencyRecord**: 비동기 작업 큐(lease·fencing), 상태 변경과 함께 커밋되는 발행 대기열, 멱등 재전송 기록.
- **ArtifactRef**: 대용량 파일의 소유권·sha256·크기·media_type·retention·삭제 상태 메타데이터. 파일 본문은 저장소 계층에 둔다.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 두 조직 fixture에서 교차 조직 조회가 전부 404 또는 목록 제외로 차단되고 객체 정보가 유출되지 않는다(`IT-002`). SSE 스트림(`GET /events/stream`, M5)과 자산·패키지 다운로드 경로(M2)는 본 스펙에 아직 존재하지 않으므로 forward-looking 목표로만 기록하고 검증은 해당 스펙에서 수행한다(artifact 저장소 자체의 교차 조직 차단은 US4에서 검증).
- **SC-002**: 등록 토큰 재사용·만료 후 사용·다른 머신 결합 시도가 100% 거부되고, revoke 후 heartbeat·events·command·results 수신이 전부 차단된다(`IT-003`).
- **SC-003**: 동일 Idempotency-Key·동일 본문 재전송 시 부수효과가 정확히 1회 발생하고, 다른 본문 재사용은 100% 409다(`UT-020`).
- **SC-004**: fencing token이 오래된 워커의 상태 갱신·결과 제출이 100% 거부되고 유효 claim은 항상 1개다(`UT-024`, `IT-012`).
- **SC-005**: 미인증 401·금지 행위 403·비인가 scope 404·입력 오류 422·충돌 409·한도 429·장애 503이 오류 형식 `{error:{code,message,request_id,details}}`로 일관되게 반환된다(`IT-001`).
- **SC-006**: 모든 인증·등록·철회·승인 관련 로그에 request_id가 연결되고 토큰·비밀 원문이 0건 포함된다(마스킹 검증 `UT-030`).

## Assumptions

- OIDC 제공자는 미정이며(`03_개발로드맵` §6), 개발·테스트는 모형 provider와 테스트용 issuer/subject로 수행한다. 무인증 운영 모드는 제공하지 않는다.
- 등록 토큰 유효기간 10분은 `04_기능별상세설계서` §2의 초기안이고, 승인 유효기간 24시간은 `02_시스템상세설계서` §4.1·`04_기능별상세설계서` §11(AC-AUDIT-01)의 초기안이다. 둘 다 파일럿 후 운영 정책에서 확정한다.
- 커넥터 credential의 실제 배포·업데이트 방식과 OS 비밀 저장소 연동은 미정이며, 서버 측 계약(해시 저장·바인딩·철회)만 이번 범위다.
- artifact 저장소의 구체 구현(로컬 볼륨/S3 호환)은 미정이며 인터페이스와 무결성·접근 계약만 정의한다.
- capability 판정 테이블(`capability_records`)의 스키마는 `07_DB_설계서` §3에 있으나 능력 평가 로직의 상세 규칙은 M3 변경 기능과 함께 확정한다. 본 스펙에서는 `verified_auto` 외 자동 쓰기 금지 원칙만 전제한다.
- SSE 이벤트 스트림·관제 도메인(agents/runs/events)은 M5 범위이므로 본 스펙에서는 인증·scope 계약의 기반만 제공한다.
- `client_installations` 행 생성 경로는 문서에 전용 API가 없다 — `06_API_설계서` §2에는 enroll/connectors 외 클라이언트 등록 엔드포인트가 없고, 문서상 유일한 생성 주체는 `POST /manual-agents`(`07_DB_설계서` §7 주석, M5 AC-OBS-01 범위)다. `POST /inventory-snapshots`는 `client_id`를 참조하지만 스냅샷이 installation을 생성하는지는 명시되지 않았다. 로드맵 M1.2("프로젝트·머신·클라이언트 등록")가 요구하는 클라이언트 등록의 구체 경로(① connector enroll 후 첫 스냅샷이 installation을 자동 등록, ② M1.2에서는 스키마만 만들고 생성은 M5 `manual-agents`로 위임)는 **[NEEDS CLARIFICATION]** — 결정 전까지 본 스펙은 테이블·스키마(T007/T015)만 포함하고 생성 API는 구현하지 않는다.
- 본 스펙 범위에서 명시적으로 제외하는 테스트 ID: `IT-013`(authorize-write 경합 — M3 AC-AUDIT-01), `IT-023`(격리 DB·artifact 복원 — M6 파일럿/복구 검증), `UI-*` 전체(프런트엔드 — M6). 이들 ID는 `10_통합_test_cases`·`13_UI_자동화_test_cases`에 정의되어 있으나 해당 마일스톤 스펙에서 연결한다.
