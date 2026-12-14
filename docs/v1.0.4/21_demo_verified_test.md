# 로컬 수집기(`connector/`) 코드 검증 및 pytest 관리 기록 (v1.0.4)

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.4 |
| 작성일 | 2026-12-08 |
| 대상 범위 | `connector/` 로컬 수집기, `scripts/compare_collector_equivalence.py`, `docs/v1.0.4/` 정합성 |
| 기준 문서 | `docs/v1.0.4/20_로컬수집기_demo_기능구현.md`, `docs/v1.0.4/19_플랫폼_연동_가이드_v1.0.4.md`, `docs/v1.0.4/08_단위_test_cases_v1.0.4.md` |
| 문서 목적 | 다른 AI 모델·작업자가 코드 결함, 문서 불일치, 필수 pytest 회귀 테스트를 한눈에 확인하고 수정·검증 상태를 지속적으로 관리하기 위한 기준 문서 |

---

## 1. 이 문서가 왜 필요한가

`connector/`는 여러 AI 도구(Claude, Codex, Gemini/Antigravity, Devin 등)의 로컬 로그를 읽어 서버로 전송하는 핵심 경로이며, 최근 C안(`source_registry.py` 도구 표 도입), `run_step` 공용화, `local_agent_collector`의 `usage_sources` 부분 허용 등 구조 변경이 집중적으로 이루어졌다.

이 과정에서 **코드 정적 검토로만 발견되는 결함**(예: 기존 단위 테스트가 통과하지만 실제 복합 시나리오에서 토큰이 이중 집계되는 버그)과 **문서-코드 간 불일치**가 생겼다. 이를 별도 관리 문서로 고정해 두어야:

1. **작업자/모델 교체 시 맥락 유실 방지:** 누가 이어받더라도 "무엇이 왜 위험하고, 어떤 테스트로 검증해야 하는지"를 재조사 없이 즉시 파악할 수 있다.
2. **수정 전·후 검증 상태 추적:** 코드 수정과 pytest 실행·통과 여부를 항목별로 기록해 "구현 완료"와 "검증 완료"를 혼동하지 않는다.
3. **회귀 방지:** 테스트가 빠진 영역(턴 토큰 억제, `run_step` 거부 롤백, 환경변수 누수 등)을 명시해 같은 결함이 재발하지 않게 한다.

---

## 2. 코드 수정 필요 항목 (우선순위별)

| ID | 우선순위 | 상태 | 대상 파일 | 요약 |
|---|---|---|---|---|
| CV-01 | P0 (치명적) | 수정완료 (2026-12-08, 미커밋) | `connector/local_agent_collector.py` | 비허용 소스의 `TurnSnapshot` 토큰 및 `tokens_cached` 미초기화로 턴 `usage_reported` 이중 집계 |
| CV-02 | P1 (중간) | 수정완료 (2026-12-08, 미커밋) | `connector/collector_common.py`, `connector/local_agent_collector.py`, `scripts/compare_collector_equivalence.py` | `run_step`의 `event_id`가 전용 수집기와 `local_agent_collector`에서 서로 다름 |
| CV-03 | P1 (중간) | 수정완료 (2026-12-08, 미커밋) | `connector/collector_common.py` | `_emit_steps()`가 HTTP 200 응답 내부의 개별 `rejected`/`conflict`를 무시하고 발송 완료 처리 |
| CV-04 | P1 (중간) | 완료(T04 unknown/conflict) | `connector/source_registry.py`, `tests/unit/test_source_registry.py` | Claude 기본 `surface`/`evidence`가 구버전 값(`claude-code`)으로 잔존 |
| CV-05 | P1 (중간) | 수정완료 (2026-12-08, 미커밋) | `connector/codex_collector.py` | `scan_codex`가 오래된 모든 `.jsonl` 파일을 매 30초 폴링마다 최대 512KB씩 읽고 파싱 |
| CV-06 | P2 (사소) | 수정완료 (2026-12-08, 미커밋) | `connector/pc_collector.py` | `subprocess.run(["ps", ...])` 직접 호출로 Ruff `S607` 경고 잔존 |
| CV-07 | P2 (사소) | 수정완료 (2026-12-08, 미커밋) | `connector/codex_collector.py` | probe rollout 스킵 시 `local_thread_catalog` 행이 `codex-unknown` 세션으로 fall-through 생성 가능 |
| CV-08 | P2 (사소) | 확인 완료·유지(T05) | `connector/source_registry.py` | `devin`의 `session_cls`가 `DevinSessionState` 대신 `SessionSnapshot`으로 설정됨 |
| CV-14 | P1 (중간) | 완료 (2026-12-09, 미커밋) | `connector/scanners/codex.py`, `src/agentcenter/store/{db,migrations,schema_sqlite,schema_pg}.py`, `src/agentcenter/store/observability/sessions.py`, `src/agentcenter/services/ingestion.py`, `src/agentcenter/api/routers/observability/_common.py`, `web/src/features/sessions/{api,model}.ts` | Codex rollout 첫 사용자 메시지의 시스템 주입 블록(`# AGENTS.md instructions...`) 제외·카탈로그 폴백, `agent_sessions.title` 저장/갱신 및 `/api/v1/sessions` 반환, `SessionsPage` 우선 연결 완료 |

### 상세 내용 및 수정이 필요한 이유

#### CV-01. [P0] `local_agent_collector`의 usage 억제가 턴(`TurnSnapshot`) 토큰을 누락
- **근거:** `connector/local_agent_collector.py` (L1604-L1608), `connector/collector_common.py` (L1218-L1272)
- **현상:** `src.name not in self._usage_sources` 분기에서 `s.tokens_in`, `s.tokens_out`, `s.requests`, `s.tool_calls`만 `None`으로 지우고, `s.tokens_cached`와 `s.turns` 내부 각 `TurnSnapshot`의 `tokens_in`/`tokens_out`/`tokens_cached`는 지우지 않는다.
- **왜 필요한가:** `collector_common.py`는 세션 레벨 `usage_reported`만 건너뛰고(`resid_committed = None`, `remaining = None`), 턴별 `usage_reported` 루프(L1218)는 그대로 실행한다. 따라서 `local_agent_collector`를 기본 설정(또는 `AGENTCENTER_LOCAL_USAGE_SOURCES=claude`)으로 실행하면서 전용 `codex_collector`를 함께 돌리면 **Codex 턴 토큰이 억제되지 않고 서버에 이중 집계**된다.
- **수정 방향:** 비허용 소스에서 `s.tokens_cached = None`과 함께 `s.turns` 각 턴의 `tokens_in = tokens_out = tokens_cached = None`을 초기화한다.

#### CV-02. [P1] `run_step`의 `event_id`가 전용 수집기와 `local_agent_collector`에서 불일치
- **근거:** `connector/collector_common.py` (L957-L980), `scripts/compare_collector_equivalence.py` (L94-L107)
- **현상:** `_emit_steps()`가 `eid = f"step:{skey}:{step['step_key']}"[:256]`을 생성한다. `LocalAgentCollector`는 내부 키 `skey = "<tool>:<orig>"`를 쓰므로 전용 수집기(`step:<orig>:<step_key>`)와 다른 `event_id`가 나온다. 비교 스크립트의 `key(e)`는 `e["id"]`를 제외해 이를 감지하지 못했다.
- **왜 필요한가:** 전용 수집기에서 `local_agent_collector`로 전환할 때 활성 세션의 `run_step`이 서버 dedupe에 걸리지 않고 중복 기록될 수 있다.
- **수정 방향:** `_record()`로 복원된 `rec["session_id"]` 기준으로 `eid`를 만들거나, 의도된 차이라면 문서와 비교 스크립트에 명시한다.

#### CV-03. [P1] `_emit_steps()`가 배치 내부 개별 거부(`rejected`/`conflict`)를 검증하지 않음
- **근거:** `connector/collector_common.py` (L986-L993)
- **현상:** `_cycle_states()`는 HTTP 200 응답이라도 `results`에 `rejected`/`conflict`/`unresolved`가 있거나 항목 수가 불일치하면 롤백·재시도하지만, `_emit_steps()`는 `post_batch(events) is None`만 검사하고 `self._emitted_steps`에 확정한다.
- **왜 필요한가:** 일시적 서버 거부나 부분 실패 시 해당 `run_step` 이벤트가 영구 유실되며, 20번 문서에서 확립한 "부분 거부 시 롤백 후 재시도" 원칙과 어긋난다.
- **수정 방향:** `_emit_steps()`에서도 `results`의 항목별 `status`를 검사해 거부 시 `_emitted_steps`에 넣지 않고 seq를 롤백한다.

#### CV-04. [P1] `source_registry.py`의 Claude 기본 `surface`/`evidence`가 구버전 값(`claude-code`)
- **근거:** `connector/source_registry.py` (L105-L119), `tests/unit/test_source_registry.py` (L17), `docs/v1.0.4/20_로컬수집기_demo_기능구현.md` (L13, L176, L429)
- **현상:** Claude CLI의 신규 출처는 `claude-cli`이나, `TOOL_SPECS["claude"]`의 기본 `surface`/`evidence`는 여전히 옛 값 `claude-code`다.
- **왜 필요한가:** 평소엔 `scan_claude`가 세션별 값을 채우지만, 구버전 `state.json`에서 `session_ended`를 재구성하거나 fallback 경로를 탈 때 옛 값 `claude-code`가 전송된다. 또한 20번 문서 L429 설명(`claude-code`/`claude-cli`)과 코드가 어긋난다.
- **수정 방향:** `claude-cli`로 변경할지 호환성상 유지할지 결정 후 코드·테스트(`GOLDEN`)·문서를 일치시킨다.

#### CV-05. [P1] `scan_codex`의 과거 `.jsonl` 전수 읽기 성능 리스크
- **근거:** `connector/codex_collector.py` (L270-L292, L639-L650)
- **현상:** Windows 데스크톱 mtime 지연(~65분) 대응으로 일반 `.jsonl`의 사전 mtime 필터를 제거해, 오래된 과거 `.jsonl` 파일까지 매 폴링(30초)마다 최대 512KB씩 읽고 JSON 파싱한다.
- **왜 필요한가:** 장기간 사용 시 `~/.codex/sessions`에 수백~수천 개 파일이 쌓여 디스크 I/O와 CPU 부하가 선형 증가한다.
- **수정 방향:** 넉넉한 mtime 상한(예: 24시간) 사전 필터 또는 `(path, mtime, size)` 캐시를 적용한다.

#### CV-06~08. [P2] 린트 및 엣지 케이스
- **CV-06 (`connector/pc_collector.py` L1116):** `subprocess.run(["ps", ...])` → `shutil.which("ps")`로 교체해 Ruff `S607` 해소.
- **CV-07 (`connector/codex_collector.py` L731-L758):** `rollout_path`가 AgentCenter health check probe여서 `_scan_rollout`이 `None`을 반환해도 `local_thread_catalog` 행이 `codex-unknown` 세션으로 추가될 수 있음 → probe 여부 구분 검토.
- **CV-08 (`connector/source_registry.py` L151-L166):** `devin`의 `session_cls` 일관성 확인(`SessionSnapshot` vs `DevinSessionState`).

---

## 3. 문서(`docs/v1.0.4`) 정합성 보완 항목

| ID | 상태 | 대상 문서 | 불일치 내용 | 왜 필요한가 |
|---|---|---|---|---|
| DOC-01 | 수정완료 (2026-12-09, 미커밋) | `docs/v1.0.4/19_플랫폼_연동_가이드_v1.0.4.md` (§3.1, §4 표) | Claude 서버·화면 실측 "미완료" 표기 잔존, `source_registry.py` 도구 표 구조 미반영 | 다른 작업자가 19번 문서만 읽고 이미 완료된 실측을 재수행하거나 옛 어댑터 구조로 수정하는 실수 방지 |
| DOC-02 | 수정완료 (2026-12-09) | `docs/v1.0.4/08_단위_test_cases_v1.0.4.md` (§1, §3 표, §4 실행 기록) | `test_source_registry.py` 및 최신 수집기 테스트 건수 미반영 → 누락 5개 파일 행 추가, 커넥터 5종 `def test_` 건수 갱신(37/54/22/59/78), 실행 근거·기준일 기재 | 단위 테스트 커버리지 기준표의 신뢰성 유지 |
| DOC-03 | 미수정 | `docs/v1.0.4/20_로컬수집기_demo_기능구현.md` (L429, L444) | L444에 이후 정정된 구 표현("Codex 이식 필요") 잔존, L429의 기본 `surface` 표기 불일치 | 인수인계 문서 내부 모순 제거 |
| DOC-04 | 미수정 | `docs/v1.0.4/18_화면설계서_v1.0.4.md` (§1, §1.2, §3, §3.4~3.5, §3.8~3.9) | 커맨드 센터 테마·관제센터 3영역 심플화(`WorkTable` 모델 열·5행 스크롤)·사이드바 `세션 내역` 통합·작업 상태 7종 통일·차트 단위/날짜(`MM/DD`) 미반영 | T17·T27 UI 개편 결과를 T24에서 화면설계서 계약과 일치시켜야 함 |

---

## 4. pytest 검증 및 추가 테스트 계획

### 4.1 신규로 반드시 추가해야 할 회귀 테스트

| ID | 상태 | 대상 테스트 파일 | 테스트 목적 | 왜 필요한가 |
|---|---|---|---|---|
| PT-01 | 통과 (2026-12-08) | `tests/unit/test_local_agent_collector.py` | `usage_sources=["claude"]`일 때 `codex` 스냅샷에 `turns=[TurnSnapshot(..., tokens_in/out/cached)]`가 있어도 `usage_reported`가 0건인지 검증 | 기존 테스트(L168-L219)는 세션 레벨 토큰만 확인해 CV-01(턴 토큰 이중 집계)을 놓쳤음 |
| PT-02 | 통과 (2026-12-08) | `tests/unit/test_local_agent_collector.py` | `_emit_steps()`에서 HTTP 200 내 `status="rejected"` 반환 시 `_emitted_steps` 미확정·seq 롤백 검증 및 `event_id` 일관성 검증 | CV-02, CV-03 수정 검증 및 `run_step` 유실/중복 회귀 방지 |
| PT-03 | 통과 (2026-12-08) | `tests/unit/test_phosphor_collector.py` | `test_payload_shape`의 전체 테스트 실행 시 환경변수 누수 원인 격리 (`monkeypatch`) | 전체 pytest 배치 실행 시 순서 의존 실패(20번 문서 L503, L539 기록) 제거 |
| PT-04 | 통과 (2026-12-08) | `tests/unit/test_codex_collector.py` | 과거 `.jsonl` 필터링(CV-05 수정 시) 및 probe+catalog 조합(CV-07 수정 시) 회귀 테스트 | 성능 최적화 후에도 mtime 지연 데스크톱 rollout이 누락되지 않음을 보장 |

### 4.2 수정 후 실행해야 할 기존 pytest 범위

1. **수집기·어댑터 단위 테스트:**
   - `tests/unit/test_source_registry.py`
   - `tests/unit/test_local_agent_collector.py`
   - `tests/unit/test_claude_code_collector.py`
   - `tests/unit/test_codex_collector.py`
   - `tests/unit/test_gemini_collector.py`
   - `tests/unit/test_devin_collector.py`
   - `tests/unit/test_local_session_sources.py`
   - `tests/unit/test_pc_collector.py`
   - `tests/unit/test_phosphor_collector.py`
2. **계약·통합 테스트:**
   - `tests/contract/test_observability_adapter_contract.py`
   - `tests/integration/test_observability.py`
3. **정적 검사:**
   - `ruff check connector/ tests/unit/test_*collector*.py tests/unit/test_source_registry.py`
   - `git diff --check`

### 4.3 Windows 실행 시 주의사항

- 시스템 임시 폴더 권한 문제 회피를 위해 `TEMP`/`TMP`를 프로젝트 내부 `data/test-runs`로 지정하고 `--basetemp` 및 `-p no:cacheprovider`, `python -X utf8` 사용을 권장한다.
- `tests/unit/test_local_agent_collector.py`의 `os.symlink` 테스트 3건(L830, L862, L880)은 Windows 개발자 모드가 꺼져 있으면 권한 오류로 실패한다.

```powershell
$env:TEMP = "c:\TeamProject_2\agentcenter\data\test-runs"
$env:TMP  = "c:\TeamProject_2\agentcenter\data\test-runs"
uv run --python 3.12 --extra dev python -X utf8 -m pytest -p no:cacheprovider --basetemp data/test-runs/bt -q `
  tests/unit/test_source_registry.py `
  tests/unit/test_local_agent_collector.py `
  tests/unit/test_claude_code_collector.py `
  tests/unit/test_codex_collector.py `
  tests/unit/test_gemini_collector.py `
  tests/unit/test_devin_collector.py `
  tests/unit/test_local_session_sources.py `
  tests/unit/test_pc_collector.py `
  tests/unit/test_phosphor_collector.py `
  tests/contract/test_observability_adapter_contract.py `
  tests/integration/test_observability.py
