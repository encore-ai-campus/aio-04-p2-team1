//! 수집 데몬 — 소스별 주기 스캔, 지수 백오프, 스풀 적재·전송, 하트비트.
//!
//! Python `connector/pc_collector.py`의 `SourceManager` 라이프사이클과
//! `connector/collector_common.py`의 스풀 전송 순서를 이식한다. Rust
//! 구현은 스레드 대신 **단일 루프**다 — 소스는 trait object로 주입되고
//! `run_once`가 순서대로 스캔한다.
//!
//! 계약:
//! - 스캔 성공 → 이벤트를 `batch_size` 단위로 스풀에 적재.
//! - 스캔 실패 → 지수 백오프(2^n초, 상한 5분), 성공 시 리셋.
//! - 스풀 적재 후 `pending` → `post_batch` → `Accepted`면 `ack`.
//! - `Rejected`(4xx)는 ack하지 않고 보류한다(운영자 개입 필요, 로그만).
//! - 토큰·credential은 로그·`status()`에 남기지 않는다.

use std::collections::{BTreeMap, HashSet};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use serde_json::{json, Map, Value};

use crate::config::{Config, RemoteConfig, DEFAULT_HEARTBEAT_SECONDS};
use crate::events::Event;
use crate::heartbeat::{self, Heartbeat};
use crate::http::{self, PostOutcome};
use crate::spool::Spool;

/// 스풀 보관 배치 수 상한(`main::SPOOL_MAX_ITEMS`와 동일).
const SPOOL_MAX_ITEMS: usize = 2_000;
/// 스풀 보관 바이트 상한 — 256MiB.
const SPOOL_MAX_BYTES: u64 = 256 * 1024 * 1024;
/// 재시도 백오프 상한(초) — 5분.
pub const BACKOFF_CAP_SECS: f64 = 300.0;
/// 원격 config 폴링 주기(초). Python `AGENTCENTER_PC_CONFIG_SECONDS` 기본값.
pub const CONFIG_POLL_SECS: u64 = 300;
/// `status()`/로그에 남기는 오류 문자열 최대 길이.
const ERROR_CLIP: usize = 256;

/// 데몬이 스캔하는 세션 소스 1개.
///
/// 실제 스캐너(`crate::sources`)가 구현한다. 테스트는 가짜 구현을 주입한다.
pub trait ScanSource {
    /// 소스 식별자(`claude`, `codex`, `gemini`, `local_agent` …).
    fn key(&self) -> &'static str;
    /// `now`(Unix 초) 기준으로 새 이벤트를 수집한다.
    fn scan(&mut self, now: f64) -> Result<Vec<Event>>;
}

/// 소스 1개의 마지막 결과.
#[derive(Debug, Clone)]
struct SourceState {
    last_success: Option<f64>,
    last_error: Option<String>,
    failures: u32,
    /// 이 시각 전에는 재스캔하지 않는다(백오프).
    next_allowed: f64,
}

impl Default for SourceState {
    fn default() -> Self {
        Self {
            last_success: None,
            last_error: None,
            failures: 0,
            next_allowed: 0.0,
        }
    }
}

/// 수집 데몬.
pub struct Daemon {
    cfg: Config,
    sources: Vec<Box<dyn ScanSource>>,
    spool: Spool,
    state: BTreeMap<&'static str, SourceState>,
    /// 원격 config가 내려준 마지막 정상본. 없으면 로컬 설정만 쓴다.
    remote: Option<RemoteConfig>,
    /// 소스 스캔 주기(초).
    poll_secs: u64,
    /// 하트비트 주기(초).
    heartbeat_secs: u64,
    /// 마지막 하트비트 성공 시각 — 스냅샷 갱신은 매 주기라 이력 손실 없음.
    last_heartbeat: Option<f64>,
    /// 다음 원격 config 조회 시각.
    next_config_fetch: f64,
    /// 관측한 세션 id — 하트비트 `sessions` 집계.
    sessions: HashSet<String>,
}

