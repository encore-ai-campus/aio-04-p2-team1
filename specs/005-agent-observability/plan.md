# Implementation Plan: 관제와 이력 (Agent Observability)

**Branch**: `005-agent-observability` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/005-agent-observability/spec.md`

## Summary

마일스톤 M5(게이트 G5): 커넥터 이벤트 수집 정규화·중복 제거·순서 관리(AC-OBS-02), heartbeat 기반 연결 상태 계산, Run 상태 투영(terminal 불변), 에이전트·Run 관제 조회와 증거 등급(AC-OBS-01), 수동 에이전트 등록, SSE 재연결·보존 만료 복구, 실측 어댑터 대조. FastAPI + PostgreSQL 위에 관제 읽기/쓰기 파이프라인을 구현한다.

## Technical Context

**Language/Version**: Python 3.12 (`uv`, `>=3.12`)

**Primary Dependencies**: FastAPI, Pydantic v2, LangChain/LangGraph(분석 worker와 분리된 관제 경로는 모델 호출 없음), PostgreSQL(driver: psycopg 계열 — 구현 시 확정), `sse-starlette` 또는 동등 SSE 구현

**Storage**: 기존 이중 방언 Store(SQLite/PostgreSQL 공용 `store/db.py` + `schema_sqlite.py`/`schema_pg.py`/`pg_dialect.py`) 위에 관제 테이블 추가 — `agents`, `agent_sessions`, `runs`, `events`, `usage_records` 신규, `connectors`, `audit_logs`, `idempotency_records`는 foundation 테이블 재사용(07_DB_설계서 §7–§8). 참조: `FOUNDATION_NOTES.md` §7

**Testing**: `pytest` — 단위 `tests/unit`(UT-025~029), 통합 `tests/integration`(IT-017~019), UI `tests/ui`(UI-012~015, UI-019~020, Playwright 후보)

**Target Platform**: 중앙 서버(Docker, Linux 컨테이너) + 로컬 커넥터(Windows 우선 검증) + React SPA 클라이언트

**Project Type**: web-service (FastAPI 백엔드 + React SPA 프런트엔드 + 로컬 커넥터)

**Performance Goals**: SSE 장기 연결과 일반 API의 proxy timeout·동시 연결 한도를 별도 검수(16 §7). 구체 수치는 파일럿 기준선 후 확정(12 §9). batch·페이지 크기 상한은 운영 설정으로 확정.

**Constraints**:
- heartbeat 판정은 **서버 수신 시각** 기준(기기 시계 무관), 30/90/300초 초기안
- terminal Run 상태 불변, 정정은 별도 이력
- null/unknown ≠ 0, evidence 5등급 필수
- SSE cursor 보존 만료 410, Idempotency-Key 필수, scope 검증 전 경로 동일 적용
- 토큰·원문 대화·개인 경로 로깅 금지(17 §8)

**Scale/Scope**: WBS M5.1~M5.5 (5개 작업), 단위 UT-025~029 + AC-OBS 관련 UT, 통합 IT-017~019, UI UI-012~015·019·020

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

프로젝트 constitution은 `.specify/memory/constitution.md`에 존재한다(docs/v1.0.0/에서 도출한 불변 원칙 I~VII). 이에 더해 설계 문서(`docs/v1.0.0/`)의 공통 계약을 준-헌법으로 적용한다:

- **게이트 준수**: G5 종료 증거 = 실측 대조 1조합+, 중복·역순·단절·재연결 검증, "heartbeat만으로 running 생성 금지", "terminal 불변"(03 §3.6)
- **완료 정의**: 기능 ID↔API↔DB↔단위·통합·UI 검수 연결, 실패 경로(철회·만료·중복·순서역전·부분·복구) 증거(03 §4)
- **비밀 최소화**: 원문 대화·소스코드·키·홈 경로 기본 미수집(17 §8)
- **미실행 표기**: 모든 신규 테스트는 초기 상태 `미실행`이며 통과로 집계 금지(12 §8)

위반 없음 — Complexity Tracking 불필요.

## Project Structure

### Documentation (this feature)

```text
specs/005-agent-observability/
├── spec.md              # 본 기능 명세 (완료)
├── plan.md              # 본 파일
└── tasks.md             # speckit-tasks 산출물
```

(001-platform-foundation 스펙의 기반 코드가 이미 `src/agentcenter/`에 존재한다 — `FOUNDATION_NOTES.md` 참조. 본 계획은 그 위에 관제 도메인 모듈만 추가한다.)

### Source Code (repository root)

```text
src/agentcenter/                     # 기존 패키지 — foundation 코드 존재
├── api/
│   ├── app.py                       # FastAPI 앱 조합, 미들웨어·라우터 등록 (기존, 관제 라우터 추가)
│   ├── appctx.py                    # 요청 컨텍스트 클로저 — 인증 주체·조직·request_id (기존)
│   ├── csrf.py                      # 세션 쿠키 unsafe 요청 Origin/Referer 검증 (기존)
│   ├── pagination.py                # cursor 페이지네이션 공통 (기존)
│   ├── sensitive_fields.py          # 응답 민감 필드 마스킹 (기존)
│   └── routers/
│       ├── core.py                  # /health/live·/health/ready, /me 등 (기존)
│       ├── auth.py                  # OIDC 로그인·콜백·로그아웃 (기존)
│       ├── observability.py         # 신규: GET /agents, /runs, /runs/{id}, /events,
│       │                             #      /events/stream, POST /heartbeats, /events/batch
│       └── manual_agents.py         # 신규: POST /manual-agents, PATCH /manual-agents/{id}
├── services/                        # 신규 도메인 서비스 (기존 services/oidc.py와 공존)
│   ├── ingestion.py                 # batch 검증, event_id dedup, epoch/sequence, receive_cursor 부여
│   ├── run_projection.py            # 이벤트→Run 상태 투영, terminal 불변, 정정 이력
│   ├── connection.py                # heartbeat 수신 시각 기반 online/stale/offline/unregistered 계산
│   ├── manual_agents.py             # 수동 등록·수정 (evidence=manual, confirmed_by/last_confirmed_at)
│   ├── sse.py                       # Last-Event-ID 재개, cursor 만료 410, 권한 필터 스트림
│   └── audit.py                     # 이벤트 충돌·수동 확인·접속 감사 append-only 기록 헬퍼
├── store/                           # 기존 이중 방언 Store 확장
│   ├── db.py                        # 커넥션·tx 생명주기 (기존)
│   ├── schema_sqlite.py / schema_pg.py  # 신규 DB용 CREATE TABLE — 관제 테이블 양쪽 추가
│   ├── pg_dialect.py                # SQLite→PG 방언 변환 (기존)
│   ├── migrations.py                # 기존 DB ALTER 보강 (기존, 관제 마이그레이션 추가)
│   ├── identity.py / platform.py / util.py  # 기존 mixin·공통 (확장)
│   └── (관제 mixin 추가)            # agents/agent_sessions/runs/events/usage_records 저장소
├── config.py                        # 기존 — heartbeat 임계값·보존 기간·batch 상한 설정 추가
├── security.py / webutil.py         # 기존 — 재사용 (오류 형식·헬퍼 흡수)
│
connector/                           # 로컬 커넥터 — 레포 밖 형제 배포 단위 또는 후속 spec 범위
└── adapters/ + uploader.py          # client별 이벤트 소스 어댑터, batch/heartbeat 전송·오프라인 버퍼

