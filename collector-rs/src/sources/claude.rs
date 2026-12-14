//! Claude Code 세션 스캐너 — `~/.claude/projects/<slug>/*.jsonl` + `~/.claude/sessions/*.json`.
//!
//! Python `connector/claude_code_collector.py`의 `scan_claude` 동작 계약을
//! 옮긴다: head/tail 윈도우 파싱, tool_use↔tool_result 매칭, usage 합산,
//! `sessions/*.json`의 recency 반영.

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};

use anyhow::Result;
use serde_json::{json, Value};

use super::{
    content_text, env_or_home, first_line, make_event, mtime, parse_iso_ts, read_jsonl_edges,
    take_recent, ScanCtx, SessionSource,
};
use crate::events::{
    base_status, clip, has_tool_result, iso, run_status_for, text_of_content, tool_use_names,
    usage_int, Event, ENDED_SECONDS,
};

const HEAD_BYTES: usize = 128 * 1024;
const TAIL_BYTES: usize = 512 * 1024;
const STEP_LIMIT: usize = 100;
const STEP_KEY_MAX: usize = 200;
const STALE_WINDOW_SECONDS: f64 = 24.0 * 3600.0;
/// 파일 본문을 그대로 반환하는 tool의 결과 첫 줄은 요약으로 남기지 않는다.
const SUMMARY_SKIP: [&str; 2] = ["read", "notebookread"];
/// 사람 입력이 필요한 interactive tool만 decision(waiting_input)으로 본다.
const DECISION_TOOLS: [&str; 2] = ["askuserquestion", "exitplanmode"];

/// Claude Code 소스. `root`는 `~/.claude/projects`에 해당한다.
pub struct ClaudeSource {
    root: PathBuf,
}

impl ClaudeSource {
    pub fn new(root: PathBuf) -> Self {
        Self { root }
    }

    /// 환경 변수/홈 디렉터리 기반 기본 루트.
    pub fn from_env() -> Self {
        Self::new(env_or_home("CLAUDE_PROJECTS_DIR", ".claude/projects"))
    }
}

impl Default for ClaudeSource {
    fn default() -> Self {
        Self::from_env()
    }
}

impl SessionSource for ClaudeSource {
    fn key(&self) -> &'static str {
        "claude"
    }

    fn discover(&self) -> Vec<PathBuf> {
        vec![self.root.clone()]
    }

    fn scan(&self, ctx: &ScanCtx) -> Result<Vec<Event>> {
        Ok(scan_claude(&self.root, ctx))
    }
}

struct ToolUse {
    key: String,
    name: String,
    attempt: usize,
    started_at: Option<String>,
}

struct ToolResult {
    key: String,
    ended_at: Option<String>,
    text: String,
    failed: bool,
}

struct Session {
    session_id: String,
    activity_at: f64,
    title: String,
    project: String,
    status: &'static str,
    doing: String,
    model: String,
    tokens_in: Option<i64>,
    tokens_out: Option<i64>,
    tokens_cached: Option<i64>,
    client_name: String,
    surface: String,
    evidence: String,
    uses: Vec<ToolUse>,
    results: Vec<ToolResult>,
}

impl Session {
    fn event_at(&self) -> String {
        iso(self.activity_at)
    }
}

/// `root` = `~/.claude/projects`.
pub fn scan_claude(root: &Path, ctx: &ScanCtx) -> Vec<Event> {
    let mut events = Vec::new();
    if !root.is_dir() {
        return events;
    }

    let mut sessions: Vec<Session> = Vec::new();
    let mut ended: Vec<Event> = Vec::new();
    for path in transcript_paths(root) {
        let file_mtime = mtime(&path);
        if file_mtime <= 0.0 {
            continue;
        }
        let age = ctx.now - file_mtime;
        if age > ENDED_SECONDS {
            // 세션 diff 엔진 없이도 종료를 관측할 수 있게 최근 24시간 내
            // 종료 파일만 session_ended로 투영한다(그보다 오래된 것은 무시).
            if age <= STALE_WINDOW_SECONDS {
                ended.push(ended_event(&path, file_mtime));
            }
            continue;
        }
        if let Some(session) = scan_transcript(&path, file_mtime, ctx.now) {
            sessions.push(session);
        }
    }

    apply_claude_sessions_dir(root, ctx.now, &mut sessions);

    let sessions = take_recent(sessions, 50, |s| s.activity_at);
    events.extend(ended);
    for session in sessions {
        emit_session(&session, &mut events);
    }
    events
}

