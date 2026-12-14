# Feature Specification: 파일럿과 운영 전환 (Pilot & Ops)

**Feature Branch**: `006-pilot-ops`

**Created**: 2026-12-02

**Status**: Draft

**Input**: 마일스톤 M6 (게이트 G6). 출처: `docs/v1.0.0/03_개발로드맵_v1.0.0.md` §3.7·§4·§6, `15_PostgreSQL_백업_복구_가이드_v1.0.0.md`, `16_배포_설치_가이드_v1.0.0.md`, `17_운영_보안_가이드_v1.0.0.md`, `12_test_guide_v1.0.0.md`, `10_통합_test_cases_v1.0.0.md` IT-023, `05_상세기획서_v1.0.0.md` §11–§12

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 중앙 서비스 배포·migration·비밀 주입 (Priority: P1)

운영자가 Docker 기반 중앙 구성(api/worker/postgres + migration 일회 작업 + TLS reverse proxy)으로 agentcenter를 배포한다. 설정 계약(환경변수·`_FILE` 비밀 참조)에 따라 비밀을 주입하고, migration 성공 후 API/worker를 기동하며, health 경로와 배포 순서·감사 기록을 따른다.

**Why this priority**: G6의 모든 검수·파일럿·복구가 배포된 시스템 위에서 수행된다. M6.1의 직접 산출물.

**Independent Test**: `compose.yml` 구조 검증(`docker compose config`) → 빈 DB migration → API 기동 → `/health/live`·`/health/ready` 확인 → worker 기동까지를 격리 환경에서 재현한다.

**Acceptance Scenarios**:

1. **Given** 릴리스 manifest와 이미지 digest, **When** 배포 순서(백업→migration→API→worker→쓰기 개방)를 실행, **Then** 각 단계의 준비 상태·권한·재시작이 검증되고 배포 시각·schema revision·digest·검수자가 감사 기록에 남는다.
2. **Given** `DATABASE_URL_FILE` 등 `_FILE` 비밀 참조 설정, **When** 컨테이너 기동, **Then** 비밀 원문이 환경변수·로그·명령 인자에 노출되지 않고 migration 역할과 앱 DB 역할이 분리된다.
3. **Given** `AGENTCENTER_ENV` 운영값, **When** 개발 인증 경로·인증 비활성 모드 시도, **Then** 차단된다(17 §3, 16 §4).
4. **Given** API 프로세스와 DB/저장소, **When** `/health/live`·`/health/ready` 호출, **Then** live는 프로세스 생존만, ready는 DB/schema·필수 저장소 준비를 최소 정보로 반환하고 내부 host·비밀·stack을 노출하지 않는다.
5. **Given** postgres 컨테이너, **When** 네트워크 확인, **Then** 외부 공개 포트가 차단되고 Docker socket·호스트 루트·사용자 홈이 마운트되지 않는다.

---

### User Story 2 - DB·artifact 일관 백업과 격리 복원 (Priority: P1)

운영자가 DB+artifact를 일관 백업하고, 격리 환경에서 복원 리허설을 수행한다. 복원 시 최신 삭제표식 재적용, recovery_epoch 전환, 키·credential 회전, 과거 승인·명령·멱등 응답·재전송 버퍼의 재생 차단을 검증하고, IT-023으로 외부 쓰기 0건을 확인한다.

**Why this priority**: G6 핵심 게이트이자 유일한 P0 통합 검수(IT-023). 복원 경로의 권한 재생은 출시 차단 사유다(05 §12).

**Independent Test**: 전용 테스트 PostgreSQL과 격리 artifact 저장소에 backup A를 만들고, 빈 격리 환경에 복원→삭제표식 적용→epoch B 전환→키 회전→과거 권한 재생 시도→외부 쓰기 0건 확인 (IT-023).

**Acceptance Scenarios**:

