# Implementation Plan: 파일럿과 운영 전환 (Pilot & Ops)

**Branch**: `006-pilot-ops` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/006-pilot-ops/spec.md`

## Summary

마일스톤 M6(게이트 G6): 중앙 api/worker/postgres Docker 배포·migration·비밀 주입(M6.1), DB+artifact 일관 백업과 격리 복원·삭제 표식·recovery_epoch 재생 차단(M6.2, IT-023), 단위·통합·UI 검수 실행(M6.3), 사용자 여정 파일럿(M6.4), 지원표·약관·요금·운영 당번·보존/삭제/외부 모델 전송 정책 결정(M6.5). 코드 산출물(compose·백업/복원 스크립트·검수 러너)과 정책 산출물(지원표·약관·당번표)을 함께 만든다.

## Technical Context

**Language/Version**: Python 3.12 (`uv`), Docker Compose, PostgreSQL, React+TypeScript SPA(Vite·TanStack·Tailwind·React Router — 프런트엔드 스택 확정, 03 §7)

**Primary Dependencies**: FastAPI, LangChain/LangGraph(격리 분석 worker), PostgreSQL, Docker Compose, pytest, Playwright 후보(UI 러너 — 12 §1, 미정)

**Storage**: PostgreSQL(업무 원장·DB 큐·outbox·감사) + 접근 제한 artifact 볼륨(원본·백업·manifest) + 별도 비밀 저장소(키·credential) + 별도 내구 저장소(삭제표식·recovery_epoch 제어)

**Testing**: `pytest tests/unit`(UT-001~032), `pytest tests/integration`(IT-001~023), UI 러너(UI-001~020, Playwright 후보), IT-023 격리 복원 리허설(전용 테스트 PostgreSQL+격리 artifact)

**Target Platform**: 중앙 서버 Linux 컨테이너 + TLS reverse proxy + Windows 검증 머신(실제 플랫폼 옵트인) + 파일럿 사용자 환경

**Project Type**: web-service + infrastructure/ops (배포·백업·복원·검수·정책)

**Performance Goals**: RTO 초기 가정 4시간(읽기 전용까지)·RPO 일일 백업 24시간 — 달성 실적 아닌 가정, 파일럿 실측으로 확정(15 §2). 분석 한도(파일 수·크기·시간·모델 호출·비용) 운영 설정 필수(16 §4).

**Constraints**:
- 비밀은 `_FILE` 참조 주입, 원문을 문서·로그·명령 인자에 두지 않음
- postgres 외부 포트 차단, Docker socket·호스트 루트 마운트 금지
- 복원은 격리 환경에서만, 쓰기·worker·outbox·connector polling 비활성 상태로 시작
- 과거 승인·command·fence·Idempotency-Key·오프라인 버퍼 재생 시 외부 쓰기 0건(IT-023)
- 미실행·blocked를 통과로 집계 금지, 검증 조합만 verified_auto
- 법무·보안 검토 없이 보존·가격·안전성을 약속하지 않음

**Scale/Scope**: WBS M6.1~M6.5, IT-023, UT 32 + IT 23 + UI 20 전체 검수, 정책 문서 세트

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

프로젝트 constitution은 `.specify/memory/constitution.md`에 존재한다(001 스펙에서 도출한 불변 원칙 I~VII). 이에 더해 `docs/v1.0.0/` 공통 계약을 준-헌법으로 적용:

- **G6 종료 증거**(03 §2): 보안·통합·UI·복원 검수와 제한 공개 범위
- **공통 완료 정의**(03 §4): 문서·구현·검수 결과·추적 증거 모두 필요, 202/모델 완료 응답만으로 완료 처리 금지, 실설치는 별도 동의된 테스트 머신·임시 대상만
- **출시 차단**(03 §4, 05 §12): 보안 결함·미확인 자동 설치·교차 조직 노출·비밀 유출·허위 정상, 미실행·blocked의 통과 집계
- **로그 절대 원칙**: 배포·변경 이력·백업 결과(성공/실패·소요시간)·보안 이벤트 기록, 토큰·개인정보 원문 금지
- **미정 항목 원칙**(03 §6): 결정 책임 역할·기본값·마감 관문 명시, 결정 전 임의 약속 금지

위반 없음 — Complexity Tracking 불필요.

## Project Structure

### Documentation (this feature)

```text
specs/006-pilot-ops/
├── spec.md              # 본 기능 명세 (완료)
├── plan.md              # 본 파일
└── tasks.md             # speckit-tasks 산출물
```

### Source Code (repository root)

```text
# 기존 애플리케이션 구조(src/agentcenter/ — foundation 코드 존재, FOUNDATION_NOTES.md 참조)
# 위에 ops 계층과 배포·스크립트 디렉터리를 repo 루트에 추가
deploy/                             # repo 루트 신규 디렉터리
├── compose.yml                      # api/worker/postgres/migration/proxy 제안 구조 구현
├── compose.dev.yml                  # 개발·검수용 오버라이드
├── Dockerfile.api                   # non-root, digest 고정 베이스
├── Dockerfile.worker                # 격리 분석 워커 (자원 제한)
├── .env.example                     # 설정 계약 변수명만 (비밀값 없음)
└── release-manifest.schema          # 이미지 digest·schema 호환성 묶음