impl Daemon {
    /// 스풀을 열고 데몬을 만든다. 네트워크는 건드리지 않는다.
    pub fn new(cfg: Config, sources: Vec<Box<dyn ScanSource>>) -> Result<Self> {
        let spool = Spool::open(&cfg.spool_dir, SPOOL_MAX_ITEMS, SPOOL_MAX_BYTES)
            .with_context(|| format!("스풀 열기 실패: {}", cfg.spool_dir.display()))?;
        let now = unix_now();
        // 스캔 전에도 status()가 모든 소스를 보여주도록 미리 등록한다.
        let state = sources
            .iter()
            .map(|source| (source.key(), SourceState::default()))
            .collect();
        Ok(Self {
            poll_secs: cfg.poll_secs,
            heartbeat_secs: DEFAULT_HEARTBEAT_SECONDS,
            cfg,
            sources,
            spool,
            state,
            remote: None,
            last_heartbeat: None,
            next_config_fetch: now + CONFIG_POLL_SECS as f64,
            sessions: HashSet::new(),
        })
    }

    /// 1사이클 — 스캔 → 스풀 적재 → 배치 전송. 전송(수용)한 이벤트 수를 돌려준다.
    ///
    /// 소스 스캔 실패는 데몬을 죽이지 않는다(백오프 기록 후 계속).
    pub fn run_once(&mut self) -> Result<usize> {
        let now = unix_now();
        self.scan_sources(now)?;
        self.drain_spool()
    }

    /// 종료 조건 없이(또는 `max_cycles`회) 주기 루프를 돈다.
    ///
    /// 마지막 사이클 뒤에는 대기하지 않는다 — 테스트·`--once`가 즉시 끝난다.
    pub fn run_forever(&mut self, max_cycles: Option<usize>) -> Result<()> {
        let limit = max_cycles.unwrap_or(usize::MAX);
        for cycle in 0..limit {
            let now = unix_now();
            if let Err(err) = self.scan_sources(now) {
                eprintln!("[daemon] 스캔 사이클 실패: {err}");
            }
            if let Err(err) = self.drain_spool() {
                eprintln!("[daemon] 스풀 전송 실패: {err}");
            }
            self.maybe_heartbeat(now);
            self.maybe_refresh_config(now);

            if cycle + 1 >= limit {
                break;
            }
            std::thread::sleep(Duration::from_secs(self.poll_secs.max(1)));
        }
        Ok(())
    }

    /// 소스별 마지막 성공/실패와 스풀 통계 — 토큰·본문은 포함하지 않는다.
    pub fn status(&self) -> Value {
        let mut sources = Map::new();
        for (key, state) in &self.state {
            sources.insert(
                (*key).to_string(),
                json!({
                    "last_success": state.last_success,
                    "last_error": state.last_error,
                    "failures": state.failures,
                    "next_allowed": state.next_allowed,
                }),
            );
        }
        let spool = self
            .spool
            .stats()
            .unwrap_or(crate::spool::SpoolStats { items: 0, bytes: 0 });
        json!({
            "sources": sources,
            "spool": {"items": spool.items, "bytes": spool.bytes},
            "sessions": self.sessions.len(),
            "poll_secs": self.poll_secs,
            "heartbeat_secs": self.heartbeat_secs,
            "last_heartbeat": self.last_heartbeat,
            "remote_config": self.remote.is_some(),
        })
    }

