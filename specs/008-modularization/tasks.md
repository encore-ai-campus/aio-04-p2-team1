# Tasks: 모듈화 리팩터링

## Phase 0 — 선행 수정
- [x] 0A. 멱등키 claim 누수 전수 수정 (77개소 guard.release) — `0fb161b`

## Phase 1 — 횡단 관심사 + 프론트엔드 구조 (병렬)
- [x] 1A. 페이지네이션 헬퍼 통합 — `api/pagination.py`에 parse_limit/parse_cursor/query_param, 라우터 복사본 제거 — `51bd91c`
- [x] 1B. 멱등키 자동 release — `idempotency_release_middleware`(request.state 레지스트리 + finally 해제) — `51bd91c`
- [x] 1C. web/src `features/<name>/{api.ts,model.ts,<Name>Page.tsx}` 10개 모듈 — `eee060c`

## Phase 2 — 백엔드 대형 파일 분할 (병렬, 파일 단위)
- [x] 2A. services/operations.py(1261) → operations/{state_machine,plan,scan_policy,targets,lifecycle,common} — `1805602`
- [x] 2B. services/recovery.py(1075) → recovery/{prepare,verify,targets,execute,common} — `1805602`
- [x] 2C. store/catalog_domain.py(1198) → catalog_domain/{sources,assets,inventory,analysis,operations,_common} + services/catalog.py(905) → catalog/{policy,enqueue,importer,recommend,handler,common,errors} — `1805602`
- [x] 2D. api/routers/observability.py(1090) → observability/{agents,runs,sessions,events,usage,manual_agents,_common} — `c899642`
- [x] 2E. api/routers/operations.py(892) → operations/{operations,actions,common} — `c899642`

## Phase 4 — v2 정적 대시보드 모듈화
- [x] 4A. `v2/app.js`(291줄) → `js/{app,api,constants,format,render}.js` ES module 분리, DOM 출력·401/부분실패·15초 폴링 동작 동일 검증 — v1.0.4에서 React SPA로 흡수·제거(`/v2`→`/app/#infra` 307)
- [x] 4B. `ac-daemon/lib.rs`(935줄) → `lib.rs`+`ticks.rs`+`batch.rs`+`health.rs`+`skills.rs` 분리, workspace 테스트·clippy·fmt·실수집기 로그 검증
- [x] 4C-a. `services/usage_hud/service.py`(2151줄) → validation/ingest/providers/queries/views/tokens/prefs/snapshots/formatting + 42줄 facade, pytest 1366·ruff 통과
- [x] 4C-b. `web/src/styles.css`(817줄) → `styles/*.css` 7개 partial + @import entrypoint, 빌드 CSS 42,071바이트 동일
- [x] 4D. `.dockerignore`에 로컬 전용 표면 추가, 미추적 `dist/`·`.playwright-mcp/` 제거
- [x] 4E-a. `store/observability.py`(1105줄, 단일 mixin) → observability/{runs,sessions,events,agents,usage,_common}/__init__ 패키지, pytest 1366 통과
- [x] 4E-b. `features/skills/SkillManager.tsx`(758줄) → page 343 + components/ 5파일, 323 테스트·빌드 통과
- [x] 4E-c. `ac-sources/devin.rs`(914줄) → devin/{steps,sqlite,titles}.rs, 79 테스트·clippy·fmt 통과

## Phase 3 — 경계 강제 + 마무리
- [x] 3A. import-linter(또는 아키텍처 테스트)로 계층 방향 강제
- [x] 3B. features/*/model.ts 순수 로직 단위 테스트 추가 (TDD)
- [x] 3C. 최종 전체 검증 + 배포