```

---

## 5. 관리 및 갱신 규칙 (다른 모델·작업자용)

1. 항목을 수정하면 표의 `상태`를 `미수정` → `수정완료(커밋 해시/날짜)`로 갱신하고, 실행한 pytest 결과(통과·실패·스킵 수)를 아래 이력에 남긴다.
2. 테스트를 실제로 실행하지 않고 `통과`로 표기하지 않는다.
3. 새로운 수집기 결함이나 테스트 공백이 발견되면 `CV-09`, `PT-05` 형식으로 이어서 추가한다.

### 검증 이력

| 날짜 | 작업자/모델 | 수행 내용 | 결과 |
|---|---|---|---|
| 2026-12-08 | 코드 검증 (정적 리뷰) | `connector/` 전체 및 `docs/v1.0.4/` 대조 검토, 초기 체크리스트 작성 (수정·pytest 미실행) | CV-01~08, DOC-01~03, PT-01~04 식별 |
| 2026-12-08 | 1단계 수정 (CV-01 · PT-01) | `local_agent_collector.py` 비허용 소스의 `tokens_cached` 및 `turns` 토큰 초기화, `test_cycle_suppresses_turn_usage_and_cached_tokens_for_unlisted_source` 추가 | pytest 6개 파일 **216 passed, 2 skipped**, `ruff check` 통과 |
| 2026-12-08 | 2단계 수정 (CV-02 · CV-03 · PT-02) | `_step_session_id`로 `run_step` `event_id`를 외부 세션 id 기준으로 통일, `_validate_batch_results` 공용화로 `_emit_steps` 개별 거부 롤백 추가, 비교 스크립트 `run_step` id 비교 보강, `test_run_step_rejected_in_200_rolls_back_and_retries` 추가 | pytest 8개 파일 **230 passed, 2 skipped**, `ruff check` 통과 |
| 2026-12-08 | 3단계 수정 (CV-05 · CV-06 · CV-07 · PT-03 · PT-04) | `codex_collector.py`: 일반 `.jsonl`에 24h mtime 상한(`_CODEX_JSONL_MAX_STALE_SECONDS`) 추가(catalog 조인은 제외), `_scan_rollout_ex`로 probe를 구분해 probe에 대응하는 catalog 행 스킵. `pc_collector.py`: `shutil.which("ps")` + `# noqa: S603`(S607 해소, ps 없으면 fail-open). PT-03 근본 원인은 `UsageHudCollector._detected()`가 호스트의 프로바이더 API 키 환경변수·키체인을 `detected`에 합치는 것 — `test_phosphor_collector.py`에 autouse 격리 픽스처 + 검증 테스트 2건, `test_codex_collector.py`에 PT-04 테스트 4건, `test_pc_collector.py`에 ps 부재 테스트 1건 + which 목 보강 | pytest 10개 파일 **291 passed, 2 skipped**, `ruff check` 통과. 실제 키 환경변수(`OPENAI_API_KEY`·`GEMINI_API_KEY`)를 설정한 상태에서 `test_ops_secrets`·`test_ops_backup_restore`·`test_phosphor_collector` 순서 실행 46 passed, 1 skipped. **미확인:** `tests/unit` 전체 일괄 실행은 약 2분간 진행이 멈춰 취소했다(원인 미조사, 이번 변경과 무관한 수집기 외 테스트 여부도 미확인). 또한 다른 작업자가 `connector/codex_collector.py`(Codex 프로세스 분류)와 `src/`·`web/`을 동시에 수정 중이어서 커밋 범위를 확인해야 한다 |
| 2026-12-09 | Devin | DOC-01: `19_플랫폼_연동_가이드_v1.0.4.md` §3.1에 `source_registry.py` `TOOL_SPECS` 도구 표 구조(생성되는 어댑터·수집기·`main()`, 호환 껍질, `scanners/`·`process_snapshot.py`·`local_session_sources.py`·`pc_collector`·`phosphor` 위치) 문단 추가, 어댑터 문단을 생성 구조로 갱신하고 Claude 서버→DB→usage API·`#usage` 화면 실측 완료(2026-12-07)·T04 출처 분류 정책(unknown/conflict) 반영, §4 Claude 행의 "서버→화면 실측 미수행" 정정. 문서만 수정, 코드·테스트·서비스 변경 없음 | `git diff --check` 통과. 실행 검사 없음(문서 정합성 항목). 기준일 2026-12-09로 갱신 |
| 2026-12-09 | DeepSeek V4.1 Flash Free | DOC-02: `08_단위_test_cases_v1.0.4.md` §1 범위 문단, §3 표에 도구 표·공통 기반(`test_source_registry`·`test_collector_foundation`)·PC/HUD(`test_pc_collector`·`test_phosphor_collector`)·기타 로컬 소스(`test_local_session_sources`) 행 추가, 커넥터 5종 `def test_` 건수 갱신, §4에 실행 근거·한계·기준일 기재. 코드·테스트·서비스 변경 없음 | 관련 11개 파일 `--collect-only` **446건**, 실행 **444 passed·2 skipped(23.68초)**, `git diff --check` 통과. 같은 날 11:52 1차(415 passed·417건) 뒤 다른 담당의 테스트 추가로 증가. 전체 스위트 재실행 아님(상단 1616 passed는 fix3-full-final 인용) |

## T02 추가 결함·회귀 검사 — 고정 단계 이벤트 재전송 (2026-12-08)

| ID | 상태 | 대상 | 확인한 문제·검증 |
|---|---|---|---|
| CV-09 | 수정·Windows 데모 적용 완료 (2026-12-08, 미커밋) | collector_common.py, services/ingestion.py | 고정 run_step ID에 스캔 창 순번(attempt)·현재 세션 모델/제목이 섞여 재시작 때 충돌. 새 전송은 가변 세션 필드를 제외하고 attempt=null. 구형 기록은 같은 세션·Run·정규 단계 ID 및 같은 핵심 payload일 때만 duplicate 인정. 기존 DB 행·해시는 보존 |
| PT-05 | 통과 (2026-12-08) | test_codex_collector.py, test_observability.py 및 기존 Claude/Gemini 단계 검사 | 창 이동·재시작·모델/제목/프로젝트 변경 뒤 payload 동일, 구형/새 수집기 혼용, 상태/결과/시각/출처/알 수 없는 필드 변경 거부, 다른 세션/Run/이벤트 유형 거부, 저장 원본 불변 |

- `test_step_payload_stable_after_restart_window_and_model_change`와 `test_legacy_step_replay_ignores_only_volatile_metadata`를 추가했다. 기존 3종 단계 검사는 임의 순번 대신 attempt=null을 확인하도록 바꿨다. 원본 스캐너의 내부 순번은 남겨 키 생성 호환을 보존하지만 공통 전송 경로에서 재시도 횟수로 내보내지 않는다.
- 1차 관련 5개 파일: **221 passed, 3 skipped**. 추가 계약·관측·계층 검사 6개 파일: **51 passed**. 합계 **272 passed, 3 skipped**이며 전체 저장소 검사 결과는 아니다. Windows TEMP/TMP·basetemp를 프로젝트 data/test-runs로 지정하고 -p no:cacheprovider, python -X utf8 사용. 확장 검사 첫 명령은 두 파일을 integration 폴더로 잘못 지정해 실행 0건이었고 실제 unit 경로로 수정한 뒤 위 결과를 얻었다.
- 관련 변경 파일 Ruff check·git diff --check 통과. 웹 코드는 T02에서 수정하지 않았고 웹 검사는 다시 실행하지 않았다. 동시에 존재하던 web 스타일 변경은 다른 작업으로 보존했다.
- 실제 원본 가짜 전송 대조: Codex 기존 9건 및 Claude 기존 46건이 구형 호환 duplicate로 판정됐고 현재 표본의 잔여 충돌 0건, Claude 신규 1건이었다. 실제 운영 전송 없이 먼저 대조했다.
- 운영 적용·재시작·로그 실측과 한계는 [20번 T02 수정 기록](20_로컬수집기_demo_기능구현.md), 작업 상태는 [22번 T02](22_demo_TODO_list.md)에 기록한다. CV-02·03의 기존 완료 이력은 수정하지 않는다.

## T25 로그 순환 저장 — CV-10 / PT-06 (2026-12-08)

| ID | 상태 | 대상 | 내용 |
|---|---|---|---|
| CV-10 | 수정·Windows 적용 완료, 미커밋 | source_registry.py, register_windows_local_agent_task.ps1 | Windows Codex·Local Agent의 무제한 로그 기록에 5MiB·백업 3개 크기 기반 순환 적용. Codex 고정 파일 사용, 기존 날짜별 로그는 보존 |
| PT-06 | 통과 | tests/unit/test_source_registry.py | 실제 회전·최신 내용·백업 3개·재시작 append·UTF-8·Windows 고정 로그 기본값 검증 |

- 신규 검사: test_rotating_log_handler_bounds_retention_and_appends_after_restart, test_windows_codex_uses_fixed_rotating_log.
- 소스 표 16 passed. 이를 포함한 관련 3파일(source_registry, codex_collector, local_agent_collector) **150 passed, 2 skipped**. 전체 저장소 검사 결과가 아니며 16개를 별도로 합산하지 않는다.
- Ruff check·PowerShell Parser 구문 검사·git diff --check 통과. 운영 작업 정의의 rotating_log_handler 및 실제 고정 파일 기록을 재시작 후 확인했다.
- 실기 로그는 아직 5MiB 미만이다. 작은 상한을 이용한 실제 파일 회전 자동 검사로 보관 동작을 검증했고 장시간 운영 임계치 도달은 미검증이다. 기존 과거 로그·WSL·API·node 로그는 이번 범위 밖이다. 적용 근거·백업은 [20번 T25 기록](20_로컬수집기_demo_기능구현.md) 참조.

## T07 Claude·T08 Antigravity 네이티브 실행 판별 (2026-12-08)

| ID | 상태 | 대상 | 내용 |
|---|---|---|---|
| CV-11 | 구현·Windows 적용 완료, 일부 실측 미검증 | collector_common.py, claude_code_collector.py, source_registry.py, observability_ingest.py | Claude 앱·내장 Code·독립 네이티브 CLI 구분. 알려진 경로·부모 관계만 근거로 사용, 모호하면 unknown |
| CV-12 | 구현·Windows 적용 완료, 일부 실측 미검증 | gemini_collector.py와 공통 관측 경로 | Antigravity 앱·agy CLI·내부 서버 구분. T07 검사 후 진행 |
| PT-07 | 통과 | test_claude_code_collector.py, test_source_registry.py, test_observability.py | 앱·CLI·동시·내장·불완전 조사·접근 미상·순환 부모·관리형 버전 파일명·한 번의 프로세스 조회·서버 상태/만료 |
| PT-08 | 통과 | test_gemini_collector.py와 공통 서버 검사 | 앱·agy·동시·셸에서 시작한 앱·보조 서버·경로 미상·실제 agy --help 실행/종료 관측 |

- 최종 9파일: **276 passed, 3 skipped**. 파일: test_claude_code_collector, test_gemini_collector, test_source_registry, test_codex_collector, test_local_agent_collector, test_collector_foundation, test_observability_adapter_contract, integration/test_observability, architecture/test_layering. 전체 저장소 검사와 구분한다. T07 중간 81/1, T08 중간 184/3, 최종 직전 275/3은 이력이며 중복 합산하지 않는다.
- Ruff check·git diff --check 통과. 신규 .py 파일 없이 기존 검사 파일에 분기를 추가했다. Windows TEMP/TMP·basetemp를 data/test-runs로 지정하고 -p no:cacheprovider 및 -X utf8로 실행했다.
- 프로세스 조회는 Windows 네이티브 목록·실행 경로·부모 관계만 사용한다. 원본 경로·PID·인자·대화는 서버에 전송하지 않는다. 모호한 경로는 셸에서 시작됐다는 이유만으로 CLI라 확정하지 않는다. 실패·미지원 OS는 unknown이다.
- 실제 Claude Store 앱과 내장 Code를 별도 CLI로 오탐하지 않았다. 독립 Windows Claude CLI는 찾지 못해 실제 실행 실측은 미검증이다. agy 1.5.23의 --help를 실행해 CLI running→stopped, 앱 running 유지 확인(새 AI 요청 없음).
- 실제 API는 Windows Claude Desktop·Antigravity Desktop running이며 기존 Codex 판별 유지. 없는 CLI 에이전트 행은 생성하지 않았다. 사용 중인 앱 종료/재실행·다른 설치/래퍼·장시간·재로그인/재부팅·WSL 판별·브라우저 직접 대조는 미검증. [20번 상세](20_로컬수집기_demo_기능구현.md), [22번 인수인계](22_demo_TODO_list.md) 참조.

## T17 · T27 웹 UI 개편 및 세션 타이틀 실측 검증 기록 (2026-12-08)

| 구분 | 상태 | 대상 | 내용 |
|---|---|---|---|
| UI-T17·T27 | 구현·전체 웹 검사·정적 빌드 완료 (미커밋) | `web/index.html`, `web/src/styles/*.css`, `web/src/App.tsx`, `web/src/api/metrics.ts`, `web/src/components/{common,charts,KpiCards,WorkTable,MetricPanels}.tsx`, `web/src/features/{sessions,runs,usage}/*`, `web/src/i18n/{ko,en}.ts` | 매트 다크 슬레이트-틸 테마, 메인 3영역 심플화, `WorkTable` 모델 열 추가·데스크톱 표시명 개선(T17)·5행 고정 내부 스크롤, 사이드바 `세션 내역` 통합·정상 타이틀 매칭/오염 필터, 작업 상태 7종 통일, 차트 단위 명시·축 확대·`MM/DD` 날짜 포맷 |
| WT-01 | 통과 (2026-12-08) | `web/src/**/*.test.ts*` (전체 21개 파일) | 한·영 사전 키 대칭, `cleanSessionTitle`·`latestTitleBySession` 오염 문구 필터링, `MM/DD` 차트 날짜 라벨, 통일 상태 라벨 포함 **333 passed (실패 0)** |

- 정적 검사·빌드: `npx.cmd tsc --noEmit` 오류 0건, `npm.cmd run build`(`vite build` → `web/dist` 갱신) 통과, `git diff --check -- web/` 통과.
- 실측 발견(`CV-14`): 데모 DB 최근 30세션의 `events.payload.title` 감사에서 Antigravity(10/10)·Claude(7/8)는 정상이나 Codex(11건)가 `# AGENTS.md instructions...` 시스템 문구로 오염되어 있고 `/api/v1/sessions`가 `title`을 내리지 않음을 확인했다. `web/`에서는 `cleanSessionTitle` 필터와 `type=run_state_changed`·`session_started` 매칭으로 우선 방어했으며, 스캐너·서버 쿼리 보정은 `CV-14`로 관리한다.
- 백엔드(`src/`), 수집기(`connector/`), 운영 서비스는 일절 수정하지 않았다. `18_화면설계서_v1.0.4.md` 정합화(`DOC-04`)는 `1208-T24`에서 수행한다.

## T09 WSL/Linux CLI 실행 판별 — CV-13 / PT-09 (2026-12-08)

| ID | 상태 | 대상 | 내용 |
|---|---|---|---|
| CV-13 | 구현·WSL 적용·현재 실행 실측 완료 | process_snapshot.py, scanners/{codex,claude,gemini}.py, source_registry.py | /proc status/exe 단일 스냅샷·OS별 판별, Codex 독립 CLI/데몬 구분, Claude 버전 경로·agy CLI 확인, 데스크톱 추정 금지 |
| PT-09 | 통과 | 기존 4종 단위 검사와 관측 통합 검사 | 정상·미실행·불완전·접근 실패·임의 경로·프로세스 종료 경합·한 번의 목록·Windows/Linux 머신 상태 격리 |

- 최종 관련 9파일 **298 passed, 3 skipped**, Ruff check·git diff --check 통과. 중간 T09a 85/2, T09b 68/0, T09c 118/0은 겹치는 검사이므로 합산하지 않는다. 파일 범위는 Codex/Claude/Gemini/source_registry/local_agent/collector_foundation 단위 검사, observability_adapter_contract, integration/test_observability, architecture/test_layering이다.
- 실제 WSL Python 3.14.4에서 source와 배포 대상 코드를 각각 import해 codex·claude-code·antigravity running을 단언했다. Windows 데스크톱 세 개는 Linux 판별에서 unknown으로 유지한다. Windows 머신의 기존 running은 실제 API 및 통합 검사에서 보존됨을 확인했다.
- WSL 수집 서비스 2개만 재시작하고 실제 CLI 464·792·890 PID는 보존했다. API의 세 Linux CLI online/running, 기존 사용량 489행 불변, 조회 시점 새 7행은 Windows 활동임을 대조했다. 실제 CLI 종료는 하지 않아 미실행은 모형 검증이다.
- T26 구조 이관을 보존하고 새 scanners/와 호환 진입점을 포함해 WSL 10개 파일을 동기화했다. 백업·실측·상태 보존 근거는 [20번 T09](20_로컬수집기_demo_기능구현.md), 진행 상태는 [22번](22_demo_TODO_list.md)에 기록한다.
- 전체 저장소·실브라우저·장시간·재부팅·자동 시작·다른 설치/래퍼·macOS 검증은 이번 범위 밖이다. T14 잔여 검증은 완료로 변경하지 않는다.

### PT-09 후속 — 실제 CLI 종료 검증 (2026-12-08)

사용자가 WSL CLI 세 개를 종료한 뒤 17:44:05 KST 관측/API에서 codex·claude-code·antigravity 모두 stopped, 연결 online을 확인했다. /proc 재조회에서도 세 이름의 프로세스가 없고 배포 판별기는 stopped였다. 실제 브라우저의 WSL 머신 필터는 활성 에이전트 0(전체 머신 3, Windows 앱 유지)이었다. 따라서 실제 종료 전환 미검증은 이 범위에서 해소됐다. pytest 재실행·코드 변경은 없다. 종료 시각을 계측하지 않아 정확한 지연 시간은 미검증이다. 작업 표의 과거 Run 실행 중/세션 수는 남는 별도 표시 문제로 확인했고 자동 종결하지 않았다. 각 CLI 개별 카드의 미실행 문구를 확인한 것이 아니라 API 개별 상태와 화면 집계를 대조한 결과다.


## T03 전체 단위 검사 재현 조사·T05/CV-08 확인 (2026-12-08)

