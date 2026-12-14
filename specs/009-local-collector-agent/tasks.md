# Tasks: 로컬 PC 수집기 에이전트

**Input**: Design documents from `/specs/009-local-collector-agent/`

**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/

**Tests**: 포함 — 프로젝트 관례상 모든 신규 동작에 단위 테스트 필수(기존 spec 001~008과 동일 기준)

**Organization**: 사용자 스토리별 독립 구현·검증 가능하도록 그룹화

## Format: `[ID] [P?] [Story] Description`

- **[P]**: 병렬 실행 가능(서로 다른 파일, 미완료 의존 없음)
- **[Story]**: US1~US4 (spec.md 우선순위)
- 정확한 파일 경로 명시

---

## Phase 1: Setup

- [ ] T001 spec 산출물(spec/plan/research/data-model/contracts/quickstart/tasks) 커밋 — `specs/009-local-collector-agent/`

---

## Phase 2: Foundational (Blocking Prerequisites)

**⚠️ CRITICAL**: 모든 유저 스토리 착수 전 완료 필수 — 스키마·공용 실행기 수정

- [ ] T002 `collector_configs` 테이블 스키마 추가 — `src/agentcenter/store/schema_pg.py`, `src/agentcenter/store/schema_sqlite.py` (컬럼: organization_id PK, config_json, version, updated_by, updated_at — data-model.md `collector_configs` 준수)
- [ ] T003 `connector_enrollments.machine_id` NULL 허용 마이그레이션 — `src/agentcenter/store/migrations.py` + `src/agentcenter/store/schema_pg.py`/`schema_sqlite.py` (기존 스키마도 nullable로 정합)
- [ ] T004 `connectors` 상태 컬럼 3종 추가 — `agent_version TEXT`, `collector_status TEXT`, `collector_status_at TEXT` — `src/agentcenter/store/schema_pg.py`, `schema_sqlite.py`, `migrations.py` (`_ensure_columns` 패턴, data-model.md `connectors` 필드)
- [ ] T005 [P] 스토어 믹스인 신규 — `src/agentcenter/store/collector_config.py`(get/upsert config, version 단조증가) + `src/agentcenter/store/connector_status.py`(update_connector_status, get_latest_for_machine) — db.py 믹스인 등록 포함
- [ ] T006 `CollectorEngine.run()` 스레드 안전화 — `connector/collector_common.py`: `signal.signal`을 `threading.main_thread()`에서만 등록, `run(stop_event: threading.Event|None=None)` 선택 파라미터 추가(미지정 시 기존 동작 — 전용 수집기 회귀 없음), `maybe_heartbeat` 스킵 없이 stop_event 체크
- [ ] T007 [P] 스키마 마이그레이션 테스트 — `tests/unit/test_schema_migrations.py`에 신규 컬럼/테이블 존재·기존 DB 업그레이드 경로 검증 추가

**Checkpoint**: 스키마+엔진 기반 완료 — US1~US4 병렬 착수 가능

---

## Phase 3: User Story 1 — 원클릭 설치·자동 등록 (P1) 🎯 MVP

**Goal**: 관리자가 설치 스크립트를 전달 → 개인PC 1회 실행 → device user code 승인 → enroll+머신 자동 생성+데몬 기동. 수동 무인 배포는 미바인딩 토큰 경로를 유지한다.

**Independent Test**: 설치 스크립트 실행 → 출력된 user code 승인 → 머신 목록에 PC 표시 + credential 발급 확인

