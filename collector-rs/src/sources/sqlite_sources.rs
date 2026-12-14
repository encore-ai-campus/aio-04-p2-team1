//! 로컬 SQLite 세션 소스 — opencode/goose/crush.
//!
//! Python `connector/local_session_sources.py`의 스키마 계약을 옮긴다:
//!
//! - opencode: `<root>/opencode.db` — `session_v2`(우선)/`session`,
//!   `time_updated`는 epoch 밀리초.
//! - goose: `<root>/sessions/sessions.db` — `sessions`, `updated_at`은
//!   UTC 텍스트/RFC3339/epoch 혼용.
//! - crush: `<root>/projects.json` 레지스트리가 가리키는 프로젝트별
//!   `<data_dir>/crush.db` — `sessions`, `updated_at`은 epoch 초.
//!
//! 모든 DB는 **읽기 전용 + busy_timeout**으로 연다(WAL DB에 불필요한 쓰기
//! 금지). 파일 부재·스키마 불일치·잠금은 그 소스만 건너뛰고 0건을 낸다 —
//! 한 도구의 드리프트가 다른 소스 스캔을 죽이지 않는다.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::Result;
use rusqlite::types::Value as SqlValue;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

use super::{env_or_home, make_event, parse_iso_ts, take_recent, ScanCtx, SessionSource};
use crate::events::{base_status, clip, iso, run_status_for, Event, ENDED_SECONDS};

/// DB에서 가져오는 후보 행 상한 — 이후 recency 필터/max_sessions가 자른다.
const ROW_LIMIT: usize = 200;
const MAX_SESSIONS: usize = 50;
/// epoch 초/밀리초 판별 기준(Python `_MS_THRESHOLD`).
const MS_THRESHOLD: f64 = 10_000_000_000.0;
const BUSY_TIMEOUT: Duration = Duration::from_secs(2);
/// opencode part(메시지 본문) 조회 상한 — 원문은 payload에 넣지 않는다.
const PART_ROW_LIMIT: usize = 400;

type SqlRow = SqlValue;
type OpenCodeRow = (
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
);
type GooseRow = (
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
    SqlRow,
);
type CrushRow = (SqlRow, SqlRow, SqlRow, SqlRow, SqlRow, SqlRow);

/// 로컬 SQLite 소스. 각 원소는 도구 데이터 디렉터리다.
pub struct SqliteSource {
    roots: Vec<PathBuf>,
}

impl SqliteSource {
    pub fn new(roots: Vec<PathBuf>) -> Self {
        Self { roots }
    }

    /// Python `AGENTCENTER_LOCAL_OPENCODE_DIR/GOOSE_DIR/CRUSH_DIR`와 같은
    /// 환경 변수를 존중한다.
    pub fn from_env() -> Self {
        Self {
            roots: vec![
                env_or_home("AGENTCENTER_LOCAL_OPENCODE_DIR", ".local/share/opencode"),
                env_or_home("AGENTCENTER_LOCAL_GOOSE_DIR", ".local/share/goose"),
                env_or_home("AGENTCENTER_LOCAL_CRUSH_DIR", ".local/share/crush"),
            ],
        }
    }
}

impl Default for SqliteSource {
    fn default() -> Self {
        Self::from_env()
    }
}

impl SessionSource for SqliteSource {
    fn key(&self) -> &'static str {
        "sqlite"
    }

    fn discover(&self) -> Vec<PathBuf> {
        self.roots
            .iter()
            .filter(|root| root.is_dir())
            .cloned()
            .collect()
    }

    fn scan(&self, ctx: &ScanCtx) -> Result<Vec<Event>> {
        let mut events = Vec::new();
        for root in &self.roots {
            if !root.is_dir() {
                continue;
            }
            events.extend(scan_opencode(root, ctx.now));
            events.extend(scan_goose(root, ctx.now));
            events.extend(scan_crush(root, ctx.now));
        }
        Ok(events)
    }
}

struct DbSession {
    tool: &'static str,
    session_id: String,
    recency: f64,
    title: String,
    project: String,
    doing: String,
    model: String,
    status: Option<&'static str>,
    tokens_in: Option<i64>,
    tokens_out: Option<i64>,
}

