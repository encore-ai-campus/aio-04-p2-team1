# Research — 현재 수집기와 서버 계약에서 확인한 사실

Rust 구현이 따라야 하는 기존 동작을 코드에서 확인해 정리했다. 근거 파일을 함께 적는다.

## 1. 이벤트 봉투와 멱등

근거: `connector/collector_common.py`, `connector/adapters/devin.py`, `src/agentcenter/services/ingestion.py`

```jsonc
// POST /api/v1/events/batch body
{ "events": [
  {
    "id": "claude-<32 hex>",
    "type": "run_state_changed",          // session_started | session_ended | run_state_changed | usage_reported | run_step | custom:*
    "occurred_at": "2026-12-05T09:00:00.000Z",
    "session_id": "external-session-key",
    "run_id": "external-run-key",
    "source_epoch": "<collector instance epoch>",
    "source_sequence": 42,
    "project_id": "",
    "payload": { "client_name": "claude-code", "status": "running", "doing": "…" }
  }
]}
```

- 이벤트 id는 **결정적**이며 Python과 동일해야 한다:
  `prefix + sha1(f"{session_key}|{etype}|{status}|{seq}|{tag}")[:32]`
  (`prefix`는 소스별: `claude-`, `codex-`, `gemini-`, `devin-`, `local-` 등)
- 서버는 `(connector_id, event_id)` UNIQUE로 중복을 흡수한다. 재전송 시 동일 id·동일 payload면 duplicate.
- payload 화이트리스트(DevinAdapter): `client_name`, `status`, `requested_model`, `response_model`,
  `model_label`, `snapshot_id`, `provider_family`, `surface`, `title`, `doing`, `project`,
  `evidence`, `usage{input_tokens, output_tokens, cached_tokens, estimated_cost, currency, pricing_version}`.
- 상태 enum: `unknown|idle|queued|running|waiting_input|waiting_approval|completed|failed|cancelled`.
  미지 상태는 `unknown`으로 투영(원문 상태를 observed로 주장하지 않음).
- `run_step` payload(별도 계약): `step_key`, `name`, `kind:"tool"`, `status:"completed"|"failed"`,
  `started_at`, `ended_at`, `duration_ms`, `attempt`, `error`, `result_summary`.
  서버가 필드 타입·길이를 검증한다(`ingestion._validate_run_step_payload`).

## 2. 전송·재시도

근거: `connector/collector_common.py::CollectorHTTP`

- `POST /api/v1/events/batch` — 3회 시도, 429/5xx만 재시도, 1s→2s→4s(캡 8s).
- 응답 본문 최대 4MB, 초과 시 실패 처리.
- `POST /api/v1/heartbeats` — 단발, 실패 시 다음 주기.
- 리다이렉트 금지: 3xx는 오류(Authorization 헤더 유출 방지).
- TLS 검증 필수. 커스텀 CA는 `--ca-file`로 지원(사내 CA 대응).
- 4xx는 재시도하지 않는다.

## 3. 소스별 로컬 데이터

근거: `connector/claude_code_collector.py`, `codex_collector.py`, `gemini_collector.py`,
`devin_collector.py`, `local_agent_collector.py`, `local_session_sources.py`

| 소스 | 위치(기본) | 형식 | 핵심 추출 |
|---|---|---|---|
| claude | `~/.claude/projects/**/*.jsonl` | JSONL (assistant/user message) | model, tool_use/tool_result, usage, timestamp, cwd |
| codex | `~/.codex/sessions/**/rollout-*.jsonl` | JSONL | `function_call`/`output`, usage, cwd/model |
| gemini | `~/.gemini/...` (SQLite/로그) | SQLite + logs | tool steps, tokens, session 상태 |
| devin | `~/.config/devin/sessions.db` | SQLite | tool_calls, tokens, status |
| local | 프로세스 스캔 + `local_session_sources.py`(opencode/goose/crush) | OS 프로세스/세션 | comm/args 미수집 원칙, 세션 요약 |

공통 규칙:
- 살아있는 세션만(파일 mtime 기준, `ENDED_SECONDS`) 스캔하고, tail 윈도우로 최근 구간만 읽는다(대용량 보호).
- 상태 변화 감지 시그니처: `status|doing|title|project|model` (토큰/시각 제외).
- 변화 없으면 heartbeat 주기 외 emit 없음.
- 세션 소멸 시 `session_ended` 1회 후 추적 해제. 재등장 시 `session_started`부터 다시.
- 원문 프롬프트·파일 본문은 payload에 넣지 않는다(도구 결과 첫 줄은 redact+clip 예외, `run_step`).

## 4. 스킬 인벤토리 동기화

근거: `connector/skill_inventory.py`, `src/agentcenter/api/routers/local_skills.py`

- 스캔 루트: `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.config/devin/skills`, `<cwd>/.devin/skills`
  (Windows: `%USERPROFILE%\.agents\skills` 등 동일 홈 기준).