- [x] T008 [US1] `issue_enrollment` machine_id optional 지원 — `src/agentcenter/services/connectors.py` (machine_id=None 허용, 바인딩 검증은 제공 시에만)
- [x] T009 [US1] enroll 라우터 machine 자동 생성 — `src/agentcenter/api/routers/enrollments.py`: 미바인딩 토큰 + `machine{name,os}` 필수 검증(1~128자/≤64자, 제어문자 제거), `enroll_with_token`에 머신 생성 경로 추가 — `src/agentcenter/services/connectors.py` (name 충돌 시 `<name>-<random6>` 접미, org는 토큰 org_id만 사용)
- [x] T010 [US1] enrollments POST machine_id optional화 — `src/agentcenter/api/routers/enrollments.py` (machine_id 생략 시 미바인딩 토큰, 응답 machine_id=null 허용)
- [x] T011 [P] [US1] enroll/config/status 단위 테스트 — `tests/unit/test_enrollments.py`에 미바인딩 발급·자동 머신 생성·machine 필드 누락 422·바인딩 토큰 회귀 케이스 추가
- [x] T012 [US1] `scripts/install-collector.sh` 신규 — POSIX sh: `--server URL --token TOKEN`, `~/.agentcenter/` 배치, git clone 또는 tarball, `collector.env`(600), `POST /connectors/enroll {token, machine:{name:$(hostname),os:$(uname)}}` → credential 저장, launchd plist(systemd는 후속 표시) 생성·bootstrap, `--status`/`--uninstall` 옵션
- [x] T013 [P] [US1] install 스크립트 셸 문법 검증 — `bash -n scripts/install-collector.sh` + enroll 호출부 mock 테스트(서버 URL/토큰 인자, credential 파일 권한 600 확인은 수동 검증 항목으로 quickstart에 기록)

**Checkpoint**: US1 독립 검증 가능 — 등록 자동화 MVP

---

## Phase 4: User Story 2 — 서버 주도 수집기 설정 (P1)

**Goal**: org config 문서 + 수집기 주기 조회·검증·hot-reload·fail-safe

**Independent Test**: PUT config(sources.claude=false) → 수집기 다음 주기에 claude 중단 / 서버 불능 시 마지막 config로 지속

- [ ] T014 [US2] config 서비스 검증·정규화 — `src/agentcenter/services/collector_config.py` 신규: 스키마 검증(알 수 없는 키 무시, poll/heartbeat 10~3600 클램프, sources 5종 bool), 기본 config 생성, version 단조증가, 감사 `collector_config_updated`
- [ ] T015 [US2] config 라우터 — `src/agentcenter/api/routers/collector_config.py` 신규: `GET /api/v1/collector-config`(viewer+), `PUT`(operator+, Idempotency-Key), `GET /api/v1/connectors/self/config`(connector credential, rate limit 적용) — app.py 라우터 등록
- [ ] T016 [P] [US2] config API 테스트 — `tests/unit/test_collector_config.py` 신규: GET 기본값, PUT 정규화·version 증가·감사, self GET 인증/스코프, 잘못된 범위 클램프
- [ ] T017 [US2] `connector/pc_config.py` 신규 — config 클라이언트: GET self/config 폴링(`AGENTCENTER_PC_CONFIG_SECONDS` 기본 300), 로컬 스키마 재검증(필드별 기본값 대체), `state/pc-config.json` 영속화, version 변경 감지, `AGENTCENTER_CONFIG_DISABLED=1` 비활성, env override(`AGENTCENTER_BASE_URL`/`CONNECTOR_TOKEN` 외 행동 설정은 서버 우선·env는 bootstrap만)
- [ ] T018 [US2] `connector/pc_collector.py` 신규 — 통합 데몬 골격: env 로드→인스턴스 락→`CollectorHTTP`→`PcConfigClient`→소스 스레드 매니저(아래 US4에서 엔진 추가, US2는 local_agent 1개로 동작 확인)→skill_actions runner 스레드→status reporter 훅(US3 연결점)→`--status` CLI
- [ ] T019 [P] [US2] pc_config/pc_collector 단위 테스트 — `tests/unit/test_pc_config.py`, `tests/unit/test_pc_collector.py` 신규: 검증 실패 폴백, 마지막 정상본 영속, version 변경 시 콜백, disabled env, 스레드 시작/정지
- [ ] T020 [US2] config 변경 hot-reload 통합 — `connector/pc_collector.py`: config sources/poll_seconds 변경 시 해당 엔진 스레드 stop_event 신호 + 새 주기로 재기동, skill_actions.enabled 반영

**Checkpoint**: US2 독립 검증 — 서버 제어 설정 채널

---

## Phase 5: User Story 3 — 머신 상태 대시보드 (P2)

**Goal**: 수집기 상태 스냅샷 보고 → 머신 상세 API/UI 표시

**Independent Test**: status POST 후 `GET /machines/{id}`에 collector_status+staleness, 웹 상세 패널 표시