fn emit_sessions(sessions: Vec<DbSession>, now: f64, events: &mut Vec<Event>) {
    let sessions = take_recent(sessions, MAX_SESSIONS, |session| session.recency);
    for session in sessions {
        let status = session
            .status
            .unwrap_or_else(|| base_status(session.recency, now));
        let run_status = run_status_for(status);
        let session_key = format!("{}:{}", session.tool, session.session_id);
        let mut payload = json!({
            "client_name": session.tool,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "status": run_status,
            "provider_family": session.tool,
            "surface": surface_of(session.tool),
            "evidence": evidence_of(session.tool),
        });
        for (key, value) in [
            ("title", &session.title),
            ("project", &session.project),
            ("doing", &session.doing),
            ("response_model", &session.model),
        ] {
            if !value.is_empty() {
                payload[key] = json!(value);
            }
        }
        events.push(make_event(
            "local-",
            &session_key,
            "session_started",
            run_status,
            &format!(
                "started|{run_status}|{}|{}",
                clip(&session.title, 60),
                clip(&session.model, 80)
            ),
            iso(session.recency),
            payload,
        ));

        let (Some(tin), Some(tout)) = (session.tokens_in, session.tokens_out) else {
            continue;
        };
        if tin == 0 && tout == 0 {
            continue;
        }
        let usage = json!({"input_tokens": tin, "output_tokens": tout});
        let payload = json!({
            "client_name": session.tool,
            "session_id": session.session_id,
            "run_id": session.session_id,
            "source_sequence": 0,
            "usage": usage,
        });
        events.push(make_event(
            "local-",
            &session_key,
            "usage_reported",
            "",
            &format!("u:{tin}:{tout}"),
            iso(session.recency),
            payload,
        ));
    }
}

fn surface_of(tool: &str) -> &'static str {
    match tool {
        "opencode" => "opencode",
        "goose" => "goose-cli",
        "crush" => "crush-cli",
        _ => "local",
    }
}

fn evidence_of(tool: &str) -> &'static str {
    match tool {
        "opencode" => "opencode",
        "goose" => "goose-cli",
        "crush" => "crush-cli",
        _ => "local",
    }
}

// ---------------------------------------------------------------------------
// opencode
// ---------------------------------------------------------------------------

fn scan_opencode(root: &Path, now: f64) -> Vec<Event> {
    let db_path = root.join("opencode.db");
    if !db_path.is_file() {
        return Vec::new();
    }
    let Some(conn) = open_ro(&db_path) else {
        return Vec::new();
    };
    let tables = table_names(&conn);
    let table = if tables.contains("session_v2") {
        "session_v2"
    } else if tables.contains("session") {
        "session"
    } else {
        return Vec::new();
    };
    let cols = columns(&conn, table);
    if !cols.contains("id") || !cols.contains("time_updated") {
        return Vec::new();
    }
    let sql = format!(
        "SELECT id, {}, {}, {}, time_updated, {}, {}, {}, {} FROM {table} \
         ORDER BY time_updated DESC LIMIT {ROW_LIMIT}",
        col_or(&cols, "title", "NULL"),
        col_or(&cols, "directory", "NULL"),
        col_or(&cols, "model", "NULL"),
        col_or(&cols, "tokens_input", "NULL"),
        col_or(&cols, "tokens_output", "NULL"),
        col_or(&cols, "time_busy", "NULL"),
        col_or(&cols, "time_idle", "NULL"),
    );
    let Ok(mut stmt) = conn.prepare(&sql) else {
        return Vec::new();
    };
    let rows: Vec<OpenCodeRow> = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, SqlValue>(0)?,
                row.get::<_, SqlValue>(1)?,
                row.get::<_, SqlValue>(2)?,
                row.get::<_, SqlValue>(3)?,
                row.get::<_, SqlValue>(4)?,
                row.get::<_, SqlValue>(5)?,
                row.get::<_, SqlValue>(6)?,
                row.get::<_, SqlValue>(7)?,
                row.get::<_, SqlValue>(8)?,
            ))
        })
        .and_then(|iter| iter.collect())
        .unwrap_or_default();
    drop(stmt);

    let mut sessions = Vec::new();
    let mut ids = Vec::new();
    for (sid, title, directory, model, updated, tin, tout, busy, idle) in rows {
        let session_id = value_text(&sid);
        if session_id.is_empty() {
            continue;
        }
        let recency = value_epoch(&updated);
        if recency <= 0.0 || now - recency > ENDED_SECONDS {
            continue;
        }
        let busy = value_epoch(&busy);
        let idle = value_epoch(&idle);
        let status = (busy > 0.0 && busy > idle).then_some("working");
        let project = basename(&value_text(&directory));
        ids.push(session_id.clone());
        sessions.push(DbSession {
            tool: "opencode",
            session_id,
            recency,
            title: clip(&value_text(&title), 60),
            project,
            doing: String::new(),
            model: parse_model(&value_text(&model)),
            status,
            tokens_in: usage_value(&tin),
            tokens_out: usage_value(&tout),
        });
    }
    if sessions.is_empty() {
        return Vec::new();
    }
    let texts = latest_part_texts(&conn, &ids);
    for session in &mut sessions {
        if let Some(text) = texts.get(&session.session_id) {
            session.doing = clip(text, 80);
        }
    }
    let mut events = Vec::new();
    emit_sessions(sessions, now, &mut events);
    events
}

