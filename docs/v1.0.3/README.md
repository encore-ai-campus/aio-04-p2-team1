# agentcenter v1.0.3 개발 문서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.3 |
| 기준일 | 2026-12-06 |
| 기준 폴더 | `docs/v1.0.3/` |
| 제품 | Skill Manager & Agent 관제센터 |
| 상태 | AS-BUILT 구현 문서. 코드 구현과 미검증 실환경 항목을 분리 기록 |

## 1. 목적과 읽는 순서

이 문서 세트는 v1.0.2 구현을 현재 저장소의 실제 코드에 맞춰 갱신한 개발 기준이다.
v1.0.3의 주요 변경: **Rust 수집기 `v2/collector/`**(localcenter에서 이전,
claude/codex/devin/gemini/opencode/goose/crush 7개 소스 + 호스트 프로세스
스캔 + host_metric 헬스 + 스킬 동기화·ops, macOS/Linux/Windows),
**v2 경량 대시보드**(`/v2` 정적 서빙, collector 디렉터리 제외),
**조직 단위 재사용 설치 키 `install_keys`**(무인 상용 배포용,
`acik_` 접두·원자적 claim·max_uses·폐기), enroll 엔드포인트 rate limit
(실패 시도만 카운트), 프로덕션 호스팅(Coolify + Tailscale Funnel
`agentcenter.tail9fdb3c.ts.net`, GitHub webhook 자동배포),
Python 수집기 대비 2차례 적대적 리뷰 기반 패리티 하드닝.

구현 근거는 `src/agentcenter/`, `connector/`, `v2/collector/`, `v2/*.html|js|css`,
`web/`, `deploy/`, `scripts/`, `tests/`와 `specs/001`~`011`의 spec·plan·tasks다.

권장 순서는 기본기획서 → 시스템 상세설계서 → 개발 로드맵 → 기능별 상세설계서 → 상세기획서다.
코드가 있는 기능은 `구현완료`, 외부 서비스·OS·클라이언트에서 재현하지 않은 조합은 `미검증`으로 쓴다.

## 2. 문서 목록

| 번호 | 문서 | 내용 |
|---|---|---|
| 01 | [기본기획서](01_기본기획서_v1.0.3.md) | 제품 범위, 사용자, 구현 기능, 플랫폼 지원 수준 |
| 02 | [시스템 상세설계서](02_시스템상세설계서_v1.0.3.md) | AS-BUILT 구조, 상태 흐름, 저장소, 배포 |
| 03 | [개발 로드맵](03_개발로드맵_v1.0.3.md) | 완료 마일스톤과 남은 검증·운영 과제 |
| 04 | [기능별 상세설계서](04_기능별상세설계서_v1.0.3.md) | 요구 ID별 API·서비스·검증 상태 |
| 05 | [상세기획서](05_상세기획서_v1.0.3.md) | 실제 사용자 여정, 지원 정책, 완료 기준 |
| 06 | [API 설계서](06_API_설계서_v1.0.3.md) | 엔드포인트·계약·오류 코드 |
| 07 | [DB 설계서](07_DB_설계서_v1.0.3.md) | 스키마·마이그레이션·저장소 계약 |
| 08 | [단위 test cases](08_단위_test_cases_v1.0.3.md) | UT-001~032 + 수집기·계층경계 영역, AS-BUILT 증거 |
| 09 | [단위 test procedure](09_단위_test_procedure_v1.0.3.md) | pytest 실행 절차·케이스별 판정 기준 |
| 10 | [통합 test cases](10_통합_test_cases_v1.0.3.md) | IT-001~023 AS-BUILT 증거·미실행/blocked 표기 |
| 11 | [통합 test procedure](11_통합_test_procedure_v1.0.3.md) | 통합·계약·아키텍처 테스트 실행 절차 |
| 12 | [테스트 가이드](12_test_guide_v1.0.3.md) | 전체 검증층 구조·명령·모형/실측 분리 |
| 13 | [UI 자동화 test cases](13_UI_자동화_test_cases_v1.0.3.md) | UI-001~020 — 브라우저 자동화 미구축 명시 |
| 14 | [UI 자동화 test procedure](14_UI_자동화_test_procedure_v1.0.3.md) | e2e 도입 전제·미수행 절차 설계 |
| 15 | [PostgreSQL 백업·복구 가이드](15_PostgreSQL_백업_복구_가이드_v1.0.3.md) | 백업 집합·격리 복원·epoch·삭제표식 |
| 16 | [배포·설치 가이드](16_배포_설치_가이드_v1.0.3.md) | Coolify 단일 컨테이너 + compose self-hosted |
| 17 | [운영·보안 가이드](17_운영_보안_가이드_v1.0.3.md) | 신뢰 경계 통제·역할·멱등·관측 상한·사고 대응 |
| 18 | [화면설계서](18_화면설계서_v1.0.3.md) | 11개 뷰·헤더 i18n·페이지별 데이터 계약 |
| 19 | [플랫폼 연동 가이드](19_플랫폼_연동_가이드_v1.0.3.md) | 수집기 5종·enrollment·capability·검증 절차 |