fn transcript_paths(root: &Path) -> Vec<PathBuf> {
    let mut paths = Vec::new();
    for dir in sorted_entries(root) {
        if !dir.is_dir() {
            continue;
        }
        for file in sorted_entries(&dir) {
            if !file.is_file() {
                continue;
            }
            let is_jsonl = file.extension().and_then(|e| e.to_str()) == Some("jsonl");
            if is_jsonl && file.file_name().and_then(|n| n.to_str()) != Some("memory.jsonl") {
                paths.push(file);
            }
        }
    }
    paths
}

fn sorted_entries(dir: &Path) -> Vec<PathBuf> {
    let mut entries: Vec<PathBuf> = std::fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .map(|entry| entry.path())
        .collect();
    entries.sort();
    entries
}

fn ended_event(path: &Path, file_mtime: f64) -> Event {
    let session_id = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or_default()
        .to_string();
    let payload = json!({
        "client_name": "claude-code",
        "session_id": session_id,
        "run_id": session_id,
        "source_sequence": 0,
        "status": "completed",
        "provider_family": "anthropic",
        "surface": "claude-code",
        "evidence": "claude-code",
    });
    make_event(
        "claude-",
        &session_id,
        "session_ended",
        "completed",
        "ended",
        iso(file_mtime),
        payload,
    )
}

fn scan_transcript(path: &Path, file_mtime: f64, now: f64) -> Option<Session> {
    let (head, tail) = read_jsonl_edges(path, HEAD_BYTES, TAIL_BYTES);
    if head.is_empty() && tail.is_empty() {
        return None;
    }

    let session_id = session_id_of(&head, &tail).unwrap_or_else(|| {
        path.file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or_default()
            .to_string()
    });

    let title = {
        let from_head = claude_title(head.iter());
        if from_head.is_empty() {
            claude_title(head.iter().chain(tail.iter()))
        } else {
            from_head
        }
    };

    let cwd = head
        .iter()
        .chain(tail.iter())
        .rev()
        .find_map(|entry| entry.get("cwd").and_then(Value::as_str))
        .filter(|value| !value.is_empty());
    let project = cwd
        .and_then(|value| Path::new(value).file_name().and_then(|n| n.to_str()))
        .map(|name| name.to_string())
        .unwrap_or_else(|| slug_project(path));

    let mut pending: Vec<String> = Vec::new();
    let mut doing = String::new();
    let mut model = String::new();
    for entry in head.iter().chain(tail.iter()) {
        if is_sidechain(entry) {
            continue;
        }
        let message = entry.get("message");
        let content = message.and_then(|m| m.get("content"));
        match entry.get("type").and_then(Value::as_str) {
            Some("assistant") => {
                if let Some(value) = message
                    .and_then(|m| m.get("model"))
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                {
                    model = value.to_string();
                }
                let names = content.map(tool_use_names).unwrap_or_default();
                if !names.is_empty() {
                    pending.extend(names);
                }
                if let Some(text) = content.map(text_of_content) {
                    let clipped = clip(&text, 80);
                    if !clipped.is_empty() {
                        doing = clipped;
                    }
                }
            }
            Some("user") if content.map(has_tool_result).unwrap_or(false) => {
                pending.clear();
            }
            _ => {}
        }
    }

    let decision = pending.iter().any(|name| is_claude_decision(name));
    let status = if decision {
        "decision"
    } else {
        base_status(file_mtime, now)
    };

    let (client_name, surface, evidence) = claude_origin(head.iter().chain(tail.iter()));
    let (tokens_in, tokens_out, tokens_cached) = match claude_usage_scan(path) {
        Some((i, o, cached)) => (Some(i), Some(o), cached),
        None => claude_tokens(head.iter().chain(tail.iter())),
    };
    let (uses, results) = claude_tools(head.iter().chain(tail.iter()));

    Some(Session {
        session_id,
        activity_at: file_mtime,
        title,
        project,
        status,
        doing: if doing.is_empty() {
            pending.last().cloned().unwrap_or_default()
        } else {
            doing
        },
        model,
        tokens_in,
        tokens_out,
        tokens_cached,
        client_name,
        surface,
        evidence,
        uses,
        results,
    })
}

fn is_sidechain(entry: &Value) -> bool {
    entry.get("isSidechain").and_then(Value::as_bool) == Some(true)
}

fn session_id_of(head: &[Value], tail: &[Value]) -> Option<String> {
    head.iter()
        .chain(tail.iter())
        .find_map(|entry| entry.get("sessionId").and_then(Value::as_str))
        .filter(|value| !value.is_empty())
        .map(|value| value.to_string())
}

