//! Codex 세션 스캐너 — `~/.codex/sessions` + `~/.codex/sqlite/codex.db`.
//!
//! Python `connector/codex_collector.py`의 `scan_codex` 동작 계약을 옮긴다:
//! rollout jsonl/.zst head·tail 파싱, function_call↔output 매칭,
//! `token_count.total_token_usage`(마지막 값) 사용량, `local_thread_catalog`
//! 조인.

use std::collections::HashMap;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::LazyLock;

use anyhow::Result;
use regex::Regex;
use serde_json::{json, Value};

use super::{
    env_or_home, first_line, make_event, mtime, parse_iso_ts, read_jsonl_edges, take_recent,
    ScanCtx, SessionSource,
};
use crate::events::{
    base_status, clip, is_decision_tool, iso, run_status_for, usage_int, Event, ENDED_SECONDS,
};

const HEAD_BYTES: usize = 256 * 1024;
const TAIL_BYTES: usize = 256 * 1024;
const STEP_LIMIT: usize = 100;
const STEP_KEY_MAX: usize = 200;
/// 일반 jsonl rollout을 열어 볼 mtime 상한 — 오래된 파일 전수 재읽기 방지.
const JSONL_MAX_STALE_SECONDS: f64 = 24.0 * 3600.0;
const ZSTD_MAX_DECOMPRESSED_BYTES: usize = 64 * 1024 * 1024;

static UUID_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        .expect("valid uuid regex")
});

/// Codex 소스. `root`는 `~/.codex/sessions`에 해당한다.
pub struct CodexSource {
    root: PathBuf,
}

impl CodexSource {
    pub fn new(root: PathBuf) -> Self {
        Self { root }
    }

    /// 환경 변수/홈 디렉터리 기반 기본 루트.
    pub fn from_env() -> Self {
        Self::new(env_or_home("CODEX_SESSIONS_DIR", ".codex/sessions"))
    }
}

impl Default for CodexSource {
    fn default() -> Self {
        Self::from_env()
    }
}

impl SessionSource for CodexSource {
    fn key(&self) -> &'static str {
        "codex"
    }

    fn discover(&self) -> Vec<PathBuf> {
        vec![self.root.clone()]
    }

    fn scan(&self, ctx: &ScanCtx) -> Result<Vec<Event>> {
        Ok(scan_codex(&self.root, ctx))
    }
}

struct Call {
    name: String,
    call_id: String,
    started_at: Option<String>,
    ended_at: Option<String>,
    output: Option<Value>,
}

struct Session {
    session_id: String,
    activity_at: f64,
    title: String,
    project: String,
    model: String,
    requested_model: String,
    doing: String,
    status: &'static str,
    client_name: String,
    surface: String,
    evidence: String,
    tokens_in: Option<i64>,
    tokens_out: Option<i64>,
    tokens_cached: Option<i64>,
    calls: Vec<Call>,
}

impl Session {
    fn event_at(&self) -> String {
        iso(self.activity_at)
    }
}

struct CatalogRow {
    thread_id: String,
    title: Option<String>,
    cwd: Option<String>,
    source_kind: Option<String>,
    recency: f64,
}

/// `root` = `~/.codex/sessions`.
pub fn scan_codex(root: &Path, ctx: &ScanCtx) -> Vec<Event> {
    let mut events = Vec::new();
    if !root.is_dir() {
        return events;
    }

    let mut sessions: Vec<Session> = Vec::new();
    let mut key_mtimes: HashMap<String, f64> = HashMap::new();
    let mut rollout_by_key: HashMap<String, PathBuf> = HashMap::new();
    let mut ended: Vec<Event> = Vec::new();

    for path in rollout_paths(root) {
        let session_id = session_key(&path);
        rollout_by_key
            .entry(session_id.clone())
            .or_insert_with(|| path.clone());
        let file_mtime = mtime(&path);
        key_mtimes.insert(session_id.clone(), file_mtime);
        if let Some(session) = scan_rollout(&path, ctx.now, true) {
            sessions.push(session);
        } else if file_mtime > 0.0 {
            let age = ctx.now - file_mtime;
            if age > ENDED_SECONDS && age <= JSONL_MAX_STALE_SECONDS {
                ended.push(ended_event(&session_id, "codex-unknown", file_mtime));
            }
        }
    }

    let db_path = root
        .parent()
        .map(|parent| parent.join("sqlite").join("codex.db"));
    if let Some(db_path) = db_path.filter(|path| path.is_file()) {
        merge_catalog(
            &db_path,
            ctx.now,
            &mut sessions,
            &mut key_mtimes,
            &rollout_by_key,
        );
    }

    let sessions = take_recent(sessions, 50, |s| s.activity_at);
    events.extend(ended);
    for session in sessions {
        emit_session(&session, &mut events);
    }
    events
}