- 소스별 결과: `{id, path, reachable, skills:[...]}`.
- 스킬 필드: `name, relpath, enabled, description, version, allowed_tools, frontmatter, file_count, size_bytes, mtime, has_skill_md, parse_error`.
  `.disabled/<name>`은 `enabled=false`로 수집.
- 스캔 결과 해시(SHA-256, 정렬 JSON)가 이전과 같으면 sync POST 생략.
- sync는 `POST /api/v1/connectors/self/skills/sync`, 성공 시 `{ok, sources, skills}`.

## 5. 스킬 op 실행

근거: `connector/skill_ops.py`, `src/agentcenter/services/local_skills.py`

- `GET /connectors/self/skill-ops/pending` → `{ops:[{id, op, payload, ...}]}` (구형 `items` 허용).
- `POST /connectors/self/skill-ops/{id}/claim` → `{claim_token}`. 실행 전 필수.
- `POST /connectors/self/skill-ops/{id}/result` body: `{status:"done"|"failed", claim_token, result?, error?}`.
- 서버 validator가 허용하는 op: `install_git`, `upload`, `uninstall`, `set_enabled`, `read_file`, `write_file`.
- `install_git`: `source_id`, `url`(또는 `repo`), `ref?`, `name?`. url은 https·허용 호스트·443만.
- `upload`: `source_id`, `name`, `files:[{path, content}]` (파일 수/크기 상한).
- `read_file` 결과 content는 512KB 이하로 잘라 보고(초과 시 413으로 op 고착 방지).

## 6. 설정·상태·하트비트

근거: `connector/pc_config.py`, `connector/pc_collector.py`, `src/agentcenter/services/collector_config.py`

- `GET /connectors/self/config` → `{version, config, updated_at}`.
- `config`: `min_agent_version`, `sources{claude,codex,gemini,devin,local_agent}`, `poll_seconds`(10~3600),
  `heartbeat_seconds`(10~3600), `skill_actions{enabled}`, `usage_hud{enabled}`.
- 필드 단위 fail-safe: 잘못된 값은 기본값, 알 수 없는 필드는 무시.
- `POST /connectors/self/status` body: `agent`, `agent_version`, `sources[]`, `skill_actions` 큐 요약, `host_label`.
  서버는 수신 시각을 `reported_at`으로 사용(클라이언트 시각 미신뢰).
- 하트비트는 `POST /api/v1/heartbeats` (connector Bearer).
- register: `POST /api/v1/connectors/enroll {token, machine?}` → 201
  `{connector_id, machine_id, organization_id, credential, recovery_epoch}` (credential은 1회만 노출).

## 7. 플랫폼 차이 조사

| 항목 | macOS | Linux | Windows |
|---|---|---|---|
| 서비스 | launchd LaunchAgent plist | systemd user/system unit | 작업 스케줄러(로그온) / SCM 서비스 |
| 종료 신호 | SIGTERM | SIGTERM | SCM control / Ctrl-C, 콘솔 이벤트 |
| 자격증명 | Keychain (`security`) | Secret Service(libsecret) | Credential Manager / DPAPI |
| 상태 경로 | `~/.agentcenter/collector` | `$XDG_STATE_HOME/agentcenter/collector` | `%LOCALAPPDATA%\agentcenter\collector` |
| 프로세스 | `sysinfo` | `sysinfo` | `sysinfo` |
| 경로 위험 | symlink | symlink | 대소문자 무시, 정션, 예약 이름, 드라이브 상대경로 |

Rust 크레이트 후보:
`tokio`, `reqwest`(rustls-tls, http2), `serde`/`serde_json`, `toml`, `clap`, `tracing`/`tracing-subscriber`/`tracing-appender`,
`thiserror`, `anyhow`(bin), `uuid`, `sha1`(또는 `sha2`+hex), `dirs`, `keyring`, `sysinfo`, `fs2`(파일 락),
`chrono`/`time`, `glob`/`ignore`, `tempfile`(dev), `wiremock`/`httpmock`(dev), `proptest`(dev),
`windows-service`(Windows 서비스 옵션), `libc`(unix 신호/락).

## 8. 발견한 제약·위험

- 세션 로그 포맷은 도구 버전에 따라 바뀐다 → 파서별 골든 픽스처와 버전 감지 필요.
- 이벤트 id 패리티가 깨지면 Python과 동시 실행 시 중복 데이터가 생긴다 → 계약 테스트 필수.
- Windows 경로 탈출은 POSIX 검사로 막을 수 없다 → canonicalize + prefix + 예약 이름 검사.
- 서버 레이트리밋(ingest 버킷)이 config/status/sync에도 적용된다 → 주기 기본값(60/300/60초)을 지킨다.
- `install_git`은 git CLI 의존 → 미설치 시 해당 op만 실패로 보고.
