# agentcenter v1.0.5 개발 문서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 기준 폴더 | `docs/v1.0.5/` |
| 제품 | Skill Manager & Agent 관제센터 |
| 상태 | AS-BUILT 구현 문서. 코드 구현과 미검증 실환경 항목을 분리 기록 |

## 1. 목적과 읽는 순서

이 문서 세트는 v1.0.3 구현을 이후 변경까지 반영해 현재 저장소 코드에 맞춰 갱신한 개발 기준이다.
v1.0.4의 주요 변경은 기능 추가보다 **구조 분할·배포 도구·화면 정밀화**다:
`store/observability.py` → `store/observability/` 패키지(runs/sessions/events/agents/usage/
`_common` mixin을 `__init__`에서 조립), `services/usage_hud/service.py` → facade +
validation/ingest/providers/queries/views/tokens/prefs/snapshots/formatting 모듈,
Rust `ac-daemon` lib.rs → lib/ticks/batch/health/skills, `ac-sources` devin.rs →
devin 루트 + `devin/{steps,sqlite,titles}.rs`, `web/src/styles.css` → `styles/*.css`
`@import` 엔트리, `SkillManager.tsx` → 페이지 + `components/{EnabledSwitch,SourceSelect,
SkillDetail,InstallDialog,UploadDialog}.tsx`.

배포 쪽은 **수집기 원클릭 설치 엔드포인트 `POST /api/v1/collector/installer`**
(조직 멤버 viewer+, install key를 넣지 않는 device-code enrollment 스크립트, 성공 후에도 자기 삭제 없음)과
**디바이스 코드 등록 `/collector/device/*`**(브라우저 승인 경로)가 반영됐다.
현재 설치 스크립트의 고정 collector 릴리스는 **collector-v0.2.3**(macOS universal/Windows x86_64/Linux x86_64·aarch64,
서버 코드에 SHA-256 핀)이며 `AGENTCENTER_COLLECTOR_RELEASE`로 태그만 바꿔도 핀 해시가 없으면 422로 거부된다.
macOS launchd 재설치 경로 수정(legacy disabled 해제 → bootstrap 재시도 → running 확인, 실패 시 이전 plist 복원)도 유지된다.
화면은 대시보드 지표 패널 높이 186px·차트 박스 145px, 모델 범례 한 줄 ellipsis+title,
3D 그래프 라벨 충돌 시 클램프/숨김, 측정 크기 기반 툴팁 클램프가 적용됐다.

구현 근거는 `src/agentcenter/`, `v2/collector/`,
`web/`, `deploy/`, `scripts/`, `tests/`와 `specs/001`~`015`의 spec·plan·tasks다.

권장 순서는 기본기획서 → 시스템 상세설계서 → 개발 로드맵 → 기능별 상세설계서 → 상세기획서다.
코드가 있는 기능은 `구현완료`, 외부 서비스·OS·클라이언트에서 재현하지 않은 조합은 `미검증`으로 쓴다.

## 2. 문서 목록