- [ ] T021 [US3] status 서비스·스토어 연결 — `src/agentcenter/store/connector_status.py`(T005)에 `update_connector_status(connector_id, agent_version, status_json)` + `get_latest_for_machine(org_id, machine_id)` 구현, staleness 계산(fresh<10m/stale<1h/none)
- [ ] T022 [US3] status 라우터 — `src/agentcenter/api/routers/collector_status.py` 신규: `POST /api/v1/connectors/self/status` — 본문 ≤64KB, sources 5종 화이트리스트, state enum 정규화, sessions int|null 유지, 문자열 ≤256 클램프, reported_at 서버 수신 시각, `_rate_limit_ingest` 적용 — app.py 등록
- [ ] T023 [P] [US3] status API 테스트 — `tests/unit/test_collector_status.py` 신규: 정상 보고 저장, 알 수 없는 소스 버림, state 정규화, sessions null 유지, 크기 상한, 인증 실패
- [ ] T024 [US3] machines 상세 응답 확장 — `src/agentcenter/api/routers/machines.py`: `GET /machines/{id}`에 `collector_status`+`staleness` 추가(복수 connector 시 최신 collector_status_at), `GET /machines` 목록에도 `collector_status_at`+`staleness` 요약 포함
- [ ] T025 [US3] 수집기 status reporter — `connector/pc_collector.py`: 60초 주기(`AGENTCENTER_PC_STATUS_SECONDS`)로 소스별 state/sessions/last_error + skill_actions 큐 상태 수집 → POST self/status, 실패 시 다음 주기 재시도
- [ ] T026 [P] [US3] machines API 테스트 — `tests/unit/test_machines.py`에 collector_status 포함·staleness 경계·connector 없는 머신 null 케이스 추가
- [ ] T027 [US3] 웹 머신 상세 상태 패널 — `web/src/features/` 머신 상세 컴포넌트에 collector_status 표시(버전·reported_at·소스별 state 배지·skill_actions 큐·staleness), i18n ko/en 키 추가(`infra.*` 네임스페이스), `web/src/api/` 타입 확장
- [ ] T028 [P] [US3] vitest — 머신 상세 status 패널 렌더링·staleness 뱃지·null 처리 테스트 추가

**Checkpoint**: US3 독립 검증 — 관제센터에서 수집기 건강 확인

---

## Phase 6: User Story 4 — 점진적 수집 소스 통합 (P2)

**Goal**: pc_collector가 5개 엔진을 내장 — 전용 수집기와 동일 이벤트 계약, 공존 멱등

**Independent Test**: claude/codex 세션 이벤트가 기존과 동일 session_key/event_id로 발행, 공존 시 duplicate 흡수

- [ ] T029 [US4] 소스 레지스트리 — `connector/pc_collector.py`: `SOURCE_REGISTRY` 매핑(tool→{engine_cls, data_dir 기본값, state_dir, env prefix}) — claude_code/codex/gemini/devin/local_agent 5종, 각 엔진은 `state/pc-collector/<tool>.json` 분리 state_path로 인스턴스화
- [ ] T030 [US4] 소스 스레드 매니저 — `connector/pc_collector.py`: config.sources 기반 enable/disable, 스레드별 `engine.run(stop_event)`, 크래시 시 지수 백오프 재기동(최대 5회 후 error 상태 보고), `last_error` 수집해 status reporter에 전달
- [ ] T031 [P] [US4] 엔진 내장 테스트 — `tests/unit/test_pc_collector.py`에 5종 레지스트리·스레드 시작/정지·비활성 소스 미기동·state_path 분리 검증 추가
- [ ] T032 [US4] skill_actions 통합 — `connector/pc_collector.py`: LocalAgentCollector 엔진이 포함하는 SkillActionRunner 폴링을 config.skill_actions.enabled와 연동(비활성 시 폴링 스레드 정지, 큐는 서버 유지), 전용 local_agent_collector와의 공존 시 이중 폴링 방지(같은 connector credential이면 서버 claim CAS가 조정 — 문서화)
- [ ] T033 [US4] `--status` 통합 CLI — `connector/pc_collector.py --status`: env 없이 동작, 등록 여부·config version·소스별 state·마지막 cycle 시각·skill 큐 요약 출력(토큰 비노출)
- [ ] T034 [P] [US4] 전용 수집기 회귀 확인 — `uv run pytest tests/unit -k "collector"` 전체 통과 + `python connector/claude_code_collector.py` 등 4종 `--help`/기동 스모크(CollectorEngine.run() 시그니처 변경 회귀 없음)
- [ ] T035 [US4] 마이그레이션 가이드 — `docs/` 또는 spec quickstart에 "전용 5종 → pc_collector 전환" 절차(launchd plist 교체, state 공유 여부 결정 — research R2: 기본 분리, `AGENTCENTER_PC_STATE_DIR`로 전용 state 재사용 옵션은 선택)