| 대상 | 결과 | 근거·남은 사항 |
|---|---|---|
| T03 과거 약 2분 정체 | 미재현·검토 대기 | 상세 진행·30초 스택 출력 설정으로 세 번 종료까지 실행. 과거 취소 원인은 확정하지 않음 |
| T03 현재 전체 unit | 통과 | 최종 1322 passed, 5 skipped / 70.08초 / 종료 코드 0 |
| Windows 경로·시간 경계 | 수정·unit 통과 | skill_actions 경로의 `..` 검사 Path.parts 사용, scanner 두 시간 제한을 >=로 변경 |
| 테스트 환경·시계 의존성 | 보완·unit 통과 | HOME/USERPROFILE 임시 경로, LF 바이트 고정, 두 버전 시각 명시, 0초 예산·동일 시계 값 검사 |
| T05 / CV-08 | 확인 완료·기본값 유지 | DevinSessionState와 SessionSnapshot 필드·동작 동일, 두 클래스로 종료 1회/연속 부재/재등장 검사 통과 |

- 이전 실행: 1차 4 failed/1317 passed/5 skipped(76.55초), 2차 2 failed/1320 passed/5 skipped(74.70초). 최종 실패 0. 이전 실패 및 과거 정체 이력은 삭제하지 않는다.
- 환경 Windows Python 3.12.10, HEAD e209966 + 공유 작업 트리. 원본 로그 `data/test-runs/t03-full-{1,2,3}.log`. 수정 8파일 Ruff check, git diff --check 통과. 통과 수를 실행별로 합산하지 않는다.
- 전체 unit 검사만 실행했다. 서비스 재시작·배포·커밋 없음. 운영 환경/WSL의 해당 수정과 integration·web 전체는 이번에 검증하지 않았다. Devin 전용 필드가 생기면 session_cls 재검토.
- 상세 변경·명령 조건은 [20번](20_로컬수집기_demo_기능구현.md), 담당과 후속은 [22번](22_demo_TODO_list.md).


## T03 수정 서비스 반영·정상 동작 확인 (2026-12-08)

- 사용자 승인: T03에서 수정한 서비스 코드 반영·정상 확인·문서/개인 위키 기록. T05는 기본 클래스 유지 결정이므로 추가 운영 코드 변경 없음. 현재 HEAD e209966 + 공유 작업 트리, 기존 다른 담당 변경 보존, 커밋 없음.
- 반영: 19:56 KST Windows 통합 수집기·API 8000/8001 재시작. Windows는 프로젝트 소스를 직접 사용한다. WSL 별도 배포 폴더의 connector/skill_actions.py 한 파일만 동기화하고 agentcenter-demo-collector.service를 재시작했다(실제 diff도 Path.parts 한 줄). scanner 시간 경계 수정은 Windows 서버 소스에 적용됐으며 WSL에는 서버가 없어 복사하지 않았다. 테스트 파일은 배포하지 않았다.
- 보존: Windows Codex 전용 PID 13412/23336, WSL Codex 전용 PID 402 유지. CLI·앱 종료 없음. 환경/사용량 기준선/자동 시작 정책 변경 없음. T03 과거 정체 미재현 상태는 이 배포로 해소된 것이 아니므로 검토 대기를 유지한다.
- 백업: 로컬 data/local-demo/evidence/t03-service-20261208/에 SQLite backup API로 만든 DB, 기존 usage 558행, API·Windows 상태 파일·소스 및 HEAD 사본 보존. WSL /home/playdata/.local/share/agentcenter-demo/backups/t03-service-20261208/에 실제 이전 파일·상태 사본·applied.diff·applied.json 보존. Windows 소스 현재 파일 사본과 HEAD 사본은 구분하며 HEAD가 실행 중이던 버전이었다고 단정하지 않는다.
- 코드 확인: Windows 실제 모듈 경로 확인, Windows 역슬래시의 상위 경로 거부 확인. WSL 실제 모듈 경로·Windows 원본과 SHA256 일치·상위 경로 거부 확인. 배포 skill_actions 지문 30c877fa57c307b78b2b45e67696d164d8f58ed5681c89924cc112871852c9b2. scanner 지문 4059ca754d355a4d196968a076569023ce53bcb55112693975ea20d438e1d030. 최종 원본 지문 재확인 통과.
- 검증: 두 주소의 /api/v1/health·/api/v1/agents?limit=200·/app/ 모두 HTTP 200. Windows·WSL 새 통합 수집기가 배치/하트비트 전송 재개, 확인한 배치 rejected=0. 실제 API에서 두 머신 연결 online, Windows 데스크톱 3종 running·WSL CLI 3종 stopped 유지. local-agent/codex-unknown의 unknown은 기존 미지원 상태로 보존했다.
- 사용량: 비교 시점 기존 558행 모든 필드 불변, 총 569행(신규 11행). 운영 활동 중 생긴 신규 행은 별도 usage-new-sample.json에 보존했다. 이 대조는 기존 값 보존 확인이며 신규 행 전체의 원본별 중복 검증을 수행했다는 뜻은 아니다.
- 검사: test_scan_policy.py·test_skill_actions_connector.py·test_devin_collector.py **70 passed / 3.05초**. 예산 0/동일 시계 값 검사는 임시 DB에서 수행했다. 앞선 전체 unit 1322 passed/5 skipped는 이전 단계 결과이고 이번에 다시 실행한 수치가 아니다.
- 일시 현상: Windows 수집기가 API보다 먼저 올라와 연결 거부 재시도 2회가 있었고 19:56:43 이후 정상 accepted/rejected=0 전송으로 회복했다. 새 API 로그 두 개에 Traceback/ERROR/CRITICAL/500 일치 0건. API 실행 스크립트 예약 작업 Ready는 시작 도우미 종료 상태이고 실제 API 두 프로세스는 실행 중이다.
- 한계: HTTP 페이지 응답과 API를 확인했으며 이번에 브라우저 화면을 직접 대조하지 않았다. 실제 스킬 설치/삭제·운영 스캔 작업은 발생시키지 않았고 해당 수정은 격리 검사로 검증했다. 별도 스캔 worker 프로세스는 실행 목록에서 확인되지 않았다. 장시간·재부팅은 미검증.
- 다음 제안(미착수): T04 Claude 기본 surface/evidence 표기 정합화. 신규 기본값 claude-cli와 기존 저장값 보존 정책을 사용자에게 확인한 뒤 수행한다. T06 실제 앱 종료·재실행은 사용자 협조가 필요하고 T15는 다른 담당 변경 종료 뒤 수행한다.

## T04 / CV-04 — Claude 출처 근거 없음과 충돌 구분 (2026-12-08, Codex)

- 사용자 결정·승인: 근거 없음은 unknown, CLI·데스크톱 근거가 함께 있으면 conflict. 기존 저장값 보존, 구현·검증·서비스 반영·20/21/22 및 개인 위키 기록 승인. 앞서 제안한 빈 출처를 claude-cli로 추정하는 방향은 채택하지 않았다.
- 입력→처리→결과: 로그의 entrypoint/clientPlatform에 명시된 근거만 읽는다. CLI와 Desktop 근거를 각각 확인한다. 둘 다 있으면 conflict, 둘 다 없으면 unknown으로 보낸다. 한 종류만 있으면 기존 CLI/Desktop 분류를 유지한다. 출처 판별과 프로그램 running/stopped는 별개다.

| 관측 근거 | client_name | surface | evidence |
|---|---|---|---|
| CLI만 | claude-code | claude-cli | claude-code-cli |
| Desktop만 | claude-desktop | desktop-app | claude-desktop |
| 없음 | claude-unknown | unknown | claude-local |
| CLI·Desktop 함께 | claude-conflict | conflict | claude-origin-conflict |

- 구조·선택: scanners/claude.py의 분류에서 conflict 분기를 분리했다. source_registry.py의 Claude 기본값도 claude-unknown/unknown/claude-local로 변경하고 어댑터가 claude-conflict를 보존하도록 했다. conflict를 별도 client로 둬 unknown과 같은 agent로 합쳐 표시되지 않게 한다. evidence=claude-local은 로컬 Claude 로그라는 근거이고 CLI라는 뜻이 아니다. 이 conflict는 동일 이벤트 ID 재전송 충돌과 다른 출처 판별 상태다. 서버 필드가 문자열을 지원하므로 서버 스키마·런타임 허용 키는 확장하지 않았다.
- 기존 값: DB 과거 출처를 일괄 수정하지 않았다. 상태 파일에서 비어 있지 않은 client_name/surface/evidence는 종료 이벤트 복원에도 보존한다. 비어 있는 값만 새 기본값으로 채운다. 새로 스캔한 기록은 현재 관측 근거로 분류하며 토큰 기준선은 초기화하지 않는다.
- 화면: WorkTable·세션 표시명·AgentStatus에 `unknown · 출처 확인 불가`와 `conflict · 출처 근거 충돌`을 구분해 표시한다. 한·영 사전 키 대칭. 원시 client_name 필드에도 claude-conflict가 유지된다. UI 변경은 출처 표시이며 runtime_state에 conflict를 넣지 않는다.
- 주요 파일: connector/scanners/claude.py(판별), connector/source_registry.py(기본값·어댑터 허용), web/src/components/{WorkTable,AgentStatus}.tsx·features/sessions/model.ts·i18n/{ko,en}.ts(표시). 기존 검사 test_claude_code_collector.py·test_source_registry.py·test_local_agent_collector.py·integration/test_observability.py·sessions/model.test.ts 확장. 새 .py 생성 없음. 다른 담당 변경 보존.
- 검사 환경: Windows Python 3.12.10, HEAD e209966 + 공유 작업 트리. 관련 Python/architecture **180 passed, 1 skipped / 9.76초**, adapter contract **3 passed / 0.35초**. 전체 unit **1331 passed, 5 skipped / 80.97초**. 서로 겹치는 검사는 합산하지 않는다. 웹 전체 **334 passed(21파일)**, TypeScript·Vite build 통과. Ruff 6파일·대상 diff 검사 통과.
- 검사 내용: CLI/Desktop/근거 없음/동일 항목 내 충돌/여러 항목 간 충돌을 스캔→이벤트 어댑터까지 검사했다. state 저장·재시작→종료 이벤트에서 옛 값 보존과 빈 값 unknown을 검사했다. 통합 수집기 출처 보존, 임시 DB/API에서 unknown/conflict 유지·옛 agent 불변·runtime_state와 분리, 화면 라벨 차이를 검사했다. 운영 DB에 가짜 conflict 이벤트를 넣지 않았다.
- 서비스: 20:28 KST Windows 통합 수집기와 WSL agentcenter-demo-collector.service만 재시작. WSL에는 source_registry.py와 scanners/claude.py 두 파일만 복사했고 이전 배포본과 diff가 이번 T04 변경만임을 확인했다. WSL PID 1498, Windows 본체 28540. Windows Codex PID 13412/23336·WSL Codex PID 402 유지. API는 코드 변경이 없어 재시작하지 않았고 웹 dist는 빌드 갱신. CLI·앱·환경·자동 시작 정책·사용량 기준선 변경 및 커밋 없음.
- 운영 확인: 두 API 주소 health·agents·app 모두 200. 실제 제공 JS/CSS 200 및 JS의 conflict 분류·한글 문구 포함 확인. 두 머신 online, Windows Desktop 3종 running·WSL CLI 3종 stopped 유지. 새 Windows host_metric accepted=1, WSL 배치 accepted=1/rejected=0 확인. 실제 스캔은 Windows Claude Desktop 1개·WSL Claude 세션 0개였고 실제 conflict 표본은 없어 모형/임시 API로 검증했다.
- 보존 대조: 백업 시 usage 610행은 비교 시점 616행 중 모든 필드 불변. 신규 6행은 별도 운영 활동으로 취급하며 원본별 전체 중복 검증을 했다는 뜻은 아니다. 기존 agent 10행의 client_name/surface/provider_family 불변 확인.
- 백업·증거: data/local-demo/evidence/t04-20261208/에 SQLite backup DB·사용량·상태·적용 소스 지문·API·로그·after.json. WSL /home/playdata/.local/share/agentcenter-demo/backups/t04-20261208/에 실제 이전 코드·상태·diff·applied.json. 검사 로그 data/test-runs/t04-final2.log 및 t04-unit-all.log. Windows 소스 사본은 적용할 코드이며 이전 실행본 사본으로 표기하지 않는다.
- 한계·후속: 실제 충돌 로그의 운영 전환·브라우저 직접 시각 대조·장시간·재부팅 미검증. UI 다른 담당 변경과 함께 현재 작업 트리 기준으로 빌드/검사했다. T03의 과거 정체 미재현 상태는 유지한다. 다음 TODO는 사용자 지정 후 수행한다.


## T01 — 실행·배포 기준 대조 (2026-12-08, 검사 재실행 없음)

- 사용자 승인: 읽기 전용 현황 확인과 문서/위키 기록만. 기준 브랜치 khj, HEAD `e209966a179c19a1dd37026c8f7df2dd19d882f6`, 20:35~20:38 KST. 53 수정+10 미추적=63파일. 관련 소스/산출물 376파일은 관찰 구간 내용 변화 0건.
- Windows API 본체 24152/25244, 통합 28540, 전용 Codex 23336. WSL 통합 1498/전용 402 active. 경로와 기동 시각·리스너를 확인했으나 메모리 내 모듈 지문을 확인한 것은 아니다.
- WSL Python 파일 42/42 일치. 아래 표는 현재 디스크의 Windows 원본/WSL 배포본 양쪽에서 같은 SHA256이다.
- node 본체 원본 SHA dbc537e289ddf96771bde3e34a0e4339a4be0f0652714a43af685faefee8e125, 배포 SHA 64ad9fabf837f4f6b692c61cc4c3a9099369b555ba7e2a6279f9a1d2021dd09b. 보조 verify_codex_appserver.mjs는 원본 3b6351a8ae31bf32f92b0108f518a1c78f57aa3d10e91e4de002859820a7b323, 배포 79becae2fb7aa657c8cdbad4e8c8706ac3ed0c15c1e134adec38776a48ee1ea6. 둘 다 줄바꿈 정규화 후 텍스트 일치. 모델 요청 허용/1440분 구성은 유지했다.
- 실제 /app/ index와 참조 JS/CSS는 프로젝트 web/dist와 바이트 일치. 재빌드/브라우저 시각 검사는 하지 않았다.
- T04의 1331 unit/334 web 통과 이후 일별 날짜 변경(usage.py, test_usage_local_day.py)이 추가됐다. 20번의 별도 5단위+1통합 통과 기록과 20:34 반영은 참고 근거이며 T01 재검증 결과가 아니다.
- CV-14는 사용자 확인에 따라 Antigravity 진행 중. 완료 인수인계와 코드 동결 뒤 최종 전체 검사가 필요하다. 과거 이력은 보존한다.

