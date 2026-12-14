# Quickstart: 로컬 PC 수집기 에이전트 검증 시나리오

## 전제

- 서버: develop 브랜치 로컬 기동 (`uv run uvicorn agentcenter.api.app:app`) 또는 테스트 픽스처
- 개인PC(또는 같은 맥의 격리 HOME): python3.12+, git
- 조직 operator 계정 1개. 수동 무인 설치를 검증할 때만 테스트용 미바인딩 enrollment 토큰 1개

## 시나리오 1 — 원클릭 등록 (US1)

```bash
# 1) operator가 플랫폼별 설치 스크립트를 받는다
curl -fsS -X POST $BASE/api/v1/collector/installer \
  -H "Authorization: Bearer $SESSION" -H "Content-Type: application/json" \
  -d '{"os":"macos"}' -o install-agentcenter-collector.command

# 2) 개인PC에서 설치 스크립트 1회 실행 — 화면에 verification URL과 user code 출력
sh install-agentcenter-collector.command
# 예시 출력: user code: ABCD-EFGH

# 3) operator가 같은 코드를 승인한다(웹 #device 화면 또는 API)
curl -X POST $BASE/api/v1/collector/device/verify \
  -H "Authorization: Bearer $SESSION" -H "Content-Type: application/json" \
  -d '{"user_code":"ABCD-EFGH"}'

# 4) 검증
curl $BASE/api/v1/machines -H "Authorization: Bearer $SESSION"
# → 신규 머신 행(name=호스트명) + connector 연결 확인
curl $BASE/api/v1/connectors/self/config -H "Authorization: Bearer <발급된 credential>"
# → {"version":1,"config":{...전부 enabled...}}
```

**기대**: 스크립트에 장기 install key가 없고, 화면의 user code 승인 후에만 머신 목록에 PC 표시, 수집기 데몬 기동(launchd/systemd/Windows Startup 폴더), 첫 heartbeat 후 connection_state online.

무인 배포를 검증할 때는 위 1~3번 대신 미바인딩 enrollment token을 발급해 `scripts/install-collector.sh --token <tok>` 또는 Rust 수집기의 `enroll --token`을 사용한다.

## 시나리오 2 — config hot-reload (US2)

```bash
# 1) 운영자가 소스 비활성화
curl -X PUT $BASE/api/v1/collector-config -H "Authorization: Bearer $SESSION" \
  -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
  -d '{"config":{"sources":{"claude":false}}}'

# 2) 수집기 config 주기(기본 5분, 테스트는 AGENTCENTER_PC_CONFIG_SECONDS=10) 후
#    claude 엔진 스레드 정지 → claude-* 이벤트 발행 중단 확인
ps aux | grep pc_collector  # 프로세스는 생존, 해당 소스만 중지

# 3) 서버 중지 시뮬레이션: BASE_URL을 잘못된 값으로 → 수집기는 마지막 config로 계속 동작,
#    state/pc-config.json에 마지막 정상본 영속 확인
```

## 시나리오 3 — 머신 상태 표시 (US3)

```bash
# 수집기가 status POST 1회 발생 후(60초 주기)
curl $BASE/api/v1/machines/<machine_id> -H "Authorization: Bearer $SESSION"
# → collector_status{agent_version, sources.{...}, skill_actions, staleness:"fresh"}
# 웹 머신 상세 페이지에 수집기 상태 패널 표시
```

## 시나리오 4 — 점진 통합·공존 (US4)

```bash
# 같은 PC에서 전용 claude_code_collector와 pc_collector(claude 소스) 공존 실행
# → 동일 session_key 이벤트가 양쪽에서 발생해도 event_id 동일(claude- prefix) →
#   서버 results에 duplicate 집계, 관제 데이터 오염 없음 확인
# → 이후 전용 수집기 launchd 해제, pc_collector 단독 운영
```

## 회귀 확인

- `uv run pytest tests/unit -k "enroll or collector or machine"` 전부 통과
- 기존 바인딩 enrollment → enroll 흐름 무회귀 (machine 필드 없는 요청도 201)
- `python connector/claude_code_collector.py --help` 등 전용 수집기 기동 무회귀
  (CollectorEngine.run()의 스레드 가드는 메인 스레드에서 기존 동작 동일)

## 부록 — 전용 5종 수집기 → pc_collector 전환 가이드 (US4)

