# Detailed Design — agentcenter-collector (Rust)

## 1. 프로세스 모델

```
main
 └─ cli (clap)
     ├─ enroll   → HTTP 1회, credential 저장
     ├─ run      → daemon
     ├─ status   → 로컬 상태/설정/최근 오류 출력
     ├─ doctor   → 권한·경로·네트워크·git 존재 점검
     └─ install-service / uninstall-service

daemon
 ├─ ConfigLoop   : GET self/config → 검증 → version 변경 시 브로드캐스트
 ├─ Supervisor   : 소스 task 생명주기(시작/중지/재시작, 지수 백오프)
 │   ├─ SourceTask(claude)
 │   ├─ SourceTask(codex)
 │   ├─ SourceTask(gemini)
 │   ├─ SourceTask(devin)
 │   └─ SourceTask(local)
 ├─ SkillInventoryLoop : 스캔→해시→필요 시 sync
 ├─ SkillOpLoop        : pending→claim→execute→result
 ├─ HeartbeatLoop      : POST /heartbeats
 └─ StatusLoop         : POST /connectors/self/status
```

- Tokio 멀티스레드 런타임, `CancellationToken`으로 우아한 종료.
- 각 loop는 독립 task. panic은 `JoinHandle`에서 잡아 소스 상태 `error`로 보고하고 supervisor가 재시작(최대 5회, 1→2→4→8→16s).
- 단일 인스턴스: Unix `flock(LOCK_EX|LOCK_NB)`, Windows `LockFileEx`/`fs2`로 state 디렉터리 락.
- 종료: SIGTERM/SIGINT(Unix), SCM control 또는 Ctrl-C(Windows) → 토큰 취소 → 진행 중 배치 1회 flush(최대 5s) → 상태 원자적 저장 → 종료 코드 0.

## 2. Source trait

```rust
pub trait Source: Send + Sync + 'static {
    fn id(&self) -> &'static str;                 // claude|codex|gemini|devin|local
    fn scan(&self, now: SystemTime) -> ScanResult; // IO + 파싱 (블로킹은 spawn_blocking)
    fn diff(&self, prev: &SourceState, snap: &ScanSnapshot) -> Vec<EventDraft>;
}

pub struct EventDraft {
    pub etype: EventType,
    pub tag: String,          // id 해시 입력
    pub occurred_at: String,
    pub session_key: String,
    pub payload: EventPayload,
    pub seq_hint: i64,
}
```

`diff`는 순수 함수로 유지한다(상태 + 스냅샷 → 이벤트). IO는 `scan`에만. 이 분리가 소스별 골든 테스트를 쉽게 한다.

### 스캔 윈도우

- 활성 파일만: mtime이 `ACTIVE_WINDOW`(기본 2시간) 이내. Claude/Codex는 tail 512KB, head 128KB.
- 라인 최대 1MB, 파일 최대 256MB(초과 시 tail만).
- JSONL 파싱 실패 라인은 건너뛰고 `parse_errors += 1`.
- Windows/Linux/macOS 동일 로직(경로만 다름).

### 세션 diff 규칙

1. 새 세션 → `session_started` + 첫 `run_state_changed`.
2. 시그니처(`status|doing|title|project|model`) 변경 → `run_state_changed`.
3. 토큰 누적 증가 → 델타 `usage_reported`(감소는 무시).
4. 도구 단계 완료 → `run_step`(step_key 안정, attempt=같은 name 순번).
5. 활성 목록에서 사라짐 → `session_ended` 1회 후 추적 제거.
6. 변화 없음 + heartbeat 주기 도달 → `run_state_changed`(상태 유지 신호).

## 3. 이벤트 id와 상태 커밋

```rust
pub fn event_id(prefix: &str, session_key: &str, etype: &str, status: &str, seq: i64, tag: &str) -> String {
    let raw = format!("{session_key}|{etype}|{status}|{seq}|{tag}");
    format!("{prefix}{}", hex::encode(sha1(raw.as_bytes()))[..32].to_string())
}
```

