//! Gemini / Antigravity 세션 스캐너.
//!
//! Antigravity CLI·데스크톱 앱은 세션별 트랜스크립트를
//! `…/brain/<session-id>/.system_generated/logs/transcript.jsonl`에 남긴다.
//! 최신 Gemini CLI의 `chats/session-*.json`( `sessionId` + `messages` )도 같은
//! 투영 규칙으로 읽는다. Python `connector/gemini_collector.py`의 SQLite
//! 대화 DB와 같은 관측(세션 수명주기·응답 모델·도구 단계·토큰)을 JSONL에서
//! 복원하되, 스키마 드리프트는 필드 부재로 흡수한다.
//!
//! emits: `session_started`, `usage_reported`, `run_step`.
//! 원문 프롬프트/도구 결과 본문은 payload에 넣지 않는다 — 제목·doing만
//! `clip`(비밀값 마스킹 포함)으로 남긴다.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use anyhow::Result;
use serde_json::{json, Value};

use super::{
    content_text, env_or_home, first_line, make_event, mtime, parse_iso_ts, take_recent, ScanCtx,
    SessionSource,
};
use crate::events::{base_status, clip, iso, run_status_for, usage_int, Event, ENDED_SECONDS};

const MAX_SESSIONS: usize = 50;
const MAX_FILES: usize = 500;
const MAX_DEPTH: usize = 5;
const MAX_FILE_BYTES: u64 = 64 * 1024 * 1024;
const STEP_LIMIT: usize = 100;
const STEP_KEY_MAX: usize = 200;

/// Gemini/Antigravity 소스. `root`는 대화 폴더(`…/brain` 또는 `…/chats`)다.
pub struct GeminiSource {
    roots: Vec<PathBuf>,
}

impl GeminiSource {
    pub fn new(root: PathBuf) -> Self {
        Self { roots: vec![root] }
    }

    /// `GEMINI_CONVERSATIONS_DIR`(Python과 동일 env) 또는 기본
    /// `~/.gemini/antigravity-cli/brain`. 설정 경로가 `conversations`면
    /// 같은 도구 폴더의 `brain`도 함께 본다(트랜스크립트 실제 위치).
    pub fn from_env() -> Self {
        let configured = env_or_home("GEMINI_CONVERSATIONS_DIR", ".gemini/antigravity-cli/brain");
        let mut roots = vec![configured.clone()];
        if configured.file_name().and_then(|n| n.to_str()) == Some("conversations") {
            if let Some(parent) = configured.parent() {
                roots.push(parent.join("brain"));
                if parent.file_name().and_then(|n| n.to_str()) == Some("antigravity-cli") {
                    if let Some(gemini) = parent.parent() {
                        roots.push(gemini.join("antigravity").join("brain"));
                    }
                }
            }
        }
        let mut seen = HashSet::new();
        roots.retain(|path| seen.insert(path.clone()));
        Self { roots }
    }
}

impl Default for GeminiSource {
    fn default() -> Self {
        Self::from_env()
    }
}

impl SessionSource for GeminiSource {
    fn key(&self) -> &'static str {
        "gemini"
    }

    fn discover(&self) -> Vec<PathBuf> {
        self.roots
            .iter()
            .filter(|root| root.is_dir())
            .cloned()
            .collect()
    }

    fn scan(&self, ctx: &ScanCtx) -> Result<Vec<Event>> {
        Ok(scan_gemini(&self.roots, ctx))
    }
}

struct Step {
    key: String,
    name: String,
    status: &'static str,
    started_at: Option<String>,
    ended_at: Option<String>,
    attempt: usize,
    error: Option<String>,
}

struct Session {
    session_id: String,
    activity_at: f64,
    title: String,
    project: String,
    doing: String,
    model: String,
    tokens_in: i64,
    tokens_out: i64,
    tokens_cached: Option<i64>,
    saw_usage: bool,
    steps: Vec<Step>,
    client_name: String,
    surface: String,
    evidence: String,
}

