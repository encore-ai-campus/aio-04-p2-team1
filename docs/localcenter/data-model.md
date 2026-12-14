# Data Model — Rust 타입·설정·상태 스키마

serde 기반 타입 초안. 필드 이름은 서버 JSON과 1:1이다. 공개 타입은 `lib.rs`에서 재노출한다.

## 1. 설정

### LocalConfig (파일/CLI/env, 최우선)

`~/.config/agentcenter/collector.toml` (Windows: `%APPDATA%\agentcenter\collector.toml`)

```toml
base_url = "https://agentcenter.example.com"
state_dir = ""            # 비우면 OS 기본
log_level = "info"        # error|warn|info|debug
log_json = false
ca_file = ""              # 사내 CA PEM

[sources]
claude = true
codex = true
gemini = true
devin = true
local = true
claude_root = ""          # 비우면 기본 경로
codex_root = ""
gemini_root = ""
devin_root = ""

[skills]
enabled = true
sync_seconds = 300
roots = { agents = "", claude = "", codex = "", devin = "" }  # 비우면 기본

[git]
allowed_hosts = ["github.com", "gitlab.com", "bitbucket.org"]
```

우선순위: CLI > 환경변수 > 로컬 파일 > 서버 config(주기/on-off만).

### ServerConfig (GET /connectors/self/config)

```rust
#[derive(Debug, Clone, Deserialize)]
pub struct ServerConfigDoc {
    pub version: i64,
    pub updated_at: Option<String>,
    pub config: ServerConfig,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ServerConfig {
    pub min_agent_version: String,
    pub sources: BTreeMap<String, bool>,   // claude|codex|gemini|devin|local_agent
    pub poll_seconds: u64,                 // 10..=3600
    pub heartbeat_seconds: u64,            // 10..=3600
    pub skill_actions: Toggle,             // { enabled: bool }
    pub usage_hud: Toggle,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Toggle { pub enabled: bool }
```

검증 원칙: 필드 단위 fail-safe. 알 수 없는 키는 무시(serde 기본). 범위 밖 값은 기본값.

## 2. 인증·상태 디렉터리

### Credential

```rust
pub struct Credential {
    pub connector_id: String,
    pub machine_id: String,
    pub organization_id: String,
    pub token: String,          // 평문은 저장 시 키체인/파일에만
    pub recovery_epoch: String,
}
```

- 키체인 서비스명: `agentcenter-collector`
- 파일 폴백: `<config_dir>/credential` (Unix 0600, Windows DPAPI 암호화 후 저장)

### StateFile (소스별)

`<state_dir>/<source>.json`

```jsonc
{
  "schema": 1,
  "source": "claude",
  "epoch": "2026-12-05T08:00:00Z-ab12cd",
  "updated_at": "2026-12-05T09:00:00Z",
  "sessions": {
    "<session_key>": {
      "seq": 12,
      "signature": "running|doing text|title|project|model",
      "tokens_in": 1200,
      "tokens_out": 800,
      "requests": 4,
      "tool_calls": 2,
      "ended": false,
      "last_emit_at": "2026-12-05T08:59:00Z"
    }
  },
  "dedupe": ["claude-…", "claude-…"],   // 최근 2,000개 링버퍼
  "skill_sync_hash": "sha256:…"
}
```

원자적 쓰기: 임시 파일(`*.tmp`) → fsync → rename. 파싱 실패 시 `<file>.corrupt-<ts>`로 백업하고 초기 상태로 시작.

### EventEnvelope

```rust
#[derive(Debug, Clone, Serialize)]
pub struct EventEnvelope {
    pub id: String,
    #[serde(rename = "type")]
    pub etype: String,
    pub occurred_at: String,
    pub session_id: String,
    pub run_id: String,
    pub source_epoch: String,
    pub source_sequence: i64,
    pub project_id: String,
    pub payload: EventPayload,
}

#[derive(Debug, Clone, Serialize, Default)]
pub struct EventPayload {
    pub client_name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<RunStatus>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub doing: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub project: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub requested_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub response_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider_family: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub surface: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub usage: Option<Usage>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub evidence: Option<String>,
}
```

`RunStatus`는 enum + `#[serde(rename_all = "snake_case")]`; 미지 값은 `Unknown`.

### RunStepPayload

```rust
pub struct RunStepPayload {
    pub step_key: String,     // 도구 호출 id (안정적)
    pub name: String,
    pub kind: String,         // "tool"
    pub status: String,       // completed|failed
    pub started_at: Option<String>,
    pub ended_at: Option<String>,
    pub duration_ms: Option<u64>,
    pub attempt: u32,
    pub error: Option<String>,        // 300자 이하, 시크릿 redact
    pub result_summary: Option<String>, // 200자 이하, 본문 금지
}
```

## 3. 스킬

```rust
pub struct SkillSyncPayload { pub sources: Vec<SkillSource> }

pub struct SkillSource {
    pub id: String,             // agents|claude|codex|devin|project
    pub path: String,
    pub reachable: bool,
    pub skills: Vec<SkillItem>,
}

pub struct SkillItem {
    pub name: String,
    pub relpath: String,
    pub enabled: bool,
    pub description: Option<String>,
    pub version: Option<String>,
    pub allowed_tools: Vec<String>,
    pub frontmatter: serde_json::Value,
    pub file_count: u64,
    pub size_bytes: u64,
    pub mtime: Option<String>,
    pub has_skill_md: bool,
    pub parse_error: Option<String>,
}

pub struct PendingOps { pub ops: Vec<SkillOp> }

pub struct SkillOp {
    pub id: String,
    pub op: SkillOpKind,      // install_git|upload|uninstall|set_enabled|read_file|write_file
    pub payload: serde_json::Value,
    pub created_at: Option<String>,
}

pub struct OpResult {
    pub status: OpStatus,     // Done|Failed
    pub claim_token: String,
    pub result: Option<serde_json::Value>,
    pub error: Option<String>,
}
```

## 4. 상태 보고

```rust
pub struct StatusReport {
    pub agent: String,        // "agentcenter-collector"
    pub agent_version: String,
    pub host_label: String,
    pub sources: Vec<SourceStatus>,
    pub skill_actions: SkillQueueStatus,
}

pub struct SourceStatus {
    pub id: String,
    pub state: SourceState,   // ok|degraded|error|disabled
    pub sessions: usize,
    pub last_error: Option<String>,
}

pub struct SkillQueueStatus {
    pub pending: usize,
    pub last_status: Option<String>,
    pub last_error: Option<String>,
}
```

## 5. OS별 경로

| 용도 | macOS | Linux | Windows |
|---|---|---|---|
| config | `~/Library/Application Support/agentcenter` | `$XDG_CONFIG_HOME/agentcenter` | `%APPDATA%\agentcenter` |
| state | `~/.agentcenter/collector` | `$XDG_STATE_HOME/agentcenter/collector` | `%LOCALAPPDATA%\agentcenter\collector` |
| skills 기본 | `~/.agents/skills` 등 홈 기준 | 동일 | `%USERPROFILE%\.agents\skills` 등 |
| 서비스 | `~/Library/LaunchAgents/com.agentcenter.collector.plist` | `~/.config/systemd/user/agentcenter-collector.service` | 작업 스케줄러 작업 `AgentCenter Collector` |

## 6. 스키마 버전·마이그레이션

- `schema` 필드로 버전 관리. 미래 버전이면 읽지 않고 백업 후 새로 시작(안전).
- 구버전 → 신버전은 `migrate_v1_to_v2` 같은 순수 함수로 테스트.
- 마이그레이션 실패는 수집 중단이 아니라 해당 소스 상태 `error`로 보고.