    /// 활성 소스를 순서대로 스캔해 스풀에 적재한다.
    fn scan_sources(&mut self, now: f64) -> Result<()> {
        let batch_size = self.cfg.batch_size.max(1);
        for source in &mut self.sources {
            let key = source.key();
            let enabled = self
                .remote
                .as_ref()
                .map(|remote| remote.source_enabled(key))
                .unwrap_or(true);
            if !enabled {
                continue;
            }

            let state = self.state.entry(key).or_default();
            if now < state.next_allowed {
                continue;
            }

            match source.scan(now) {
                Ok(events) => {
                    let mut payloads = Vec::with_capacity(events.len());
                    for event in &events {
                        self.sessions
                            .extend(session_id_of(event).map(str::to_string));
                        payloads.push(event_json(event));
                    }
                    for chunk in payloads.chunks(batch_size) {
                        let bytes = serde_json::to_vec(chunk).context("이벤트 배치 직렬화 실패")?;
                        self.spool
                            .enqueue(&bytes)
                            .with_context(|| format!("소스 {key} 이벤트 스풀 적재 실패"))?;
                    }
                    state.last_success = Some(now);
                    state.last_error = None;
                    state.failures = 0;
                    state.next_allowed = now;
                }
                Err(err) => {
                    state.failures = state.failures.saturating_add(1);
                    // 2^n초, 상한 5분 — 성공하면 다음 스캔에서 리셋된다.
                    let delay = 2f64
                        .powi(state.failures.min(16) as i32)
                        .min(BACKOFF_CAP_SECS);
                    state.next_allowed = now + delay;
                    let message = clip(&format!("{err:#}"), ERROR_CLIP);
                    state.last_error = Some(message.clone());
                    eprintln!(
                        "[daemon] 소스 {key} 스캔 실패({}회) — {delay:.0}초 후 재시도: {message}",
                        state.failures
                    );
                }
            }
        }
        Ok(())
    }

    /// 스풀을 seq 순서대로 전송한다. 거부/재시도 가능 오류에서 멈춘다.
    fn drain_spool(&self) -> Result<usize> {
        let items = self.spool.pending()?;
        let mut sent = 0usize;
        for item in items {
            let events: Vec<Value> = match serde_json::from_slice(&item.bytes) {
                Ok(events) => events,
                Err(err) => {
                    // 깨진 배치는 보존하되 큐에서는 격리한다 — 그대로 두면
                    // 매 사이클 재파싱 로그가 쌓이고, 그냥 넘기면(continue)
                    // 뒤 배치가 먼저 승인돼 receive_cursor 순서가 뒤집힌다.
                    eprintln!("[daemon] 스풀 배치 파싱 실패(격리) seq={}: {err}", item.seq);
                    // seq 재사용·동일 초 재격리로 기존 .corrupt를 덮어쓰지 않게
                    // 나노초 스탬프를 붙인다. `.id`도 함께 치워 고아 파일을 남기지 않는다.
                    let stamp = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    let quarantine = |suffix: &str| {
                        item.path.with_file_name(format!(
                            "{}.{suffix}-{stamp}",
                            item.path
                                .file_name()
                                .map(|n| n.to_string_lossy().into_owned())
                                .unwrap_or_default()
                        ))
                    };
                    let moved = std::fs::rename(&item.path, quarantine("corrupt")).and_then(|_| {
                        let id_path = item.path.with_extension("id");
                        if id_path.exists() {
                            std::fs::rename(&id_path, quarantine("id"))?;
                        }
                        Ok(())
                    });
                    match moved {
                        Ok(()) => continue,
                        // 격리 실패(권한 등) — 순서 유지를 위해 보류하고 다음 사이클 재시도.
                        Err(rename_err) => {
                            eprintln!(
                                "[daemon] 스풀 배치 격리 실패 seq={}: {rename_err}",
                                item.seq
                            );
                            break;
                        }
                    }
                }
            };
            let batch_id = item.id.as_str();
            match http::post_batch(&self.cfg, batch_id, &events) {
                PostOutcome::Accepted { accepted, rejected } => {
                    self.spool.ack(item.seq)?;
                    sent += events.len();
                    if rejected > 0 {
                        eprintln!(
                            "[daemon] 배치 seq={} accepted={accepted} rejected={rejected}",
                            item.seq
                        );
                    }
                }
                PostOutcome::Rejected { status, body } => {
                    // 4xx — 재시도 무의미. ack하지 않고 순서를 유지한 채 보류.
                    eprintln!(
                        "[daemon] 배치 seq={} 거부(보류) status={status}: {}",
                        item.seq,
                        clip(body.trim(), ERROR_CLIP)
                    );
                    break;
                }
                PostOutcome::Retryable { status, error } => {
                    eprintln!(
                        "[daemon] 배치 seq={} 재시도 예정 status={status:?}: {}",
                        item.seq,
                        clip(error.trim(), ERROR_CLIP)
                    );
                    break;
                }
            }
        }
        Ok(sent)
    }