1. **Given** 일관 백업 절차, **When** 백업 실행, **Then** 백업 ID·schema revision·파일 해시·manifest 해시·완료 시각이 기록되고 DB의 `artifact_refs`와 manifest가 동일 객체 집합·해시를 가리킨다(불일치 시 불일치 보고).
2. **Given** 격리 복원 환경(외부 네트워크 차단, 쓰기·worker·outbox·connector polling 비활성), **When** backup A 복원, **Then** 모든 artifact 해시와 DB 참조가 대조되고 누락 시 읽기 전용 상태를 유지한다.
3. **Given** 최신 삭제표식(백업보다 최신), **When** 복원 후 적용, **Then** 삭제 데이터가 재노출되지 않고 내보내기·검색·artifact 접근에서도 제거된다.
4. **Given** recovery_epoch를 B로 전환하고 키 회전, **When** A의 approved 승인·command·fence·Idempotency-Key·오프라인 버퍼 재전송 및 복구 새 승인 전 authorize-write 시도, **Then** 쓰기 재개가 불가하고 외부 쓰기 0건이다(IT-023).
5. **Given** 복원된 `approved`/`pending` 승인과 `applying` 작업, **When** 상태 조회, **Then** 과거 승인은 새 쓰기 권한이 아니며 대기 승인은 `invalidated`, 영향 작업은 `blocked`, 종료 기록(`completed`/`rolled_back`)은 불변이다.
6. **Given** 복원 리허설, **When** 완료, **Then** 실제 복구 소요 시간과 손실 범위가 기록되고 리허설 데이터가 폐기된다(RTO 4시간·RPO 24시간 초기 가정 대비 실측).

---

### User Story 3 - 단위·통합·UI 검수 실행과 출시 판정 (Priority: P2)

QA/검증자가 `12_test_guide` 기준으로 단위(UT-001~032)·통합(IT-001~023)·UI(UI-001~020) 케이스를 실행하고 결과·증거·결함을 기록한다. 미실행·blocked를 통과로 집계하지 않고, P0 실패·보안 결함·미확인 자동 설치·교차 조직 노출·비밀 유출·허위 정상은 출시 차단으로 판정한다.

**Why this priority**: G6의 "단위·통합·UI 검수" 산출물이지만 실제 플랫폼 검수(IT-022)와 파일럿은 별도 동의·환경이 필요해 P2.

**Independent Test**: `python -m pytest tests/unit`, `python -m pytest tests/integration` 실행과 UI 러너(Playwright 후보)로 케이스별 `미실행/통과/실패/blocked` 결과 JSON과 증거를 생성하고 출시 판정표를 작성한다.

**Acceptance Scenarios**:

1. **Given** 구현된 테스트 코드, **When** 단위·통합·UI 실행, **Then** 각 케이스 ID별 상태·implementation commit·환경·fixture·observed/expected·증거·request_id가 12 §8 양식으로 기록된다.
2. **Given** 실패 또는 blocked 케이스, **When** 집계, **Then** blocked는 차단 원인·재개 조건을 별도 기록하고 통과율 분모에서 임의 제외하지 않는다.
3. **Given** P0 실패·비밀 canary 노출·무승인 쓰기·거짓 완료, **When** 검수 판정, **Then** 출시 차단으로 표시하고 자동 관리 검증·배포 완료를 선언하지 않는다.
4. **Given** 검증한 (client_family, version_range, os, asset_type, action) 조합만, **When** capability 판정, **Then** `verified_auto`로 승격하고 미검증·수동 입력을 자동 실적으로 집계하지 않는다.

---

### User Story 4 - 사용자 여정 파일럿 (Priority: P2)

파일럿 참여자가 승인 요청→API/운영 절차의 승인 결정→적용→검증 여정을 수행하고, 운영팀은 승인 소요 시간·원복 성공·미확인/unknown 상태에 대한 사용자 이해도를 측정한다. 위험 오해·허위 정상·권한 우회가 없어야 한다. 전용 승인 센터 UI는 2026-12-10 제거됐다.

**Why this priority**: G6의 파일럿 검수(M6.4)이며 실사용 증거가 필요하지만, 사전 검수(US3) 통과가 전제다.

**Independent Test**: 제한된 파일럿 범위(검증된 조합만 `verified_auto`)에서 승인 요청→API/운영 절차의 승인 결정→apply→재조회 완료 여정을 수행하고, 승인 시간·원복 건수·미확인 표시 이해도 설문/관찰을 기록한다.

**Acceptance Scenarios**:

1. **Given** 파일럿 사용자와 검증 조합, **When** 변경 계획→검사→승인 요청→API/운영 절차의 승인 결정→적용→재조회, **Then** 각 단계의 상태·승인자·만료·근거가 UI와 API에서 일치하고 완료는 대상 재조회로만 판정된다.
2. **Given** 승인 후 구성 변경·만료·drift, **When** 사용자가 apply 시도, **Then** 409·무효/만료 이유가 표시되고 자동 재시도·성공 토스트가 없다(UI-010).
3. **Given** 부분 실패 작업, **When** 사용자가 결과 확인, **Then** 대상별 partial·증거·복구 한계가 표시되고 복원 불가 대상을 복원 가능으로 안내하지 않는다(UI-011).
4. **Given** 파일럿 종료, **When** 측정 집계, **Then** 승인 시간·원복률·미확인 이해도·위험 오해 사례가 기록되고 허위 정상·권한 우회 0건이다.

---

### User Story 5 - 지원표·약관·요금·운영 당번·보존/전송 정책 결정 (Priority: P3)

제품·운영·법무·보안 책임자가 출시 범위(지원표)·비용 상한·문의 경로·약관·요금·운영 당번·보존/삭제/외부 모델 전송 정책을 결정한다. 영업 약속과 실제 검증 범위가 일치해야 하고, 결정 전에는 임의의 지원·가격·안전성을 약속하지 않는다.

**Why this priority**: G6 마감 의사결정(M6.5, 03 §6 미정 항목)으로 코드 산출물이 아닌 정책 문서 작업이다.

**Independent Test**: 결정 문서 세트(지원표, 약관 초안, 요금·한도, 온콜/당번표, 보존·삭제·외부 전송 정책)를 작성하고 각 항목에 책임 역할·결정 시점·근거를 기록한다.

**Acceptance Scenarios**:

1. **Given** 검증 결과(US3·US4), **When** 지원표 작성, **Then** `verified_auto` 조합만 자동 관리로 표기하고 guided/manual/investigating/unsupported를 구분 표기한다.
2. **Given** 분석·이벤트·보존 비용, **When** 요금·한도 결정, **Then** 파일 크기·파일 수·시간·모델 호출·비용·이벤트·보존량 상한과 초과 시 명시적 제한(자동 추가 결제·무통보 모델 호출 금지)을 포함한다(05 §11).
3. **Given** 문의·사고 경로, **When** 지원 절차 확정, **Then** request_id·operation/scan/run ID·비밀 제거 오류·검증 조합을 사용하고 원문 대화·토큰·홈 디렉터리를 기본 요구하지 않으며 보안 사고는 일반 문의와 분리한다(05 §11, 17 §9).
4. **Given** 보존·삭제·외부 모델 전송, **When** 정책 결정, **Then** 최소 수집 원칙(원문 대화·코드·키·개인 경로 기본 제외), 임시 원문 7일·정규화 이벤트 30일·감사 90일·백업 30일 초기안의 법무 검토 결과, 삭제표식·복원 후 재삭제, 외부 모델 전송 동의·비용 확인을 포함한다(05 §10, 07 §10, 03 §6).
5. **Given** 모든 결정, **When** G6 판정, **Then** 각 미정 항목에 책임 역할·결정 근거·마감 관문이 기록되고 영업 약속이 검증 범위와 일치한다.

---

### Edge Cases

- 백업과 artifact GC·삭제가 동시에 진행될 때의 일관성: 백업 중 GC·삭제·덮어쓰기 차단 절차 필요(15 §4).
- 복원 시 DB만 성공하고 artifact manifest 불일치: 읽기 전용 유지, 성공 집계 금지.
- PITR 미지원 시 "임의 시점 복구 가능" 표시 금지 — 일일 논리 백업만으로 PITR를 약속하지 않는다(15 §2).
- schema downgrade 미검증 시 구 이미지 강제 기동 금지 — expand/contract 또는 forward fix 우선(16 §9).
- 복원 snapshot·artifact 만료·삭제 시 복원 불가 명시, 복원 가능 버튼 제공 금지(15 §5).
- 커넥터 오프라인 버퍼의 과거 세대 이벤트: 격리·기록 또는 정책 거부(15 §7).
- 파일럿 중 발견된 P1 결함: 출시 차단 여부와 hotfix/보류 판단 기준 — [NEEDS CLARIFICATION: 파일럿 결함 처리 SLA·출시 보류 기준 미정]
- 요금·가격 자체: [NEEDS CLARIFICATION: 구독 가격·무료 체험·좌석/머신/분석량 기준·결제·환불 미정 — 05 §11, 03 §6]
- RPO/RTO 최종 수치: [NEEDS CLARIFICATION: 초기 가정(24h/4h)은 달성 실적 아님, 파일럿 실측 후 확정 — 15 §2]
- 운영 당번·온콜 체계: [NEEDS CLARIFICATION: 당번 편성·에스컬레이션·통지 기한 미정 — 17 §9는 통지 의무를 관할·계약 확인 후 정하라고 명시]

