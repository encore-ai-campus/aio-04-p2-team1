# Implementation Plan: 플랫폼 기반 — 인증·조직·커넥터 (M1 / 게이트 G1)

**Branch**: `001-platform-foundation` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/001-platform-foundation/spec.md`

## Summary

OIDC 세션(웹)과 커넥터 Bearer credential(로컬)의 이중 인증, 조직·프로젝트·머신 scope 집행, 일회성 커넥터 등록·철회, PostgreSQL 기반 작업 큐·outbox·멱등 기록, 접근 제한 artifact 저장소 인터페이스를 구현한다. 모든 후속 도메인의 신뢰 경계이므로 "deny by default + 서버 측 scope 도출 + 해시 기반 자격증명"을 일관 원칙으로 삼는다. 세부 API·DB 계약은 `docs/v1.0.0/06_API_설계서_v1.0.0.md` §1~§2와 `07_DB_설계서_v1.0.0.md` §1~§3·§8이 정본이며 본 계획은 그 계약을 `src/agentcenter/` 구조에 배치하는 방법만 정의한다. 참조 구현 패턴은 형제 저장소 `workmateboard`(`src/jobmate/`의 Store 믹스인·라우터·보안 모듈 구성)을 참고하되, agentcenter 고유의 이중 주체·멱등·fence 계약을 새로 설계한다.

## Technical Context

**Language/Version**: Python >=3.12, 패키지 관리 `uv`

**Primary Dependencies**: FastAPI(인증·정책·API), LangChain/LangGraph(후속 분석 도메인 — 본 스펙에서는 의존성 선언만), PostgreSQL(psycopg 계열 드라이버), OIDC 클라이언트 라이브러리(제공자 미정 — `authlib` 또는 `joserfc` 계열, [NEEDS CLARIFICATION: OIDC 제공자·라이브러리 미확정]), Docker(개발·배포)

**Storage**: PostgreSQL 15+ (`07_DB_설계서` §1~§10). artifact 본문은 파일시스템/S3 호환 저장소 + `artifact_refs` 메타데이터

**Testing**: `pytest` — 단위(`tests/unit/`), 계약·통합(`tests/integration/`), 실제 OIDC는 모형 provider fixture. 문서상 모든 테스트는 현재 미실행 상태이며 구현과 함께 `08_단위_test_cases`, `10_통합_test_cases` ID에 연결한다

**Target Platform**: Linux 서버(Docker `api`/`worker`/`postgres` 서비스 구분, `02_시스템상세설계서` §8). 프런트엔드는 후속 마일스톤

**Project Type**: web-service (FastAPI 백엔드 + React SPA 프런트엔드는 M6 파일럿 전 별도 트랙)

**Performance Goals**: 문서상 수치 미확정. heartbeat 30초·stale 90초·offline 300초 초기안, 목록 limit 기본 50/최대 200, 분석 한도(크기·시간·모델 비용)는 파일럿 전 운영 설정으로 확정(`01_기본기획서` §9, `06_API_설계서` §6)

**Constraints**: 커넥터는 outbound 연결만(서버가 임의 셸을 전달하지 않음), 중앙 컨테이너에 호스트 파일시스템·Docker socket 무제한 마운트 금지, 비밀 원문 저장·로깅 금지, 분산 원자성 비보장 전제 하의 fence·재조회 설계

**Scale/Scope**: MVP 단일 조직~소수 조직, 분석 job과 로컬 변경 command의 두 큐 도메인 분리(`02_시스템상세설계서` §7)

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

`.specify/memory/constitution.md`는 작성 완료 상태이며 7개 원칙(문서 우선, deny-by-default, null/unknown 정직성, 불변 자산, 멱등·감사, 관제 진실성, 검수 증거)을 정의한다. 본 계획은 이를 다음과 같이 적용한다:

| 원칙 | 본 계획 적용 |
|---|---|
| I. 문서 우선(Docs-as-Contract) | 스키마·라우트·오류 형식을 `docs/v1.0.0` 계약과 1:1 대응, 충돌 시 v1.0.0 우선 |
| II. Deny-by-Default 권한·승인 | scope·capability·승인 검사를 서버에서 집행, 본문 org/machine 주장 불신, `verified_auto` 외 자동 쓰기 금지 |
| III. Null/Unknown 정직성 | unknown/null과 0·실측 구분, capability 미검증은 명시 거부 |
| IV. 불변 자산·해시 고정·출처 추적 | artifact_refs의 sha256·소유권·retention 메타데이터 관리(자산 도메인 자체는 M2) |
| V. 변경 상태·멱등·감사 | Idempotency-Key·body hash·원 응답 재생, append-only 감사 로그, 비밀 원문 로깅 금지 |
| VI. 관제 데이터의 진실성 | 본 스펙은 관제 도메인 미포함 — 커넥터 last_seen_at·connection 상태의 실측/수동 구분 원칙만 전제 |
| VII. 테스트·검수 증거 | UT-001~003·020·024·030, IT-001~003 등 문서상 ID에 테스트를 연결, 미검증을 완료로 주장하지 않음 |

위반 사항 없음. 복잡도 추적 불필요.

## Project Structure

### Documentation (this feature)

```text
specs/001-platform-foundation/
├── spec.md              # 이번 작성 — 사용자 스토리·FR·성공 기준
├── plan.md              # 이 파일
└── tasks.md             # /speckit-tasks 출력 (WBS M1.x·UT/IT ID 매핑)
```

### Source Code (repository root)

```text
src/agentcenter/
├── __init__.py
├── config.py            # 환경 설정(비밀은 env 참조만), 한도 상한 기본값
├── api/
│   ├── app.py           # FastAPI 앱 조합: 미들웨어·라우터·예외 핸들러
│   ├── appctx.py        # 요청 컨텍스트 클로저(인증 주체·조직·request_id)
│   ├── deps.py          # Depends: 웹 세션/OIDC, 커넥터 Bearer, scope 검사
│   ├── errors.py        # {error:{code,message,request_id,details}} 변환
│   ├── idempotency.py   # Idempotency-Key 검증·기록 미들웨어/Depends
│   ├── csrf.py          # SameSite 쿠키 + 쓰기 요청 CSRF 토큰 검증
│   └── routers/
│       ├── core.py      # GET /me, health, 공통
│       ├── projects.py  # GET/POST /projects
│       ├── machines.py  # GET/POST /machines, GET/PATCH /machines/{id}
│       ├── enrollments.py   # POST /connector-enrollments, POST /connectors/enroll
│       ├── connectors.py    # POST /connectors/{id}/revoke (M5에서 commands 추가)
│       └── jobs.py      # GET /jobs/{job_id} (US3)
├── auth/
│   ├── oidc.py          # OIDC 세션 발급·검증(제공자 미정 — 모형 주입 가능)
│   ├── session.py       # 세션 쿠키·CSRF 토큰 발급/검증
│   ├── principals.py    # 웹 사용자/커넥터 principal 도출·직렬화
│   └── policy.py        # 조직·프로젝트·머신 scope 교집합 평가
├── store/
│   ├── db.py            # 커넥션·tx 생명주기 (workmateboard Store 패턴 참고)
│   ├── schema.sql       # 07_DB_설계서 기반 마이그레이션 SQL(버전 관리)
│   ├── repos/           # organizations/users/memberships/projects/machines/
│   │                    # connectors/enrollments/jobs/outbox/idempotency/artifact_refs
│   └── queue.py         # SKIP LOCKED claim·lease·fencing 갱신·dispatcher
├── services/
│   ├── tenancy.py       # scope 해석·검사 (org/project/machine)
│   ├── connectors.py    # 등록 토큰 발급/소비·credential 해시·회전·철회
│   ├── machines.py      # 머신 등록·CAS 갱신
│   └── audit.py         # 감사 로그 append-only 기록(마스킹)
├── artifacts/
│   ├── base.py          # ArtifactStore 인터페이스(put/get/delete/verify)
│   └── local.py         # 로컬 파일시스템 구현(경로·링크·해시 검사)
├── workers/
│   └── dispatcher.py    # outbox 발행·job claim 루프 (US3)
└── logging_conf.py      # 접근/에러/앱/인증 로그, request_id, 마스킹 필터