    /// 하트비트가 주기(성공 시각 기준)를 넘겼으면 1회 전송한다.
    fn maybe_heartbeat(&mut self, now: f64) {
        let due = match self.last_heartbeat {
            Some(last) => now - last >= self.heartbeat_secs as f64,
            None => true,
        };
        if !due {
            return;
        }
        let spool_items = self.spool.stats().map(|stats| stats.items).unwrap_or(0);
        let hb = Heartbeat {
            sessions: self.sessions.len(),
            spool_items,
            version: crate::VERSION.to_string(),
            marks: self.marks(),
        };
        match heartbeat::send(&self.cfg, &hb) {
            PostOutcome::Accepted { .. } => self.last_heartbeat = Some(now),
            PostOutcome::Rejected { status, .. } => {
                eprintln!("[daemon] 하트비트 거부 status={status}");
            }
            PostOutcome::Retryable { status, error } => {
                eprintln!(
                    "[daemon] 하트비트 재시도 예정 status={status:?}: {}",
                    clip(error.trim(), ERROR_CLIP)
                );
            }
        }
    }

    /// 원격 config를 주기적으로 재조회해 주기·소스 활성 맵을 갱신한다.
    ///
    /// 실패하면 마지막 정상본을 유지한다 — 서버 불능이 수집을 멈추지 않는다.
    fn maybe_refresh_config(&mut self, now: f64) {
        if now < self.next_config_fetch {
            return;
        }
        self.next_config_fetch = now + CONFIG_POLL_SECS as f64;
        match self.cfg.fetch_remote() {
            Ok(remote) => {
                self.poll_secs = remote.interval("poll_secs", self.poll_secs);
                self.heartbeat_secs = remote.interval("heartbeat_secs", self.heartbeat_secs);
                self.remote = Some(remote);
            }
            Err(err) => {
                eprintln!(
                    "[daemon] 원격 config 조회 실패 — 마지막 정상본 유지: {}",
                    clip(&format!("{err:#}"), ERROR_CLIP)
                );
            }
        }
    }

    /// 하트비트·`status()`용 소스 마크.
    fn marks(&self) -> Value {
        let mut marks = Map::new();
        for (key, state) in &self.state {
            marks.insert(
                (*key).to_string(),
                json!({
                    "last_success": state.last_success,
                    "failures": state.failures,
                    "last_error": state.last_error,
                }),
            );
        }
        Value::Object(marks)
    }
}

/// 이벤트를 서버 `/events/batch` JSON으로 변환한다.
///
/// `payload`의 객체 필드는 Python `_record`처럼 최상위로 펼친다. 예약 키
/// (`id`, `kind`, `occurred_at`)는 이벤트 본체 값이 이긴다.
pub fn event_json(event: &Event) -> Value {
    let mut map = Map::new();
    if let Value::Object(fields) = &event.payload {
        for (key, value) in fields {
            map.insert(key.clone(), value.clone());
        }
    }
    map.insert("id".to_string(), Value::String(event.id.clone()));
    map.insert("kind".to_string(), Value::String(event.event_type.clone()));
    map.insert(
        "occurred_at".to_string(),
        Value::String(event.occurred_at.clone()),
    );
    if !event.payload.is_object() {
        map.insert("payload".to_string(), event.payload.clone());
    }
    Value::Object(map)
}

/// 이벤트 payload의 `session_id` — 세션 집계용.
fn session_id_of(event: &Event) -> Option<&str> {
    event.payload.get("session_id").and_then(Value::as_str)
}

/// 현재 Unix 시각(초).
fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

/// UTF-8 경계를 지키며 문자열을 자른다.
fn clip(text: &str, max: usize) -> String {
    if text.len() <= max {
        return text.to_string();
    }
    let mut end = max;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}…", &text[..end])
}