## Requirements *(mandatory)*

### Functional Requirements

**배포·설정 (M6.1, 16)**

- **FR-OPS-001**: 중앙 구성을 Docker compose로 구성한다 — `api`(내부 DB·제한된 artifact), `worker`(격리 분석 임시영역·자원 제한), `postgres`(전용 영속 볼륨·외부 포트 차단), migration 일회 작업(배포 시 실행·성공 후 기동), TLS reverse proxy(API 앞단). Redis·Celery·Langfuse는 필수 의존성이 아니다.
- **FR-OPS-002**: 설정 계약을 구현한다 — `AGENTCENTER_ENV`, `DATABASE_URL_FILE`, `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET_FILE`, `SESSION_SIGNING_KEY_FILE`, `ARTIFACT_ROOT`, `SECRET_KEY_REFERENCE`, `RECOVERY_EPOCH_FILE`, `ALLOWED_SOURCE_HOSTS`, `PUBLIC_BASE_URL`, `MODEL_API_KEY_FILE`, 분석 한도(`ANALYSIS_MAX_BYTES`/`ANALYSIS_MAX_FILES`/`ANALYSIS_TIMEOUT_SECONDS`/`MODEL_CALL_LIMIT`/`MODEL_COST_BUDGET`). 비밀은 `_FILE` 참조로 주입하고 원문을 문서·로그·명령 인자에 두지 않는다.
- **FR-OPS-003**: 배포 순서를 구현·문서화한다 — 릴리스 manifest·digest 검토→쓰기·claim 정지→일관 백업→migration→API 기동·readiness·권한·테넌트 격리 확인→worker 기동→커넥터 쓰기 검수 후 개방→감사 기록.
- **FR-OPS-004**: `/health/live`·`/health/ready`를 `/api/v1` 외부 경로로 제공하고, 준비 상태·버전·비밀·내부 host·예외 stack을 공개하지 않는다. 모델 공급자 장애는 API 생존과 분리해 분석 작업 failed/대기로 처리한다.
- **FR-OPS-005**: 이미지 digest·schema 호환성을 하나의 릴리스 manifest로 묶고, 아티팩트 볼륨을 익명 임시 볼륨으로 두거나 재생성 시 제거하지 않는다. 로그에는 request_id·작업 ID·상태만 기록한다.

**백업·복원 (M6.2, 15)**