fn claude_title<'a>(entries: impl Iterator<Item = &'a Value>) -> String {
    for entry in entries {
        if entry.get("type").and_then(Value::as_str) != Some("user") {
            continue;
        }
        if entry.get("isMeta").and_then(Value::as_bool) == Some(true) {
            continue;
        }
        let text = entry
            .get("message")
            .and_then(|m| m.get("content"))
            .map(text_of_content)
            .unwrap_or_default();
        let trimmed = text.trim();
        // <command-...>, <local-command-...> 같은 메타 프롬프트 제외
        if !trimmed.is_empty() && !trimmed.starts_with('<') {
            return clip(trimmed, 60);
        }
    }
    String::new()
}

fn slug_project(path: &Path) -> String {
    path.parent()
        .and_then(|parent| parent.file_name())
        .and_then(|name| name.to_str())
        .map(|slug| {
            let decoded = slug.trim_start_matches('-').replace('-', "/");
            decoded
                .rsplit('/')
                .next()
                .filter(|value| !value.is_empty())
                .unwrap_or(slug)
                .to_string()
        })
        .unwrap_or_default()
}

fn claude_origin<'a>(entries: impl Iterator<Item = &'a Value>) -> (String, String, String) {
    let mut desktop = false;
    let mut cli = false;
    for entry in entries {
        let entrypoint = entry.get("entrypoint").and_then(Value::as_str);
        let platform = entry.get("clientPlatform").and_then(Value::as_str);
        desktop |= entrypoint == Some("claude-desktop") || platform == Some("desktop_app");
        cli |= matches!(entrypoint, Some("cli") | Some("sdk-cli"));
    }
    if desktop && !cli {
        (
            "claude-desktop".to_string(),
            "desktop-app".to_string(),
            "claude-desktop".to_string(),
        )
    } else if cli && !desktop {
        (
            "claude-code".to_string(),
            "claude-cli".to_string(),
            "claude-code-cli".to_string(),
        )
    } else {
        (
            "claude-unknown".to_string(),
            "unknown".to_string(),
            "claude-local".to_string(),
        )
    }
}

fn is_claude_decision(name: &str) -> bool {
    let short = name.rsplit('.').next().unwrap_or(name).to_ascii_lowercase();
    DECISION_TOOLS.contains(&short.as_str())
}

/// Claude의 일반·캐시 생성·캐시 읽기 입력을 전체 입력으로 합친다.
fn usage_values(usage: &Value) -> (Option<i64>, Option<i64>, Option<i64>) {
    let plain = usage_int(usage.get("input_tokens"));
    let created = usage_int(usage.get("cache_creation_input_tokens"));
    let cached = usage_int(usage.get("cache_read_input_tokens"));
    let output = usage_int(usage.get("output_tokens"));
    let total = if plain.is_some() || created.is_some() || cached.is_some() {
        Some(plain.unwrap_or(0) + created.unwrap_or(0) + cached.unwrap_or(0))
    } else {
        None
    };
    (total, output, cached)
}

/// 전체 transcript를 스트리밍해 assistant usage를 합산한다.
fn claude_usage_scan(path: &Path) -> Option<(i64, i64, Option<i64>)> {
    let file = std::fs::File::open(path).ok()?;
    let reader = BufReader::new(file);
    let mut tin = 0i64;
    let mut tout = 0i64;
    let mut cached_total = 0i64;
    let mut seen = false;
    let mut saw_cached = false;
    for line in reader.lines() {
        let Ok(line) = line else { break };
        if !line.contains("\"usage\"") {
            continue;
        }
        let Ok(entry) = serde_json::from_str::<Value>(&line) else {
            continue;
        };
        if entry.get("type").and_then(Value::as_str) != Some("assistant") {
            continue;
        }
        let Some(usage) = entry.get("message").and_then(|m| m.get("usage")) else {
            continue;
        };
        if !usage.is_object() {
            continue;
        }
        let (i, o, cached) = usage_values(usage);
        if i.is_none() && o.is_none() {
            continue;
        }
        tin += i.unwrap_or(0);
        tout += o.unwrap_or(0);
        if let Some(value) = cached {
            cached_total += value;
            saw_cached = true;
        }
        seen = true;
    }
    if seen {
        Some((tin, tout, saw_cached.then_some(cached_total)))
    } else {
        None
    }
}