fn rollout_paths(root: &Path) -> Vec<PathBuf> {
    let mut paths = Vec::new();
    collect_rollouts(root, &mut paths, 0);
    paths.sort();
    paths
}

fn collect_rollouts(dir: &Path, paths: &mut Vec<PathBuf>, depth: usize) {
    if depth > 6 {
        return;
    }
    for entry in std::fs::read_dir(dir).into_iter().flatten().flatten() {
        let path = entry.path();
        if path.is_dir() {
            collect_rollouts(&path, paths, depth + 1);
        } else {
            let name = path
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or_default();
            if name.ends_with(".jsonl") || name.ends_with(".jsonl.zst") {
                paths.push(path);
            }
        }
    }
}

fn session_key(path: &Path) -> String {
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or_default();
    UUID_RE
        .find(name)
        .map(|m| m.as_str().to_string())
        .unwrap_or_else(|| name.to_string())
}

fn ended_event(session_id: &str, client_name: &str, file_mtime: f64) -> Event {
    let payload = json!({
        "client_name": client_name,
        "session_id": session_id,
        "run_id": session_id,
        "source_sequence": 0,
        "status": "completed",
        "provider_family": "openai",
        "surface": "codex-cli",
        "evidence": "codex-cli",
    });
    make_event(
        "codex-",
        session_id,
        "session_ended",
        "completed",
        "ended",
        iso(file_mtime),
        payload,
    )
}