/// part 테이블의 최신 text 파트(메시지 본문)를 세션별 1건만 꺼낸다.
/// 본문은 payload에 그대로 넣지 않고 `doing`으로 80자 clip 해 쓴다.
fn latest_part_texts(conn: &Connection, ids: &[String]) -> HashMap<String, String> {
    let mut out = HashMap::new();
    if ids.is_empty() {
        return out;
    }
    let tables = table_names(conn);
    if !tables.contains("part") {
        return out;
    }
    let cols = columns(conn, "part");
    if !cols.contains("session_id") || !cols.contains("data") {
        return out;
    }
    let order = col_or(&cols, "time_updated", "rowid");
    let placeholders = std::iter::repeat_n("?", ids.len())
        .collect::<Vec<_>>()
        .join(",");
    let sql = format!(
        "SELECT session_id, data FROM part WHERE session_id IN ({placeholders}) \
         ORDER BY {order} DESC LIMIT {PART_ROW_LIMIT}"
    );
    let Ok(mut stmt) = conn.prepare(&sql) else {
        return out;
    };
    let params = rusqlite::params_from_iter(ids.iter().map(String::as_str));
    let Ok(rows) = stmt.query_map(params, |row| {
        let session: SqlValue = row.get::<_, SqlValue>(0)?;
        let data: SqlValue = row.get::<_, SqlValue>(1)?;
        Ok((value_text(&session), value_text(&data)))
    }) else {
        return out;
    };
    for (session_id, data) in rows.flatten() {
        if session_id.is_empty() || out.contains_key(&session_id) {
            continue;
        }
        let Ok(value) = serde_json::from_str::<Value>(&data) else {
            continue;
        };
        if value.get("type").and_then(Value::as_str) != Some("text") {
            continue;
        }
        let Some(text) = value.get("text").and_then(Value::as_str) else {
            continue;
        };
        if !text.trim().is_empty() {
            out.insert(session_id, text.to_string());
        }
    }
    out
}

// ---------------------------------------------------------------------------
// goose
// ---------------------------------------------------------------------------