/// `roots` = 대화 폴더들. 없는 루트는 건너뛴다.
pub fn scan_gemini(roots: &[PathBuf], ctx: &ScanCtx) -> Vec<Event> {
    let mut files = Vec::new();
    for root in roots {
        if root.is_dir() {
            collect_transcripts(root, &mut files, 0);
        }
    }
    if files.is_empty() {
        return Vec::new();
    }
    files.sort();
    files.truncate(MAX_FILES);

    let mut sessions: Vec<Session> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    for file in files {
        let file_mtime = mtime(&file);
        if file_mtime <= 0.0 {
            continue;
        }
        let Some(session) = scan_transcript(&file, file_mtime, ctx.now) else {
            continue;
        };
        if !seen_ids.insert(session.session_id.clone()) {
            continue;
        }
        sessions.push(session);
    }

    let sessions = take_recent(sessions, MAX_SESSIONS, |session| session.activity_at);
    let mut events = Vec::new();
    for session in &sessions {
        emit_session(session, ctx.now, &mut events);
    }
    events
}

fn collect_transcripts(dir: &Path, out: &mut Vec<PathBuf>, depth: usize) {
    if depth > MAX_DEPTH || out.len() >= MAX_FILES {
        return;
    }
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    let mut paths: Vec<PathBuf> = entries.flatten().map(|entry| entry.path()).collect();
    paths.sort();
    for path in paths {
        if out.len() >= MAX_FILES {
            return;
        }
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        if meta.is_dir() {
            collect_transcripts(&path, out, depth + 1);
        } else if meta.is_file() && is_transcript(&path) {
            out.push(path);
        }
    }
}

fn is_transcript(path: &Path) -> bool {
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or_default();
    // transcript_full.jsonl은 transcript.jsonl의 전체 사본 — 중복 이벤트가 된다.
    if name == "transcript_full.jsonl" {
        return false;
    }
    match path.extension().and_then(|e| e.to_str()) {
        Some("jsonl") => true,
        // Gemini CLI 채팅 기록: <root>/chats/session-*.json
        Some("json") => {
            path.parent()
                .and_then(|parent| parent.file_name())
                .and_then(|n| n.to_str())
                == Some("chats")
        }
        _ => false,
    }
}

fn scan_transcript(path: &Path, file_mtime: f64, now: f64) -> Option<Session> {
    let size = std::fs::metadata(path).ok()?.len();
    if size > MAX_FILE_BYTES {
        return None;
    }
    let text = std::fs::read_to_string(path).ok()?;
    let trimmed = text.trim_start();
    if trimmed.is_empty() {
        return None;
    }

    let mut accum = Accum::default();
    let mut any = false;
    if (trimmed.starts_with('{') && !trimmed.contains('\n')) || is_chat_document(trimmed) {
        if let Ok(doc) = serde_json::from_str::<Value>(trimmed) {
            if let Some(messages) = doc.get("messages").and_then(Value::as_array) {
                any = true;
                if let Some(session_id) = doc_id(&doc) {
                    accum.session_id = session_id.to_string();
                }
                for message in messages {
                    accum.observe(&normalize_message(message));
                }
            }
        }
    }
    if !any {
        for value in crate::events::iter_jsonl(text.as_bytes()) {
            any = true;
            accum.observe(&value);
        }
    }
    if !any {
        return None;
    }

    let session_id = if accum.session_id.is_empty() {
        session_id_from_path(path)
    } else {
        accum.session_id.clone()
    };
    if session_id.is_empty() {
        return None;
    }

    let activity_at = file_mtime.max(accum.last_activity);
    if now - activity_at > ENDED_SECONDS {
        return None;
    }
    let doing = if accum.doing.is_empty() {
        accum.last_tool.clone()
    } else {
        accum.doing.clone()
    };
    let (client_name, surface, evidence) = origin(path);
    Some(Session {
        session_id,
        activity_at,
        title: clip(&accum.title, 60),
        project: accum.project,
        doing: clip(&doing, 80),
        model: clip(&accum.model, 80),
        tokens_in: accum.tokens_in,
        tokens_out: accum.tokens_out,
        tokens_cached: accum.saw_cached.then_some(accum.tokens_cached),
        saw_usage: accum.saw_usage,
        steps: accum.steps,
        client_name,
        surface,
        evidence,
    })
}