fn scan_rollout(path: &Path, now: f64, check_alive: bool) -> Option<Session> {
    let file_mtime = mtime(path);
    let is_zst = path.extension().and_then(|e| e.to_str()) == Some("zst");
    if check_alive {
        if is_zst {
            if !alive(file_mtime, now) {
                return None;
            }
        } else if file_mtime > 0.0 && (now - file_mtime) > JSONL_MAX_STALE_SECONDS {
            return None;
        }
    }

    let (head, tail) = if is_zst {
        let (head_buf, tail_buf) = zstd_edges(path, HEAD_BYTES, TAIL_BYTES);
        (parse_jsonl(&head_buf), parse_jsonl(&tail_buf))
    } else {
        read_jsonl_edges(path, HEAD_BYTES, TAIL_BYTES)
    };

    let mut activity_at = file_mtime;
    for entry in head.iter().chain(tail.iter()) {
        if let Some(stamp) = entry.get("timestamp").and_then(Value::as_str) {
            if let Some(observed_at) = parse_iso_ts(stamp) {
                if observed_at <= now + 60.0 {
                    activity_at = activity_at.max(observed_at);
                }
            }
        }
    }
    if check_alive && !alive(activity_at, now) {
        return None;
    }

    let mut project = String::new();
    let mut title = String::new();
    let mut model = String::new();
    let mut requested_model = String::new();
    let (mut client_name, mut surface) = ("codex-unknown".to_string(), "unknown".to_string());
    let mut is_agentcenter_probe = false;

    for entry in head.iter() {
        let payload = payload_of(entry);
        if entry.get("type").and_then(Value::as_str) == Some("session_meta") {
            let (name, origin_surface) = codex_origin(payload.get("originator"));
            client_name = name;
            surface = origin_surface;
            if let Some(cwd) = payload.get("cwd").and_then(Value::as_str) {
                if !cwd.is_empty() {
                    project = Path::new(cwd)
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or_default()
                        .to_string();
                }
            }
        }
        collect_model(payload, &mut model);
        if let Some(candidate) = codex_title_entry(entry) {
            if title.is_empty() {
                title = candidate;
            }
        }
    }
    for entry in head.iter().chain(tail.iter()) {
        if codex_title_entry(entry)
            .map(|title| title.starts_with("AgentCenter demo health check."))
            .unwrap_or(false)
        {
            is_agentcenter_probe = true;
            break;
        }
    }
    if is_agentcenter_probe {
        // App Server 전용 점검 수집기가 같은 턴의 사용량을 보고한다.
        return None;
    }
    if project.is_empty() {
        project = project_from_path(path);
    }

    let mut pending: Vec<(String, String)> = Vec::new();
    let mut doing = String::new();
    let mut saw_task_complete = false;
    let mut last_signal = "";
    let mut calls: Vec<Call> = Vec::new();
    let mut open_indexes: Vec<usize> = Vec::new();
    let mut by_id: HashMap<String, usize> = HashMap::new();

    for entry in head.iter().chain(tail.iter()) {
        let etype = entry
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let payload = payload_of(entry);
        let ptype = payload
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if etype == "token_usage_record" {
            continue;
        }
        if model.is_empty() {
            collect_model(payload, &mut model);
        }
        if etype == "event_msg" {
            match ptype {
                "token_count" => {}
                "thread_settings_applied" => {
                    if let Some(value) = payload
                        .get("thread_settings")
                        .and_then(|s| s.get("model"))
                        .and_then(Value::as_str)
                        .filter(|value| !value.is_empty())
                    {
                        requested_model = value.to_string();
                    }
                }
                "task_complete" => {
                    saw_task_complete = true;
                    last_signal = "task_complete";
                    continue;
                }
                _ => {}
            }
        }
        if etype == "turn_context" {
            continue;
        }
        if etype != "response_item" {
            continue;
        }
        match ptype {
            "message" => {
                let text = clip(&codex_text(payload), 80);
                match payload.get("role").and_then(Value::as_str) {
                    Some("assistant") if !text.is_empty() => {
                        doing = text;
                        last_signal = "assistant";
                    }
                    Some("user") if title.is_empty() => {
                        title = clip(&text, 60);
                    }
                    _ => {}
                }
            }
            "function_call" | "custom_tool_call" | "local_shell_call" => {
                let name = payload
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("tool")
                    .to_string();
                let call_id = payload
                    .get("call_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                pending.push((name.clone(), call_id.clone()));
                let call = Call {
                    name,
                    call_id: call_id.clone(),
                    started_at: entry
                        .get("timestamp")
                        .and_then(Value::as_str)
                        .map(|value| value.to_string()),
                    ended_at: None,
                    output: None,
                };
                if !call_id.is_empty() {
                    by_id.insert(call_id, calls.len());
                }
                open_indexes.push(calls.len());
                calls.push(call);
                last_signal = "call";
            }
            other if other.ends_with("_output") => {
                let call_id = payload
                    .get("call_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if !call_id.is_empty() {
                    pending.retain(|(_, id)| id != &call_id);
                } else {
                    pending.pop();
                }
                let target = if !call_id.is_empty() {
                    by_id.get(&call_id).copied()
                } else {
                    open_indexes.last().copied()
                };
                if let Some(target) = target {
                    if calls[target].output.is_none() {
                        calls[target].output = Some(payload.clone());
                        calls[target].ended_at = entry
                            .get("timestamp")
                            .and_then(Value::as_str)
                            .map(|value| value.to_string());
                        open_indexes.retain(|&open| open != target);
                    }
                }
                last_signal = "output";
            }
            _ => {}
        }
    }

    let pending_name = pending
        .last()
        .map(|(name, _)| name.clone())
        .unwrap_or_default();
    let decision =
        !pending_name.is_empty() && is_decision_tool(&pending_name) && last_signal == "call";
    let status = if decision {
        "decision"
    } else if saw_task_complete && last_signal == "task_complete" {
        "rest"
    } else {
        base_status(activity_at, now)
    };

    let (tokens_in, tokens_out, tokens_cached) = codex_tokens(head.iter().chain(tail.iter()));
    let evidence = match surface.as_str() {
        "desktop-app" => "codex-desktop",
        "codex-cli" => "codex-cli",
        _ => "codex-local",
    }
    .to_string();

    Some(Session {
        session_id: session_key(path),
        activity_at,
        title,
        project,
        model,
        requested_model,
        doing: if doing.is_empty() {
            pending_name
        } else {
            doing
        },
        status,
        client_name,
        surface,
        evidence,
        tokens_in,
        tokens_out,
        tokens_cached,
        calls,
    })
}

fn alive(mtime: f64, now: f64) -> bool {
    mtime > 0.0 && (now - mtime) <= ENDED_SECONDS
}

fn payload_of(entry: &Value) -> &Value {
    entry.get("payload").unwrap_or(&Value::Null)
}

fn collect_model(payload: &Value, model: &mut String) {
    let state = payload.get("state");
    for container in [Some(payload), state] {
        if let Some(value) = container
            .and_then(|c| c.get("model"))
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
        {
            *model = value.to_string();
        }
    }
}

fn codex_origin(originator: Option<&Value>) -> (String, String) {
    let Some(value) = originator.and_then(Value::as_str) else {
        return ("codex-unknown".to_string(), "unknown".to_string());
    };
    let lower = value.to_ascii_lowercase();
    if lower == "codex desktop" {
        ("codex-desktop".to_string(), "desktop-app".to_string())
    } else if lower == "codex_exec" || lower == "codex-tui" {
        ("codex".to_string(), "codex-cli".to_string())
    } else {
        ("codex-unknown".to_string(), "unknown".to_string())
    }
}

fn codex_text(payload: &Value) -> String {
    match payload.get("content") {
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|block| block.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        Some(Value::String(text)) => text.clone(),
        _ => String::new(),
    }
}

fn codex_title_entry(entry: &Value) -> Option<String> {
    if entry.get("type").and_then(Value::as_str) != Some("response_item") {
        return None;
    }
    let payload = payload_of(entry);
    if payload.get("type").and_then(Value::as_str) == Some("message")
        && payload.get("role").and_then(Value::as_str) == Some("user")
    {
        let text = clip(&codex_text(payload), 60);
        if !text.is_empty() {
            return Some(text);
        }
    }
    None
}

fn project_from_path(path: &Path) -> String {
    for ancestor in path.ancestors() {
        let name = ancestor
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default();
        if name.is_empty() || name.starts_with('.') || name == "sessions" {
            break;
        }
        if name.len() == 4 && name.chars().all(|c| c.is_ascii_digit()) {
            continue;
        }
        if name.len() == 2 && name.chars().all(|c| c.is_ascii_digit()) {
            continue;
        }
        return name.to_string();
    }
    String::new()
}

fn codex_tokens<'a>(
    entries: impl Iterator<Item = &'a Value>,
) -> (Option<i64>, Option<i64>, Option<i64>) {
    let mut tokens_in = None;
    let mut tokens_out = None;
    let mut tokens_cached = None;
    for entry in entries {
        if entry.get("type").and_then(Value::as_str) != Some("event_msg") {
            continue;
        }
        let payload = payload_of(entry);
        if payload.get("type").and_then(Value::as_str) != Some("token_count") {
            continue;
        }
        let Some(total) = payload
            .get("info")
            .and_then(|info| info.get("total_token_usage"))
        else {
            continue;
        };
        if let Some(value) = usage_int(total.get("input_tokens")) {
            tokens_in = Some(value);
        }
        if let Some(value) = usage_int(total.get("output_tokens")) {
            tokens_out = Some(value);
        }
        if let Some(value) = usage_int(total.get("cached_input_tokens")) {
            tokens_cached = Some(value);
        }
    }
    (tokens_in, tokens_out, tokens_cached)
}