tests/
├── unit/                # 정책·멱등·fence·해시·마스킹 (UT-001~003, 020, 024, 030)
├── contract/            # OpenAPI·오류 형식·상태 코드 계약
└── integration/         # IT-001~003 등 10_통합_test_cases 매핑

frontend/                # React+TS SPA — M6 파일럿 전 별도 스펙 (본 계획 범위 외)
```

**구현 상태 주의**: 아래 트리는 목표 구조다. 실제 저장소에는 이미 `src/agentcenter/` 기반 인프라가 구현되어 있다(`FOUNDATION_NOTES.md` §7~9) — OIDC 인증(`services/oidc.py`), 세션·CSRF(`api/csrf.py`), 오류 봉투·접근 로그·헬스(`api/app.py`·`appctx.py`), `store/schema_sqlite.py`·`schema_pg.py`·`migrations.py` 이중 스키마, `store/identity.py`·`platform.py` mixin(auth/audit/jobs/outbox/idempotency). `auth/`·`artifacts/`·`workers/`·`store/repos/` 디렉터리와 `store/schema.sql` 단일 파일은 아직 없으며, 위 트리의 해당 항목은 구현 시 실제 구조에 맞춰 배치한다(인증·감사·멱등·헬스는 재사용·검증 대상).

**Structure Decision**: 단일 `src/agentcenter/` 패키지 + `api/`(HTTP 경계), `auth/`(신뢰 경계), `store/`(영속성), `services/`(도메인), `artifacts/`(저장소 추상화), `workers/`(비동기)로 계층을 나눈다. `02_시스템상세설계서` §3의 "하나의 애플리케이션 안에서 명시적 서비스 계층" 원칙에 따라 조기 마이크로서비스 분리는 하지 않는다. workmateboard의 `store/db.py` 커넥션/tx 생명주기와 라우터 조합 방식을 참고하되, 실제 구현은 SQLite/PostgreSQL 이중 방언(`schema_sqlite.py`·`schema_pg.py`·`pg_dialect.py`·`migrations.py`)으로 되어 있으므로 도메인 스키마 추가도 두 방언을 함께 갱신한다(FOUNDATION_NOTES.md §1).

## Data Model (pointer)

스키마 정본은 `docs/v1.0.0/07_DB_설계서_v1.0.0.md`다. 본 기능이 사용하는 테이블:

- §3 계정·머신·능력: `organizations`, `users`, `memberships`, `projects`, `machines`, `client_installations`, `connectors`, `connector_enrollments`, `capability_records`
- §4 artifact_refs(소유권·해시·보존 메타데이터)
- §8 큐·outbox·멱등: `jobs`, `outbox`, `idempotency_records`
- 공통 규칙(§1): UUID PK, timestamptz UTC, `(organization_id, resource_id)` 복합 FK, version CAS, JSONB는 크기·스키마 제한 필드만

복합 FK·인덱스 목록은 `07_DB_설계서` §9를 그대로 따른다. 본 계획에서 스키마를 재정의하지 않는다.

## API Contracts (pointer)

정본은 `docs/v1.0.0/06_API_설계서_v1.0.0.md`. 본 기능 범위:

- §1 공통 규약: prefix `/api/v1`, 목록 cursor 계약, 오류 형식·상태 코드 표, 멱등성 규칙, request_id
- §2 인증·프로젝트·머신: `GET /me`, `GET/POST /projects`, `GET/POST /machines`, `GET/PATCH /machines/{machine_id}`, `POST /connector-enrollments`, `POST /connectors/enroll`, `POST /connectors/{connector_id}/revoke`, `GET /capabilities`(읽기 조회 — M3 범위에서 쓰기 capability 판정에 사용), `POST/PATCH /manual-agents`(M5 범위 — 라우트 골격만)

`/connectors/{id}/commands`, `/commands/{id}/claim|authorize-write|results`는 M3 범위이나 커넥터 인증·scope 검증은 본 기반이 제공한다.

## Constitution Check (post-design)

재확인 결과 위반 없음. 단, 다음 설계 결정은 헌법상 명시 근거가 필요해 Complexity Tracking에 기록한다.

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|-----------|------------|-------------------------------------|
| `idempotency_records`의 body hash 저장 | `06_API_설계서` §1.2가 같은 키·다른 본문 409를 요구 | 키만 저장하면 본문 변조 재전송을 구분 못 함 |
| `connector_enrollments` 별도 테이블 | 일회 소비 CAS·만료·생성자 추적이 `connectors`와 수명 주기가 다름 | 단일 테이블 플래그는 소비 경합·만료 조회를 복잡하게 함 |
| artifact 저장소 인터페이스 추상화 | 로컬 FS/S3 교체와 접근 제어 단일 지점 필요 | 직접 파일 경로 노출은 공개 URL·경로 탈출 위험 |
