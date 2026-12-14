use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::Path;
use std::time::UNIX_EPOCH;

use serde_json::Value;

use crate::discover::{discover, ConversationRoots, SessionSource};
use crate::extract::antigravity::{parse_parent_reference, AntigravityExtractor};
use crate::extract::claude::ClaudeExtractor;
use crate::extract::codex::CodexExtractor;
use crate::extract::omp::OmpExtractor;
use crate::extract::{devin, opencode};
use crate::jsonl::JsonlMemory;
use crate::model::{
    cap_chars, hex_sha256, to_wire_turns, tool_identity, ExtractedSession, TurnStatus, WireTurn,
    MAX_TITLE_CHARS,
};
use crate::opencode_db::{self, OpencodeSchema};
use crate::state::{ConversationState, ConversationStateStore, Fingerprint, SessionSyncState};

pub const DEFAULT_SETTLE_SECONDS: u64 = 90;
pub const DEFAULT_MAX_TURNS: usize = 50;
pub const DEFAULT_MAX_BYTES: usize = 900_000;
/// tick당 업로드 배치 상한(세션 간·세션 내 공통) — 첫 백필이 데몬 루프(heartbeat)를 굶기지 않게 한다.
pub const DEFAULT_MAX_BATCHES_PER_TICK: usize = 20;
pub const BACKOFF_CAP_MS: i64 = 3_600_000;
const MAX_DEVIN_TRANSCRIPT_BYTES: u64 = 32 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct SyncConfig {
    pub settle_seconds: u64,
    pub max_turns: usize,
    pub max_bytes: usize,
    pub max_batches_per_tick: usize,
    pub excluded_tools: BTreeSet<String>,
    pub excluded_paths: Vec<String>,
}