| 파일 | Windows 원본 = WSL 배포 SHA256 | 결과 |
|---|---|---|
| `connector/__init__.py` | `ed8dc4968daba7a2645c568a568cbeb071493fcdaecfcb920b99fa72a1fc24e9` | 일치 |
| `connector/adapters/__init__.py` | `014d1710cb781df25ff121499233f7467511cb22384842e3e7c66acc465ac0fc` | 일치 |
| `connector/adapters/claude_code.py` | `465d8ba7badce9fe5a3e541d5171acb715ac6b981778b0e84e410c8ec7b6314c` | 일치 |
| `connector/adapters/codex.py` | `6f8c8e6aa7da0534da187ed54fe12b13c7e4a6b7a45cf2c8ce4cd1622ec6b88b` | 일치 |
| `connector/adapters/devin.py` | `5d18ba87742c87352cbfad585e8a428924b2b41dbd671f43ad43915ebb018568` | 일치 |
| `connector/adapters/gemini.py` | `bc92d5c62a7682378944556d72890b88635b25b16f3dc5129e95dcf0477cf761` | 일치 |
| `connector/adapters/local_agent.py` | `65db132758305ebe9e1389c439c4b8e1883cc6f35825b3458138636414468a67` | 일치 |
| `connector/claude_code_collector.py` | `351c19872abc8c8fcaff32ee35248416728a27271321739e12e2e65c4cb6d02c` | 일치 |
| `connector/codex_collector.py` | `0e0cea50e8b91c0c924624bd88ed7f66ac466ae784c6dc96ec9e17992d31b8f0` | 일치 |
| `connector/collector_common.py` | `6707b8a99b9454eed4692654c1a8f976b1de3123ada91eff0bf8fd37e5b60e3f` | 일치 |
| `connector/devin_collector.py` | `79fa6440e2d46b670be32869118a7b7f0be45d85618062bf9c9b160ef9affa5d` | 일치 |
| `connector/gemini_collector.py` | `66b91f74335c6551bd09b55adb079f8c4b1909d637cdf61cebf6582a5cf99f76` | 일치 |
| `connector/local_agent_collector.py` | `dbc72b6b04e28c93a9c8c34616f11e88d59fd3dd236f10e1ff818b5bc8142aae` | 일치 |
| `connector/local_session_sources.py` | `30305607fb34c8e9ff0138c00b4fbc68ac06b323215e801dc7ff62c91f61f9c5` | 일치 |
| `connector/pc_collector.py` | `72cce4c4209e7d4e11c5c65a93937f170b9c64241236f7ce5e6f65182e549df5` | 일치 |
| `connector/pc_config.py` | `1dfd3d14ffc6dfd04f21b73beff0fe002b723bb027a12a71573942c44e222e67` | 일치 |
| `connector/phosphor/__init__.py` | `e5e618df0c3d1198a6771a7dc1ec38d862e3026aa0a916fc91213923940c7ff6` | 일치 |
| `connector/phosphor/_core.py` | `b0c75ffe111398969f50964f908337f0e6b9fe7f3c42ab6a0efe957405151f65` | 일치 |
| `connector/phosphor/accounts.py` | `bfbd990ce333734ed8056ec064d5da129bc0b1fcbfaf18b53df6cc3d0f6b7302` | 일치 |
| `connector/phosphor/authrefresh.py` | `6b7659dd2e1869277f99481cde16cb42815b5f4917375573e579216a52fe2b9a` | 일치 |
| `connector/phosphor/catalog.py` | `8dc673fbbe8a4ed9db680ebe190f7e513b2b240d4e01db310858aa4a483b2e6e` | 일치 |
| `connector/phosphor/collector.py` | `347af3a87f315ba91b10cef2f4a870f24a443f5dc586f9ea33698add4eb09ed1` | 일치 |
| `connector/phosphor/devstats.py` | `c84f2c11e3fc7c5c720102a02f1a6ed5bea04f492588b7c3b7feeaca40aca417` | 일치 |
| `connector/phosphor/extra_sources.py` | `03b7c2b4e3f650fd10e734be1396501bf4752169e9f84eddd3094a1dbf4643d8` | 일치 |
| `connector/phosphor/http.py` | `cd330c60a3258b47534c4f7e5387c701c67445efd8713ef0c1fe74b3606ff79c` | 일치 |
| `connector/phosphor/keychain.py` | `2f85021165917d02ea50c71d25b1fb0cb92e330879ebeeb548a8dcf3e4bfe21d` | 일치 |
| `connector/phosphor/logscanner.py` | `97a7c2b61e6ac1c89e887243eabb86664be6f8ad2bd3e3b437da46e21078f06b` | 일치 |
| `connector/phosphor/models.py` | `5dc16c12a4351e4947278f7121225a18c6f6c8571a3a4a6f2f44cc51f99d527c` | 일치 |
| `connector/phosphor/pricing.py` | `0783fc74e534f0b47483a1aa02e9e05ea72702ae81152f8ef12d43f73c044ecf` | 일치 |
| `connector/phosphor/registry.py` | `1e2a7ab6cd6fac22837988ee2e7a5aaa0249b928aab60c2375c9409599a47f71` | 일치 |
| `connector/phosphor/shell.py` | `693e5c2c95d7397b677007e3c5d6abac62bf647ebdb3eed001a3333afd52ef72` | 일치 |
| `connector/phosphor/sources/__init__.py` | `59261b1c02ad996f3394a84d46681a8dd47e3015821436bbf08a6899f0108de3` | 일치 |
| `connector/phosphor/sources/native.py` | `72c90b12d2b3cfbfb07f4a29f6ad21fd2b94ce5b20c29785c333b4ed62bc5189` | 일치 |
| `connector/process_snapshot.py` | `7da4cb822af5d0b6ca2f603b4928398321eda11fa0debb0e6615c89f279eb84d` | 일치 |
| `connector/scanners/__init__.py` | `f8591b3218e0776cf5fdebf2e4aed6ba794357574b4ddc616cfb692c3d14ec70` | 일치 |
| `connector/scanners/claude.py` | `2d737cab8aa46eebb6061980532325921a3d6fb612831021f47cb9eb6f5fb671` | 일치 |
| `connector/scanners/codex.py` | `c4ee7c2a6b24f6ebd9c957cf760e679a0057ae03c27eec9ff30c8c69a43ba9df` | 일치 |
| `connector/scanners/gemini.py` | `5c49bc698161615b3d3dcbf394d0a19148cfcfcbd1ffdd31b312d9b63d73b6ae` | 일치 |
| `connector/skill_actions.py` | `30c877fa57c307b78b2b45e67696d164d8f58ed5681c89924cc112871852c9b2` | 일치 |
| `connector/skill_inventory.py` | `44d29b22c753758d337f5aa9ffcad307f215cbf95ee9ce91d893d798127a149e` | 일치 |
| `connector/skill_ops.py` | `2298dd2f256f287a9f9ca9c01b1bde441d96afeb857467ceca56d45dc089caa0` | 일치 |
| `connector/source_registry.py` | `89439ffd8f6b319bb0f5331c1bee1e145c9a19370d6d1698ff7ef8ae0a6b80e2` | 일치 |

- 한계: 지문은 디스크 스냅샷이다. 실행 메모리의 동일성·향후 다른 모델 변경 없음·의존성/전 배포 환경 동일성·기능 정상 전체를 입증하지 않는다. 코드/서비스/상태/DB를 수정하지 않았고 검사도 실행하지 않았다. 상세 경로·담당·Git 목록은 [20번](20_로컬수집기_demo_기능구현.md), T15 선행 조건은 [22번](22_demo_TODO_list.md).


### CV-14 진행 기록 — 세션 타이틀 1단계 Claude (2026-12-08 20:44)

- 상태: CV-14는 2026-12-09에 2~4단계까지 **완료**되었다. (아래 2026-12-09 완료 기록 참조)
- 코드: `connector/scanners/claude.py`의 `_claude_custom_title()`이 custom-title.json과 로그의 마지막 `custom-title`을 첫 프롬프트보다 우선한다. 이름만 바뀐 옛 세션도 생존 판정에 포함된다.
- 자동 검사(PT): `tests/unit/test_claude_code_collector.py` 신규 3건(마지막 이름 우선·json 우선과 폴백·이름만 바꾼 옛 세션) 포함 관련 3파일 156 passed, ruff 통과. 전체 unit·웹 검사는 이번에 실행하지 않았다.
- 미검증: 실제 로컬 데이터 실측, 서비스 반영 후 `/api/v1/events` payload.title 및 화면 대조(재시작 승인 대기).


## T06 Windows·WSL Codex 실행·종료 실측 — PT-10 (2026-12-08, Claude)

| 항목 | 결과 |
|---|---|
| PT-10 | 앱 단독·WSL CLI 단독·동시·CLI 종료(WSL) 통과. **Windows npm CLI 실행·종료 통과(2026-12-09, `codex.cmd`, 각 약 16초 안에 반영, 20번 T06b)**. **앱 종료·재실행 통과(2026-12-09, 트레이 완전 종료 후 약 22초에 stopped, 재실행 후 약 11초에 running 복귀, 20번 T06c)**. 관측 만료·화면 확인은 미검증 |
| 신규 발견 | `/api/v1/agents`에 `codex`가 수집기별로 2건(Windows stopped / WSL running). 병합 규칙 없음 — 20번 "T06" 참조 |

증거: `data/test-runs/t06_watch.csv`(감시 로그, 주의: 첫 항목만 기록해 WSL 값이 빠진 구간 있음). 코드 변경 없음.

## 1209-AGY-USAGE — Antigravity 모델별 토큰 수집 검증 (2026-12-09, Codex)

**상태: 구현·관련 검사 통과, 전체 저장소 검사는 실패 3건을 포함함. 운영 서비스 미반영.** 환경은 Windows Python 3.12.10, khj / f34c191 + 공유 작업 트리다. 검사 도중 다른 담당의 Codex 제목·서버 세션·웹 변경이 존재하므로 완전 동결된 릴리스 검사로 해석하지 않는다.

| 범위 | 결과·근거 |
|---|---|
| 관련 8파일 | **284 passed, 1 skipped / 25.12초**. Gemini·LocalAgent·Claude·SourceRegistry·Devin 단위 검사, 어댑터 계약, 관측 통합, 계층 검사. `data/test-runs/agy-1209-related.log` |
| 전체 Python | **1573 passed, 3 failed, 6 skipped / 204.81초**. unit+integration+contract+architecture. `data/test-runs/agy-1209-full.log`, `agy-1209-full.xml` |
| 정적 검사 | 이번 코드·검사 7파일 Ruff check 및 대상 git diff --check 통과. 웹 미수정이므로 웹 검사·빌드 재실행 없음 |
| 실제 원본 읽기 | Windows 앱 2.38.0·CLI 1.5.23 및 WSL CLI 1.5.26. 새 모델 호출·운영 서버 전송 없이 토큰/모델 메타데이터만 대조. 앱 혼합 Gemini/Claude 세션 원본→가짜 전송 합계 일치, 두 번째 스캔 사용량 0 |

서로 겹치는 검사 수는 합산하지 않는다. 첫 검사 수집 중 새 테스트의 pytest import 누락으로 NameError가 나서 수정했다. 이후 4개 수집기 검사에서는 268 passed/1 failed/2 skipped였고, 실패는 아래 Codex 제목 검사다. 초기 Ruff의 import 정렬·행 길이 4건은 수정해 최종 통과했다.

### 신규 검증 내용

- 실제 번호 구조를 본뜬 가상 Protobuf/SQLite로 앱·CLI 양쪽의 Gemini+Claude 혼합 모델, 캐시 포함 입력 변환, 캐시 쓰기, 추론 중복 없음, 모델 미상 분리, 메시지 없음과 proto3 기본 0을 검사했다.
- 응답 ID 중복·충돌, ID 없는 행, 출력 합계 불일치, 잘린 바이트/정수/외부 메시지·중복 필드·잘못된 형식·범위 초과를 검사했다. 불완전 세션 합계를 마지막 모델에 넘기지 않는다.
- 행·전체 바이트·개별 행·모델 수 상한, 1,005개 생성 기록의 모델별 상태 묶음, 미체크포인트 WAL 읽기·트랜잭션 종료를 검사했다.
- 재스캔·디스크 상태 복원·Gemini→Claude→Gemini 변경, 네트워크 실패·HTTP 200 내부 부분 거부 재시도, 원본 누적값 감소 뒤 증가분, 통합 계량 허용/억제와 출처 보존을 검사했다.
- 실제 임시 DB/API까지 앱·CLI 두 출처를 각각 연결해 Gemini 총 180·Claude 총 47·전체 227, 캐시 90, usage 2행을 확인했다. 재시작·수용 배치 재전송 뒤에도 합계가 같았다. by_model은 분리되지만 기존 도구 provider_family=google은 유지한다(T19 별도).

### 전체 검사 실패와 관계 확인

1. `tests/unit/test_codex_collector.py::test_catalog_join_fills_fields_from_stale_rollout`: 다른 담당의 제목 우선순위 변경은 catalog title을 반환하고 기존 검사는 joined task를 기대한다. **HEAD의 수정 전 collector_common을 메모리에서 로드해도 같은 실패**를 재현했다. `agy-1209-baseline.log`. 해당 소스·검사는 수정하지 않았다.
2. `tests/unit/test_collector_status.py::test_machine_latest_connector_wins`: 전체 실행에서 최신 보고 대신 이전 보고를 반환했다. 수정 전 공통 엔진을 사용한 단독 검사에서는 통과해 **재현 조건·원인은 미확정**이다. 시간/정렬 경계 가설은 확정 사실이 아니다. 해당 라우터·저장소는 이번 작업에서 수정하지 않았다.
3. `tests/contract/test_asset_apis_contract.py::test_asset_detail_versions_newest_first`: 버전 최신순 불일치. 수정 전 공통 엔진으로 단독 반복 시 통과와 실패를 모두 확인했다(`agy-1209-baseline-ties.log`, 3회 결과 [0,1,0], asset 실패 1회). 이번 변경이 없는 경로에서도 재현되며 시간/ID 정렬 문제의 상세 원인은 후속 조사다.

`agy-1209-baseline-other.log`에는 두 최신순 검사의 단독 통과가 있다. 같은 프로세스에서 pytest.main을 반복한 보조 조사에는 이전 캡처 스트림이 닫혀 logging 오류가 동반됐다. 이는 전체 검사 결과가 아니며 보조 재현 로그의 한계로 남긴다. 전체 검사를 통과로 승격하거나 반복 실행 수를 합산하지 않는다.

### 재실행 방법과 한계

실행 폴더 `C:/TeamProject_2/agentcenter`에서 TEMP/TMP를 `data/test-runs`로 지정하고 `.venv/Scripts/python.exe -B -X utf8 -m pytest -p no:cacheprovider --basetemp <새 임시 경로> -q tests/unit tests/integration tests/contract tests/architecture`를 실행한다. 위 전체 결과에는 실패 3건이 있으며, 성공 확인은 종료 코드·실패 목록·JUnit을 함께 본다.

검증 상태는 **수집 코드와 격리 경로 확인**이다. Windows/WSL 배포·실제 사용량 상태·env·서비스 재시작·운영 원본→DB/API/브라우저는 수행하지 않았다. CLI의 실제 Claude 표본, 장시간·재부팅·모델 미상 후 보정·과거 일별 복원은 미검증이다. 계량 Run은 완료 상태의 모델별 누적 묶음이므로 기존 실행 내역/완료 Run 집계에 포함될 수 있다. 요청 수·성공률을 실제 사용자 작업 수로 해석하지 않도록 서비스 반영 전에 표시 정책도 검토해야 한다. 상세 구현과 반영 조건은 [20번](20_로컬수집기_demo_기능구현.md)의 1209-AGY-USAGE를 따른다.

## 1209-AGY-USAGE 사전 확인 — 모델별 기준선·집계 영향 (2026-12-09)

**확인 결과: 서비스 반영 차단 사유 2종을 재현했다.** 수집 코드·운영 서비스·설정·실제 상태·운영 DB 쓰기 없음. 별도의 전체 pytest 재실행은 하지 않았으며 이전 실패 3건을 해결했다고 표시하지 않는다.

- 모형 비교: 기준선 없음 → 과거 2건 전송. 모델별 turn_usage/turn_seen_usage와 세션 총량·resid=0 → 초기 사용량 0, 상태 직렬화 복원 뒤 Gemini의 새 [11,6,2]만 Gemini로 전송.
- 전환 사이 활동: resid_*만 과거 총량으로 채우고 첫 스캔에 이미 Gemini 증가분이 있을 때 Claude로 잘못 귀속됨을 assertion으로 재현. 모델별 기준선은 같은 조건에서 Gemini 귀속.
- 기존 상태 정리: ended=true·last_push=31일 전 기준선 복사본이 save_state에서 제거됨. 재활성화 모형에서 과거 사용량 2건 재전송. 기준선 영속 수명 설계 미완료.
- 임시 Store/FastAPI TestClient: 실제 업무 Run 3개(성공1·실패1·진행1) → 올바른 기준선만 적용해도 전체5·완료3·성공률75%(이전50%)·해당 세션 run_count3(이전1). 사용량 행은 이 단계에서 0. 활성 세션1·전체 세션3 유지.
- 실제 web/src/api/metrics.ts successStats 및 WorkTable.tsx toWorkRow 함수 본문을 Node 내장 TypeScript 타입 제거 후 위 임시 API 응답에 적용: 성공률50→75%, 종료 행2→4, 계량용 종료 행2 확인. 번역/스타일 함수는 대체했고 실제 브라우저 렌더링은 하지 않았다.
- 코드 대조: is_accounting이 봉투/서버에 분류로 저장되지 않음. /runs·세션 run_count·WorkTable·successStats가 계량 Run을 제외하지 않음. KPI의 LLM 요청수는 usage totals.records이며 실제 생성 호출 수가 아님.
- 실제 읽기: Windows 상태의 gemini 세션2·WSL4, 모델별 기준선 없음, 계량 허용 claude만. 운영 Antigravity 사용량·계량 Run 모두0건(조회 시점). 실제 원본/상태는 변경하지 않음.
- 검사 도구 한계: 최초 임시 폴더 정리에서 Windows DB 잠금(WinError32)이 발생해 자동 삭제하지 않는 새 임시 경로로 재검증했다. 설치 TypeScript 라이브러리 경로가 없어 Node 내장 타입 제거로 전환했으며 실서비스 빌드/설치는 하지 않았다.

새 근거: [결과 JSON](C:/TeamProject_2/agentcenter/data/test-runs/agy-preflight-1209.json), [임시 검사 로그](C:/TeamProject_2/agentcenter/data/test-runs/agy-preflight-1209.log). 상세 표·권고는 [20번 후속](20_로컬수집기_demo_기능구현.md)에 있다. 이 확인은 구현 검사의 통과를 취소하는 것이 아니라, 서비스 반영 전에 확인한 제품 집계·기준선 수명 결함을 추가한 것이다.

## 1209-AGY-USAGE 후속 수정 검증 — 계량/업무 분리·지속 원장 (2026-12-09)

**범위:** 사용자 일괄 승인에 따른 수집·사용량 저장·요청수 라벨·자동 검사·동일 문서/위키 기록. 서비스·실제 env·수집 상태·운영 DB·배포·재시작·커밋은 미반영. Windows Python3.12.10, khj/f34c191 + 다른 담당 변경이 공존하는 공유 작업 트리다.

| 검사 | 직접 확인한 결과 |
|---|---|
| 최신 관련9파일 | **365 passed, 3 skipped / 28.65초**. Gemini·LocalAgent·Claude·Codex·SourceRegistry·Devin 단위, 어댑터 계약, 관측 통합, 계층 검사. agy-v2-final.log/xml |
| 사용량 정렬 보완 | **49 passed, 1 skipped / 26.51초**. observability_fixes + 관측 통합. 같은 저장 시각/역방향 UUID에도 receive_cursor 순으로 비용/사용량이 조회됨 |
| 웹 전체 | **335 passed, 21파일**, tsc --noEmit 통과. 사용량 수집 건수 라벨 한·영 검사 포함 |
| 격리 웹 빌드 | npm run build -- --outDir ../data/test-runs/agy-v2-web-dist 통과. 운영 web/dist를 덮지 않음 |
| 실제 원본 준비 | 앱·CLI 원본으로 Windows 모델별 기준선25개·WSL2개 메모리 준비. 실제 혼합 모델 + 모의 증가분 [11,6,2]을 가짜 전송기로 확인. 새 모델 요청·실제 HTTP·원본 상태 쓰기0 |
| 정적 검사 | 이번 수집·서버·검사15파일 Ruff 및 대상 git diff --check 통과. 다른 담당 문서의 공백 오류 등은 별도 이력으로 구분 |