tests/                               # repo 루트 (기존 conftest.py·test_*.py와 공존)
├── unit/                            # UT-025~029 + 관련
├── integration/                     # IT-017~019
└── ui/                              # UI-012~015, UI-019~020 (Playwright 후보)

frontend/                           # React SPA (별도 spec 범위이나 관제 화면 계약 소비)
└── src/
    ├── pages/observability/        # 에이전트 목록·Run 상세·이벤트 뷰, SSE 구독
    └── hooks/useEventStream.ts     # Last-Event-ID 재연결·410 재동기화
```

**Structure Decision**: 기존 `src/agentcenter/` 단일 패키지 구조를 유지한다(001-platform-foundation plan의 계층 분리: `api/` HTTP 경계, `store/` 영속성, `services/` 도메인). 관제 도메인은 `services/` 아래 ingestion→projection→connection→sse 파이프라인으로 분리하고, 수동 등록은 별도 라우터·서비스로 분리해 실측 경로와 provenance를 구조적으로 구분한다. 커넥터 Bearer 인증(`connectors.credential_hash` 조회)·`idempotency_records`·`audit_logs` append-only·`/health/*`·접근/에러 로그 미들웨어는 foundation에 이미 구현되어 있어 재사용하고, 본 기능은 관제 테이블·도메인 서비스·엔드포인트만 추가한다. 저장소는 기존 SQLite/PostgreSQL 이중 방언(`schema_sqlite.py`+`schema_pg.py`+`pg_dialect.py`) 패턴을 그대로 따르며 별도 방언 재구현은 하지 않는다.

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

해당 없음.

---

### Data Model 포인터 (07_DB_설계서 §7)

| 테이블 | 본 기능 관련 핵심 제약 |
|---|---|
| `agents` | registration_mode(manual/connector), evidence, confirmed_by, last_confirmed_at, connection_state, last_seen_at, version(CAS) |
| `agent_sessions` | external_session_id는 agent 범위 UNIQUE |
| `runs` | status 9종 enum, model_evidence, last_source_epoch/sequence, terminal 불변, (org, session_id, external_run_id) UNIQUE |
| `events` | UNIQUE(connector_id, event_id), receive_cursor와 원본 순서 분리, payload 스키마 제한 |
| `usage_records` | null≠0, evidence 분리, 공급자 청구액과 추정 분리 |
| `connectors` | credential_hash, recovery_epoch, revoked_at — 연결 상태·수신 권한의 기준 |
| `idempotency_records` | batch·manual-agents POST의 멱등 보장 |

### API 계약 포인터 (06_API_설계서 §2·§5)

| Method | 경로 | 비고 |
|---|---|---|
| GET | `/agents` | 서비스·머신·클라이언트·연결 상태 필터 |
| GET | `/runs`, `/runs/{run_id}` | 세션·모델·상태·시간 필터, 필드별 출처 |
| GET | `/events` | cursor·run·machine·유형 필터 |
| GET | `/events/stream` | SSE, Last-Event-ID, 410 `cursor_expired` |
| POST | `/heartbeats` | connector 전용 |
| POST | `/events/batch` | connector 전용, Idempotency-Key |
| POST | `/manual-agents` | 201, evidence=manual 서버 기록 |
| PATCH | `/manual-agents/{agent_id}` | expected_version CAS |

### 검수 매핑

- 단위: UT-025(heartbeat 연결 시간), UT-026(이벤트 중복), UT-027(역순·종료), UT-028(관측 근거·누락), UT-029(SSE cursor 의미), UT-030(비밀 최소화)
- 통합: IT-017(관제 중복·역순·단절, P0), IT-018(SSE 재개·410, P1), IT-019(모델·사용량 근거 + manual-agents, P1)
- UI: UI-012(연결과 실행 분리, P0), UI-013(관측 모델·누락, P1), UI-014(SSE 중복·역순, P0), UI-015(SSE 만료 복구, P1), UI-019(키보드·색상 독립, P1), UI-020(모바일 조회·수동 경계, P1)
- UI(교차 절단, AC-AUTH-01 계열 — 본 기능 경로에도 적용): UI-016(연결 철회 — US1 AS6·FR-OBS-005/020의 철회 차단 시나리오 대응), UI-017(교차 조직 노출·SSE 인젝션 — US5 AS4·FR-OBS-012의 scope 필터 대응)
- 교차 절단 테스트 ID(AC-AUTH-01·보안/마스킹 계열 — 관제 경로에 동일 적용): UT-030(비밀 최소화), IT-002(조직 범위), IT-021(마스킹·노출). 이들은 관제 전용 케이스가 아니라 플랫폼 공통 검수 ID다