fn scan_goose(root: &Path, now: f64) -> Vec<Event> {
    let db_path = root.join("sessions").join("sessions.db");
    if !db_path.is_file() {
        return Vec::new();
    }
    let Some(conn) = open_ro(&db_path) else {
        return Vec::new();
    };
    let tables = table_names(&conn);
    if !tables.contains("sessions") {
        return Vec::new();
    }
    let cols = columns(&conn, "sessions");
    if !cols.contains("id") || !cols.contains("updated_at") {
        return Vec::new();
    }
    let name_expr = if cols.contains("name") && cols.contains("description") {
        "COALESCE(NULLIF(name, ''), NULLIF(description, ''), '')"
    } else if cols.contains("name") {
        "name"
    } else if cols.contains("description") {
        "description"
    } else {
        "''"
    };
    let sql = format!(
        "SELECT id, {name_expr}, {}, updated_at, {}, {}, {}, {}, {}, {} \
         FROM sessions ORDER BY updated_at DESC LIMIT {ROW_LIMIT}",
        col_or(&cols, "working_dir", "NULL"),
        col_or(&cols, "model_config_json", "NULL"),
        col_or(&cols, "parent_session_id", "NULL"),
        col_or(&cols, "session_type", "NULL"),
        col_or(&cols, "archived_at", "NULL"),
        col_or(&cols, "input_tokens", "NULL"),
        col_or(&cols, "output_tokens", "NULL"),
    );
    let Ok(mut stmt) = conn.prepare(&sql) else {
        return Vec::new();
    };
    let rows: Vec<GooseRow> = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, SqlValue>(0)?,
                row.get::<_, SqlValue>(1)?,
                row.get::<_, SqlValue>(2)?,
                row.get::<_, SqlValue>(3)?,
                row.get::<_, SqlValue>(4)?,
                row.get::<_, SqlValue>(5)?,
                row.get::<_, SqlValue>(6)?,
                row.get::<_, SqlValue>(7)?,
                row.get::<_, SqlValue>(8)?,
                row.get::<_, SqlValue>(9)?,
            ))
        })
        .and_then(|iter| iter.collect())
        .unwrap_or_default();
    drop(stmt);

    let mut sessions = Vec::new();
    for (sid, name, working_dir, updated, model, parent, session_type, archived, tin, tout) in rows
    {
        let session_id = value_text(&sid);
        if session_id.is_empty() || !value_text(&parent).is_empty() || value_epoch(&archived) > 0.0
        {
            continue;
        }
        if matches!(
            value_text(&session_type).to_ascii_lowercase().as_str(),
            "hidden" | "subagent"
        ) {
            continue;
        }
        let recency = value_epoch(&updated);
        if recency <= 0.0 || now - recency > ENDED_SECONDS {
            continue;
        }
        sessions.push(DbSession {
            tool: "goose",
            session_id,
            recency,
            title: clip(&value_text(&name), 60),
            project: basename(&value_text(&working_dir)),
            doing: String::new(),
            model: parse_model(&value_text(&model)),
            status: None,
            tokens_in: usage_value(&tin),
            tokens_out: usage_value(&tout),
        });
    }
    let mut events = Vec::new();
    emit_sessions(sessions, now, &mut events);
    events
}

// ---------------------------------------------------------------------------
// crush
// ---------------------------------------------------------------------------

fn scan_crush(root: &Path, now: f64) -> Vec<Event> {
    let mut events = Vec::new();
    for (project_root, db_path) in crush_dbs(root) {
        let Some(conn) = open_ro(&db_path) else {
            continue;
        };
        let tables = table_names(&conn);
        if !tables.contains("sessions") {
            continue;
        }
        let cols = columns(&conn, "sessions");
        if !cols.contains("id") || !cols.contains("updated_at") {
            continue;
        }
        let parent_filter = if cols.contains("parent_session_id") {
            "WHERE parent_session_id IS NULL"
        } else {
            ""
        };
        let sql = format!(
            "SELECT id, {}, updated_at, {}, {}, {} \
             FROM sessions {parent_filter} ORDER BY updated_at DESC LIMIT {ROW_LIMIT}",
            col_or(&cols, "title", "''"),
            col_or(&cols, "parent_session_id", "NULL"),
            col_or(&cols, "prompt_tokens", "NULL"),
            col_or(&cols, "completion_tokens", "NULL"),
        );
        let Ok(mut stmt) = conn.prepare(&sql) else {
            continue;
        };
        let rows: Vec<CrushRow> = stmt
            .query_map([], |row| {
                Ok((
                    row.get::<_, SqlValue>(0)?,
                    row.get::<_, SqlValue>(1)?,
                    row.get::<_, SqlValue>(2)?,
                    row.get::<_, SqlValue>(3)?,
                    row.get::<_, SqlValue>(4)?,
                    row.get::<_, SqlValue>(5)?,
                ))
            })
            .and_then(|iter| iter.collect())
            .unwrap_or_default();
        drop(stmt);

        let mut sessions = Vec::new();
        for (sid, title, updated, _parent, tin, tout) in rows {
            let session_id = value_text(&sid);
            if session_id.is_empty() {
                continue;
            }
            let recency = value_epoch(&updated);
            if recency <= 0.0 || now - recency > ENDED_SECONDS {
                continue;
            }
            sessions.push(DbSession {
                tool: "crush",
                session_id,
                recency,
                title: clip(&value_text(&title), 60),
                project: basename(&project_root.to_string_lossy()),
                doing: String::new(),
                model: String::new(),
                status: None,
                tokens_in: usage_value(&tin),
                tokens_out: usage_value(&tout),
            });
        }
        emit_sessions(sessions, now, &mut events);
    }
    events
}