fn output_text(payload: &Value) -> String {
    match payload.get("output") {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|block| block.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        Some(Value::Object(map)) => ["output", "text", "content", "stdout"]
            .iter()
            .find_map(|key| map.get(*key).and_then(Value::as_str))
            .unwrap_or_default()
            .to_string(),
        _ => String::new(),
    }
}

fn output_failed(payload: &Value, text: &str) -> bool {
    if payload.get("is_error").and_then(Value::as_bool) == Some(true) {
        return true;
    }
    if let Some(status) = payload.get("status").and_then(Value::as_str) {
        if matches!(
            status.to_ascii_lowercase().as_str(),
            "failed" | "error" | "failure"
        ) {
            return true;
        }
    }
    match payload.get("output") {
        Some(Value::Object(map)) => {
            if map.get("is_error").and_then(Value::as_bool) == Some(true) {
                return true;
            }
            if let Some(code) = map.get("exit_code").and_then(Value::as_i64) {
                if code != 0 {
                    return true;
                }
            }
        }
        Some(Value::Array(blocks))
            if blocks.iter().any(|block| {
                matches!(
                    block.get("type").and_then(Value::as_str),
                    Some("error") | Some("tool_error")
                )
            }) =>
        {
            return true;
        }
        _ => {}
    }
    if let Some(code) = payload.get("exit_code").and_then(Value::as_i64) {
        if code != 0 {
            return true;
        }
    }
    exit_code_from_text(text)
        .map(|code| code != 0)
        .unwrap_or(false)
}