scripts/                             # repo 루트 신규 디렉터리
├── backup.sh / backup.py            # 일관 백업 절차 (15 §4)
├── restore.sh / restore.py          # 격리 복원 리허설 (15 §6)
├── verify_backup.py                 # manifest↔artifact_refs 해시 대조
├── replay_guard.py                  # 과거 권한 재생 시험 (IT-023 보조)
└── deploy.sh                        # 배포 순서 래퍼 (16 §6)

src/agentcenter/                     # 기존 패키지 (foundation 코드 존재)
├── ops/                             # 신규 ops 계층
│   ├── backup.py                    # 백업 집합 구성·manifest 생성·삭제표식 수집
│   ├── restore.py                   # 복원 검증·삭제표식 재적용·epoch 전환 연계
│   ├── recovery_epoch.py            # 외부 제어 저장소 epoch 발급·검증
│   └── health.py                    # /health/* 보조 로직 — 실제 엔드포인트는 api/routers/core.py 기존 구현 확장
└── ...                              # 기존 api/services/store/security/config (foundation 재사용)

tests/                               # repo 루트 (기존 tests/와 공존)
├── unit/                            # UT-001~032
├── integration/                     # IT-001~023
│   └── test_it023_restore.py        # 격리 복원·재생 차단 전용
└── ui/                              # UI-001~020 (Playwright 후보)

docs/ops/                            # 운영 산출물 (docs/v1.0.0 수정 아님)
├── runbook-deploy.md                # 배포 절차 + 사고 대응 (17 §9 연계)
├── runbook-backup-restore.md        # 백업·복원·리허설 절차
├── support-matrix.md                # 지원표 (capability 기반)
├── terms-draft.md                   # 약관 초안
├── pricing-limits.md                # 요금·한도·비용 상한
├── oncall-roster.md                 # 운영 당번·에스컬레이션
└── retention-policy.md              # 보존·삭제·외부 모델 전송 정책

pilot/                               # repo 루트 신규 디렉터리
├── pilot-plan.md                    # 파일럿 범위·참여자·측정 항목
└── pilot-results.md                 # 승인 시간·원복·이해도 측정 기록
```

**Structure Decision**: 코드 변경은 repo 루트 `deploy/`(compose·Dockerfile)·`scripts/`(백업/복원/검수 스크립트)·`src/agentcenter/ops/`(복원·epoch·health 보조 로직)에 국한하고, 정책 산출물은 `docs/ops/`·`pilot/`에 둔다. `/health/live`·`/health/ready` 엔드포인트와 `audit_logs` 기록 경로는 foundation에 이미 구현되어 있어(`FOUNDATION_NOTES.md` §7·§9) 확장·재사용한다. `docs/v1.0.0/` 설계 문서는 수정하지 않는다(변경 필요 시 별도 버전 관리). workmateboard 저장소의 백업/복원·audit chain·migration 인프라를 설계 참조로 이식하되, 저장소 계층은 기존 이중 방언 Store(`schema_sqlite.py`+`schema_pg.py`+`pg_dialect.py`) 패턴을 그대로 따른다.

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

해당 없음.

---

### Data Model 포인터 (07_DB_설계서 §10, 15 §3)

| 개념 | 저장 위치 | 비고 |
|---|---|---|
| 업무 원장(DB) | PostgreSQL | organizations~audit_logs 전체, 일관 백업 대상 |
| artifact | 접근 제한 볼륨 | 원본·복원 백업·manifest, `artifact_refs` 해시 대조 |
| manifest | 백업 산출물 | 백업 ID·schema revision·크기·해시, 비밀·개인 경로 제외 |
| 삭제표식 | 별도 내구 저장소 | 백업보다 최신 관리, 복원 시 재적용 |
| recovery_epoch | 외부 제어 저장소(`RECOVERY_EPOCH_FILE`) | DB 백업과 독립, 복원 시 새 epoch 발급 |
| 키 참조 | 별도 비밀 저장소 | 키 ID·버전·저장소 참조만 DB/manifest에, 실제 키 분리 |

### API·스크립트 계약 포인터

| 대상 | 계약 |
|---|---|
| compose 서비스 | api/worker/postgres/migration/proxy — 16 §3 표 |
| 환경변수 | 16 §4 표 전체, `_FILE` 비밀 주입 |
| health | `/health/live`, `/health/ready` — `/api/v1` 외부, 최소 정보 |
| 백업 절차 | 15 §4 9단계, 백업 집합 15 §3 표 |
| 복원 절차 | 15 §6 9단계, 재생 방지 15 §7 |
| IT-023 | 10 §2 IT-023 전제·절차·기대결과·실행 제한 |
| 검수 양식 | 12 §8 결과·증거 필드 |

### 검수 매핑

- 통합: IT-001~021(모형), IT-022(실제 플랫폼 옵트인), **IT-023(격리 복원·재생 차단, P0)**
- 단위: UT-001~032 전체 재실행
- UI: UI-001~020 전체 재실행
- 파일럿: M6.4 측정 항목(승인 시간·원복·미확인 이해도)
- 정책: 03 §6 미정 항목 6종