관련/전체/정렬 검사는 겹치므로 수를 합산하지 않는다. 최신 관련 검사 뒤 사용량 조회의 동률 정렬만 보완했고, 해당49개와 최종 전체 검사에 포함했다. 별도의 Postgres 실기 검사는 하지 않았다.

### 신규 핵심 검증

- 기준선만 적용해도 사용자 업무 Run3·completed1·failed1·성공률50%·세션3·각 세션 run_count1 보존. 시작 사용량0, 다음 Gemini 증가분만 사용량1행/총17로 저장. 계량용 completed/별도 Run ID 없음.
- 앱·CLI 가상 원본→스캐너→엔진→실제 임시 DB/API에서 Gemini180·Claude47을 한 세션 Run의 사용량 모델 스냅샷으로 분리. 업무의 마지막 모델은 Claude이며 과거 Gemini 집계는 유지됨. 수용 배치 재전송/재시작 후 중복0.
- 기존 스키마의 nullable response_model 컬럼 추가·기존 행 ID/토큰 보존·마이그레이션11 멱등 확인. 기존 NULL 모델 행의 종전 폴백 유지, 임의 백필 없음.
- 31일 종료 관측 정리 뒤 지속 모델별 원장 보존·재시작/재활성화에서 과거 사용량0. 비활성 원본 전체 읽기, 실패 시 준비 중단, 준비 재호출로 전환 뒤 새 모델 사용량을 제외하지 않음.
- 시작 캡처와 첫 수집 사이 Gemini 증가분, 이후 최초 Claude 사용, 원본 누적 역행 뒤 재증가, 네트워크 실패·ACK 소실/재시작/원본 증가, 모델별 부분 ACK·고정 봉투 재전송, 디스크 선저장 실패 시 HTTP 차단, 비정상 ACK 보존.
- 손상된 JSON/원장 형식을 빈 기준선으로 초기화하지 않고 오류로 중단. 기존 Devin의 corrupt state 기대도 이 동작으로 변경. 지연된 사용량 봉투가 title/doing/project/requested_model을 복원하지 않게 제외.
- 계량 허용 안 된 소스는 계속 억제. 실제 원본 준비 함수는 계량 설정을 바꾸지 않고 메모리만 갱신한다.

### 전체 실행과 발견한 실패

첫 전체 unit+integration+contract+architecture는 **1585 passed, 4 failed, 6 skipped /258.69초**였다(agy-v2-full.log/xml). 실패는 다음과 같았다.

1. test_usage_cost_rejects_non_numeric: 비용 검증 자체가 아니라 같은 created_at에 저장된2행을 UUID로 정렬해 마지막 비용 행이 뒤집혔다. 실패 DB에서 동일시각·receive_cursor2가1보다 먼저 나옴을 직접 확인. 사용량 조회에 이벤트 수신 순번 보조 정렬을 추가하고 회귀 검사 및49개 검사를 통과했다.
2. test_conflict_check_stale_snapshot_limitation: 새 snapshot의 최신순 판단에서 stale_snapshot이 빠짐. 이번 수정 파일이 아닌 충돌 검사 경로이며 원인 상세는 후속 조사다.
3. test_session_title_persisted_updated_and_returned_by_api: 다른 담당이 추가한 tests/integration/test_session_title.py에서 TestClient lifespan 미진입으로 app.state.store가 없음. 파일을 임의 수정하지 않았다.
4. test_asset_detail_versions_newest_first: 자산 버전 최신순 기대 불일치. 앞선 작업에서도 수정 전 공통 엔진에서 통과/실패 혼재했던 별도 정렬 경로다. 이번에 수정하지 않았다.

정렬 보완 뒤 최종 전체 실행은 agy-v2-full-final.log/xml에 남겼으며 아래 최종 판정을 따른다. 다른 담당 파일이 검사 중 추가·수정되는 공유 트리이므로 릴리스 코드 동결/최종 배포 검증을 뜻하지 않는다.

### 서비스 경계와 재검증 조건

운영 데모 DB를 읽기 전용으로 조회해 **usage_records.response_model 없음·마이그레이션11 기록0**을 확인했다. 실제 schema/collector 반영을 하지 않았다는 확인이다. 서버 스키마11/사용량 저장을 먼저 반영해야 새 수집기가 보내는 모델 스냅샷이 영속 저장된다. 원본 상태 백업과 대상 수집기 정지/상태 락, 별도 기준선 복사본 대조 뒤 승인된 운영 적용이 필요하다.

실제 운영 원본→DB/API/브라우저·장기 실제 동작·PostgreSQL 실기·실제 CLI Claude 표본·미상 모델 사후 재귀속은 미검증이다. 실제 호출 수는 복원하지 않고 사용량 수집 건수로 표시했다. 실제 원본에 대한 기준선 읽기는 앱2.38.0/Windows CLI1.5.23/WSL CLI1.5.26 범위다. 최초 실측 보조 명령의 import 경로가 빠진 것은 sys.path/작업 경로를 지정한 뒤 수정했다. 서비스 호출은 발생하지 않았다.

재실행은 프로젝트에서 TEMP/TMP를 data/test-runs로 지정하고 .venv/Scripts/python.exe -B -X utf8 -m pytest -p no:cacheprovider --basetemp <새경로> -q tests/unit tests/integration tests/contract tests/architecture. 성공 판정은 종료 코드·실패 목록·JUnit을 함께 확인한다. [실제 표본 요약](C:/TeamProject_2/agentcenter/data/test-runs/agy-v2-live-summary.json), [20번 구현](20_로컬수집기_demo_기능구현.md), [22번 상태](22_demo_TODO_list.md).

### 후속 수정 최종 판정 (2026-12-09)

- **최종 전체:1591 passed,3 failed,6 skipped /260.55초.** agy-v2-full-final.log/xml. 신규 ACK4개와 사용량 동률 정렬 회귀를 포함한1600개 수집 결과다. 전체 통과 아님.
- 남은 실패: tests/unit/test_asset_version.py::test_latest_asset_versions_picks_newest, tests/contract/test_asset_apis_contract.py::test_asset_detail_versions_newest_first(자산 최신순2건), tests/integration/test_session_title.py::test_session_title_persisted_updated_and_returned_by_api(TestClient 초기화/lifespan1건). 이 파일/해당 제품 경로를 이번 작업에서 수정하지 않았다.
- 첫 전체에서 실패한 사용량 비용 행 순서는 수정 후 관련49개와 최종 전체에서 통과했다. 충돌 검사 stale_snapshot은 최종에서 통과했으나 별도 원인을 해결했다고 선언하지 않는다. 다른 실행의 결과를 합산하지 않는다.
- **이 요청의 구현·검증 수행은 완료, 서비스는 미반영.** 최신 관련365 passed/3 skipped, 웹335 passed, 타입 검사·격리 빌드·Ruff·대상코드 diff검사 통과. 운영 DB 신규 모델 컬럼/마이그레이션11 미적용을 읽기 전용 확인했다.
- 실제 반영 전: 공유 코드 동결·남은 회귀 실패 인계/정리 → 서버 스키마11/모델 저장 먼저 → 상태 백업/쓰기 락·기준선 복사본 검증 → 별도 승인된 실제 적용/화면 대조. 사용자 요청 없이 커밋·서비스 반영은 하지 않았다.

## 1209 잔여 실패 3건 — 재현·수정·검증

### 자산 최신순 2건

기존 검사는 연속 저장 시각이 다르면 통과해 간헐적으로 실패했다. 시각을 고정하고 새 UUID를 이전 UUID보다 작게 강제하자 단위 검사(동률/5초 역행)2개와 API 계약1개가 수정 전 모두 실패했다. 재현 로그: [fix3-repro.log](C:/TeamProject_2/agentcenter/data/test-runs/fix3-repro.log). 잠금 아래 자산별 단조 증가 생성 시각을 부여한 후 모두 통과했다. 기존 버전 행은 수정하지 않는다. 목록 커서 다음 페이지·동시 두 Store/4스레드8버전·연결 재개도 확인했다.

### 세션 제목 검사 초기화

TestClient를 context 밖에서 사용해 app.state.store가 없던 실패를 재현했다. context를 적용한 뒤에는 공통 사용자 쿠키 때문에 수집 POST가 사용자 권한으로 해석돼403이 났다. POST의 커넥터 인증과 GET의 사용자 인증을 분리하자 payload 밖 client_name으로 인해 unresolved인 계약 오류가 드러났다. 실제 계약대로 payload.client_name을 전달하고 무효 프로젝트 주장을 제거했다. 최초 제목·이름 변경 모두 accepted와 API 반환을 확인했다. 제품 인증·초기화 코드는 완화하지 않았다.

### 관련 검사와 실행 환경

- Windows/Python3.12, 현재 공유 저장소 C:/TeamProject_2/agentcenter. 관련 검사5파일 **31 passed/10.42초**. Ruff4파일·대상코드 diff 검사 통과.
- 명령: `.venv/Scripts/python.exe -m pytest tests/unit/test_asset_version.py tests/contract/test_asset_apis_contract.py tests/integration/test_session_title.py tests/integration/test_asset_import.py tests/unit/test_asset_search.py -q --tb=short --basetemp=data/test-runs/fix3-related3-tmp -p no:cacheprovider --junitxml=data/test-runs/fix3-related.xml`.
- 기본 Windows 임시 경로 접근이 거부돼 저장소의 별도 basetemp를 지정했다. 기존 증거 경로를 삭제하지 않고 새 경로로 실행했다. 증거: [관련 로그](C:/TeamProject_2/agentcenter/data/test-runs/fix3-related.log), [관련 JUnit](C:/TeamProject_2/agentcenter/data/test-runs/fix3-related.xml).
- 전체 명령: `.venv/Scripts/python.exe -m pytest -q --tb=short --basetemp=data/test-runs/fix3-full-tmp -p no:cacheprovider --junitxml=data/test-runs/fix3-full.xml`. 최신 결과는 아래 최종 판정에 기록한다.
- 서버/수집 서비스 배포·재시작·운영 DB/상태/설정 변경은 하지 않았다. 실제 운영 화면·장기 운영·실제 CLI Claude·PostgreSQL 실기와 과거 동률 버전 생성 순서 복원은 검증 범위 밖이다.

### 첫 전체 결과와 추가 보완

- 첫 전체 fix3-full.log/xml: **1610 passed/6 failed/6 skipped,246.12초**. 요청한 자산2·세션 제목1은 모두 통과했다. 공유 트리에 추가된 검사도 포함하므로 이전1600개와 총수가 다르다.
- 나머지 실패: 기본 cp949로 한글 소스를 읽은 계층 검사1건(UTF-8 단독 실행 통과), 스냅샷 최신순/오래된 스냅샷 판정2건(동률 received_at에서 UUID 역순), 사용량 요약 비용 함수 호출3건(TypeError: unexpected keyword argument inp).
- 스냅샷 생성 시 조직/머신별 직렬화·시각 보정, 비용 함수는 TokenUsage 객체와 모델을 전달하도록 수정했다. 합성 가격표로 캐시를 입력에서 빼고 캐시 요금에 한 번만 반영하는 계산도 확인했다. 다른 담당의 제공자/모델 집계 변경은 보존했다.
- 중간 확장 검사에서 테스트용 고정 ID를 설치 항목도 소비해 StopIteration이 났다. ID 네 개(스냅샷2/설치항목2)를 준비한 뒤 재검사했다. 제품 버그로 기록하지 않는다.
- 수정 뒤 추가3파일 **54 passed/1 skipped,14.23초**: tests/unit/test_inventory.py, tests/integration/test_conflict_merge.py, tests/integration/test_observability.py. [로그](C:/TeamProject_2/agentcenter/data/test-runs/fix3-extra-final.log), [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/fix3-extra-final.xml). 원래 관련31개와 일부 겹치므로 합산하지 않는다.
- 최종 전체는 TEMP/TMP=data/test-runs, Python `-B -X utf8`, `--basetemp=data/test-runs/fix3-full-final-tmp`로 실행했다. 근거는 fix3-full-final.log/xml이며 결과는 아래 최종 판정을 따른다. Ruff9파일·대상코드 diff 검사 통과.


## 2026-12-09 CV-14 · T16 · T19 후속 · 비용 표시 보완 검증 기록

- **CV-14 테스트 추가:**
  - `tests/unit/test_codex_collector.py`: `test_scan_codex_filters_system_preamble_and_falls_back_to_catalog_title` 추가.
  - `tests/integration/test_session_title.py` (신규): `agent_sessions.title` 저장·갱신, `GET /api/v1/sessions` 반환, 마이그레이션 v10 검증 추가.
  - `web/src/features/sessions/model.test.ts`: `session.title` 우선 및 오염 문구 폴백 검증 추가.
- **T19 후속 단위 테스트:**
  - `tests/unit/test_source_registry.py`: `test_infer_model_provider` 추가 (`20 passed`).
- **최종 실행 결과 (2026-12-09):**
  - `ruff check` (수정/신규 Python 파일 전체): **All checks passed!**
  - `web`: `tsc --noEmit` 오류 0, `vitest run` **21개 파일 335 passed**, `vite build` 통과.
  - 전체 `pytest` 일괄 실행은 `1208-T15` 마감 통합 검증 단계에서 수행 예정.

### 운영 상태 읽기 전용 재확인 — 이전 미적용 기록 보정

2026-12-09 이번 후속 작업 중 운영 데모 DB를 sqlite mode=ro로 재조회하니 response_model 컬럼과 마이그레이션11이 이미 존재했다. 기록 시각은 **2026-12-09 10:14:30 KST**다. 앞선 미적용/컬럼 없음 확인은 당시 이력이며 현재 상태를 뜻하지 않는다. 이 작업에서는 운영 DB를 Store로 열거나 마이그레이션/서비스 재시작/설정·실제 상태 변경 명령을 실행하지 않았다. 변경 주체와 경위는 미확인이다. Windows uvicorn 프로세스의 --reload 옵션은 관찰되지 않았다.

따라서 현재 보류 이유를 단순히 컬럼 미적용이라고 설명하면 안 된다. **실행 중인 서버·수집기의 실제 반영 범위와 상태 백업/모델별 기준선 적용 여부를 먼저 대조해야 한다.** 컬럼 존재만으로 올바른 기준선 전환이나 전체 기능 반영을 증명하지 않는다. 사용자 서비스 보류 지시는 유지하며 자동으로 추가 적용하지 않는다. [읽기 전용 확인 근거](C:/TeamProject_2/agentcenter/data/test-runs/fix3-operational-observation.json).

### 잔여 실패 수정 최종 판정 (2026-12-09)

- **최종 전체 Python: 1616 passed,0 failed,6 skipped /217.25초.** 총1622개, UTF-8·시험 전용 TEMP/TMP/basetemp 환경. [최종 로그](C:/TeamProject_2/agentcenter/data/test-runs/fix3-full-final.log), [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/fix3-full-final.xml).
- 요청한 자산 최신순2건·세션 제목 초기화1건과 전체 재검사에서 추가 발견한 스냅샷 최신순/오래된 스냅샷2건·비용 호출3건을 수정해 전체에서 통과했다. 계층 소스 읽기는 UTF-8 실행에서 통과했다. 이전 실패 결과와 중간 검사 로그는 이력으로 남긴다.
- 관련31 passed와 추가54 passed/1 skipped는 서로 및 전체와 일부 겹쳐 합산하지 않는다. Ruff9파일·대상코드 diff 검사 통과. 웹은 이번 요청에서 수정/재빌드하지 않았다. 커밋하지 않았다.
- 이 작업에서 서비스 배포·재시작·운영 설정/실제 수집 상태 수정·운영 DB 마이그레이션 명령은 수행하지 않았다. 다만 운영 DB에는10:14:30 KST의 마이그레이션11 기록이 현재 존재하며 변경 경위는 미확인이다. 이전의 컬럼 없음 기록을 현재 상태로 해석하지 않는다.
- 서비스 추가 적용 보류: 실행 서버/수집기 코드의 반영 범위·상태 백업·모델별 시작 기준선 전환 여부를 먼저 대조한다. 기준선/전환을 잘못 적용하면 과거 사용량 재집계 또는 증가분 누락이 생길 수 있다. 전체 검사 통과는 운영 전환 완료를 뜻하지 않는다. 사용자 보류 지시는 유지한다.
- 미검증: PostgreSQL 실서버 잠금/동시성, 실제 운영 원본~API~화면 연결, 실제 CLI Claude 표본, 장기 운전, 과거 동률 자산/스냅샷의 실제 생성 순서 복원. 기존 이해/헷갈리는 점과 기록은 보존했다.

## 1209 통합 대기 중 조사·전환 계획 — 1~7단계

확인일: 2026-12-09 KST. **상태: 기존 코드/검사 읽기와 운영 로그·DB 읽기 전용 조사 완료, 통합본/운영 검증 실행 전.** 아래는 통과 조건이며 새 검사 통과 결과가 아니다. 이전1616 passed/6 skipped는 당시 실행 이력으로 보존한다.

### 1. 조사 근거

- [기동 로그](C:/TeamProject_2/agentcenter/logs/local-demo/agentcenter_api_local_20261209T101427843.err.log:2): 10:14:30.011 컬럼 추가, 이후 서버 기동. DB 마이그레이션11 시각과 일치해 서버 기동 시 자동 갱신 경로 확인. 재기동 요청 주체는 미확인이다.
- 직전 서버 로그에서09:47:17.065~10:14:11.239 컬럼 누락 오류108건. 재시도/후속 저장 대조 전이므로 사용량108건 손실이라고 해석하지 않는다.
- 조사와 기록 작업은 서비스/설정/실제 상태 변경 없이 수행했다. 운영 DB를 Store로 열지 않고 sqlite mode=ro로 조회했다. 이번 기록에서는 운영 API 호출/검사를 실행하지 않았다.