- **FR-OPS-006**: 일관 백업 절차를 구현한다 — 백업 ID 발급→신규 명령 발행·claim·artifact 변경 일시 중지(적용 중 대상은 강제 중단 않고 불확실 상태 기록)→artifact immutable 고정·GC 차단→DB 스냅샷 시점 일치 기준 기록→읽기 일관 PostgreSQL 논리 백업→artifact+manifest 복사·개별 해시 검증→암호화·별도 장애 영역 업로드·표본 검수→감사 기록→동결 해제.
- **FR-OPS-007**: 백업 집합에 DB·artifact·manifest(백업 ID·시각·schema revision·크기·해시)·삭제표식·키 참조(키 ID·버전·저장소 참조, 실제 키는 별도 비밀 저장소)·배포 호환성(이미지 digest·설정 schema·어댑터 버전)을 포함한다. 비밀값·개인 절대 경로는 제외한다.
- **FR-OPS-008**: 격리 복원 리허설 절차를 구현한다 — 운영과 분리된 새 환경·외부 네트워크 차단→쓰기·worker·outbox·connector polling 비활성→백업 무결성·버전 호환성·키 접근 확인→빈 DB 복원+manifest artifact 복원→전체 해시·DB 참조 대조(누락 시 읽기 전용)→최신 삭제표식 적용·제거 확인→세션·토큰·credential·승인·명령 재사용 차단→권한·감사·상태 검수→소요 시간·손실 범위 기록→리허설 데이터 폐기.
- **FR-OPS-009**: recovery_epoch를 DB 백업과 독립된 운영 제어 저장소에서 발급·관리한다(`RECOVERY_EPOCH_FILE`). 복원된 commands·credential·승인·write_grant가 현재 epoch와 불일치하면 거부한다. 복원 후 옛 승인을 새 epoch로 바꿔 재발행하지 않는다.
- **FR-OPS-010**: 복원 시 서버 비밀·세션 서명키·커넥터 credential을 교체하고 커넥터를 새 등록으로 연결한다. raw credential을 백업에서 되살리지 않고 OS 비밀 저장소 참조를 새 자격으로 재결합한다.
- **FR-OPS-011**: 과거 권한 재생을 차단한다 — 복원된 `approved`는 새 쓰기 권한이 아니며 원본 기록 보존+복원 무효화 이력 추가, 대기 승인은 `invalidated`·영향 작업 `blocked`, 종료 기록 불변, `applying`/`verifying`은 재조회 전 단정 금지, 과거 lease·fence·outbox 권한 폐기, 동일 Idempotency-Key·command ID가 새 부수효과를 유발하지 않음을 재생 시험으로 확인.
- **FR-OPS-012**: 삭제표식은 백업보다 최신일 수 있으므로 별도 내구 저장소에서 관리하고, 복원 시 재적용한다. 삭제표식 자체의 최소 메타데이터·보존 근거·접근 권한을 승인받는다.
- **FR-OPS-013**: IT-023을 전용 테스트 환경에서 실행한다 — backup A의 DB+artifact를 빈 격리 환경에 실제 복원, manifest/hash 대조, 최신 삭제표식 반영, recovery_epoch B·키 회전, A의 승인·command·fence·Idempotency-Key·오프라인 버퍼 재전송, 복구 새 승인 전 authorize-write 시도, 외부 쓰기 0건·과거 terminal 불변·읽기 전용 유지 확인. 운영 DB·운영 connector와 네트워크 연결 금지.

**검수·판정 (M6.3)**

- **FR-OPS-014**: 단위(UT-001~032)·통합(IT-001~023, IT-022는 별도 옵트인)·UI(UI-001~020) 케이스를 `12_test_guide` §8 양식으로 실행·기록한다. 실제 플랫폼 검수와 fake adapter 계약 검수를 구분한다.
- **FR-OPS-015**: 미실행·blocked를 통과로 집계하지 않고, P0 실패·보안 결함·미확인 자동 설치·교차 조직 노출·비밀 유출·잘못된 정상 표시는 출시 차단이다. 환경별 실패는 미지원 표로 남긴다.
- **FR-OPS-016**: 검증한 조합만 `verified_auto`로 승격한다. 문서 확인·fake adapter 성공만으로 승격하지 않는다.

**파일럿 (M6.4)**

- **FR-OPS-017**: 제한된 파일럿을 운영한다 — 검증된 조합만 자동 관리, 나머지는 안내·수동. 승인 시간·원복·미확인 이해도를 측정하고 위험 오해·허위 정상·권한 우회를 0건으로 유지한다.
- **FR-OPS-018**: 완료는 명령 종료·202·모델 응답이 아니라 대상 재조회로 판정한다. 부분 실패는 대상별 partial·rollback_pending·failed로 보존한다.

**정책 결정 (M6.5, 03 §6)**

- **FR-OPS-019**: 지원표를 확정한다 — 조합별 capability(verified_auto/guided/manual/investigating/unsupported)와 실제 검증 범위를 공개하고 영업 약속과 일치시킨다.
- **FR-OPS-020**: 요금·한도·비용 상한을 확정한다 — 분석 파일 수·크기·시간·모델 호출·비용, 이벤트 업로드·재전송 버퍼·보존량 상한, 초과 시 명시적 제한·미완료 결과, 자동 추가 결제·무통보 모델 호출 금지.
- **FR-OPS-021**: 고객 지원 경로를 확정한다 — request_id·operation/scan/run ID·비밀 제거 오류·검증 조합 사용, 원문 대화·토큰·홈 디렉터리 기본 요구 금지, 보안 사고는 일반 문의와 분리(17 §9 runbook 연계).
- **FR-OPS-022**: 보존·삭제·외부 모델 전송 정책을 법무·보안과 확정한다 — 최소 수집(원문 대화·코드·키·개인 경로 기본 제외), 임시 원문 7일·정규화 이벤트 30일·감사 90일·백업 30일 초기안의 법적 검토, 삭제표식·복원 후 재삭제, 외부 모델 전송 동의·계약·비용 확인.
- **FR-OPS-023**: 운영 당번·사고 대응 책임을 확정한다 — 발견·차단·증거 보존·영향 범위·복구·통지 시각 기록, 통지 기한·법적 신고 의무는 관할·계약 확인 후 결정, 증거는 접근 제한 저장소 사용(17 §9).
- **FR-OPS-024**: 각 미정 항목(OIDC 제공자·가입 정책, UI 테스트 runner, 실제 지원 조합, 위험 허용 정책, 보존·삭제·외부 전송, 구독 가격·한도·RPO/RTO)에 책임 역할·결정 시점·근거를 기록하고 G6 관문에 연결한다(03 §6).