- `prefix`: `claude-`, `codex-`, `gemini-`, `devin-`, `local-`.
- `tag`: payload 핵심 값(예: 상태/doing/토큰 델타). 같은 seq·다른 payload는 다른 id.
- **커밋 순서**: 배치 POST 200 수신 → 응답 results 확인 → 해당 이벤트의 seq/시그니처/델타 기준선을 상태에 반영 → 원자적 저장. 실패 시 상태 미변경(다음 주기 재전송, 서버 dedupe).
- 상태 저장 전 crash → 재전송 중복(안전). 저장 후 crash → 유실 없음.

## 4. HTTP 계층

```rust
pub struct ApiClient { base: Url, token: SecretString, http: reqwest::Client }

impl ApiClient {
    pub async fn batch(&self, events: &[EventEnvelope]) -> Result<BatchResponse>;
    pub async fn heartbeat(&self) -> Result<()>;
    pub async fn config(&self) -> Result<ServerConfigDoc>;
    pub async fn status(&self, report: &StatusReport) -> Result<()>;
    pub async fn skill_sync(&self, payload: &SkillSyncPayload) -> Result<()>;
    pub async fn ops_pending(&self) -> Result<PendingOps>;
    pub async fn op_claim(&self, id: &str) -> Result<ClaimToken>;
    pub async fn op_result(&self, id: &str, body: &OpResult) -> Result<()>;
}
```

- `reqwest` + `rustls-tls`, HTTP/2, `redirect::Policy::none()`.
- 타임아웃: 연결 5s, 전체 20s(배치). `--ca-file`로 `Certificate::from_pem`.
- 재시도: 429/5xx, 1→2→4s(±20%), 최대 3회. `Retry-After` 우선. 4xx 즉시 실패.
- 인증 실패(401/403)가 3회 연속이면 `StatusReport.sources[].state=error` + 안내 로그(시크릿 없이).
- 응답 4MB 상한.

## 5. 설정 병합·hot-reload

```rust
pub struct EffectiveConfig {
    pub poll: Duration,
    pub heartbeat: Duration,
    pub sources: BTreeMap<SourceId, bool>,   // 로컬 enabled AND 서버 enabled
    pub skills_enabled: bool,
}
```

- 로컬 `[sources]`가 false면 서버가 true여도 비활성(로컬 우선).
- 서버 `poll_seconds`/`heartbeat_seconds`는 클램프(10~3600). 변경 시 supervisor에 반영(소스 task 재시작 없이 주기만 갱신).
- config 조회 실패: 마지막 정상본 사용, `config_age`를 status에 포함.
- `min_agent_version` 미달: 수집은 지속, status에 `version_warning=true`.

## 6. 스킬 인벤토리

- 루트 5종(기본): `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.config/devin/skills`, `<cwd>/.devin/skills`.
- 각 스킬 디렉터리: `SKILL.md` 존재/파싱, `.disabled/<name>` → enabled=false, 파일 수/크기/mtime 합산.
- **심볼릭 링크/정션은 따라가지 않는다**(Windows 포함). `read_link` 발견 시 `parse_error=symlink`.
- 해시: 정렬 JSON의 SHA-256(변경 없으면 sync 생략).
- sync는 300초 또는 해시 변경 시. `reachable=false`도 전송.

## 7. 스킬 op 실행

### 경로 jail (모든 OS)

```rust
pub fn resolve_skill_path(root: &Path, name: &str, rel: Option<&str>) -> Result<PathBuf> {
    // 1) name: [A-Za-z0-9._-]+, 점 시작 금지, 예약 이름 금지(Windows)
    // 2) root canonicalize
    // 3) 후보 경로 join → canonicalize(존재 시)
    // 4) 후보.starts_with(root) (Windows: case-insensitive)
    // 5) 심볼릭 링크/정션/재분석 지점 거부
}
```