fn is_chat_document(text: &str) -> bool {
    // 여러 줄로 pretty-print된 채팅 기록(JSONL은 줄마다 객체 하나).
    text.contains("\"messages\"")
}

fn doc_id(doc: &Value) -> Option<&str> {
    doc.get("sessionId")
        .or_else(|| doc.get("session_id"))
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
}

fn normalize_message(message: &Value) -> Value {
    let mut out = message.clone();
    if out.get("created_at").is_none() {
        if let Some(ts) = message.get("timestamp").or_else(|| message.get("time")) {
            out["created_at"] = ts.clone();
        }
    }
    let role = message
        .get("type")
        .or_else(|| message.get("role"))
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_ascii_lowercase();
    let is_user = role == "user" || role == "human" || role == "user_input";
    if out.get("type").is_none() {
        out["type"] = json!(if is_user { "user" } else { "assistant" });
    }
    if out.get("tool_calls").is_none() {
        if let Some(calls) = message.get("toolCalls") {
            out["tool_calls"] = calls.clone();
        }
    }
    out
}

fn session_id_from_path(path: &Path) -> String {
    // <root>/<session-id>/... — brain 폴더의 세션 디렉터리 이름.
    // transcript는 <session>/.system_generated/logs/ 아래에 있으므로
    // 파일·logs·.system_generated를 건너뛴 첫 구성요소가 세션 id다.
    if path
        .parent()
        .and_then(|parent| parent.file_name())
        .and_then(|name| name.to_str())
        == Some("chats")
    {
        return path
            .file_stem()
            .and_then(|stem| stem.to_str())
            .unwrap_or_default()
            .to_string();
    }
    for component in path.components().rev().skip(1) {
        let name = component.as_os_str().to_string_lossy();
        if name.is_empty() || name == "logs" || name == ".system_generated" {
            continue;
        }
        return name.to_string();
    }
    path.file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or_default()
        .to_string()
}

fn origin(path: &Path) -> (String, String, String) {
    let desktop = path
        .components()
        .any(|component| component.as_os_str() == "antigravity");
    if desktop {
        (
            "antigravity-desktop".to_string(),
            "desktop-app".to_string(),
            "antigravity-desktop".to_string(),
        )
    } else {
        (
            "antigravity".to_string(),
            "antigravity-cli".to_string(),
            "antigravity-cli".to_string(),
        )
    }
}

#[derive(Default)]
struct Accum {
    session_id: String,
    title: String,
    project: String,
    doing: String,
    last_tool: String,
    model: String,
    tokens_in: i64,
    tokens_out: i64,
    tokens_cached: i64,
    saw_usage: bool,
    saw_cached: bool,
    last_activity: f64,
    steps: Vec<Step>,
    attempts: HashMap<String, usize>,
}