`connector/pc_collector.py`는 claude/codex/gemini/devin/local_agent 5개
`CollectorEngine`을 단일 프로세스의 소스별 데몬 스레드로 내장한다.
`SOURCE_REGISTRY`(connector/pc_collector.py)가 tool→엔진·data_dir·env
prefix를 매핑하고, 각 엔진의 state는 `~/.agentcenter/pc-collector/state/<tool>.json`으로
분리된다(research R2 — 전용 수집기의 `~/.agentcenter-<tool>-collector/state.json`과
seq 기준선을 공유하지 않는다).

### 전환 절차 (도구별 순차 권장)

1. **pc_collector 설치·등록**: `scripts/install-collector.sh --token <tok>`로
   통합 수집기 1대를 먼저 등록한다(US1). enroll이 발급한 credential을
   `~/.agentcenter/collector.env`에 저장한다.
2. **tool별 순차 전환**: 서버 config의 `sources.<tool>` 플래그로 한 번에
   하나씩 전환한다. 기본값은 전부 `true`이므로, 전환할 도구만 먼저
   `true`로 두고 나머지는 `false`로 시작하는 것이 안전하다:

   ```bash
   # 예: claude만 pc_collector가 담당하도록 제한
   curl -X PUT $BASE/api/v1/collector-config -H "Authorization: Bearer $SESSION" \
     -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
     -d '{"config":{"sources":{"claude":true,"codex":false,"gemini":false,"devin":false,"local_agent":false}}}'
   ```

3. **전용 수집기 중지**: 전환 대상 tool의 전용 수집기 launchd plist를
   내린다(예: `launchctl bootout gui/$UID/com.agentcenter.claude-collector`
   또는 해당 plist의 Label 확인 후 unload). **반드시 전용 수집기를 먼저
   내리고 pc_collector 소스를 켠다** — 역순이면 같은 세션 이벤트가 두
   경로에서 발행돼 event_id가 달라(내부 키 차이) 서버 dedupe가 흡수하지
   못한다. 공존은 전환기 일시적 상황으로만 허용한다.
4. **검증**: `python -m connector.pc_collector --status`로 소스별
   state/sessions/last_cycle을 확인하고, 서버 머신 상세의
   `collector_status.sources.<tool>`이 `active`인지 본다.

### state 분리 기본 + 재사용 옵션

- 기본: 분리. pc_collector는 `state/<tool>.json` 신규 기준선으로 시작 —
  기존 세션의 seq가 이어지지 않으므로 session_started부터 다시 emit된다
  (서버는 같은 session_key의 새 이벤트로 수용, 이력 단절은 전환 시점뿐).
- 재사용 옵션(선택): seq 연속성을 유지하려면 전용 수집기를 완전히 내린
  뒤 `AGENTCENTER_PC_STATE_DIR`를 전용 state 디렉터리 구조에 맞춰
  지정하는 대신, **권장하지 않는다** — pc_collector는 `<state_dir>/<tool>.json`
  단일 파일 규칙이라 전용 수집기의 `state.json` 경로와 형태가 다르다.
  seq 연속성이 꼭 필요하면 전용 수집기의 state를 `<tool>.json`으로
  rename해 `state/`에 배치하는 수동 절차가 필요하다(비공식, 후속 과제).

### 주의사항

- 내장 `local_agent` 엔진은 claude/codex/gemini/devin 세션 스캔을
  **제외**한다 — 해당 4종은 전용 엔진이 담당하고, local_agent는
  opencode/goose/crush + 프로세스/호스트 세션만 커버한다. `sources.<tool>`을
  끄면 그 도구 세션은 어디서도 수집되지 않는다.
- skill_actions 큐 폴링은 pc_collector의 `SkillActionLoop`이
  `config.skill_actions.enabled`에 따라 수행한다. 전용
  `local_agent_collector`와 같은 credential로 공존하면 양쪽이 폴링할 수
  있으나 서버 claim CAS가 중복 실행을 조정한다 — 전환 완료 후에는
  전용 수집기를 내리는 것을 권장한다.
- 데이터 디렉터리는 전용 수집기와 같은 env(`CLAUDE_PROJECTS_DIR`,
  `CODEX_SESSIONS_DIR`, `GEMINI_CONVERSATIONS_DIR`, `DEVIN_DATA_DIR`)를
  공유하므로 collector.env에 기존 설정을 그대로 옮기면 된다.
