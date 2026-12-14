# Phase 0 — Research: 로컬 PC 수집기 에이전트

## R1. 통합 수집기의 실행 모델 — 스레드 vs 단일 루프

- **Decision**: 소스별 `CollectorEngine` 인스턴스를 **데몬 스레드**로 각각 `run()` 실행. `pc_collector` 본체는 config 폴링·skill-actions 감독·시그널만 담당.
- **Rationale**: `CollectorEngine.run()`은 자체 loop(cycle→maybe_heartbeat→sleep poll_seconds)를 갖고 상태 파일·seq·롤백을 내부 관리한다. 소스별 poll/heartbeat 주기가 다를 수 있고 한 소스의 스캔 지연(I/O)이 다른 소스를 막지 않아야 한다. 스레드 격리가 가장 단순하고 기존 엔진을 무수정에 가깝게 재사용한다.
- **필요한 수정**: `CollectorEngine.run()`이 `signal.signal()`을 호출 — 비-메인 스레드에서 `ValueError`. `run()`의 시그널 등록을 `threading.current_thread() is threading.main_thread()`일 때만 수행하도록 collector_common을 최소 수정한다. 각 엔진 스레드는 `threading.Thread(daemon=True)`로 실행하고, pc_collector 종료 시 `threading.Event` 기반 stop을 엔진에 전달할 수 있도록 `run()`에 선택적 `stop_event` 파라미터를 추가한다(미지정 시 기존 동작 유지 — 전용 수집기 회귀 없음).
- **Alternatives**: ① 단일 루프에서 순차 cycle() — poll 주기 스케줄링을 직접 구현해야 하고 스캔 블로킹이 전체를 지연. ② 멀티프로세스 — 상태 파일·락은 공유 가능하나 config/status 채널 중복 구현 비용. ③ asyncio — 기존 동기 스캔 코드 전면 재작성 필요.

## R2. 이벤트 중복·공존 안전성

- **Decision**: 통합 수집기는 기존 엔진 클래스를 **그대로** 인스턴스화 — tool/client_name/event_prefix(`claude-`/`codex-`/`gemini-`/`devin-`/`local-`)가 전용 수집기와 동일하므로 event_id·session_key가 일치한다.
- **Rationale**: 서버는 event id 기준 멱등이므로 같은 PC에 통합 수집기와 전용 수집기가 공존해도 동일 이벤트는 duplicate로 흡수된다. FR-009(이벤트 계약 동일)·FR-010(공존) 충족.
- **주의**: state 파일은 반드시 소스별 분리(`~/.agentcenter/pc-collector/state/<tool>.json`) — 전용 수집기의 state(`~/.agentcenter-<tool>-collector/state.json`)와 분리해 seq 기준선을 공유하지 않는다. seq가 다르면 같은 session_key에 다른 seq의 이벤트가 섞여 conflict 가능 → **권장 마이그레이션: 전용 수집기 중단 후 통합 수집기로 전환**(설치 스크립트가 launchd plist를 교체). 공존은 "전환기 일시적"으로만 허용하고 문서화한다. (state를 공유 디렉터리로 지정하면 seq 연속성 유지 가능 — `PC_STATE_DIR` env로 전용 수집기 state 경로를 가리키는 옵션 제공 검토, tasks에서 결정)

## R3. Config 채널 — 저장·버전·전달

- **Decision**: org당 단일 행 `collector_configs`(org_id PK, config_json, version, updated_by, updated_at). `GET /api/v1/connectors/self/config`는 connector credential 인증으로 `{version, config}` 반환. 운영자용 `GET/PUT /api/v1/collector-config`(session, operator+).
- **Rationale**: org 단위 정책이 1차 요구(머신별 분기는 후속). PUT은 Idempotency-Key + 감사(`collector_config_updated`) — constitution V. version은 서버가 단조 증가시켜 수집기가 변경 감지에 사용(내용 동일 PUT도 version 증가 — 단순·예측 가능).
- **수집기 측**: `pc_config.py`가 JSON 스키마 검증(필드별 타입·범위 클램프, 알 수 없는 키 무시), 마지막 정상 config를 state 파일에 영속화해 오프라인 시 사용. env `AGENTCENTER_PC_CONFIG_SECONDS`(기본 300)로 주기 조정, `AGENTCENTER_CONFIG_DISABLED=1`로 채널 비활성.
- **Alternatives**: ① 머신별 config 오버라이드 — 스키마 복잡도 대비 필요성 낮아 org 단일로 시작. ② 기존 commands 채널 재사용 — commands는 작업 큐 의미론이고 config는 pull 모델이 적합(수집기가 언제든 최신 조회). ③ ETag/304 — 소규모 문서라 불필요.