### Key Entities *(include if feature involves data)*

- **BackupSet/Manifest**: 백업 ID·시각·schema revision·DB 해시·artifact 파일 크기·해시·삭제표식·키 참조·배포 호환성 메타데이터. `artifact_refs`와 동일 객체 집합 검증.
- **RecoveryEpoch**: DB 백업과 독립된 서버 제어 저장소의 복구 세대. commands·credential·승인·write_grant의 유효성 기준.
- **DeletionMarker**: 조직/객체 삭제 식별자·삭제 시각·적용 범위. 별도 내구 저장소, 복원 시 재적용.
- **TestResult**: case_id·status(미실행/통과/실패/blocked)·implementation·environment·fixture·observed/expected·evidence·request_id·defect(12 §8).
- **CapabilityRecord**: client_family·version_range·os·asset_type·action·support_level·verified_at·evidence_ref — 지원표의 근거.
- **PilotMetric**: 승인 시간·원복률·미확인 이해도·위험 오해 사례 등 파일럿 측정값(05 §12).
- **SupportPolicy**: 요금·한도·보존·문의 경로·당번 정책 결정 문서(책임 역할·근거·결정 시각 포함).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 빈 환경에 compose 배포→migration→API/worker 기동→health 확인이 문서 절차대로 재현된다(16 §6).
- **SC-002**: IT-023에서 격리 복원 후 과거 승인·command·fence·Idempotency-Key·오프라인 버퍼 재생 시 외부 쓰기 0건, 삭제 데이터 재노출 0건(10 IT-023).
- **SC-003**: 복원 리허설의 실측 RTO가 기록되고 초기 가정(4시간) 대비 결과가 보고된다 — 달성 주장 없이 실측만(15 §2).
- **SC-004**: UT 32건·IT 23건·UI 20건 전부에 대해 `미실행/통과/실패/blocked` 상태와 증거가 기록되고, blocked는 재개 조건을 포함한다(12 §8).
- **SC-005**: 출시 판정표에서 P0 실패·보안 결함·교차 조직 노출·비밀 유출·허위 정상 0건, 미지원 조합이 capability 표와 일치한다(03 §4, 05 §12).
- **SC-006**: 파일럿에서 승인 시간·원복률·미확인 이해도가 측정 기록되고 위험 오해·권한 우회 0건이다(M6.4).
- **SC-007**: 지원표·약관·요금·당번·보존/전송 정책 문서가 책임 역할·결정 근거와 함께 확정되고 미정 항목 6종 전부 결정 또는 명시적 보류 사유가 기록된다(03 §6).

## Assumptions

- M1~M5의 기능(인증·자산·변경·관제)이 구현되어 G6 검수 대상이 된 것으로 가정한다. 본 spec은 그 위의 배포·복원·검수·파일럿·정책 작업만 다룬다.
- 배포 대상은 중앙 서버 1식 + Docker compose 제안 구조이며, TLS reverse proxy·호스팅 제품·OIDC 제공자는 미정이다(16 §1, 03 §6).
- 실제 플랫폼 검수(IT-022)는 별도 승인된 Windows 검증 머신에서만 수행하고 기본 실행군에 포함하지 않는다(10 §1).
- RPO 24시간·RTO 4시간·보존 기간(7/30/90/30일)은 초기 가정·제안이며 달성 실적·법정 기준이 아니다(15 §2·§5).
- 커넥터 머신의 실제 파일 상태와 외부 MCP·서비스 쓰기는 중앙 DB 복원으로 되돌아가지 않는다(15 §1).
- 법무 검토(개인정보·보존·약관)는 외부 전문가 확인이 필요하며 본 spec은 결정 절차와 체크리스트를 제공한다.