impl Accum {
    fn observe(&mut self, value: &Value) {
        if self.session_id.is_empty() {
            if let Some(id) = doc_id(value) {
                self.session_id = id.to_string();
            }
        }
        let created_at = value
            .get("created_at")
            .or_else(|| value.get("timestamp"))
            .or_else(|| value.get("time"))
            .and_then(Value::as_str)
            .filter(|text| parse_iso_ts(text).is_some())
            .map(str::to_string);
        if let Some(ts) = created_at.as_deref().and_then(parse_iso_ts) {
            if ts > self.last_activity {
                self.last_activity = ts;
            }
        }

        if let Some(model) = string_field(value, &["model", "model_name"]) {
            self.model = model;
        }
        if self.project.is_empty() {
            if let Some(cwd) = string_field(value, &["cwd", "working_dir", "directory"]) {
                self.project = Path::new(&cwd)
                    .file_name()
                    .and_then(|name| name.to_str())
                    .unwrap_or_default()
                    .to_string();
            }
        }

        self.observe_tokens(value);

        let kind = value
            .get("type")
            .or_else(|| value.get("role"))
            .and_then(Value::as_str)
            .unwrap_or_default();
        let source = value
            .get("source")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let is_user = source == "USER_EXPLICIT"
            || matches!(
                kind.to_ascii_uppercase().as_str(),
                "USER" | "HUMAN" | "USER_INPUT" | "USER_MESSAGE"
            );
        let is_assistant = source == "MODEL"
            || matches!(
                kind.to_ascii_uppercase().as_str(),
                "ASSISTANT" | "GEMINI" | "MODEL" | "PLANNER_RESPONSE" | "GENERIC" | "ERROR_MESSAGE"
            );

        let content = value
            .get("content")
            .or_else(|| value.get("text"))
            .map(content_text)
            .unwrap_or_default();
        if is_user && self.title.is_empty() {
            self.title = meaningful_line(&content);
        } else if is_assistant {
            let upper = kind.to_ascii_uppercase();
            if upper != "GENERIC" && upper != "ERROR_MESSAGE" {
                let line = meaningful_line(&content);
                if !line.is_empty() {
                    self.doing = line;
                }
            }
        }

        self.observe_tools(value, kind, created_at.as_deref());
    }

    fn observe_tokens(&mut self, value: &Value) {
        let tokens = value.get("tokens").or_else(|| value.get("usage"));
        let pick = |key: &str, alt: &str| -> Option<i64> {
            usage_int(value.get(key)).or_else(|| {
                tokens
                    .and_then(|t| usage_int(t.get(key)))
                    .or_else(|| tokens.and_then(|t| usage_int(t.get(alt))))
            })
        };
        let input = pick("input_tokens", "input");
        let output = pick("output_tokens", "output");
        let cached = pick("cache_read_tokens", "cached");
        if let Some(input) = input {
            self.tokens_in += input;
            self.saw_usage = true;
        }
        if let Some(output) = output {
            self.tokens_out += output;
            self.saw_usage = true;
        }
        if let Some(cached) = cached {
            self.tokens_cached += cached;
            self.saw_cached = true;
            self.saw_usage = true;
        }
    }

    fn observe_tools(&mut self, value: &Value, kind: &str, created_at: Option<&str>) {
        let calls = value
            .get("tool_calls")
            .or_else(|| value.get("toolCalls"))
            .and_then(Value::as_array);
        let Some(calls) = calls else {
            return;
        };
        let line_failed = kind.eq_ignore_ascii_case("ERROR_MESSAGE");
        for call in calls {
            let Some(name) = string_field(call, &["name", "tool_name", "toolName"]) else {
                continue;
            };
            let status = match tool_status(call, value, line_failed) {
                Some(status) => status,
                None => continue,
            };
            let attempt = *self.attempts.get(&name).unwrap_or(&0);
            self.attempts.insert(name.clone(), attempt + 1);
            let key = string_field(call, &["id", "call_id", "callId"])
                .unwrap_or_else(|| format!("{name}:{attempt}"));
            let error = if status == "failed" {
                string_field(value, &["error"])
                    .or_else(|| string_field(call, &["error"]))
                    .map(|text| clip(&text, 300))
                    .filter(|text| !text.is_empty())
            } else {
                None
            };
            if self.last_tool.is_empty() || self.doing.is_empty() {
                self.last_tool = clip(&name, 80);
            }
            self.steps.push(Step {
                key: clip(&key, STEP_KEY_MAX),
                name: clip(&name, STEP_KEY_MAX),
                status,
                started_at: created_at.map(str::to_string),
                ended_at: created_at.map(str::to_string),
                attempt,
                error,
            });
            if self.steps.len() > STEP_LIMIT {
                let excess = self.steps.len() - STEP_LIMIT;
                self.steps.drain(..excess);
            }
        }
    }
}