- Windows 예약 이름(`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`)과 후행 점/공백 거부.
- 드라이브 상대경로(`C:foo`), UNC(`\\server\share`), `\\?\` prefix 거부.
- 쓰기 전 부모 디렉터리 생성은 root 내부에서만.

### op별 동작

| op | 동작 | 제한 |
|---|---|---|
| `install_git` | `git clone --depth 1 [--branch ref] url <tmp>` → SKILL.md 확인 → root/name으로 rename | https, 443, allowlist, ref 정규식 |
| `upload` | files[]를 root/name에 쓰기 | 파일 수 ≤ 100, 합계 ≤ 5MB, 경로 jail |
| `uninstall` | root/name 삭제 | root 밖 거부, `.disabled` 포함 정리 |
| `set_enabled` | `<name>` ↔ `.disabled/<name>` 이동 | 동일 볼륨, rename 실패 시 복사+삭제 |
| `read_file` | SKILL.md 또는 스킬 내부 상대경로 읽기 | ≤512KB로 clip |
| `write_file` | 스킬 내부 상대경로 쓰기(백업) | ≤512KB, 경로 jail |

- git 실행은 `Command::new("git").args([...])` — 셸 없음, `--` 구분, `GIT_TERMINAL_PROMPT=0`.
- 실패는 `{status:"failed", error:"<짧은 사유>"}`로 보고. 에러에 URL 자격증명/토큰 미포함.

## 8. 상태 보고·로그

- status: 60초. `sources[]`는 수집기 자기보고(서버 실시간 관측 아님).
- 로그: `tracing` JSON 옵션, 파일 로테이션(일 1회, 7일). 필드: ts, level, target, source, event, session_hash(원문 아님).
- 시크릿 마스킹: `token`, `Authorization`, `credential`, URL userinfo, PEM, JWT, `key=value` 패턴.
- 메트릭(로컬): 이벤트 emit/성공/실패, 배치 지연, 파싱 오류, op 결과. `status`에서 요약 출력.

## 9. 플랫폼 계층

| 기능 | Unix(`cfg(unix)`) | Windows(`cfg(windows)`) |
|---|---|---|
| 서비스 | launchd plist / systemd unit 생성·등록 | `schtasks /Create /SC ONLOGON` 기본, `windows-service` 선택 |
| 종료 | `tokio::signal::unix` SIGTERM/SIGINT | `tokio::signal::ctrl_c` + SCM handler |
| 락 | `flock` | `LockFileEx`(fs2) |
| 자격증명 | Keychain / Secret Service → 파일 0600 | Credential Manager → DPAPI 파일 |
| 경로 | XDG/홈 | `%APPDATA%`, `%LOCALAPPDATA%`, 예약 이름 |
| 프로세스 | `sysinfo` | `sysinfo` |

서비스 파일은 템플릿 문자열로 생성하고, 골든 테스트로 내용을 검증한다. 설치는 사용자 권한(LaunchAgent, `systemctl --user`, 로그온 작업)을 기본으로 하고, 시스템 전역은 옵션 플래그로만.

## 10. 오류 분류

```rust
#[derive(thiserror::Error, Debug)]
pub enum CollectorError {
    #[error("config: {0}")] Config(String),
    #[error("auth: {0}")] Auth(String),
    #[error("network: {0}")] Network(#[from] reqwest::Error),
    #[error("state: {0}")] State(String),
    #[error("source {source}: {message}")] Source { source: &'static str, message: String },
    #[error("skill op {op}: {message}")] SkillOp { op: String, message: String },
    #[error("platform: {0}")] Platform(String),
}
```

- 소스 오류는 해당 소스 상태만 `error`로. 전역 중단 없음.
- 인증 오류는 재시도 루프와 분리해 상태 보고로 승격.
- `anyhow`는 bin 진입점에서만.

## 11. 빌드·패키징

| OS | 타깃 | 산출물 |
|---|---|---|
| macOS | `aarch64-apple-darwin`, `x86_64-apple-darwin` | universal2 바이너리, `install.sh` |
| Linux | `x86_64-unknown-linux-musl`, `aarch64-unknown-linux-musl` | 정적 바이너리, `install.sh` |
| Windows | `x86_64-pc-windows-msvc` | zip + `install.ps1`, (후속) MSI |

- 릴리스 아티팩트에 SHA-256 체크섬. 서명/공증은 후속.
- CI: 3 OS matrix, `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test`, `cargo audit`.