/// 출력 텍스트의 명시적 종료코드 표기만 신호로 쓴다.
fn exit_code_from_text(text: &str) -> Option<i64> {
    for line in text.lines() {
        let lower = line.trim().to_ascii_lowercase();
        let rest = ["exit code", "process exited with code", "exit status"]
            .iter()
            .find_map(|prefix| lower.strip_prefix(prefix))
            .map(|rest| rest.trim().trim_start_matches([':', '=']).trim());
        if let Some(rest) = rest {
            if let Ok(code) = rest.parse::<i64>() {
                return Some(code);
            }
        }
    }
    None
}

fn merge_catalog(
    db_path: &Path,
    now: f64,
    sessions: &mut Vec<Session>,
    key_mtimes: &mut HashMap<String, f64>,
    rollout_by_key: &HashMap<String, PathBuf>,
) {
    let rows = catalog_rows(db_path);
    if rows.is_empty() {
        return;
    }
    let mut index: HashMap<String, usize> = sessions
        .iter()
        .enumerate()
        .map(|(i, session)| (session.session_id.clone(), i))
        .collect();
    for row in rows {
        if let Some(&position) = index.get(&row.thread_id) {
            if row.recency > *key_mtimes.get(&row.thread_id).unwrap_or(&0.0) {
                key_mtimes.insert(row.thread_id.clone(), row.recency);
                let session = &mut sessions[position];
                if session.status != "decision" {
                    session.status = base_status(row.recency, now);
                }
                session.activity_at = row.recency;
            }
            continue;
        }
        if row.recency <= 0.0 || (now - row.recency) > ENDED_SECONDS {
            continue;
        }
        let project = row
            .cwd
            .as_deref()
            .and_then(|cwd| Path::new(cwd).file_name().and_then(|n| n.to_str()))
            .map(|name| name.to_string())
            .unwrap_or_else(|| row.source_kind.clone().unwrap_or_default());
        if let Some(path) = rollout_by_key.get(&row.thread_id) {
            if let Some(mut session) = scan_rollout(path, now, false) {
                let effective = row.recency.max(session.activity_at);
                if session.status != "decision" {
                    session.status = base_status(effective, now);
                }
                session.activity_at = effective;
                if session.title.is_empty() {
                    session.title = clip(row.title.as_deref().unwrap_or_default(), 60);
                }
                if session.project.is_empty() {
                    session.project = project;
                }
                sessions.push(session);
                index.insert(row.thread_id.clone(), sessions.len() - 1);
                continue;
            }
        }
        sessions.push(Session {
            session_id: row.thread_id.clone(),
            activity_at: row.recency,
            title: clip(row.title.as_deref().unwrap_or_default(), 60),
            project,
            model: String::new(),
            requested_model: String::new(),
            doing: String::new(),
            status: base_status(row.recency, now),
            client_name: "codex-unknown".to_string(),
            surface: "unknown".to_string(),
            evidence: "codex-local".to_string(),
            tokens_in: None,
            tokens_out: None,
            tokens_cached: None,
            calls: Vec::new(),
        });
        index.insert(row.thread_id, sessions.len() - 1);
    }
}

fn catalog_rows(db_path: &Path) -> Vec<CatalogRow> {
    use rusqlite::{types::Value as SqlValue, OpenFlags};

    let Ok(conn) = rusqlite::Connection::open_with_flags(db_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
    else {
        return Vec::new();
    };
    let has_table: bool = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='local_thread_catalog'",
            [],
            |row| row.get::<_, i64>(0),
        )
        .map(|count| count > 0)
        .unwrap_or(false);
    if !has_table {
        return Vec::new();
    }
    let Ok(mut stmt) = conn.prepare(
        "SELECT thread_id, display_title, cwd, source_kind, source_recency_at \
         FROM local_thread_catalog WHERE missing_candidate = 0 \
         ORDER BY source_recency_at DESC LIMIT 50",
    ) else {
        return Vec::new();
    };
    let mapped = stmt.query_map([], |row| {
        let thread_id: Option<String> = row.get(0)?;
        let title: Option<String> = row.get(1)?;
        let cwd: Option<String> = row.get(2)?;
        let source_kind: Option<String> = row.get(3)?;
        let recency_value: SqlValue = row.get(4)?;
        let recency = match recency_value {
            SqlValue::Integer(value) => value as f64,
            SqlValue::Real(value) => value,
            SqlValue::Text(text) => text.trim().parse::<f64>().unwrap_or(0.0),
            _ => 0.0,
        };
        Ok(CatalogRow {
            thread_id: thread_id.unwrap_or_default(),
            title,
            cwd,
            source_kind,
            recency,
        })
    });
    let Ok(mapped) = mapped else {
        return Vec::new();
    };
    mapped
        .flatten()
        .filter(|row| !row.thread_id.is_empty())
        .collect()
}