| 번호 | 문서 | 내용 |
|---|---|---|
| 01 | [기본기획서](01_기본기획서_v1.0.5.md) | 제품 범위, 사용자, 구현 기능, 플랫폼 지원 수준 |
| 02 | [시스템 상세설계서](02_시스템상세설계서_v1.0.5.md) | AS-BUILT 구조, 상태 흐름, 저장소, 배포 |
| 03 | [개발 로드맵](03_개발로드맵_v1.0.5.md) | 완료 마일스톤과 남은 검증·운영 과제 |
| 04 | [기능별 상세설계서](04_기능별상세설계서_v1.0.5.md) | 요구 ID별 API·서비스·검증 상태 |
| 05 | [상세기획서](05_상세기획서_v1.0.5.md) | 실제 사용자 여정, 지원 정책, 완료 기준 |
| 06 | [API 설계서](06_API_설계서_v1.0.5.md) | 엔드포인트·계약·오류 코드(수집기 원클릭 installer 포함) |
| 07 | [DB 설계서](07_DB_설계서_v1.0.5.md) | 스키마·마이그레이션·저장소 계약 |
| 08 | [단위 test cases](08_단위_test_cases_v1.0.5.md) | UT-001~032 + 수집기·계층경계 영역, AS-BUILT 증거 |
| 09 | [단위 test procedure](09_단위_test_procedure_v1.0.5.md) | pytest 실행 절차·케이스별 판정 기준 |
| 10 | [통합 test cases](10_통합_test_cases_v1.0.5.md) | IT-001~023 AS-BUILT 증거·미실행/blocked 표기 |
| 11 | [통합 test procedure](11_통합_test_procedure_v1.0.5.md) | 통합·계약·아키텍처 테스트 실행 절차 |
| 12 | [테스트 가이드](12_test_guide_v1.0.5.md) | 전체 검증층 구조·명령·모형/실측 분리 |
| 13 | [UI 자동화 test cases](13_UI_자동화_test_cases_v1.0.5.md) | UI-001~020 — 브라우저 자동화 미구축 명시 |
| 14 | [UI 자동화 test procedure](14_UI_자동화_test_procedure_v1.0.5.md) | e2e 도입 전제·미수행 절차 설계 |
| 15 | [PostgreSQL 백업·복구 가이드](15_PostgreSQL_백업_복구_가이드_v1.0.5.md) | 백업 집합·격리 복원·epoch·삭제표식 |
| 16 | [배포·설치 가이드](16_배포_설치_가이드_v1.0.5.md) | Coolify 단일 컨테이너 + compose self-hosted + collector 릴리스·원클릭 설치 |
| 17 | [운영·보안 가이드](17_운영_보안_가이드_v1.0.5.md) | 신뢰 경계 통제·역할·멱등·설치 키 수명·관측 상한·사고 대응 |
| 18 | [화면설계서](18_화면설계서_v1.0.5.md) | 9개 뷰·헤더 i18n·페이지별 데이터 계약·대시보드 지표 패널 규격 |
| 19 | [플랫폼 연동 가이드](19_플랫폼_연동_가이드_v1.0.5.md) | 플랫폼별 수집기·enrollment·capability·검증 절차 |
| 20 | [로컬 수집기 데모 기능 구현](20_로컬수집기_demo_기능구현.md) | Windows 데모 이력과 Codex·Claude CLI/데스크톱 실측·구현·남은 검증 |
| 21 | [데모 검증 관리표](21_demo_verified_test.md) | CV(코드 점검), DOC(문서 정합성), PT(자동 검사) 항목과 검증 이력 |
| 22 | [데모 TODO 리스트](22_demo_TODO_list.md) | 날짜별 할 일과 담당 모델 지정 |

v1.0.0의 동명 문서는 설계 참고자료이며 v1.0.5의 구현 상태를 증명하지 않는다.
API와 DB의 최종 사실은 현재 코드와 스키마가 우선한다.

## 3. 기준 계약과 우선순위

1. 실행 계약은 FastAPI 라우터와 서비스·스토어 구현을 기준으로 한다.
2. 요구 의도와 추적 ID는 `specs/001`~`015`를 기준으로 한다.
3. tasks 체크박스가 코드와 다르면 둘을 함께 기록한다.
4. 실제 플랫폼 지원은 실측 증거가 있을 때만 검증 완료로 승격한다.
5. 변경 API는 조직 scope, 역할(viewer < approver < operator), CSRF 또는 Bearer 인증과 `Idempotency-Key` 계약을 따른다.

`specs/004-conflict-merge/tasks.md`는 40개 항목이 미체크지만,
충돌 검사·병합 제안·적용 코드와 테스트가 저장소에 존재한다.
따라서 기능은 구현완료, 작업표 정합성은 미완료로 구분한다.

## 4. 구현 추적

| 영역 | 구현 근거 | v1.0.5 상태 |
|---|---|---|
| 플랫폼 기반 | `api/app.py`, auth, store, queue, artifacts | 구현완료 |
| 자산 관리 | assets, inventory, analyses, scans 서비스·라우터 | 구현완료 |
| 변경 작업 | operations, approvals, commands, write grants | 구현완료 |
| 충돌·병합 | conflicts 라우터와 conflict/merge 서비스 | 구현완료, tasks 미정리 |
| 관측 | agents/runs/events/sessions/usage/SSE/ingest 라우터 | 구현완료 |
| 로컬 수집기 (Rust) | `v2/collector/` Cargo 워크스페이스 — `agentcenter-collector` 바이너리, ac-{config,core,net,platform,rules,sources,state,skills,daemon} 크레이트 | 구현완료 — macOS 실환경 검증, Linux·Windows 실기 E2E 미검증, 쓰기 capability와 무관 |
| v2 대시보드 | v1.0.4에서 React SPA로 흡수·제거 — `/v2`는 `/app/#infra`로 307 | 제거 완료 |
| 설치·등록 | `install_keys` 테이블 + `/api/v1/install-keys` + enroll 폴백, `/api/v1/collector/installer` device-code 스크립트, `/collector/device/*` 승인 | 구현완료(프로덕션 키 발급·claim 실측) |
| 파일럿 운영 | ops, deploy, scripts, runbook | 구현완료, 실환경 일부 미검증 |
| Skill Radar | radar 수집·분석 API + `features/radar/` + worker 일일 자동 큐잉(06:00 KST) | 구현완료 |
| 웹 UI | `web/` 9개 뷰 + vitest 591건(63 파일) | 구현완료(브라우저 e2e 미구축) |
| 외부 플랫폼 쓰기 | `adapters/windows_skill.py`·`mcp_plugin.py`·`capability.py` | 계약 구현, verified_auto 0건(deny-by-default) |