impl Default for SyncConfig {
    fn default() -> Self {
        Self {
            settle_seconds: DEFAULT_SETTLE_SECONDS,
            max_turns: DEFAULT_MAX_TURNS,
            max_bytes: DEFAULT_MAX_BYTES,
            max_batches_per_tick: DEFAULT_MAX_BATCHES_PER_TICK,
            excluded_tools: BTreeSet::new(),
            excluded_paths: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SyncStats {
    pub sessions: usize,
    pub sent: usize,
    pub unchanged: usize,
    pub rejected: usize,
    pub deferred: usize,
    pub failed: usize,
    pub batches: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TurnReceipt {
    pub turn_key: String,
    pub hash: String,
}

#[derive(Debug, Clone)]
pub struct PendingBatch {
    pub state_key: String,
    pub tool: String,
    pub session_id: String,
    pub body: Value,
    pub idempotency_key: String,
    pub receipts: Vec<TurnReceipt>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TurnOutcome {
    Accepted,
    PermanentRejected,
    Retry,
}

#[derive(Debug, Default)]
pub struct ScanOutcome {
    pub batches: Vec<PendingBatch>,
    pub stats: SyncStats,
}

struct ScanFacts {
    tool: String,
    key: String,
    fp: Option<Fingerprint>,
    cursor_ms: i64,
    offset: u64,
    session: ExtractedSession,
    settled_by_time: bool,
}

pub struct ConversationCollector {
    roots: ConversationRoots,
    config: SyncConfig,
    store: ConversationStateStore,
    state: ConversationState,
    jsonl: HashMap<String, JsonlMemory>,
    pub last_error: String,
    pub last_stats: SyncStats,
}

impl ConversationCollector {
    pub fn new(
        roots: ConversationRoots,
        config: SyncConfig,
        state_dir: &Path,
    ) -> std::io::Result<Self> {
        let store = ConversationStateStore::new(state_dir);
        let loaded = store.load()?;
        Ok(Self {
            roots,
            config,
            store,
            state: loaded.state,
            jsonl: HashMap::new(),
            last_error: String::new(),
            last_stats: SyncStats::default(),
        })
    }

    pub fn state(&self) -> &ConversationState {
        &self.state
    }

    pub fn save(&self) -> std::io::Result<()> {
        self.store.save(&self.state)
    }

    pub fn scan(&mut self, enabled_tools: &BTreeSet<String>, now_ms: i64) -> ScanOutcome {
        let mut outcome = ScanOutcome::default();
        let sources = discover(
            &self.roots,
            enabled_tools,
            &self.config.excluded_tools,
            &self.config.excluded_paths,
        );
        let mut live_jsonl = HashSet::new();
        for source in sources {
            if source.tool != "opencode" {
                live_jsonl.insert(format!("{}:{}", source.tool, source.key));
            }
            // 상한 도달 후 세션은 state를 건드리지 않고 다음 tick으로 미룬다(유실 없음).
            if outcome.batches.len() >= self.config.max_batches_per_tick.max(1) {
                outcome.stats.deferred += 1;
                continue;
            }
            match source.tool.as_str() {
                "opencode" => self.scan_opencode(&source.path, now_ms, &mut outcome),
                "devin" => self.scan_devin(&source, now_ms, &mut outcome),
                "claude" | "codex" | "antigravity" | "omp" => {
                    self.scan_jsonl(&source, now_ms, &mut outcome)
                }
                _ => {}
            }
        }
        self.jsonl.retain(|key, _| live_jsonl.contains(key));
        outcome.stats.batches = outcome.batches.len();
        self.last_stats = outcome.stats.clone();
        outcome
    }

    fn retry_blocked(&self, state_key: &str, now_ms: i64) -> bool {
        self.state
            .sessions
            .get(state_key)
            .map(|rec| rec.retry_after_ms > now_ms)
            .unwrap_or(false)
    }

    fn scan_jsonl(&mut self, source: &SessionSource, now_ms: i64, outcome: &mut ScanOutcome) {
        let state_key = format!("{}:{}", source.tool, source.key);
        if self.retry_blocked(&state_key, now_ms) {
            outcome.stats.deferred += 1;
            return;
        }
        let Some(fp) = fingerprint(&source.path) else {
            outcome.stats.failed += 1;
            self.last_error = format!("{}: io", source.tool);
            return;
        };
        let settled_by_time = settled_by_time(
            (fp.mtime_ns / 1_000_000) as i64,
            now_ms,
            self.config.settle_seconds,
        );
        let prior = self
            .state
            .sessions
            .get(&state_key)
            .cloned()
            .unwrap_or_default();
        if prior.scan_valid
            && prior.fp == Some(fp)
            && !prior.pending
            && prior.settled == settled_by_time
        {
            return;
        }

        if !self.jsonl.contains_key(&state_key) {
            let parent = antigravity_parent(source);
            let memory = jsonl_memory(source, parent.as_ref().map(|p| p.branch_step));
            self.jsonl.insert(state_key.clone(), memory);
        }
        let consume = self
            .jsonl
            .get_mut(&state_key)
            .expect("jsonl memory inserted")
            .consume_file(&source.path, settled_by_time);
        if let Err(_err) = consume {
            outcome.stats.failed += 1;
            self.last_error = format!("{}: io", source.tool);
            return;
        }
        let memory = self.jsonl.get(&state_key).expect("jsonl memory");
        let mut session = memory.extractor.finish();
        if source.tool == "antigravity" {
            session.parent = antigravity_parent(source);
        }
        let facts = ScanFacts {
            tool: source.tool.clone(),
            key: source.key.clone(),
            fp: Some(fp),
            cursor_ms: 0,
            offset: memory.offset,
            session,
            settled_by_time,
        };
        self.queue_extracted(facts, outcome);
        if settled_by_time {
            // 정착된 파일은 fingerprint skip이 가능하므로 본문 누적 메모리를 버린다.
            // 업로드 실패로 scan_valid가 지워지면 다음 주기에 전체 파일을 한 번 재구성한다.
            self.jsonl.remove(&state_key);
        }
    }

    fn scan_devin(&mut self, source: &SessionSource, now_ms: i64, outcome: &mut ScanOutcome) {
        let state_key = format!("{}:{}", source.tool, source.key);
        if self.retry_blocked(&state_key, now_ms) {
            outcome.stats.deferred += 1;
            return;
        }
        let Some(fp) = fingerprint(&source.path) else {
            outcome.stats.failed += 1;
            self.last_error = "devin: io".into();
            return;
        };
        let settled_by_time = settled_by_time(
            (fp.mtime_ns / 1_000_000) as i64,
            now_ms,
            self.config.settle_seconds,
        );
        let prior = self
            .state
            .sessions
            .get(&state_key)
            .cloned()
            .unwrap_or_default();
        if prior.scan_valid
            && prior.fp == Some(fp)
            && !prior.pending
            && prior.settled == settled_by_time
        {
            return;
        }
        if fp.size > MAX_DEVIN_TRANSCRIPT_BYTES {
            outcome.stats.failed += 1;
            self.last_error = "devin: too_large".into();
            return;
        }
        let parsed = std::fs::read_to_string(&source.path)
            .ok()
            .and_then(|text| serde_json::from_str::<Value>(&text).ok());
        let Some(value) = parsed else {
            outcome.stats.failed += 1;
            self.last_error = "devin: parse".into();
            return;
        };
        let session = devin::parse_transcript(&source.key, &value);
        self.queue_extracted(
            ScanFacts {
                tool: source.tool.clone(),
                key: source.key.clone(),
                fp: Some(fp),
                cursor_ms: 0,
                offset: fp.size,
                session,
                settled_by_time,
            },
            outcome,
        );
    }

    fn scan_opencode(&mut self, path: &Path, now_ms: i64, outcome: &mut ScanOutcome) {
        let conn = match opencode_db::open_readonly(path) {
            Ok(conn) => conn,
            Err(_) => {
                outcome.stats.failed += 1;
                self.last_error = "opencode: io".into();
                return;
            }
        };
        let Some(schema) = opencode_db::schema(&conn) else {
            return;
        };
        let metas = match opencode_db::session_metas(&conn, schema) {
            Ok(metas) => metas,
            Err(_) => {
                outcome.stats.failed += 1;
                self.last_error = "opencode: query".into();
                return;
            }
        };
        for meta in metas {
            if outcome.batches.len() >= self.config.max_batches_per_tick.max(1) {
                outcome.stats.deferred += 1;
                continue;
            }
            let state_key = format!("opencode:{}", meta.id);
            if self.retry_blocked(&state_key, now_ms) {
                outcome.stats.deferred += 1;
                continue;
            }
            let settled_by_time =
                settled_by_time(meta.time_updated_ms, now_ms, self.config.settle_seconds);
            let prior = self
                .state
                .sessions
                .get(&state_key)
                .cloned()
                .unwrap_or_default();
            if prior.scan_valid
                && prior.cursor_ms == meta.time_updated_ms
                && !prior.pending
                && prior.settled == settled_by_time
            {
                continue;
            }
            let rows = opencode_db::load_session_rows(&conn, schema, &meta.id);
            let Ok((messages, parts)) = rows else {
                outcome.stats.failed += 1;
                self.last_error = "opencode: query".into();
                continue;
            };
            let session = match schema {
                OpencodeSchema::V2 => opencode::parse_v2_session(&meta, &messages, &parts),
                OpencodeSchema::Legacy => opencode::parse_legacy_session(&meta, &messages, &parts),
            };
            self.queue_extracted(
                ScanFacts {
                    tool: "opencode".into(),
                    key: meta.id.clone(),
                    fp: None,
                    cursor_ms: meta.time_updated_ms,
                    offset: 0,
                    session,
                    settled_by_time,
                },
                outcome,
            );
        }
    }

    fn queue_extracted(&mut self, facts: ScanFacts, outcome: &mut ScanOutcome) {
        let state_key = format!("{}:{}", facts.tool, facts.key);
        let prior = self
            .state
            .sessions
            .get(&state_key)
            .cloned()
            .unwrap_or_default();
        if facts.session.helper_session {
            let rec = self.state.sessions.entry(state_key).or_default();
            rec.fp = facts.fp;
            rec.cursor_ms = facts.cursor_ms;
            rec.offset = facts.offset;
            rec.scan_valid = true;
            rec.settled = facts.settled_by_time;
            rec.pending = false;
            return;
        }
        outcome.stats.sessions += 1;
        let mut ready = to_wire_turns(&facts.session);
        let settled = facts.settled_by_time || facts.session.last_turn_ended;
        let mut held = false;
        if !ready.is_empty() && !settled {
            let last_original = ready.last().expect("non-empty").clone();
            if prior.sent.get(&last_original.turn_key) != Some(&last_original.content_hash()) {
                if let Some(last) = ready.last_mut() {
                    last.status = TurnStatus::InProgress;
                }
                held = true;
                outcome.stats.deferred += 1;
            }
        }
        let ready_len = ready.len();
        let todo: Vec<WireTurn> = ready
            .into_iter()
            .filter(|turn| prior.sent.get(&turn.turn_key) != Some(&turn.content_hash()))
            .collect();
        outcome.stats.unchanged += ready_len.saturating_sub(todo.len());

        {
            let rec = self.state.sessions.entry(state_key.clone()).or_default();
            rec.fp = facts.fp;
            rec.cursor_ms = facts.cursor_ms;
            rec.offset = facts.offset;
            rec.scan_valid = true;
            rec.settled = facts.settled_by_time;
            rec.pending = held;
        }

        let room = self
            .config
            .max_batches_per_tick
            .max(1)
            .saturating_sub(outcome.batches.len());
        let all = chunks(todo, self.config.max_turns, self.config.max_bytes);
        if all.len() > room {
            // tick 상한으로 잘린 세션 — 다음 tick에 fingerprint skip 없이 재독해 남은 턴을 보낸다.
            if let Some(rec) = self.state.sessions.get_mut(&state_key) {
                rec.pending = true;
            }
        }
        for chunk in all.into_iter().take(room) {
            let receipts: Vec<TurnReceipt> = chunk
                .iter()
                .map(|turn| TurnReceipt {
                    turn_key: turn.turn_key.clone(),
                    hash: turn.content_hash(),
                })
                .collect();
            let idempotency_key = idempotency_key(&facts.key, &receipts);
            let body = envelope(&facts, &chunk);
            outcome.batches.push(PendingBatch {
                state_key: state_key.clone(),
                tool: facts.tool.clone(),
                session_id: facts.key.clone(),
                body,
                idempotency_key,
                receipts,
            });
        }
    }

    /// 서버가 턴 결과를 돌려준 뒤 호출한다. outcomes는 batch.receipts와 같은 순서다.
    pub fn complete_batch(&mut self, batch: &PendingBatch, outcomes: &[TurnOutcome], now_ms: i64) {
        let mut retry = false;
        {
            let rec = self
                .state
                .sessions
                .entry(batch.state_key.clone())
                .or_default();
            for (idx, receipt) in batch.receipts.iter().enumerate() {
                match outcomes.get(idx).copied().unwrap_or(TurnOutcome::Retry) {
                    TurnOutcome::Accepted | TurnOutcome::PermanentRejected => {
                        rec.sent
                            .insert(receipt.turn_key.clone(), receipt.hash.clone());
                    }
                    TurnOutcome::Retry => retry = true,
                }
            }
            if retry {
                mark_failure(rec, now_ms);
            } else {
                rec.fail = 0;
                rec.retry_after_ms = 0;
            }
        }
        if retry {
            self.last_error = "server storage error".into();
        } else {
            self.last_error = String::new();
        }
    }

    /// 네트워크/HTTP 실패 — 어떤 턴도 확정하지 않고 세션 백오프를 한다.
    pub fn fail_batch(&mut self, batch: &PendingBatch, now_ms: i64) {
        let rec = self
            .state
            .sessions
            .entry(batch.state_key.clone())
            .or_default();
        mark_failure(rec, now_ms);
        self.last_error = "transport".into();
    }
}

fn mark_failure(rec: &mut SessionSyncState, now_ms: i64) {
    rec.fail = rec.fail.saturating_add(1);
    let shift = rec.fail.min(7);
    let backoff = 30_000i64.saturating_mul(1i64 << shift);
    rec.retry_after_ms = now_ms.saturating_add(backoff.min(BACKOFF_CAP_MS));
    // 실패한 주기의 fingerprint는 커밋하지 않는다 — 다음 허용 시점에 원본을 다시 읽는다.
    rec.scan_valid = false;
}

fn settled_by_time(modified_ms: i64, now_ms: i64, settle_seconds: u64) -> bool {
    now_ms.saturating_sub(modified_ms) >= (settle_seconds as i64).saturating_mul(1000)
}

fn fingerprint(path: &Path) -> Option<Fingerprint> {
    let meta = path.metadata().ok()?;
    let modified = meta.modified().ok()?;
    let nanos = modified
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos().min(u128::from(u64::MAX)) as u64)
        .unwrap_or(0);
    Some(Fingerprint {
        mtime_ns: nanos,
        size: meta.len(),
    })
}

fn jsonl_memory(source: &SessionSource, branch_step: Option<i64>) -> JsonlMemory {
    match source.tool.as_str() {
        "claude" => JsonlMemory::new(Box::new(ClaudeExtractor::new(source.key.clone()))),
        "codex" => JsonlMemory::new(Box::new(CodexExtractor::new(source.key.clone()))),
        "antigravity" => JsonlMemory::new(Box::new(AntigravityExtractor::new(
            source.key.clone(),
            branch_step.unwrap_or(-1),
        ))),
        "omp" => JsonlMemory::new(Box::new(OmpExtractor::new(source.key.clone()))),
        _ => JsonlMemory::new(Box::new(ClaudeExtractor::new(source.key.clone()))),
    }
}

fn antigravity_parent(source: &SessionSource) -> Option<crate::model::ParentRef> {
    if source.tool != "antigravity" {
        return None;
    }
    let db = source.db_path.as_ref()?;
    let conn =
        rusqlite::Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .ok()?;
    let blob: Vec<u8> = conn
        .query_row(
            "select data from parent_references order by idx limit 1",
            [],
            |row| row.get(0),
        )
        .ok()?;
    parse_parent_reference(&blob)
}

pub fn chunks(mut turns: Vec<WireTurn>, max_turns: usize, max_bytes: usize) -> Vec<Vec<WireTurn>> {
    let max_turns = max_turns.max(1);
    let max_bytes = max_bytes.max(1);
    let mut out = Vec::new();
    let mut current = Vec::new();
    let mut size = 0usize;
    for turn in turns.drain(..) {
        let bytes = serde_json::to_vec(&turn.to_json())
            .map(|raw| raw.len())
            .unwrap_or(0);
        if !current.is_empty()
            && (current.len() >= max_turns || size.saturating_add(bytes) > max_bytes)
        {
            out.push(std::mem::take(&mut current));
            size = 0;
        }
        current.push(turn);
        size = size.saturating_add(bytes);
    }
    if !current.is_empty() {
        out.push(current);
    }
    out
}

fn envelope(facts: &ScanFacts, turns: &[WireTurn]) -> Value {
    let (client_name, provider_family, surface) = tool_identity(&facts.tool);
    serde_json::json!({
        "client_name": client_name,
        "provider_family": provider_family,
        "surface": surface,
        "session_id": facts.key,
        "title": cap_chars(&facts.session.title, MAX_TITLE_CHARS),
        "turns": turns.iter().map(|turn| turn.to_json()).collect::<Vec<_>>(),
    })
}

fn idempotency_key(session_key: &str, receipts: &[TurnReceipt]) -> String {
    let mut raw = String::from(session_key);
    raw.push('|');
    for (idx, receipt) in receipts.iter().enumerate() {
        if idx > 0 {
            raw.push('|');
        }
        raw.push_str(&receipt.turn_key);
        raw.push(':');
        raw.push_str(&receipt.hash);
    }
    format!("conv-{}", &hex_sha256(raw.as_bytes())[..40])
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;
    use crate::discover::ConversationRoots;
    use crate::model::TurnStatus;

    fn wire(turn_key: &str, status: TurnStatus, text: &str) -> WireTurn {
        WireTurn {
            turn_key: turn_key.into(),
            turn_no: 1,
            user_text: text.into(),
            commentary_text: Vec::new(),
            final_answer_text: "done".into(),
            status,
            occurred_at: String::new(),
            parent_external_session_id: String::new(),
            branch_turn_no: None,
        }
    }

    #[test]
    fn chunks_split_by_turn_count_and_bytes() {
        let turns: Vec<WireTurn> = (0..5)
            .map(|idx| wire(&format!("p{idx}"), TurnStatus::Complete, "u"))
            .collect();
        assert_eq!(chunks(turns.clone(), 2, usize::MAX).len(), 3);
        let byte_size = serde_json::to_vec(&turns[0].to_json()).unwrap().len();
        assert_eq!(chunks(turns, usize::MAX, byte_size).len(), 5);
    }

    #[test]
    fn idempotency_is_content_sensitive_and_stable() {
        let receipts = vec![TurnReceipt {
            turn_key: "p1".into(),
            hash: "h1".into(),
        }];
        assert_eq!(
            idempotency_key("s", &receipts),
            idempotency_key("s", &receipts)
        );
        assert_ne!(
            idempotency_key("s", &receipts),
            idempotency_key(
                "s",
                &[TurnReceipt {
                    turn_key: "p1".into(),
                    hash: "h2".into()
                }]
            )
        );
    }

    fn file_mtime_ms(path: &Path) -> i64 {
        let duration = path
            .metadata()
            .unwrap()
            .modified()
            .unwrap()
            .duration_since(UNIX_EPOCH)
            .unwrap();
        duration.as_millis() as i64
    }

    fn claude_fixture() -> (
        tempfile::TempDir,
        tempfile::TempDir,
        ConversationRoots,
        PathBuf,
    ) {
        let source_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let claude = source_dir.path().join("claude");
        std::fs::create_dir_all(claude.join("proj")).unwrap();
        let path = claude.join("proj/sid.jsonl");
        std::fs::write(
            &path,
            concat!(
                r#"{"type":"user","sessionId":"sid","timestamp":"2026-01-01T00:00:00Z","message":{"content":"hello"}}"#,
                "\n"
            ),
        )
        .unwrap();
        let roots = ConversationRoots {
            claude,
            ..Default::default()
        };
        (source_dir, state_dir, roots, path)
    }

    fn enabled(names: &[&str]) -> BTreeSet<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    #[test]
    fn active_last_turn_uploads_in_progress_then_settles_to_original_status() {
        let (_src, state, roots, path) = claude_fixture();
        let now = file_mtime_ms(&path);
        let mut collector =
            ConversationCollector::new(roots, SyncConfig::default(), state.path()).unwrap();
        let first = collector.scan(&enabled(&["claude"]), now);
        assert_eq!(first.batches.len(), 1);
        let batch = &first.batches[0];
        assert_eq!(batch.body["session_id"], "sid");
        assert_eq!(batch.body["client_name"], "claude-unknown");
        assert_eq!(batch.body["turns"][0]["status"], "in_progress");
        assert!(batch.idempotency_key.starts_with("conv-"));
        collector.complete_batch(batch, &[TurnOutcome::Accepted], now);
        collector.save().unwrap();

        assert!(collector
            .scan(&enabled(&["claude"]), now)
            .batches
            .is_empty());
        let settled = collector.scan(&enabled(&["claude"]), now + 91_000);
        assert_eq!(settled.batches.len(), 1);
        assert_eq!(settled.batches[0].body["turns"][0]["status"], "no_final");
    }

    #[test]
    fn tick_batch_cap_defers_remaining_sessions_without_losing_them() {
        let (_src, state, roots, path) = claude_fixture();
        std::fs::copy(&path, path.with_file_name("sid2.jsonl")).unwrap();
        let now = file_mtime_ms(&path);
        let config = SyncConfig {
            max_batches_per_tick: 1,
            ..SyncConfig::default()
        };
        let mut collector = ConversationCollector::new(roots, config, state.path()).unwrap();
        let first = collector.scan(&enabled(&["claude"]), now);
        assert_eq!(first.batches.len(), 1);
        collector.complete_batch(&first.batches[0], &[TurnOutcome::Accepted], now);
        let second = collector.scan(&enabled(&["claude"]), now);
        assert_eq!(second.batches.len(), 1);
        assert_ne!(second.batches[0].state_key, first.batches[0].state_key);
    }

    #[test]
    fn tick_batch_cap_splits_one_large_session_across_ticks() {
        let (_src, state, roots, path) = claude_fixture();
        let mut body = String::new();
        for idx in 0..3 {
            body.push_str(&format!(
                r#"{{"type":"user","sessionId":"sid","timestamp":"2026-01-01T00:00:0{idx}Z","message":{{"content":"q{idx}"}}}}"#
            ));
            body.push('\n');
        }
        std::fs::write(&path, body).unwrap();
        let now = file_mtime_ms(&path) + 91_000;
        let config = SyncConfig {
            max_turns: 1,
            max_batches_per_tick: 1,
            ..SyncConfig::default()
        };
        let mut collector = ConversationCollector::new(roots, config, state.path()).unwrap();
        let mut seen = Vec::new();
        for _ in 0..3 {
            let scan = collector.scan(&enabled(&["claude"]), now);
            assert_eq!(scan.batches.len(), 1);
            let batch = &scan.batches[0];
            seen.push(batch.receipts[0].turn_key.clone());
            collector.complete_batch(batch, &[TurnOutcome::Accepted], now);
        }
        seen.dedup();
        assert_eq!(seen.len(), 3);
        assert!(collector
            .scan(&enabled(&["claude"]), now)
            .batches
            .is_empty());
    }

    #[test]
    fn retry_backoff_defers_and_permanent_rejection_is_not_resent() {
        let (_src, state, roots, path) = claude_fixture();
        let now = file_mtime_ms(&path);
        let mut collector =
            ConversationCollector::new(roots, SyncConfig::default(), state.path()).unwrap();
        let batch = collector.scan(&enabled(&["claude"]), now).batches.remove(0);
        collector.complete_batch(&batch, &[TurnOutcome::Retry], now);
        assert!(collector
            .scan(&enabled(&["claude"]), now + 30_000)
            .batches
            .is_empty());
        let retry = collector.scan(&enabled(&["claude"]), now + 61_000);
        assert_eq!(retry.batches.len(), 1);

        collector.complete_batch(&batch, &[TurnOutcome::PermanentRejected], now + 61_000);
        assert!(collector
            .scan(&enabled(&["claude"]), now + 62_000)
            .batches
            .is_empty());
    }

    #[test]
    fn state_contains_hashes_offsets_and_no_conversation_text() {
        let (_src, state, roots, path) = claude_fixture();
        let now = file_mtime_ms(&path);
        let mut collector =
            ConversationCollector::new(roots, SyncConfig::default(), state.path()).unwrap();
        let batch = collector.scan(&enabled(&["claude"]), now).batches.remove(0);
        collector.complete_batch(&batch, &[TurnOutcome::Accepted], now);
        collector.save().unwrap();
        let raw = std::fs::read_to_string(state.path().join("conversations.json")).unwrap();
        assert!(!raw.contains("hello"));
        assert!(raw.contains("offset"));
        assert!(raw.contains("p0"));
    }

    #[test]
    fn opencode_changed_sessions_are_extracted_from_sqlite() {
        let source_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let db = source_dir.path().join("opencode.db");
        let conn = rusqlite::Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table session_v2(id text primary key, title text, parent_id text, time_updated integer);
             create table session_message(id text primary key, session_id text, type text, seq integer, time_created integer, time_updated integer, data text);
             create table session_part(message_id text, session_id text, ordinal integer, type text, call_id text, time_created integer, time_updated integer, data text);
             insert into session_v2 values('ses','db title',null,1000000);
             insert into session_message values('m1','ses','user',1,1000000,1000000,'{\"text\":\"hello opencode\"}');
             insert into session_message values('m2','ses','assistant',2,1000001,1000001,'{\"finish\":\"stop\"}');
             insert into session_part values('m2','ses',0,'text',null,1000001,1000001,'{\"type\":\"text\",\"text\":\"done\"}');",
        )
        .unwrap();
        drop(conn);
        let roots = ConversationRoots {
            opencode_db: db,
            ..Default::default()
        };
        let mut collector =
            ConversationCollector::new(roots, SyncConfig::default(), state_dir.path()).unwrap();
        let outcome = collector.scan(&enabled(&["opencode"]), 1_091_000);
        assert_eq!(outcome.batches.len(), 1);
        let body = &outcome.batches[0].body;
        assert_eq!(body["session_id"], "ses");
        assert_eq!(body["client_name"], "opencode");
        assert_eq!(body["turns"][0]["status"], "complete");
        assert_eq!(body["turns"][0]["final_answer_text"], "done");
    }
}