/// `projects.json` → [(프로젝트 루트, crush.db)]. 잘못된 항목은 건너뛴다.
fn crush_dbs(root: &Path) -> Vec<(PathBuf, PathBuf)> {
    let Ok(text) = std::fs::read_to_string(root.join("projects.json")) else {
        return Vec::new();
    };
    let Ok(value) = serde_json::from_str::<Value>(&text) else {
        return Vec::new();
    };
    let Some(entries) = value.as_array() else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in entries {
        let Some(raw_path) = entry.get("path").and_then(Value::as_str) else {
            continue;
        };
        let raw_path = raw_path.trim();
        if raw_path.is_empty() || raw_path.contains('\0') {
            continue;
        }
        let project = expand_home(raw_path);
        let data_dir = entry
            .get("data_dir")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty() && !value.contains('\0'))
            .map(expand_home)
            .unwrap_or_else(|| PathBuf::from(".crush"));
        let db_dir = if data_dir.is_absolute() {
            data_dir
        } else {
            project.join(data_dir)
        };
        let db_path = db_dir.join("crush.db");
        if db_path.is_file() {
            out.push((project, db_path));
        }
    }
    out
}

fn expand_home(raw: &str) -> PathBuf {
    if let Some(rest) = raw.strip_prefix("~/") {
        if let Ok(home) = super::home_dir() {
            return home.join(rest);
        }
    }
    PathBuf::from(raw)
}

// ---------------------------------------------------------------------------
// 공통 SQLite/값 헬퍼
// ---------------------------------------------------------------------------

/// 읽기 전용 + busy_timeout. WAL DB도 쓰기 없이 연다(실패는 None).
fn open_ro(path: &Path) -> Option<Connection> {
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    conn.busy_timeout(BUSY_TIMEOUT).ok()?;
    Some(conn)
}

fn table_names(conn: &Connection) -> HashSet<String> {
    let mut out = HashSet::new();
    let Ok(mut stmt) = conn.prepare("SELECT name FROM sqlite_master WHERE type='table'") else {
        return out;
    };
    let Ok(rows) = stmt.query_map([], |row| row.get::<_, String>(0)) else {
        return out;
    };
    for name in rows.flatten() {
        out.insert(name);
    }
    out
}

fn columns(conn: &Connection, table: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    let Ok(mut stmt) = conn.prepare(&format!("PRAGMA table_info({table})")) else {
        return out;
    };
    let Ok(rows) = stmt.query_map([], |row| row.get::<_, String>(1)) else {
        return out;
    };
    for name in rows.flatten() {
        out.insert(name);
    }
    out
}

/// 존재하는 컬럼만 SELECT에 넣는다 — 스키마 드리프트 방어.
fn col_or(cols: &HashSet<String>, name: &str, fallback: &str) -> String {
    if cols.contains(name) {
        name.to_string()
    } else {
        fallback.to_string()
    }
}

fn value_text(value: &SqlValue) -> String {
    match value {
        SqlValue::Null => String::new(),
        SqlValue::Integer(v) => v.to_string(),
        SqlValue::Real(v) => v.to_string(),
        SqlValue::Text(text) => text.trim().to_string(),
        SqlValue::Blob(_) => String::new(),
    }
}

fn value_i64(value: &SqlValue) -> Option<i64> {
    match value {
        SqlValue::Integer(v) => Some(*v),
        SqlValue::Real(v) if v.fract() == 0.0 && *v >= 0.0 => Some(*v as i64),
        SqlValue::Text(text) => text.trim().parse().ok(),
        _ => None,
    }
}