## 5. 공통 불변 조건

- 조직 간 데이터는 404 방식으로 격리하고 역할은 viewer < approver < operator 순서다.
- 상태 변경 요청은 해당 라우터 계약에 따라 `Idempotency-Key`를 요구한다.
  핸들러 오류 종료 시 pending claim은 `idempotency_release_middleware`가 자동 해제한다.
- 승인에는 목적·계획 해시·만료를 결합하고 실행 직전에 다시 검증한다.
- 커넥터 쓰기는 lease·fencing token·recovery epoch·단기 write grant를 검증한다.
- ingest payload의 조직·머신·커넥터 클레임은 credential 바인딩과 다르면 403으로 거부한다.
- 원문 자산과 병합 후보의 계보를 보존하며 부분 실패를 성공으로 축약하지 않는다.
- 토큰·세션·API 키·개인정보 원문을 로그와 감사 상세에 남기지 않는다 —
  감사 `redacted_details`는 기록 시점에 `sanitize_details`로 마스킹되고,
  수집기 payload는 `_redact_secrets`가 발행 전에 마스킹한다.
- 관측의 configured·observed·manual·inferred를 구분하고 heartbeat를 실행 상태로 해석하지 않는다.

## 6. 검증 현황

2026-12-14 clean worktree 실측: pytest(unit+integration) **3418 passed**, 0 failed, 10 skipped,
`ruff check src tests` clean. `mypy src`는 **33 errors / 14 files**로 아직 clean하지 않다.
웹: `cd web && npm test` → vitest **591 passed**(63 파일), `npm run build`의 `tsc`·`vite build` clean.
Rust 워크스페이스는 clean checkout에서 `.gitignore` 규칙(`*credential*`, `*.pem`) 때문에
`ac-platform/src/credential.rs`와 `ac-skills/tests/fixtures/edge-cases/keys.pem`이 빠져
`cargo test --workspace`를 끝까지 검증할 수 없다 — 따라서 과거의 누적 테스트 수를 현재 수치로 쓰지 않는다.

미검증 항목은 실제 Claude·ChatGPT·Gemini·Devin 조합의 쓰기 capability,
수집기 실 머신 필드 대조, **Windows 실기 수집 E2E**, 모바일 OS,
브라우저 UI 자동화 전체 케이스, PostgreSQL 운영 복구 재연,
장기 파일럿 지표다.

## 7. 배포 현실과 갱신 규칙

현행은 Coolify의 **단일 컨테이너** 배포다 — 루트 `Dockerfile`이 web
정적 자산 빌드와 Python 런타임을 만들고(v2 정적 UI는 제거되어 COPY하지 않으며
`v2/collector`는 `.dockerignore`로 제외) bash supervisor가 `workers.daemon`+uvicorn을
함께 띄운다(`wait -n`, SIGTERM 양방향 전파). Traefik이 프록시·TLS를 담당하고
**GitHub webhook → Coolify 자동배포**가 동작한다(push → webhook 200 →
이미지 빌드·컨테이너 교체 실측). 프로덕션 공개 경로는 Tailscale Funnel
`https://agentcenter.tail9fdb3c.ts.net`(스트립 prefix `/agentcenter`
라우트와 루트 라우트 병행)다. SQLite(`/data`)가 기본 저장소이며
PostgreSQL 전환은 `AGENTCENTER_DATABASE_URL`로 가능하다.
self-hosted는 `deploy/compose.yml`(api/worker/postgres/migration/ops/proxy 분리)과
`scripts/deploy.sh`를 사용한다(16 문서).

요구나 구현이 바뀌면 관련 spec·plan·tasks와 이 문서를 함께 갱신한다.
미실행·blocked·미검증을 통과로 합산하지 않으며 증거 없는 플랫폼 지원을 선언하지 않는다.