fn zstd_edges(path: &Path, head_bytes: usize, tail_bytes: usize) -> (Vec<u8>, Vec<u8>) {
    let mut child = match Command::new("zstd")
        .args(["-dc"])
        .arg(path)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    {
        Ok(child) => child,
        Err(_) => return (Vec::new(), Vec::new()),
    };
    let Some(mut stdout) = child.stdout.take() else {
        return (Vec::new(), Vec::new());
    };
    let mut head = Vec::new();
    let mut tail: Vec<u8> = Vec::new();
    let mut buffer = vec![0u8; 1024 * 1024];
    let mut total = 0usize;
    let mut head_done = false;
    while let Ok(read) = stdout.read(&mut buffer) {
        if read == 0 {
            break;
        }
        total += read;
        let mut chunk = &buffer[..read];
        if !head_done {
            let need = head_bytes.saturating_sub(head.len());
            if chunk.len() <= need {
                head.extend_from_slice(chunk);
                if total >= ZSTD_MAX_DECOMPRESSED_BYTES {
                    break;
                }
                continue;
            }
            head.extend_from_slice(&chunk[..need]);
            chunk = &chunk[need..];
            head_done = true;
        }
        tail.extend_from_slice(chunk);
        if tail.len() > tail_bytes {
            let drop = tail.len() - tail_bytes;
            tail.drain(..drop);
        }
        if total >= ZSTD_MAX_DECOMPRESSED_BYTES {
            break;
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    (head, tail)
}

fn parse_jsonl(data: &[u8]) -> Vec<Value> {
    crate::events::iter_jsonl(data).collect()
}

fn emit_session(session: &Session, events: &mut Vec<Event>) {
    let run_status = run_status_for(session.status);
    let mut payload = json!({
        "client_name": session.client_name,
        "session_id": session.session_id,
        "run_id": session.session_id,
        "source_sequence": 0,
        "status": run_status,
        "provider_family": "openai",
        "surface": session.surface,
        "evidence": session.evidence,
    });
    if !session.title.is_empty() {
        payload["title"] = json!(session.title);
    }
    if !session.doing.is_empty() {
        payload["doing"] = json!(session.doing);
    }
    if !session.project.is_empty() {
        payload["project"] = json!(session.project);
    }
    if !session.requested_model.is_empty() {
        payload["requested_model"] = json!(session.requested_model);
    }
    if !session.model.is_empty() {
        payload["response_model"] = json!(session.model);
    }
    events.push(make_event(
        "codex-",
        &session.session_id,
        "session_started",
        run_status,
        &format!("started|{run_status}|{}|{}", session.title, session.model),
        session.event_at(),
        payload,
    ));

    emit_usage(session, events);
    emit_calls(session, events);
    emit_steps(session, events);
}

fn emit_usage(session: &Session, events: &mut Vec<Event>) {
    if session.tokens_in.is_none()
        && session.tokens_out.is_none()
        && session.tokens_cached.is_none()
    {
        return;
    }
    let mut usage = json!({});
    if let Some(value) = session.tokens_in {
        usage["input_tokens"] = json!(value);
    }
    if let Some(value) = session.tokens_out {
        usage["output_tokens"] = json!(value);
    }
    if let Some(value) = session.tokens_cached {
        usage["cached_tokens"] = json!(value);
    }
    let payload = json!({
        "client_name": session.client_name,
        "session_id": session.session_id,
        "run_id": session.session_id,
        "source_sequence": 0,
        "usage": usage,
    });
    events.push(make_event(
        "codex-",
        &session.session_id,
        "usage_reported",
        "",
        &format!(
            "u:{:?}:{:?}:{:?}",
            session.tokens_in, session.tokens_out, session.tokens_cached
        ),
        session.event_at(),
        payload,
    ));
}

fn emit_calls(session: &Session, events: &mut Vec<Event>) {
    let mut attempts: HashMap<String, usize> = HashMap::new();
    for call in &session.calls {
        let attempt = *attempts.get(&call.name).unwrap_or(&0);
        attempts.insert(call.name.clone(), attempt + 1);
        let key = call_key(
            &call.name,
            &call.call_id,
            call.started_at.as_deref(),
            attempt,
        );
        let payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "tool_use_id": key,
            "name": call.name,
            "status": "running",
        });
        events.push(make_event(
            "codex-",
            &session.session_id,
            "tool_call",
            "running",
            &format!("call:{key}"),
            call.started_at
                .clone()
                .unwrap_or_else(|| session.event_at()),
            payload,
        ));
        if let Some(output) = &call.output {
            let text = output_text(output);
            let failed = output_failed(output, &text);
            let status = if failed { "failed" } else { "completed" };
            let summary = clip(&first_line(&text), 200);
            let mut payload = json!({
                "client_name": session.client_name,
                "session_id": session.session_id,
                "run_id": session.session_id,
                "source_sequence": 0,
                "tool_use_id": key,
                "status": status,
            });
            if failed {
                payload["error"] = json!(summary);
            } else if !summary.is_empty() {
                payload["result_summary"] = json!(summary);
            }
            events.push(make_event(
                "codex-",
                &session.session_id,
                "tool_result",
                status,
                &format!("result:{key}:{status}"),
                call.ended_at.clone().unwrap_or_else(|| session.event_at()),
                payload,
            ));
        }
    }
}