fn tool_status(call: &Value, line: &Value, line_failed: bool) -> Option<&'static str> {
    if line_failed {
        return Some("failed");
    }
    let raw = call
        .get("status")
        .or_else(|| line.get("status"))
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_ascii_uppercase();
    match raw.as_str() {
        "DONE" | "COMPLETED" | "COMPLETE" | "SUCCESS" | "SUCCEEDED" => Some("completed"),
        "ERROR" | "FAILED" | "FAILURE" => Some("failed"),
        // 중단/진행 중은 완료·실패 어느 쪽도 단정하지 않는다.
        _ => None,
    }
}

fn string_field(value: &Value, keys: &[&str]) -> Option<String> {
    for key in keys {
        if let Some(text) = value.get(key).and_then(Value::as_str) {
            let trimmed = text.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

fn meaningful_line(text: &str) -> String {
    text.lines()
        .map(str::trim)
        .find(|line| !line.is_empty() && !line.starts_with('<'))
        .map(str::to_string)
        .unwrap_or_else(|| first_line(text))
}

fn emit_session(session: &Session, now: f64, events: &mut Vec<Event>) {
    let status = base_status(session.activity_at, now);
    let run_status = run_status_for(status);
    let mut payload = json!({
        "client_name": session.client_name,
        "session_id": session.session_id,
        "run_id": session.session_id,
        "source_sequence": 0,
        "status": run_status,
        "provider_family": "google",
        "surface": session.surface,
        "evidence": session.evidence,
    });
    for (key, value) in [
        ("title", &session.title),
        ("doing", &session.doing),
        ("project", &session.project),
        ("response_model", &session.model),
    ] {
        if !value.is_empty() {
            payload[key] = json!(value);
        }
    }
    events.push(make_event(
        "gemini-",
        &session.session_id,
        "session_started",
        run_status,
        &format!("started|{run_status}|{}|{}", session.title, session.model),
        iso(session.activity_at),
        payload,
    ));

    emit_usage(session, events);
    emit_steps(session, events);
}

fn emit_usage(session: &Session, events: &mut Vec<Event>) {
    if !session.saw_usage {
        return;
    }
    if session.tokens_in == 0 && session.tokens_out == 0 && session.tokens_cached.unwrap_or(0) == 0
    {
        return;
    }
    let mut usage = json!({
        "input_tokens": session.tokens_in,
        "output_tokens": session.tokens_out,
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
        "gemini-",
        &session.session_id,
        "usage_reported",
        "",
        &format!(
            "u:{}:{}:{:?}",
            session.tokens_in, session.tokens_out, session.tokens_cached
        ),
        iso(session.activity_at),
        payload,
    ));
}

fn emit_steps(session: &Session, events: &mut Vec<Event>) {
    let start = session.steps.len().saturating_sub(STEP_LIMIT);
    for step in &session.steps[start..] {
        let mut payload = json!({
            "client_name": session.client_name,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "step_key": step.key,
            "name": step.name,
            "kind": "tool",
            "status": step.status,
            "attempt": step.attempt,
        });
        if let Some(started) = &step.started_at {
            payload["started_at"] = json!(started);
        }
        if let Some(ended) = &step.ended_at {
            payload["ended_at"] = json!(ended);
        }
        if let Some(error) = &step.error {
            payload["error"] = json!(error);
        }
        events.push(make_event(
            "gemini-",
            &session.session_id,
            "run_step",
            step.status,
            &format!("step:{}:{}", step.key, step.status),
            step.ended_at
                .clone()
                .unwrap_or_else(|| iso(session.activity_at)),
            payload,
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tool_status_skips_unknown() {
        let line = json!({"status": "RUNNING"});
        assert_eq!(tool_status(&json!({}), &line, false), None);
        assert_eq!(
            tool_status(&json!({"status": "DONE"}), &line, false),
            Some("completed")
        );
        assert_eq!(tool_status(&json!({}), &line, true), Some("failed"));
    }

    #[test]
    fn title_skips_markup_lines() {
        assert_eq!(meaningful_line("<USER_REQUEST>\nFix bug\n"), "Fix bug");
    }
}