## R4. 자동 등록(셀프 enroll)

- **Decision**: `connector_enrollments.machine_id`를 nullable로 완화. machine_id 없는 토큰은 "미바인딩" 등록 토큰 — `POST /connectors/enroll` 요청에 `machine: {name, os}`를 추가하면 서버가 머신 행을 자동 생성(org는 토큰의 org_id)한 뒤 connector 발급.
- **Rationale**: 기존 흐름은 관리자가 머신을 미리 등록해야 해 개인PC 셀프 설치가 불가. 미바인딩 토큰 + enroll 시 머신 자동 생성이 최소 변경으로 "등록까지 자동"을 만족. 기존 바인딩 토큰 흐름은 그대로 유지(하위 호환).
- **보안**: enroll은 토큰 자체가 인증(기존과 동일). 자동 생성 머신의 name/os는 클라이언트 주장값 — 표시용 메타데이터이며 권한 근거로 사용하지 않는다(deny-by-default: org/credential은 서버 발급). 머신 이름 충돌 시 `name (hostname)` 자동 접미 또는 중복 허용 — machines.name에 unique 제약이 있는지 구현 시 확인, 있으면 `pc-<hostname>-<shortid>` 생성 규칙.
- **Alternatives**: ① 관리자가 여전히 머신 선등록 — UX 요구(자동) 미충족. ② 별도 self-enroll 엔드포인트 — 기존 enroll 재사용이 변경 최소.

## R5. 상태 보고 채널

- **Decision**: `POST /api/v1/connectors/self/status` — connector credential 인증, 본문 `{agent_version, sources: {<tool>: {state, sessions, last_cycle_ok}}, skill_actions: {pending, running, last_error}, host: {label?}}`. 서버는 connectors 행에 `agent_version`, `collector_status`(JSON), `collector_status_at` 컬럼으로 최신 스냅샷 저장(이력 없음 — 최신만). `GET /api/v1/machines/{id}` 응답에 `collector_status` 포함.
- **Rationale**: heartbeat는 "연결 살아있음"만 증명하고 수집 내용은 모른다. status는 자기보고 스냅샷 — constitution III/VI에 따라 "실시간 관측"이 아니라 "수집기 자기보고 시각"을 그대로 노출(`reported_at` 필수). 이력 테이블은 v1에서 만들지 않음(필요 시 후속).
- **Rate limit**: `_rate_limit_ingest`와 동일 정책 적용(분당 제한). 상태 POST는 60초 주기 권장.
- **Alternatives**: ① heartbeat 페이로드 확장 — heartbeat는 경량 keepalive로 유지하고 상태는 분리(관심사 분리, 실패 격리). ② 별도 status 테이블 이력 — 과잉, 최신 스냅샷으로 충분.

## R6. 설치 스크립트·배포

- **Decision**: `scripts/install-collector.sh`(POSIX sh) — 인자 `--server URL --token TOKEN [--dir DIR]`. repo를 git clone하거나 릴리스 tarball을 받아 `~/.agentcenter/`에 배치, `~/.agentcenter/collector.env`(600) 작성, enroll 호출→credential 저장, OS별 데몬 등록(launchd plist / systemd --user unit). Windows는 후속.
- **Rationale**: Phase 4(embeddable zip)의 전 단계로 git clone 기반 설치가 가장 단순 — python3.12+ 필요 조건 명시. 데몬 등록 템플릿은 기존 launchd plist 패턴 재사용.
- **미결( tasks ):** enroll 페이로드에 수집기가 보고할 `machine.name` 기본값(호스트명), `agent_version` 소스(코드 상수 vs git describe).

## Constitution 재평가 (Phase 1 후)

- II deny-by-default: config/status 모두 `/connectors/self/*` credential 전용, org는 토큰 도출 — PASS 유지.
- III null 정직성: status의 소스 state는 `active|disabled|error|unknown` enum, 미보고 필드는 생략이 아닌 명시 — PASS.
- V 멱등·감사: status POST는 덮어쓰기 멱등(별도 idempotency 불필요 — 마지막 쓰기 승), config PUT은 Idempotency-Key 적용 — PASS.