fn claude_tokens<'a>(
    entries: impl Iterator<Item = &'a Value>,
) -> (Option<i64>, Option<i64>, Option<i64>) {
    let mut tin = 0i64;
    let mut tout = 0i64;
    let mut cached_total = 0i64;
    let mut seen = false;
    let mut saw_cached = false;
    for entry in entries {
        if entry.get("type").and_then(Value::as_str) != Some("assistant") {
            continue;
        }
        let Some(usage) = entry.get("message").and_then(|m| m.get("usage")) else {
            continue;
        };
        if !usage.is_object() {
            continue;
        }
        let (i, o, cached) = usage_values(usage);
        if i.is_none() && o.is_none() {
            continue;
        }
        tin += i.unwrap_or(0);
        tout += o.unwrap_or(0);
        if let Some(value) = cached {
            cached_total += value;
            saw_cached = true;
        }
        seen = true;
    }
    if seen {
        (Some(tin), Some(tout), saw_cached.then_some(cached_total))
    } else {
        (None, None, None)
    }
}

fn claude_tools<'a>(entries: impl Iterator<Item = &'a Value>) -> (Vec<ToolUse>, Vec<ToolResult>) {
    let mut uses: Vec<ToolUse> = Vec::new();
    let mut results: Vec<ToolResult> = Vec::new();
    let mut seen: HashMap<String, usize> = HashMap::new();
    for entry in entries {
        if is_sidechain(entry) {
            continue;
        }
        let message = entry.get("message");
        let Some(blocks) = message
            .and_then(|m| m.get("content"))
            .and_then(Value::as_array)
        else {
            continue;
        };
        let timestamp = entry
            .get("timestamp")
            .and_then(Value::as_str)
            .map(|value| value.to_string());
        match entry.get("type").and_then(Value::as_str) {
            Some("assistant") => {
                for block in blocks {
                    if block.get("type").and_then(Value::as_str) != Some("tool_use") {
                        continue;
                    }
                    let name = clip(
                        block.get("name").and_then(Value::as_str).unwrap_or("tool"),
                        200,
                    );
                    let attempt = *seen.get(&name).unwrap_or(&0);
                    seen.insert(name.clone(), attempt + 1);
                    let key = block
                        .get("id")
                        .and_then(Value::as_str)
                        .filter(|value| !value.trim().is_empty())
                        .map(|value| clip(value, STEP_KEY_MAX))
                        .unwrap_or_else(|| clip(&format!("{name}:{attempt}"), STEP_KEY_MAX));
                    uses.push(ToolUse {
                        key,
                        name,
                        attempt,
                        started_at: timestamp.clone(),
                    });
                }
            }
            Some("user") => {
                for block in blocks {
                    if block.get("type").and_then(Value::as_str) != Some("tool_result") {
                        continue;
                    }
                    let key = block
                        .get("tool_use_id")
                        .and_then(Value::as_str)
                        .filter(|value| !value.is_empty())
                        .map(|value| clip(value, STEP_KEY_MAX))
                        .unwrap_or_default();
                    let text = block.get("content").map(content_text).unwrap_or_default();
                    results.push(ToolResult {
                        key,
                        ended_at: timestamp.clone(),
                        text,
                        failed: block.get("is_error").and_then(Value::as_bool) == Some(true),
                    });
                }
            }
            _ => {}
        }
    }
    (uses, results)
}

fn apply_claude_sessions_dir(root: &Path, now: f64, sessions: &mut [Session]) {
    let Some(sessions_dir) = root.parent().map(|parent| parent.join("sessions")) else {
        return;
    };
    if !sessions_dir.is_dir() {
        return;
    }
    let index: HashMap<String, usize> = sessions
        .iter()
        .enumerate()
        .map(|(i, session)| (session.session_id.clone(), i))
        .collect();
    for file in sorted_entries(&sessions_dir) {
        if file.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let file_mtime = mtime(&file);
        if file_mtime <= 0.0 || (now - file_mtime) > ENDED_SECONDS {
            continue;
        }
        let Ok(text) = std::fs::read_to_string(&file) else {
            continue;
        };
        let Ok(meta) = serde_json::from_str::<Value>(&text) else {
            continue;
        };
        let Some(session_id) = meta
            .get("sessionId")
            .or_else(|| meta.get("session_id"))
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
        else {
            continue;
        };
        let Some(&position) = index.get(session_id) else {
            continue;
        };
        let session = &mut sessions[position];
        if file_mtime <= session.activity_at {
            continue;
        }
        session.activity_at = file_mtime;
        if session.status != "decision" {
            session.status = base_status(file_mtime, now);
        }
    }
}