fn usage_value(value: &SqlValue) -> Option<i64> {
    value_i64(value).filter(|v| *v >= 0)
}

fn value_epoch(value: &SqlValue) -> f64 {
    match value {
        SqlValue::Integer(v) => normalize_epoch(*v as f64),
        SqlValue::Real(v) => normalize_epoch(*v),
        SqlValue::Text(text) => text_epoch(text),
        _ => 0.0,
    }
}

fn normalize_epoch(value: f64) -> f64 {
    if value > MS_THRESHOLD {
        value / 1000.0
    } else {
        value
    }
}

/// sqlite 시각 텍스트 → epoch 초. 숫자 문자열·ISO8601(UTC 가정) 순으로 해석한다.
fn text_epoch(raw: &str) -> f64 {
    let text = raw.trim();
    if text.is_empty() {
        return 0.0;
    }
    if let Ok(value) = text.parse::<f64>() {
        return normalize_epoch(value);
    }
    if let Some(ts) = parse_iso_ts(text) {
        return ts;
    }
    let iso_form = text.replace(' ', "T");
    // RFC3339 오프셋(+09:00)은 UTC 기준으로 환산한다.
    if let Some((body, offset)) = split_offset(&iso_form) {
        if let Some(ts) = parse_iso_ts(&format!("{body}Z")) {
            return ts - offset;
        }
    }
    // sqlite `datetime('now')` — naive 문자열은 UTC다.
    parse_iso_ts(&format!("{iso_form}Z")).unwrap_or(0.0)
}

/// `2026-12-09T10:00:00+09:00` → (`2026-12-09T10:00:00`, 32400).
/// 날짜 부분의 `-`는 오프셋이 아니므로 시간 구분자 뒤에서만 찾는다.
fn split_offset(text: &str) -> Option<(&str, f64)> {
    let time_start = text.find(['T', ' '])?;
    let tail = &text[time_start..];
    let rel = tail.find(['+', '-'])?;
    let index = time_start + rel;
    let (body, offset) = text.split_at(index);
    let sign = if offset.starts_with('-') { -1.0 } else { 1.0 };
    let mut parts = offset[1..].split(':');
    let hours: f64 = parts.next()?.parse().ok()?;
    let minutes: f64 = parts.next().unwrap_or("0").parse().ok()?;
    Some((body, sign * (hours * 3600.0 + minutes * 60.0)))
}

fn basename(value: &str) -> String {
    Path::new(value)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default()
        .to_string()
}

/// opencode/goose의 model 컬럼(JSON 문자열 또는 평문) → 모델 id.
fn parse_model(raw: &str) -> String {
    let text = raw.trim();
    if text.is_empty() {
        return String::new();
    }
    if text.starts_with('{') {
        let Ok(value) = serde_json::from_str::<Value>(text) else {
            return String::new();
        };
        for key in ["id", "model_name", "model", "name"] {
            if let Some(model) = value.get(key).and_then(Value::as_str) {
                let model = model.trim();
                if !model.is_empty() {
                    return clip(model, 80);
                }
            }
        }
        return String::new();
    }
    clip(text, 80)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn epoch_handles_seconds_and_millis() {
        assert_eq!(normalize_epoch(1_700_000_000.0), 1_700_000_000.0);
        assert_eq!(normalize_epoch(1_700_000_000_000.0), 1_700_000_000.0);
        assert_eq!(text_epoch("2026-12-09 10:00:00"), 1_796_810_400.0);
    }

    #[test]
    fn text_epoch_handles_offset() {
        assert_eq!(
            text_epoch("2026-12-09T10:00:00+09:00"),
            1_796_810_400.0 - 9.0 * 3600.0
        );
    }

    #[test]
    fn model_json_prefers_id() {
        assert_eq!(parse_model(r#"{"id":"glm-5","providerID":"x"}"#), "glm-5");
        assert_eq!(parse_model(r#"{"provider":"x"}"#), "");
        assert_eq!(parse_model("plain-model"), "plain-model");
    }
}