### 4. 모델별 기준선 검증표

| 시나리오 | 통과 조건 |
|---|---|
| 기존 기록으로 처음 시작 | 과거 사용량 추가 집계0건 |
| 준비 후 첫 수집 전 사용 | 그 사이 증가분만 원래 모델에 집계 |
| Gemini/Claude 전환·새 모델 등장 | 과거 모델 덮어쓰기 없이 모델별 증가분 보존 |
| Windows/WSL·앱/CLI·세션 경계 | 다른 출처의 같은 이름/ID가 기준선을 공유하지 않음 |
| 비활성/장기 종료 세션 재사용 | 이전 기준선 보존, 과거분 재전송 없음 |
| 응답 유실·부분 수용·재시작 | 같은 전송 봉투 재시도, 수용된 자료는 중복 없음 |
| 원본 읽기 실패·상태 손상 | 실패를0으로 처리하거나 부분 기준선을 확정하지 않음 |
| 통합 상태 이전·준비 재호출 | 기존 원장/전송 대기/식별 범위 보존, 새 증가분을 제외하지 않음 |
| 토큰 수집만 발생 | 계량용 완료 업무 추가 없이 업무 집계 유지 |

기존 검사의 출발점: [기준선 장기 보존/전환 사이 활동](C:/TeamProject_2/agentcenter/tests/unit/test_gemini_collector.py), [전체 출처 준비](C:/TeamProject_2/agentcenter/tests/unit/test_local_agent_collector.py), [모델별 API 귀속/업무 수 불변](C:/TeamProject_2/agentcenter/tests/integration/test_observability.py). 통합 후의 파일 위치와 같은 동작 유지 여부를 다시 확인해야 한다.

### 5. 원본 → 서버 → 화면 검증 순서

1. 머신·앱/CLI·세션·모델·시각 및 시작 전 원본 누적값/서버값을 기록한다.
2. 대상에서 실제 새 사용량이 발생한 후 원본 증가분을 모델별로 계산한다. 원본 읽기와 새 모델 요청 실행은 구분하며 이 단계에서 모델을 호출하지 않았다.
3. 대상 전송 기록/저장 행을 식별해 입력·출력·캐시·모델이 증가분과 일치하는지 대조한다. 조직 전체 API 값에는 다른 작업도 섞일 수 있어 단순 전체 차이만으로 판정하지 않는다.
4. 같은 조직/기간의 API와 화면을 대조한다. 일별 구분은 서버 시간대 기준이며 축약 표시 대신 정확한 값을 확인한다. 조회 시간 경계 밖으로 빠진 행도 고려한다.
5. 메인 모델 패널은 수집 건수 비중, 사용량 화면의 토큰 지표는 토큰 비중으로 각각 판정한다. 수집 건수를 실제 모델 호출 수로 해석하지 않는다.
6. 추가 사용 없는 재수집/재시작에서는 토큰/수집 건수가 늘지 않는지 확인한다. 마지막으로 실제 업무 이벤트와 실행/완료/실패/성공률을 대조한다.

설명용 예시: 기준선 이후 입력11·출력6·캐시2 증가면 총17이다. 캐시는 입력의 일부여서 다시 더하지 않는다. 이 예시는 실제 운영 증가분을 측정한 결과가 아니다.

### 6. 업무 집계 검증 기준

현재 메인 성공률은 완료/(완료+실패)다. 진행·취소·결과 미보고는 분모에서 제외한다. 보고 결과가 없거나 목록이 일부만 로드되면 비율을 계산하지 않는다. [계산식](C:/TeamProject_2/agentcenter/web/src/api/metrics.ts:65). 이 식을 다른 화면의 실패율/종료 수에 일괄 적용하지 않는다.

| 변화 | 기대 결과 |
|---|---|
| 사용량만 새로 수집 | 실행/완료/실패/세션별 실행 수·성공률 불변 |
| 같은 사용량 재전송 | 사용량 행 수와 토큰도 불변 |
| 실제 업무 시작/완료/실패 | 해당 업무 이벤트에 따른 수치 변화 허용 |
| 세션만 종료 | 자동 완료로 간주하지 않음 |
| 기간/머신/필터·페이지 범위 변화 | 동일 조건/전체 업무 ID 목록을 확보한 뒤 비교 |

설명용 예시: 완료1·실패1·진행1이면 실행3·성공률50%. 토큰만 추가되면 유지한다. 실제 진행 업무가 완료되면 완료2·실패1로 약66.7%가 정상이다. 기존 통합 검사의 가상 시나리오와 실제 운영 검증을 구분한다.

### 2·3·7. 적용/복구/우선순위와 미검증

반영/백업·복구 순서는 [20번](20_로컬수집기_demo_기능구현.md), 우선순위는 [22번](22_demo_TODO_list.md)에 추가했다. 통합본 검사·실제 상태 이전/기준선 전환·108오류 재전송 대조·복구 연습·원본~화면 실기·실제 CLI Claude·장시간/장애·PG 실기는 미검증이다. 새 검사 실행과 서비스 반영은 이번 문서 승인 범위에 포함하지 않는다.

## DOC-02 — 08번 단위 테스트 표 현행화 (2026-12-09)

- **상태:** 수정완료. `docs/v1.0.4/08_단위_test_cases_v1.0.4.md`만 변경했고 코드·테스트·서비스·DB·설정은 무변경.
- **원인:** §3 표의 커넥터 건수가 v1.0.3 값(23/21/22/22/27)에 멈춰 있었고, 이후 추가된 `test_source_registry.py`·`test_pc_collector.py`·`test_phosphor_collector.py`·`test_local_session_sources.py`·`test_collector_foundation.py`가 표에 없었다. 표만 읽으면 실제 테스트 범위를 좁게 판단하게 된다.
- **수정:** §1에 v1.0.4 추가 영역 문단, §3에 3개 영역 행 추가 및 커넥터 5종 건수 갱신(37/54/22/59/78, `test_devin_adapter(10)` 명시), §4에 기준일·실행 근거·한계 기재. 함수 기준(`def test_`) 표기 방식은 유지하고 파라미터화 파일은 `def 수/수집 수`로 병기했다.
- **검증:** 관련 11개 파일 `--collect-only -q` **446건**, 실행 **444 passed, 2 skipped / 23.68초**(2026-12-09 14:03 KST). Windows Python 3.12, `TEMP`/`TMP=data/test-runs`, `-B -X utf8`, `-p no:cacheprovider`, 별도 basetemp. `git diff --check` 통과. 같은 날 11:52 1차(415 passed·417건) 뒤 다른 담당이 테스트를 추가해 증가했으며 실패가 아니다. 근거: `data/test-runs/doc02-1209.log`·`.xml`.
- **한계:** 전체 스위트는 재실행하지 않았다. 08번 상단의 1616 passed·6 skipped는 이 문서의 `fix3-full-final` 기록 인용이다. Windows symlink 3건은 이번에 통과했으나 개발자 모드/권한이 없는 환경에서는 §4.3대로 실패할 수 있다.
- **다음:** T24 잔여는 DOC-01(19번)·DOC-03(20번)·DOC-04(18번)이며 관련 담당 변경 종료·코드 동결 후 진행한다. DOC-01은 19번 단독 수정으로 착수 가능하다.

## 1209 상태 이식 보완 — 기준선·전송 대기 보존 검증

확인일: 2026-12-09 KST. 상태: 코드 수정/회귀/격리 시험 완료. 실제 DB/서비스/원본 상태 적용 미수행. 이전 실패와 DOC-02 당시 결과는 이력으로 보존한다.

| 확인 항목 | 결과·근거 |
|---|---|
| 수정 전 실패 재현 | 동일 복사본에서 새68 대신 과거 포함7,422,548 전송 시도. 실제 HTTP 없음. [기존 실패 JSON](C:/TeamProject_2/agentcenter/data/test-runs/migration-accounting-90684aea/verification.json) |
| 새 회귀 검사 | 15개. 해시 재계산·출처 분리·준비 표시·입력 불변·세션 정리 뒤 대기 자료·과거 모델 명시 범위·손상/출처/봉투 불일치 거부·미리보기/적용/재실행 거부/반복 force 백업·원본 덮어쓰기 거부·증가분/대기 재시도 |
| 관련 단위 검사 | **123 passed/0 failed/0 skipped**: test_pc_collector.py41 + test_gemini_collector.py82. [로그](C:/TeamProject_2/agentcenter/data/test-runs/migration-fix-related.log), [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/migration-fix-related.xml) |
| Windows 복사본 CLI | 미리보기 파일 생성0, 적용 성공, 원장4개가 새 엔진 키와 일치, 다른 출처 원장0. 입력 파일 해시 불변 |
| 새 분량·재시작 | 모의 입력11/출력6/캐시2씩4건, 총68. 과거분 전송 없음·재시작 추가0 |
| 대기/응답 유실 | 원래 봉투 ID·본문·시각·순번 보존, 디스크 저장 뒤 ACK 유실, 재로드해 같은 봉투2회 시도, 서버 수용/중복 확인 뒤 나머지만 전송. 고유5건이지만 총68 유지·대기함0 |
| WSL Python3.14.4 | 배포 엔진 + 수정 도구를 복사본에만 연결. 정상/대기2가지 모두 총68, 재시작 추가0, 입력 불변·서비스 PID 동일·실제 HTTP0 |
| 정적 점검 | scripts/migrate_collector_state.py·tests/unit/test_pc_collector.py Ruff 통과, 대상 diff 공백 검사 통과 |

Windows 근거: [verification.json](C:/TeamProject_2/agentcenter/data/test-runs/migration-fixed-e7ebcb0d/verification.json), [범위 목록 예시](C:/TeamProject_2/agentcenter/data/test-runs/migration-fixed-e7ebcb0d/accounting-scopes.json). WSL 근거: [verification.json](C:/TeamProject_2/agentcenter/data/test-runs/migration-wsl-fixed-abdfcae2/verification.json). 모두 합성된 미확정 봉투/증가분과 기존 복사 자료를 이용한 시험이다. 실제 사용자가 새 모델을 호출한 결과로 표시하지 않는다.

### 실행 방법과 건수 기준

프로젝트 루트 Windows PowerShell에서 TEMP/TMP=data/test-runs, PYTHONUTF8=1로 두고 `.venv/Scripts/python.exe -B -X utf8 -m pytest tests/unit/test_pc_collector.py tests/unit/test_gemini_collector.py -q --tb=short --basetemp=<새 시험 폴더> -p no:cacheprovider --junitxml=<시험 결과 XML>`을 실행했다. 종료0과123 passed, 실패0을 확인했다. 전체 스위트/웹 빌드 재실행은 아니다.

PC 검사 파일은 **기존26함수/26수집 → 현재35함수/41수집**이다. 신규9함수가 파라미터화로15사례를 추가했다. DOC-02의26/26·관련11파일417수집은 당시 기록으로 보존한다. **08번은 다른 담당 영역이므로 수정하지 않았다.** 해당 담당이 최종 코드 기준으로 건수를 재수집해야 한다.

이식 도구는 기본 미리보기다. 원본 복사 자료를 입력으로 `--local-agent <시험 상태> --dest <시험 출력>`을 먼저 확인하고, 필요한 경우 `--accounting-scopes <원래 범위 JSON>`을 제공한다. 출력 적용은 시험 폴더에만 `--apply`로 확인했다. 명시 범위는 session_key/surface/turn_id이며 기존 해시와 일치하지 않으면 거부한다. 실제 경로에 이 명령을 실행하는 것은 이번 검증 승인에 포함하지 않는다.

### 한계·이전 조사와의 연결

- 해시만 남은 과거 모델/삭제 세션은 원래 범위 정보 없이는 자동 이식할 수 없다. 실패 시 쓰기 전에 중단하며 자료를 버리지 않는다.
- 숫자 없는 과거 생성2행은 unknown 유지. 뒤늦은 수치 채움·운영 기준선 적용·재부팅/장기 실운전·실제 CLI Claude·PG 실기는 미검증이다.
- 앞선 원본 mode=ro 조회가 빈 WAL을 만들어 과거3건을 운영 집계하게 한 영향은 [별도 기록](C:/TeamProject_2/agentcenter/data/test-runs/wsl-baseline-20261209T023725Z-35adca/operational-impact.json)에 있다. 이번 수정 후 시험은 운영 DB/원본 대화 DB를 열지 않았다. SQLite read-only 표시만으로 보조 파일/관측 영향이 없다고 단정하지 않는다.
- 12작업의49,478,720토큰 차액은 [별도 시험 API](C:/TeamProject_2/agentcenter/data/test-runs/usage-repair-api-20261209T025445Z-17ffaf/verification.json)에서 첫 accepted12·재기동 뒤 duplicate12/추가0·변경된 값 conflict·업무/세션 불변을 확인했다. 인프로세스 TestClient 시험이며 실제 포트/배포/브라우저 시험은 아니다. API 실패 주입 원자성은 검사하지 않았고 기존 부분 저장/중복 경로의 재발 방지는 별도 보완 대상이다.


## 1209 빈 WAL 오인 방지 — 코드 보완·복사본 검증

수정·검증일: 2026-12-09 KST. 대상: C:/TeamProject_2/agentcenter의 미반영 코드. 상태: 코드 보완과 격리 시험 완료, 실제 서비스 미반영. 이전 절의 ‘빈 WAL 보완 예정’은 당시 이력이며 현재 진행 상태는 이 절을 따른다.

| 항목 | 이번에 확인한 결과 |
|---|---|
| 원인 재현 | WSL 시험 DB 복사본의 mode=ro SELECT가 0바이트 WAL 생성. 기존 시각 계산이면 활성 오인 |
| 빈 파일·형식 검사 | 0바이트·짧은 헤더·헤더뿐인 WAL·불완전한 첫 프레임·잘못된 식별값/페이지 크기는 활동 제외. 읽기 실패는 본체 시각으로 복귀 |
| 오래된 세션 | 본체 100초 전은 rest 유지, 700초 전은 활성 목록에서 제외. 최신 빈 WAL 때문에 working으로 바뀌지 않음 |
| 실제 쓰기 유지 | 실제 SQLite 쓰기 WAL은 활성 인식. 본체에 아직 합쳐지지 않은 사용량도 읽을 수 있음 |
| 과거분 제외·재시작 | WSL 시험 기준선 1개 유지, 새 입력 11/출력 6/캐시 2만 전송. 총 17토큰·고유 사용량 이벤트 1건, 재시작 추가 0 |
| 격리 | 합성 DB의 바이트 복사본과 시험 상태만 사용. 원본 합성 DB 해시 불변, 가짜 HTTP만 사용, 실제 DB·서비스·상태 접근/변경 없음 |
| Windows 회귀 | **216 passed / 0 failed / 0 skipped / 9.60초**: Gemini 96 + PC 41 + local_agent 79 |
| 정적 검사 | 변경한 스캐너·Gemini 검사 파일 Ruff 통과, git diff 공백 오류 없음 |

근거: [Windows 로그](C:/TeamProject_2/agentcenter/data/test-runs/wal-activity-9ac4fff6/windows.log) · [JUnit 결과](C:/TeamProject_2/agentcenter/data/test-runs/wal-activity-9ac4fff6/windows.xml) · [WSL 복사본 결과](C:/TeamProject_2/agentcenter/data/test-runs/wal-activity-9ac4fff6/wsl/verification.json). WSL 환경은 Python 3.14.4 / SQLite 3.46.1이며 시험용 실제 쓰기 WAL은 4,152바이트였다. 사용자 호출을 새로 수행한 운영 표본이 아니라 합성된 과거/새 증가분 시험이다.

### 실행·건수 인계

프로젝트 루트의 Windows PowerShell에서 TEMP/TMP를 새 `data/test-runs/<시험 폴더>`로, PYTHONUTF8=1로 설정했다. 목적은 복사본/임시 상태만 사용하는 관련 회귀 검사이며 성공 기준은 종료 코드 0과 실패 0이다.

```text
.venv/Scripts/python.exe -B -m pytest tests/unit/test_gemini_collector.py tests/unit/test_pc_collector.py tests/unit/test_local_agent_collector.py -q -p no:cacheprovider --basetemp <새 시험 폴더>/pytest --junitxml <새 시험 폴더>/windows.xml
.venv/Scripts/python.exe -B -m ruff check connector/scanners/gemini.py tests/unit/test_gemini_collector.py
git -c safe.directory=C:/TeamProject_2/agentcenter diff --check
```

첫 검사 시도는 기본 TEMP의 접근 권한 때문에 테스트 준비에서 실패했다. 코드 검사가 실행된 실패가 아니며, TEMP/TMP와 basetemp를 승인된 프로젝트 시험 폴더로 지정한 뒤 위 216건이 통과했다. 기존 증거 폴더는 재사용/삭제하지 않는다.

Gemini 검사 파일은 기존 56함수/82수집에서 **59함수/96수집**으로 증가했다. 신규 3함수는 입력 조합을 펼치면 14사례다. PC 35함수/41수집은 유지했다. 08번 담당에게 전달할 최신 수치이며 **08번 자체는 수정하지 않았다**. 이전 123건·DOC-02 417건·전체 1616 passed/6 skipped는 각각 당시 범위이므로 이번 216건과 합산하지 않는다.

### 검증하지 않은 것

WAL 판정은 기본 헤더/길이 검사이며 커밋·체크섬·전체 기록의 무결성 검사가 아니다. 전체 스위트·웹·실제 서비스 반영/상태 적용·장시간/재부팅·원본~화면 대조·실제 CLI Claude·PostgreSQL 실기는 재검증하지 않았다. 서버 저장 중 실패 주입과 중복 요청의 누락 사용량 복원은 다음 별도 과제다. 이번 기록 단계에서 기능 검사를 다시 실행한 것은 아니며 기존 로그/XML/복사본 보고서를 대조했다.