v1.0.0의 동명 문서는 설계 참고자료이며 v1.0.3의 구현 상태를 증명하지 않는다.
API와 DB의 최종 사실은 현재 코드와 스키마가 우선한다.

## 3. 기준 계약과 우선순위

1. 실행 계약은 FastAPI 라우터와 서비스·스토어 구현을 기준으로 한다.
2. 요구 의도와 추적 ID는 `specs/001`~`011`를 기준으로 한다.
3. tasks 체크박스가 코드와 다르면 둘을 함께 기록한다.
4. 실제 플랫폼 지원은 실측 증거가 있을 때만 검증 완료로 승격한다.
5. 변경 API는 조직 scope, 역할(viewer < approver < operator), CSRF 또는 Bearer 인증과 `Idempotency-Key` 계약을 따른다.

`specs/004-conflict-merge/tasks.md`는 40개 항목이 미체크지만,
충돌 검사·병합 제안·적용 코드와 테스트가 저장소에 존재한다.
따라서 기능은 구현완료, 작업표 정합성은 미완료로 구분한다.

## 4. 구현 추적

| 영역 | 구현 근거 | v1.0.3 상태 |
|---|---|---|
| 플랫폼 기반 | `api/app.py`, auth, store, queue, artifacts | 구현완료 |
| 자산 관리 | assets, inventory, analyses, scans 서비스·라우터 | 구현완료 |
| 변경 작업 | operations, approvals, commands, write grants | 구현완료 |
| 충돌·병합 | conflicts 라우터와 conflict/merge 서비스 | 구현완료, tasks 미정리 |
| 관측 | agents/runs/events/sessions/usage/SSE/ingest 라우터 | 구현완료 |
| 로컬 수집기 | `connector/{devin,claude_code,codex,gemini,local_agent}_collector.py` + `collector_common.py` + `adapters/` + 통합 수집기 `pc_collector.py`/`pc_config.py`(spec 009) | 구현완료(필드 대조 UNVERIFIED), 쓰기 capability와 무관 |
| Rust 수집기 (v2) | `v2/collector/` Cargo 워크스페이스 — `agentcenter-collector` 바이너리, ac-{config,core,net,platform,sources,state,skills,daemon} 크레이트 | 구현완료 — macOS 실환경 검증, Linux·Windows 실기 E2E 미검증 |
| v2 대시보드 | `v2/index.html`+`js/{app,api,constants,format,render}.js`+`styles.css` — 빌드 없는 정적 ES module 구조 | 구현완료(프로덕션 서빙 확인) |
| 설치 키 | `install_keys` 테이블 + `/api/v1/install-keys` + enroll 폴백 | 구현완료(프로덕션 키 발급·claim 실측) |
| 파일럿 운영 | ops, deploy, scripts, runbook | 구현완료, 실환경 일부 미검증 |
| Skill Radar | radar 수집·분석 API + `features/radar/` + worker 일일 자동 큐잉(06:00 KST) | 구현완료 |
| 웹 UI | `web/` 11개 뷰 + vitest model 269건 | 구현완료(브라우저 e2e 미구축) |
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

2026-12-06 실측: `uv run pytest tests -q` → **1382 passed**,
`ruff check` clean. Rust 수집기 `cargo test --workspace` → **115 passed**
(3 ignored live 테스트), `clippy -D warnings`·`fmt` clean,
`x86_64-pc-windows-gnu` 타겟 check/clippy/release 링크 검증.
웹: `cd web && npm test` → vitest 313 passed(20 files, 직전 측정), `tsc`·`vite build` clean.

미검증 항목은 실제 Claude·ChatGPT·Gemini·Devin 조합의 쓰기 capability,
수집기 실 머신 필드 대조, **Windows 실기 수집 E2E**, 모바일 OS,
브라우저 UI 자동화 전체 케이스, PostgreSQL 운영 복구 재연,
장기 파일럿 지표다.

## 7. 배포 현실과 갱신 규칙

현행은 Coolify의 **단일 컨테이너** 배포다 — 루트 `Dockerfile`이 web+v2
정적 자산 빌드와 Python 런타임을 만들고(`COPY v2 ./v2`, `v2/collector`는
`.dockerignore`로 제외) bash supervisor가 `workers.daemon`+uvicorn을 함께
띄운다(`wait -n`, SIGTERM 양방향 전파). Traefik이 프록시·TLS를 담당하고
**GitHub webhook → Coolify 자동배포**가 동작한다(push → webhook 200 →
이미지 빌드·컨테이너 교체 실측). 프로덕션 공개 경로는 Tailscale Funnel
`https://agentcenter.tail9fdb3c.ts.net`(스트립 prefix `/agentcenter`
라우트와 루트 라우트 병행)다. SQLite(`/data`)가 기본 저장소이며
PostgreSQL 전환은 `AGENTCENTER_DATABASE_URL`로 가능하다.
self-hosted는 `deploy/compose.yml`(api/worker/postgres/migration/ops/proxy 분리)과
`scripts/deploy.sh`를 사용한다(16 문서).

요구나 구현이 바뀌면 관련 spec·plan·tasks와 이 문서를 함께 갱신한다.
미실행·blocked·미검증을 통과로 합산하지 않으며 증거 없는 플랫폼 지원을 선언하지 않는다.