**Checkpoint**: US4 독립 검증 — 단일 수집기 전 소스 커버

---

## Phase 7: Polish & Cross-Cutting

- [ ] T036 docs v1.0.2 반영 — `docs/v1.0.2/` API 설계서(06)에 config/status/self-enroll 계약 추가, 배포 가이드(16)에 install-collector.sh 절차 추가, 기능 설계서에 pc_collector 구조 반영
- [ ] T037 [P] i18n 키 정리 — web 신규 문자열 ko/en 패리티 확인(i18n.test 통과)
- [ ] T038 전체 검증 — `uv run pytest`(backend), `uv run ruff check`, `uv run mypy`, `cd web && npx tsc --noEmit && npx vitest run` 전부 통과
- [ ] T039 적대적 리뷰 — codex/agy로 diff 리뷰, Critical/High 수정 후 재검증
- [ ] T040 커밋·푸시 — develop, 리뷰 결과 보고 포함

---

## Dependencies

```
Phase 2 (Foundational) ──┬──> Phase 3 US1 (독립)
                          ├──> Phase 4 US2 (독립)
                          ├──> Phase 5 US3 (US2의 status reporter 훅 필요)
                          └──> Phase 6 US4 (US2의 pc_collector 골격 필요)
```

- US1은 US2~US4와 완전 독립 — MVP로 US1만 먼저 배포 가능
- US3는 T018(pc_collector 골격)의 status reporter 훅에 의존 — US2 완료 후 진행 권장
- US4는 T018~T020 골격 위에 소스 레지스트리 확장 — US2 완료 후 진행
- US2와 US3는 status POST 엔드포인트만 공유 — 병렬 가능하나 reporter 연결은 US3에서

## Parallel Opportunities

- **Phase 2**: T005(store 믹스인 2개), T006(엔진 수정), T007(테스트) 병렬
- **Phase 3**: T008~T010(서버 enroll)은 순차, T011(테스트)·T012~T013(스크립트)는 서버 작업과 병렬
- **Phase 4**: T014~T015(서버)와 T017~T018(커넥터) 병렬 — 계약은 contracts/로 고정
- **Phase 5**: T021~T023(서버)와 T025(커넥터 reporter)·T027~T028(웹) 3-way 병렬
- **Phase 6**: T029~T031(레지스트리/스레드)과 T033(--status)는 같은 파일이라 순차, T034~T035는 병렬

## Implementation Strategy

**MVP**: Phase 2 + US1 — "토큰 발급→설치→자동 등록"만으로 개인PC 수집기 배포 가능(기존 local_agent_collector 단일 소스로 시작)

**Incremental**:
1. US1 완료 → install 스크립트로 실제 개인PC 1대 등록 검증
2. US2 완료 → config 채널로 소스 on/off 원격 제어
3. US3 완료 → 관제센터 머신 상세에 수집기 건강 표시
4. US4 완료 → 5개 전용 수집기를 pc_collector로 점진 전환(도구별 순차 마이그레이션 가능 — sources.<tool> 플래그로 제어)

## Format Validation

- 모든 태스크 `- [ ] T### [P?] [US?] 설명 + 파일경로` 형식 준수
- 유저 스토리 태스크에 [US1]~[US4] 라벨, Setup/Foundational/Polish는 라벨 없음
- 데이터 모델 제약 필드 인용: T002(configs 컬럼), T003(machine_id nullable), T004(connectors 3컬럼), T014(config 스키마), T022(status 스키마) — data-model.md `Entity.field` 대응