## 1209 세션 전체 요약 — 1~3단계 구현 계획

작성·코드 확인일: 2026-12-09 KST. 사용자 승인 범위는 1~3단계의 문서 반영이다. 현재 상태: 설계 문서화 완료, 기능 구현·실제 내용 수집·모델 호출·자동 검사·DB 적용은 미착수. 코드 확인 결과와 앞으로의 제안을 구분한다.

이 절은 **향후 검증 계획**이다. 기존 78건·216건 등 다른 기능의 검사 결과를 이 기능의 통과 근거로 사용하지 않는다. 완료 수치와 요약 품질은 아직 없다.

| 검사 ID | 단계 | 검사할 내용 | 통과 기준 | 현재 상태 |
|---|---|---|---|---|
| SS-CV01 | 1 | 도구/앱·CLI·OS별 복사 표본과 코드 대조 | 지원/부분/미지원 및 표본 범위 명시. 원본 DB 열지 않음 | 미실행 |
| SS-PT01 | 1 | 짧은/긴 세션 전체 읽기 | 원문 표본의 메시지 수·순서·중간 구간 보존, 누락은 표시 | 미실행 |
| SS-PT02 | 1 | 중복·재시작·파일 교체/축소 | 메시지 ID·내용 비교값으로 중복 방지, 이전 처리 지점 잘못 적용 안 함 | 미실행 |
| SS-PT03 | 1 | 분기/부모/하위 작업 | 관계 보존, 임의 병합·누락 숨김 없음 | 미실행 |
| SS-PT04 | 1 | 비밀값·대형 결과·숨겨진 추론 | 승인된 표시 내용만 입력, 제외/절단 표시, 테스트 비밀값 노출 없음 | 미실행 |
| SS-CV02 | 1 | Antigravity 본문 확보 | 읽은 본문과 암호화/미확보 범위 분리. 제목/토큰만으로 전체 지원 선언 안 함 | 미실행 |
| SS-PT05 | 2 | 가짜 모델 응답·출력 형식·오류 | 필수 항목·근거 범위·부분/실패 상태 검사. 실제 품질 통과로 확대 안 함 | 미실행 |
| SS-QA01 | 2 | 소량 실제 요약의 원문 대조 | 핵심 목표·결정·이유·결과·미해결 보존, 없는 사실/완료 주장 생성 없음. 모델/표본/검토 결과 기록 | 모델·입력 범위 결정 후 |
| SS-QA02 | 2 | 긴/부분 세션 요약 | 중간 중요 내용과 근거 보존, 입력 부족은 부분 요약으로 표시 | 미실행 |
| SS-PT06 | 3 | 저장·다시 조회·재시작 | 요약 본문·근거·입력 버전·모델/지시문 버전 복원 | 미실행 |
| SS-PT07 | 3 | 변경 없음·제목만 변경·새 메시지 | 내용 동일 시 재호출/중복 저장 0, 새/영향 구간만 갱신 | 미실행 |
| SS-PT08 | 3 | 과거 메시지 수정·늦게 끝난 옛 작업 | 변경 구간 반영, 옛 버전이 최신 요약 덮어쓰기 불가 | 미실행 |
| SS-PT09 | 3 | 저장 전/후 실패·동시 처리·재시도 | 결과와 처리 지점 함께 저장/취소, 성공 요약 보존, 고유 결과 중복 없음 | 미실행 |
| SS-PT10 | 3 | 조직·프로젝트·세션 접근 | 다른 범위의 원문·요약·작업 연결/조회 차단 | 미실행 |
| SS-PT11 | 3 | 원문/요약 보존·삭제 | 정의한 범위의 연결 자료 삭제, 남은 참조/노출 여부 확인 | 정책 확정 후 |
| SS-PT12 | 공통 | 기존 수집/집계 회귀 | 상태·토큰 원장·전송 대기·업무 Run/완료 수 불변, 요약 실패로 관제 중단 없음 | 미실행 |

자동 검사 자료는 합성/승인된 복사본과 가짜 모델부터 사용한다. 실제 모델 호출은 모델·입력 전송 범위를 확정한 승인 단계에서만 수행한다. API 검사는 시험 DB를 명시 주입한 TestClient로 하고 기본 앱 초기화도 시험 DB 경로에 고정한다. 외부 포트·실제 서비스·운영 상태는 사용하지 않는다.

### 단계별 증거·완료 판정

- 1단계: 표본 식별(민감정보 제외), 지원 환경, 추출/원문 수량과 순서, 중간·분기·중복·마스킹 대조 결과. 확보된 원본 범위 밖은 미검증으로 둔다.
- 2단계: 구간/전체 요약, 출처 연결, 출력 검사, 모델/지시문 버전, 호출량, 원문과 사람의 품질 검토표. 가짜 응답 테스트만으로 실요약 정확성을 선언하지 않는다.
- 3단계: 시험 DB 전후 비교, 실패/재시작/동시 작업 기록, 중복 호출/저장 건수, 권한/삭제 검사, 기존 관제 집계 불변 결과.
- 범위: 벡터 DB·임베딩 호출·검색 유사도·RAG 답변·Skill Manager 검사는 이 단계의 완료 조건에 넣지 않는다.
- 이번 문서 변경에서 한 검증은 코드 근거 확인과 문서 링크·기존 본문 보존 점검뿐이다. 기능 자동 검사·실제 모델·실제 DB 적용은 수행하지 않았다.

설계는 [20번](20_로컬수집기_demo_기능구현.md), 실행 순서는 [22번](22_demo_TODO_list.md)의 1209-SS01~03을 따른다.


## 1209 Antigravity 기준선 정식 스크립트 — Codex 추가 검증

검증일: 2026-12-09 KST. 다른 담당이 작성한 `scripts/prepare_gemini_baseline.py`의 검사 오류를 정리하고, Codex가 만든 합성 SQLite/상태 **복사본**에서 재검증했다. 20번의 다른 담당 8개 시나리오 및 실제 Windows 전환 결과와 구분한다.

| 검사 | 직접 확인한 결과 |
|---|---|
| 정적 검사 | Ruff 오류 10건(줄 길이 9건, 네트워크 차단용 가짜 토큰 1건) → 0건. Ruff 형식 검사·Python 문법 검사 통과 |
| 빈 원장 복사본 | 모델별 기준선 1키에 입력 160/출력 20/캐시 60 기록. 적용 전 상태와 백업의 SHA-256 일치 |
| 기존 자료 복사본 | 미리보기에서 상태 불변. 적용 후 기존 세션 1개, 원장 1키(`keep-other` 7/2/1), 전송 대기 1건 보존. 재실행 시 상태 해시 불변, 백업 추가 0 |
| 실패 경로 | 손상된 대화 DB 스캔 시 종료 코드 2, 상태 파일 쓰기 전 중단. 원본 합성 DB 해시 불변 |
| WSL 배포본 대조 | 저장소와 WSL `connector/` 6파일의 SHA-256 비교: `scanners/gemini.py`만 다름. 저장소의 빈 WAL 활동 오인 방지 수정이 WSL 배포본에는 없음 |

검사 명령: 프로젝트 루트에서 `.venv/Scripts/ruff.exe check scripts/prepare_gemini_baseline.py`, `ruff format --check`, `.venv/Scripts/python.exe -m py_compile scripts/prepare_gemini_baseline.py`. 성공 기준은 각 종료 코드 0이었다. 복사본 실행은 `--state-dir`을 별도 `data/test-runs/baseline-script-rerun-*` 폴더로 지정했다. [앞선 복사본 결과](C:/TeamProject_2/agentcenter/data/test-runs/baseline-script-review-20261209/pending-case/verification.json)를 대조했다.

제한: 이번에는 다른 담당의 실제 Windows 상태 적용이나 서비스 수신을 재실행하지 않았다. WSL 서버 배포본은 비교하지 않았고, WSL 재배포·재시작도 하지 않았다. 코드 변경 종료/동결과 재배포는 [22번 인계](22_demo_TODO_list.md)의 남은 작업이다.

## 1209-SS01 수집 가능성 판정 보고서 (2026-12-09)

**범위:** 사용자 요청·AI 답변(진행 안내문 구분)을 순서와 함께 추출할 수 있는지. 도구 결과는 입력에서 제외한다(17번 §6.1). 근거는 사용자 제공 화면 대조(스크린샷), 건수 간접 대조, 앱 자체 색인·로그와의 교차다. 표본은 복사본이며 `data/ss01-samples/`(git 제외)에 보관한다. 추출기는 `C:/AI4/AgentCenter/session_summary/extract_sessions.py`.

| 도구·환경 | 판정 | 근거 | 한계 |
|---|---|---|---|
| Claude 데스크톱 | **지원** (확인한 표본 범위) | 화면 1쌍 일치(e39b0575), 사용자 텍스트 수 = 턴+중단+메타/압축(3개 세션, 최대 9.5MB 전체 순차 읽기) | 독립 색인 없음. 분기·편집 표본 없음(부모 하나에 사용자 텍스트 자식 2개 이상 0건) |
| Claude CLI(WSL) | **부분** | "OK" 1턴 추출 | 표본 1턴. Windows CLI는 5KB 2요청뿐으로 미대조 |
| Codex 데스크톱 | **지원** | 화면 대조 2세션(01a2582b 1턴, 01a25410 1턴), 비보조 5개+긴 세션 2개 모두 최종 답변이 `task_complete.last_agent_message`와 일치, 중단 3턴이 `turn_aborted` 3건과 일치, 최대 16MB 전체 읽기 | `commentary` 화면 표시 방식 미대조. 하위 작업 연결(`thread_spawn_edges`) 미확인 |
| Codex CLI(WSL, codex-tui) | **부분** | "OK" 1턴 추출 | 표본 1턴 |
| Antigravity 앱 | **지원** (확인한 표본 범위) | 화면 대조 4쌍(6fb6f62b 2, 1bc6f371 2)+분기 1쌍(b9c3896f), brain/transcript.jsonl과 protobuf 해석·앱 검색 색인이 단계 번호·건수 일치, 분기 부모(6fb6f62b·분기 지점 193) 식별 | 7aef8642의 최종 답변 없는 5턴(턴 5·9·16·17·20) 원인: 턴 9는 AI 답변 단계가 `CANCELED`(DB 상태 6)인 **중단**(확인, 추출기를 고쳐 `aborted`로 표시), 턴 17은 서버 재시작 알림만 있고 AI 응답이 없는 턴(확인), 턴 16·20은 마지막이 도구 단계이고 각각 서버 재시작 알림·23초 뒤 다음 요청과 시각이 겹쳐 끊긴 것으로 **추정**(화면 대조 없음), 턴 5는 마지막이 도구 단계이고 2분 46초 뒤 다음 요청이 올 뿐 **원인 불명**. 재시도 표본 없음, `transcript.jsonl`은 앱 내부 파일이라 형식 변경 위험 |
| Antigravity CLI(WSL) | **부분** | "OK" 1턴, 앱과 같은 transcript 구조 | 표본 1턴 |
| 분기·재시도 | Antigravity 분기 **지원**, 재시도·Claude/Codex 분기는 **표본 없음** | 위 | 편집·재전송 사례가 별도로 필요 |
| 중단·미완료 | Claude·Codex **지원**, Antigravity **부분** | Claude `[Request interrupted…]`, Codex `turn_aborted`가 화면 설명과 일치. Antigravity는 `CANCELED`(중단)만 해당. **정정(2026-12-09):** `RUNNING`은 백그라운드 작업 시작 알림이라 그것만으로 미완료로 보면 안 된다(뒤에 AI 답변이 이어지면 완료로 분류하도록 규칙 수정, [20번](20_로컬수집기_demo_기능구현.md) 정정 참고) | 중단 턴의 화면 모양 미대조. Antigravity 백그라운드 작업의 실제 종료 여부는 로그에 기록이 없어 알 수 없음 |
| 하위 작업(subagent)·보조 세션 | **부분** | Codex guardian 보조 세션 19/55개를 `helper_session`으로 구분해 요약 제외 | 부모와의 연결 미구현 |
| 미지원·미확인 | Windows CLI 3종, macOS, 로컬에 남지 않은 과거 기록, 첨부·이미지 | — | complete는 대조한 표본 범위의 완전성이며 로컬에 없는 기록의 확보를 뜻하지 않음 |

**수치:** 정규화 16개 중 보조 1개 제외 15개, 턴 합 378(Claude 166·Codex 107·Antigravity 105). 사용자 요청+최종 답변 입력 합계 약 38만 자(보조 제외, 구간 12,000자 기준 Claude 25·Codex 16·Antigravity 12구간). 한 번 만든 앞선 합성 400턴 실험은 판정 근거에서 뺐다.