fn emit_session(session: &Session, events: &mut Vec<Event>) {
    let run_status = run_status_for(session.status);
    let mut payload = json!({
        "client_name": session.client_name,
        "session_id": session.session_id,
        "run_id": session.session_id,
        "source_sequence": 0,
        "status": run_status,
        "provider_family": "anthropic",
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
    if !session.model.is_empty() {
        payload["response_model"] = json!(session.model);
    }
    let started_at = session.event_at();
    events.push(make_event(
        "claude-",
        &session.session_id,
        "session_started",
        run_status,
        &format!("started|{run_status}|{}|{}", session.title, session.model),
        started_at.clone(),
        payload,
    ));

    emit_usage(session, events);
    emit_tool_events(session, events);
    emit_steps(session, events);
}

fn emit_usage(session: &Session, events: &mut Vec<Event>) {
    let (Some(tokens_in), Some(tokens_out)) = (session.tokens_in, session.tokens_out) else {
        return;
    };
    if tokens_in == 0 && tokens_out == 0 && session.tokens_cached.unwrap_or(0) == 0 {
        return;
    }
    let mut usage = json!({
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
    });
    if let Some(cached) = session.tokens_cached {
        usage["cached_tokens"] = json!(cached);
    }
    let payload = json!({
        "client_name": session.client_name,
        "session_id": session.session_id,
        "run_id": session.session_id,
        "source_sequence": 0,
        "usage": usage,
    });
    events.push(make_event(
        "claude-",
        &session.session_id,
        "usage_reported",
        "",
        &format!("u:{tokens_in}:{tokens_out}:{:?}", session.tokens_cached),
        session.event_at(),
        payload,
    ));
}

fn emit_tool_events(session: &Session, events: &mut Vec<Event>) {
    for block in &session.uses {
        let payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "tool_use_id": block.key,
            "name": block.name,
            "status": "running",
        });
        events.push(make_event(
            "claude-",
            &session.session_id,
            "tool_call",
            "running",
            &format!("call:{}", block.key),
            block
                .started_at
                .clone()
                .unwrap_or_else(|| session.event_at()),
            payload,
        ));
    }
    for result in &session.results {
        let status = if result.failed { "failed" } else { "completed" };
        let mut payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "tool_use_id": result.key,
            "status": status,
        });
        let summary = clip(&first_line(&result.text), 200);
        if result.failed {
            payload["error"] = json!(summary);
        } else if !summary.is_empty() {
            payload["result_summary"] = json!(summary);
        }
        events.push(make_event(
            "claude-",
            &session.session_id,
            "tool_result",
            status,
            &format!("result:{}:{status}", result.key),
            result
                .ended_at
                .clone()
                .unwrap_or_else(|| session.event_at()),
            payload,
        ));
    }
}

fn emit_steps(session: &Session, events: &mut Vec<Event>) {
    let results: HashMap<&str, &ToolResult> = session
        .results
        .iter()
        .map(|result| (result.key.as_str(), result))
        .collect();
    let start = session.uses.len().saturating_sub(STEP_LIMIT);
    for block in &session.uses[start..] {
        let Some(result) = results.get(block.key.as_str()) else {
            continue;
        };
        let status = if result.failed { "failed" } else { "completed" };
        let duration_ms = match (
            block.started_at.as_deref().and_then(parse_iso_ts),
            result.ended_at.as_deref().and_then(parse_iso_ts),
        ) {
            (Some(start), Some(end)) if end >= start => Some(((end - start) * 1000.0) as u64),
            _ => None,
        };
        let summary = clip(&first_line(&result.text), 200);
        let skip_summary =
            result.failed || SUMMARY_SKIP.contains(&block.name.to_ascii_lowercase().as_str());
        let error = result.failed.then(|| clip(&first_line(&result.text), 300));
        let mut payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "step_key": block.key,
            "name": block.name,
            "kind": "tool",
            "status": status,
            "attempt": block.attempt,
        });
        if let Some(started) = &block.started_at {
            if parse_iso_ts(started).is_some() {
                payload["started_at"] = json!(started);
            }
        }
        if let Some(ended) = &result.ended_at {
            if parse_iso_ts(ended).is_some() {
                payload["ended_at"] = json!(ended);
            }
        }
        if let Some(duration) = duration_ms {
            payload["duration_ms"] = json!(duration);
        }
        if let Some(error) = error.filter(|value| !value.is_empty()) {
            payload["error"] = json!(error);
        }
        if !skip_summary && !summary.is_empty() {
            payload["result_summary"] = json!(summary);
        }
        events.push(make_event(
            "claude-",
            &session.session_id,
            "run_step",
            status,
            &format!("step:{}:{status}", block.key),
            result
                .ended_at
                .clone()
                .unwrap_or_else(|| session.event_at()),
            payload,
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decision_tool_is_case_insensitive() {
        assert!(is_claude_decision("AskUserQuestion"));
        assert!(is_claude_decision("tools.exitplanmode"));
        assert!(!is_claude_decision("Bash"));
    }
}