fn emit_steps(session: &Session, events: &mut Vec<Event>) {
    let start = session.calls.len().saturating_sub(STEP_LIMIT);
    let mut attempts: HashMap<String, usize> = HashMap::new();
    for call in &session.calls[start..] {
        let attempt = *attempts.get(&call.name).unwrap_or(&0);
        attempts.insert(call.name.clone(), attempt + 1);
        let Some(output) = &call.output else {
            continue;
        };
        let text = output_text(output);
        let failed = output_failed(output, &text);
        let status = if failed { "failed" } else { "completed" };
        let duration_ms = match (
            call.started_at.as_deref().and_then(parse_iso_ts),
            call.ended_at.as_deref().and_then(parse_iso_ts),
        ) {
            (Some(begin), Some(end)) if end >= begin => Some(((end - begin) * 1000.0) as u64),
            _ => None,
        };
        let key = clip(
            &call_key(
                &call.name,
                &call.call_id,
                call.started_at.as_deref(),
                attempt,
            ),
            STEP_KEY_MAX,
        );
        let summary = clip(&first_line(&text), 200);
        let error = failed.then(|| clip(&first_line(&text), 300));
        let mut payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "step_key": key,
            "name": clip(&call.name, STEP_KEY_MAX),
            "kind": "tool",
            "status": status,
            "attempt": attempt,
        });
        if let Some(begin) = &call.started_at {
            if parse_iso_ts(begin).is_some() {
                payload["started_at"] = json!(begin);
            }
        }
        if let Some(end) = &call.ended_at {
            if parse_iso_ts(end).is_some() {
                payload["ended_at"] = json!(end);
            }
        }
        if let Some(duration) = duration_ms {
            payload["duration_ms"] = json!(duration);
        }
        if let Some(error) = error.filter(|value| !value.is_empty()) {
            payload["error"] = json!(error);
        }
        if !failed && !summary.is_empty() {
            payload["result_summary"] = json!(summary);
        }
        events.push(make_event(
            "codex-",
            &session.session_id,
            "run_step",
            status,
            &format!("step:{key}:{status}"),
            call.ended_at.clone().unwrap_or_else(|| session.event_at()),
            payload,
        ));
    }
}

fn call_key(name: &str, call_id: &str, started: Option<&str>, attempt: usize) -> String {
    if !call_id.is_empty() {
        return call_id.to_string();
    }
    match started {
        Some(value) => format!("{name}:{value}"),
        None => format!("{name}:{attempt}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_key_extracts_uuid() {
        let key = session_key(Path::new(
            "rollout-2026-12-09T10-00-00-11111111-1111-1111-1111-111111111111.jsonl",
        ));
        assert_eq!(key, "11111111-1111-1111-1111-111111111111");
    }

    #[test]
    fn exit_code_parses_known_lines() {
        assert_eq!(exit_code_from_text("Exit code: 2"), Some(2));
        assert_eq!(exit_code_from_text("process exited with code 0"), Some(0));
        assert_eq!(exit_code_from_text("no code here"), None);
    }
}