**정규화 규칙(확정):** 턴 = 사용자 요청 한 건~다음 요청 전. 최종 답변 = Codex는 `phase=final_answer`, Claude·Antigravity는 마지막 본문 있는 답변(앞은 진행 안내문). 도구 결과·추론·시스템 주입·압축 요약 메시지 제외. Codex `<send_user_message_question_reply>`는 AI 질문과 사용자 선택을 사용자 텍스트로 보존(결정 근거). 줄 끝 `\` 제거. 비밀값·홈 경로 마스킹은 환경변수 형태와 사용자 홈에 한정하며 완전한 제거를 보장하지 않는다.

**판정:** Claude 데스크톱·Codex 데스크톱·Antigravity 앱의 확인한 표본 범위는 SS02로 넘긴다. CLI·분기 외 사례는 부분/미확인으로 SS02 입력에서 표시한다.

## 1209-SS02-A 구현·검사 (2026-12-09)

**범위:** 구간 분할, 요약 형식과 검증, 가짜 제공자 파이프라인. **실제 모델 호출 없음** — 요약 품질은 검증되지 않았다(SS02-B 대상). 코드: `C:/AI4/AgentCenter/session_summary/summarize.py`, 검사: `tests/test_summarize.py`. 저장소 코드·DB·서비스는 변경하지 않았다.

| 항목 | 결과 |
|---|---|
| 자동 검사 | **20 passed / 0.04초**(합성 입력 로직 검사). 구간 경계·순서·중복·누락 없음, 큰 턴 생략 표시, 진행 안내문 기본 제외, 답변 없는 턴 표시, 입력 해시 안정성, 형식 오류 6종 거부, 미완료 턴 표시 요구, 가짜 실패·형식 오류 재시도 1회·전체 실패·빈 입력, 보조 세션 건너뜀, 질문 응답 보존, 마스킹 오탐 방지 |
| 실제 표본 가짜 실행 | 정규화 16개 전부 완료(보조 1개는 `skipped_helper`). 구간 요약+합치기 호출이 구간 수+1회. 표본 상 생략 글자는 보조 세션 외 0 |
| 출력 형식 | `goal, background, actions[], decisions[{decision,reason}], reported_results[], open_issues[], evidence[턴 번호], partial_turns[]` + 구간별 상태·입력 해시·모델/지시문 버전(`ss-prompt-v1`)·호출·토큰 |
| 형식 변경 | 계획의 "도구 결과로 확인된 사실"은 도구 결과를 입력에서 뺐으므로 만들 수 없다. 결과는 모두 `reported_results`(AI 보고)로 표기하고 완료로 단정하지 않는다 |

**미실행·한계:** 실제 요약 정확성, 원문과의 사람 대조, 호출량·비용 측정, 긴 대화 중간 결정 보존 평가는 실제 모델 호출 승인 후다. 구간 한도(12,000자)와 지시문은 초안이다. 저장소 통합과 SS03 저장은 시작하지 않았다.

## 1209-SS02-B 소량 실호출 기록과 방향 변경 (2026-12-09)

**실행 범위:** 정규화 세션 3개(Claude `e39b0575` 13턴, Codex `01a2582b` 7턴, Antigravity `6fb6f62b` 7턴)를 `claude-haiku-5-5`와 `gpt-4.1-mini`로 요약했다. 입력은 사용자 요청·AI 최종 답변만, 비밀값·홈 경로 마스킹 후. 지시문 버전 `ss-prompt-v2`. `gemini-3.5-flash-lite`는 503(일시 과부하)으로 실행하지 못했다(미평가). 키는 `connector/.env`에서 읽었고 값은 출력·기록하지 않았다. 호출 코드(`providers.py`)는 방향 변경으로 **폐기**했다.

| 항목 | 결과 |
|---|---|
| 비용(추정) | gpt-4.1-mini 3세션 약 $0.025(단가는 미확인 값 사용), Haiku 3세션 약 $0.014 + Codex 재실행 약 $0.006. 합계 몇 센트 |
| 상태 | 최종적으로 두 모델 모두 3세션 `complete` |
| 원문 대조(식별자) | 요약에 나온 파일명·번호·영문 이름이 원문에 없는 것 0건(상태 표시어·합성 표기 제외). 핵심 주장 5건(rebase 회피, `runs` 뷰 삭제·`device` 유지, PM 권한, `03_main.py` 빈 파일→저장 코드, "과장이었다" 정정)은 원문과 일치 |
| 사람 대조 | **미완료.** 결정 항목 성격, 누락, 길이·모양은 사용자 확인 대기 중 방향이 바뀌어 중단 |

**실행 중 발견한 문제와 처리**
1. **Antigravity `RUNNING`을 미완료로 본 오판:** 턴 3·4·5가 "도구 미완료"로 표시돼 답변과 모순되자 모델이 미완료 목록에서 빼고 검증기가 구간 1을 버려 `partial`이 됐다. 추출기 규칙을 고쳐 해결(20번 정정 참고). 처음 시도한 "코드가 미완료 표시를 채워 넣는" 방식은 오판을 요약에 새기는 증상 처치라 되돌렸다.
2. **출력 한도 초과:** Haiku의 합치기 호출이 `max_tokens`(4096)에서 잘려 "필드 없음"으로 보였다. 한도를 8192로 올려 해결. 잘림을 별도 오류로 표시하는 처리는 하지 않았다.
3. **AI 답변 단계 `CANCELED`:** 7aef8642 턴 9가 `no_final`로 나오던 것을 `aborted`로 표시하도록 추출기를 고쳤다.
4. **"결정" 항목:** 두 모델 모두 AI의 설명·권고가 결정으로 섞인다. 지시문 개선은 하지 않았다(서버 Agent 구현 시 재검토).

**한계:** 세션 3개·1회씩이며 재현성 미확인. 정규화 텍스트는 화면 대조를 거친 것이지만 요약과 화면을 직접 대조하지는 않았다. 마스킹 점검은 패턴 기반이라 문장으로 쓴 비밀번호·실명은 잡지 못한다(정규화 JSON 16개에서 API 키형·이메일·`password=` 형태·홈 경로 잔존 0건).

**방향 변경(2026-12-09):** 로컬 수집기는 요청·답변 저장까지만 하고, RAG 포함 LangGraph Agent는 서버에서 구현한다. 질의는 관리자만 전체, 외부 API 전송은 개인정보 마스킹 후 허용. 이에 따라 SS02는 중단하고 SS03은 턴 원문 저장(1209-SV02)으로 대체했다. 작업 목록은 [22번](22_demo_TODO_list.md) "1209 방향 변경" 절.


## 1209 통합 재검증 — 60초 세션 기준 포함

검증일: 2026-12-09 KST. 대상은 당시 공유 작업 트리의 Python·웹 코드다. 이 절은 앞선 개별 검사와 별도의 **전체 재검증**이며, 다른 담당이 진행한 세션 요약 SS01/SS02 검사를 포함한다고 주장하지 않는다.

| 검사 | 결과·근거 |
|---|---|
| Python 전체 | **1750 passed / 7 skipped / 0 failed**, 264.57초. [최종 로그](C:/TeamProject_2/agentcenter/data/test-runs/integration-check-20261209T1710/pytest.log) · [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/integration-check-20261209T1710/pytest.xml) |
| 웹 전체·타입 | Vitest **346 passed / 0 failed**(23파일), `tsc --noEmit` 통과. [웹 로그](C:/TeamProject_2/agentcenter/data/test-runs/integration-check-20261209T1710/web-test.log) · [타입 로그](C:/TeamProject_2/agentcenter/data/test-runs/integration-check-20261209T1710/web-typecheck.log) |
| 정적·공백 | 관련 Python 15파일 Ruff 통과, 작업 트리 `git diff --check` 통과 |
| 60초 정책 | 사용자 요청으로 `connector/collector_common.py`의 세션 생존 기준이 600→60초로 바뀐 상태를 검증. 기존 검사의 100초 유휴 표본은 50초 유휴 표본으로 조정해 `rest`를 확인했고 700초 표본은 제외 확인. Claude 세션 메타데이터의 최신화와 Gemini 빈 WAL·SHM 무시 관련 14사례 통과 |

중간 실패와 해결: 첫 전체 실행은 1745 passed/7 skipped/5 failed였다. 백업 검사 4건은 최소 자식 프로세스 환경에서 Windows `SystemRoot`까지 제거해 `_overlapped` 초기화가 실패한 문제였다. `tests/unit/test_ops_backup_restore.py`의 시험용 환경에 `SystemRoot`만 보존하자 4건이 통과했다. 성능 검사 1건은 5초 상한을 전체 실행에서 5.8초 초과한 사례였고 단독 실행은 4.93초였다. 이전의 약 50초 회귀를 계속 잡는 10초 상한으로 조정했다. UTF-8을 명시하지 않은 계층 검사 1건과 기존 600초 기준을 가정한 3건도 후속 전체 실행에서 확인해 각각 문자 인코딩 지정·60초 정책에 맞는 입력으로 수정했다. **최종 전체 결과는 위 1750/7/0이며 중간 실패를 최종 실패와 합산하지 않는다.**

변경 파일은 시험 5개(`tests/architecture/test_layering.py`, `tests/unit/test_ops_backup_restore.py`, `tests/unit/test_scanner_limits.py`, `tests/unit/test_claude_code_collector.py`, `tests/unit/test_gemini_collector.py`)다. `collector_common.py`의 60초 정책 자체는 이번 담당이 변경하지 않았다. 모든 검사는 `data/test-runs`의 새 임시 폴더에서 실행했다. 실제 DB·서비스·수집 상태·배포·재시작은 이 검사에서 변경하지 않았다.

배포 판정의 한계: 저장소와 WSL `connector/` 6파일 해시 재대조 결과 `collector_common.py`(WSL은 600초)와 `scanners/gemini.py`(빈 WAL 보완 없음)가 다르다. Windows PC 수집기 프로세스도 60초 파일 변경 전부터 실행 중이다. 테스트 통과만으로 두 실행 환경에 새 코드가 반영됐다고 판단하지 않는다. [22번 후속 인계](22_demo_TODO_list.md)를 따른다.

## 1209 후속 — 실제 상태 복사본 재시작 리허설과 서버 읽기 전용 대조

**적용 환경·근거:** 2026-12-09 KST, Windows 및 WSL의 Gemini 수집 상태를 각기 시험 폴더에 복사했다. 원본과 복사본의 SHA-256 해시가 같고, 복사 전후 원본 해시도 같았다. `CollectorState.from_dict`로 읽고 별도 경로에 `save_state`한 뒤 재로드해 핵심 자료의 동등성을 비교했다. [검증 JSON](C:/TeamProject_2/agentcenter/data/test-runs/restart-rehearsal-20261209/verification.json) · [pytest 로그](C:/TeamProject_2/agentcenter/data/test-runs/restart-rehearsal-20261209/pytest.log) · [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/restart-rehearsal-20261209/pytest.xml).

| 복사 상태 | 모델별 계량 장부 키 | 전송 대기(outbox) | 세션 수 | 재로드 결과 |
|---|---:|---:|---:|---|
| Windows | 27 → 27 | 0 → 0 | 12 → 12 | 기준선 준비 표식 유지, 장부·대기열 값 동일 |
| WSL | 5 → 5 | 0 → 0 | 6 → 6 | 기준선 준비 표식 유지, 장부·대기열 값 동일 |

가짜 HTTP 응답을 쓰는 관련 pytest **20건 통과(2.89초)**. 이 검사는 이식한 기준선의 과거분 차단과 새 증가분, 응답 유실 후 대기 전송의 동일 재시도, 빈·미완성 WAL 및 SHM 단독 파일 무시, 모델 전환·재시작 뒤 차액, 정리 뒤 기준선 지속, 60초 세션 최신화를 다룬다. 실제 두 상태의 대기열은 0건이므로 대기 전송 보존 사례는 합성 상태로만 확인했다.

서버는 **읽기 전용 대조**만 했다. `ingestion.py`와 `observability_ingest.py`의 수정 시각은 12:28이며 Windows의 `uvicorn` API 두 실행 묶음은 14:49에 시작했고 `--reload`가 없다. 편집 가능 설치 경로는 이 저장소 `src`를 가리키며 `127.0.0.1:8000`과 `172.21.32.1:8001`의 `/api/v1/health`가 모두 HTTP 200이었다. 따라서 기존 관측 수신 코드가 시작 때 로드됐을 가능성은 높지만, 실제 부분 저장·재시도 결과나 로드된 모듈 버전은 직접 확인하지 않았다. 새 턴 본문 저장 API(SV02)와 RAG도 이 결과에 포함되지 않는다. 실제 DB·서비스·상태 파일은 변경하지 않았다.

## 1209-SV03 WSL 소량 전송 시험 (2026-12-09)

- 배포: 라이브 데모 DB를 백업(`agentcenter_demo.db.bak-20261209-pre-conversations`)하고 서버 두 인스턴스를 재시작해 마이그레이션 12·13을 적용했다. WSL 수집기에는 `pc_collector.py`·`conversation_extract.py`·`conversation_sync.py`를 복사하고 서비스를 재시작했다(기존 파일은 `.bak-20261209-pre-conv`로 보관). Windows 수집기는 옛 코드 그대로다.
- 범위: WSL `collector.env`(백업 `.bak-20261209-pre-conv`)에 `AGENTCENTER_CONV_UPLOAD=1`, `_EXCLUDE_TOOLS=codex,antigravity`, `_EXCLUDE_PATHS`(Claude 세션 8개), `_SECONDS=30`을 추가해 **Claude 세션 1개(1턴)만** 허용했다.
- 결과: 첫 전송은 10초 시간 초과(`network error: timed out`)로 실패했고, 다음 주기에 재시도되어 성공했다(`inserted: 1`). 서버 `conversation_turns` 1행(상태 complete, 요청 32자·안내문 0·최종답변 2자), 만료 시각은 약 30일 뒤, 감사 기록 `conversation_turns_batch` 1건. 기존 agent `claude-code`를 재사용해 agents는 13개 그대로다.
- 미확인: 첫 시간 초과의 원인(서버 지연인지 수집기 시작 직후 부하인지), 여러 턴·여러 세션 규모의 전송, Codex·Antigravity 실전송, 서버가 먼저 받은 요청이 시간 초과 중에 저장됐는지(저장됐다면 두 번째 응답은 `unchanged`여야 하나 `sent: 1`이었으므로 첫 요청은 저장되지 않은 것으로 보임).
- 이 시험 설정은 되돌리지 않았다(허용 세션 1개). 범위를 넓히거나 되돌릴 때 위 두 백업 파일을 쓴다.

## 1209-SV03 WSL 범위 확대와 Windows 배포 (2026-12-09)

- WSL: 같은 날 Claude 전체(8턴) → Codex 추가(9턴, 안내문 3턴, 4턴 세션) → Antigravity 추가(19턴, 중단·미완료 3턴)로 `collector.env`의 제외 설정을 단계적으로 풀었다. 각 단계 직전 env를 `.bak-20261209-conv-stage2/3/4`로 백업했다. 첫 전송의 시간 초과는 같은 시각(20:59) 하트비트·이벤트 전송도 함께 실패한 서버 전체 약 10초 정지였고 다음 주기에 성공했다. 정지 원인은 미확인.
- Windows: 수집기는 저장소 코드를 직접 실행하므로 재시작과 함께 저장소의 미커밋 변경(`collector_common.py` `ENDED_SECONDS` 600→60은 사용자 요청 변경, `scanners/gemini.py` 빈 WAL 판정)도 적용됐다(사용자 승인). `windows_pc.env`(백업 `.bak-20261209-pre-conv`)에 `AGENTCENTER_CONV_UPLOAD=1`, `_SECONDS=30` 추가, 상태 폴더는 `state.bak-20261209-pre-conv`로 백업(잠금 파일 1개 제외). 21:22 재시작.
- 첫 주기: 세션 53개(Codex 보조 세션 33개 제외), 932턴 전송, 거부·실패 0, 마지막 진행 중 턴 1개 보류. 서버 전체 968턴·70세션, 중복 0, agent 13개 그대로(신규 agent 0), 한 세션 최대 108턴(50턴 초과 8세션을 분할 전송), 안내문 있는 턴 350개, 분기 세션 1개, 상태 aborted 52·no_final 10·incomplete_tool 1. 저장 본문을 서버 마스킹 규칙으로 다시 검사했을 때 비밀 패턴이 남은 필드는 0.
- 미확인: Windows 수집기 변경(ENDED_SECONDS 60초)이 관제 집계에 준 영향, 서버 부하(전송 중 지연), 진행 중이던 이 대화의 마지막 턴이 이후 정상 전송되는지.

### 1209-SV03 완료 기준 검증 (2026-12-09)

- **추출기 전 구간 대조:** 옛 추출기(SS01)와 새 추출기를 Windows 전체 세션(Claude 8·Codex 26·Antigravity 20, 939턴)과 WSL 전체(26세션)에서 비교. 턴 수·상태·요청·최종 답변이 일치하지 않는 턴은 5개(Claude 1, Codex 4)이며 전부 최종 답변의 마스킹 차이다. 새 규칙이 `key=lambda`, `password=` 뒤 값, `"inputTokens":숫자`처럼 비밀이 아닌 값도 `***`로 가린다(과잉 마스킹, 안전한 방향). 이 규칙은 기존 수집기 `_redact_secrets`이며 서버 규칙과 동일하다. Codex 보조 세션 33개는 양쪽 모두 제외로 판정이 같다.
- **마스킹 실전 근거:** 마스킹을 끄고 추출하면 비밀 패턴이 잡히는 필드가 5개(조각 1종) 있고, 그 조각이 서버 저장본에 있는 경우는 0. 가려진 조각이 적어 근거는 약하다.
- **분기:** 분기 세션 1개(분기 시점 7번 턴, 부모 세션이 서버에 있고 부모 턴 7개 저장)로 일관. Claude·Codex의 분기 표본은 없다.
- **진행 중 턴:** 이 작업 세션 81턴 중 서버 80턴(마지막 턴은 정지 5분 후 전송).
- **서버 부하:** Windows 재시작 후 대화 전송 67건 p50 35ms, 최대 476ms, 오류 0. 20:59의 10초 정지는 재현되지 않았고 원인은 미확인.
- **종료 기준 변경(600→60초):** 대화 전송은 이 값을 쓰지 않고 파일 상태로 판단하므로 영향 없음. 관제 화면 집계 영향은 이 작업 범위 밖이라 미확인.
- **LLM 키:** Windows·WSL 수집기 프로세스 환경에 LLM 키 없음(WSL은 프로세스 환경 확인, Windows는 사용자·시스템 환경 미설정과 env 파일 키 이름 확인). `connector/.env`를 읽는 코드는 없으며 파일은 `.gitignore`로 제외된다. 사용자 결정: 내일 RAG(SV05)에서 외부 API 키가 필요할 수 있어 파일은 삭제하지 않고 유지한다.

## 2026-12-09 마감 검증 범위 — 다음 날 재검사 기준

- **화면 후속 검사(18:16 KST, Codex 직접 실행):** 지난 전체 검사 뒤 `web/src/components/WorkTable.tsx`의 종료 분류 변경을 확인하고 `web`에서 `npm.cmd test -- --run`을 실행해 Vitest **23파일·346건 통과**, `npm.cmd run typecheck`로 `tsc --noEmit` 통과를 확인했다. 관련 화면 5파일과 수집기 2파일의 SHA-256은 이 검사 전후 동일했고, 화면 대상 `git diff --check`도 통과했다. 이 검사는 당시 작업 트리의 화면 코드만 검증한다.
- **시점 구분:** 앞 절의 Python 전체 **1750 passed / 7 skipped**는 17:10 무렵 스냅샷의 결과다. 이후 SV02 서버 및 SV03 수집기 코드·운영 반영이 진행됐으므로 이를 오늘 최종 코드의 전체 회귀 통과로 재사용하지 않는다. SV02 새 검사 19건 및 SV03 단위 10건·수집기→서버 3건, 실전 전송 결과는 해당 담당의 앞선 절에 기록돼 있다. 전체 Python 재검사는 코드 변경 종료 뒤 `1208-T15`에서 수행한다.
- **운영 관찰의 범위:** 앞 절의 「서버 읽기 전용 대조」와 「WSL·Windows 반영 대기」는 그 시각의 결과다. 이후 다른 담당이 사용자 승인으로 SV02 서버와 SV03 대화 전송을 실제 환경에 반영했다고 이 문서에 기록했다. Windows의 60초 기준은 재시작으로 반영됐고, **관제 집계에 미친 영향은 아직 확인되지 않았다.** WSL의 기존 사용량 수집기 두 파일은 당시 차이가 있었으며 SV03 배포 목록에는 포함되지 않아 다음 시작 때 재대조가 필요하다. 이번 마감 문서화에서 운영 데이터·서비스를 다시 건드리거나 실시간 수치를 재조회하지 않았다.

### 1209-SV02·SV03 시험 수 확정 (2026-12-09 22시대)

- **전체 시험:** `pytest -q`(백업 시험 2건 제외) **1782 passed, 5 skipped, 2 deselected**(292초). SV02·SV03 코드와 현재 저장소 변경을 모두 포함한 값이다. 앞서 17:10 스냅샷의 1750/7은 이 값으로 대체한다.
- **신규 32건:** 수신 API 통합 8(`test_conversation_ingest.py`), 마스킹 11(`test_conversation_redaction.py`), 수집기 단위 10(`test_conversation_sync.py`), 수집기→서버 종단 3(`test_conversation_sync_e2e.py`). 따로 실행해 32 passed(13초). SV02는 19건(8+11), SV03는 13건(10+3)이다.
- **제외한 2건:** `test_ops_backup_restore.py::test_backup_encryption_roundtrip`, `::test_backup_cli_verify_encrypted_reports_restore_error`. **원인 확정:** Git Bash의 GNU tar가 `C:` 경로를 원격 호스트로 해석해 `Cannot connect to C: resolve failed`로 실패한다. Windows 기본 `tar.exe`가 먼저 잡히는 PowerShell에서는 2건 모두 통과(2 passed). 제품 코드·SV02/SV03 변경과 무관한 실행 환경 차이이며, 이 시험 파일은 다른 담당의 미커밋 수정이 있다. 시험을 Git Bash에서 돌릴 때는 `tar` 경로가 Windows 쪽을 가리켜야 한다.
- **커밋 정리 메모:** 저장소에 SV02·SV03와 무관한 미커밋 변경(web 화면, 사용량·수집기 변경, 위 백업 시험 수정, `scripts/` 3개)이 섞여 있다. 커밋은 파일을 골라 올리고, `collector_common.py`·`scanners/gemini.py`는 Windows에서 이미 실행 중인 코드이므로 그 담당 변경과 함께 올릴지 먼저 정한다.
