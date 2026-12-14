//! sessions.db 읽기 전용 접근 — 세션 행과 서브에이전트 head 조회.

use std::path::Path;

use rusqlite::{types::Value as SqlValue, Connection, OpenFlags};

use super::MAX_SESSIONS;

pub(super) struct SessionRow {
    pub(super) id: Option<String>,
    pub(super) title: Option<String>,
    pub(super) working_directory: Option<String>,
    pub(super) last_activity_at: f64,
    pub(super) model: Option<String>,
}

/// DB 파일을 읽기 전용으로 연다. 파일이 없거나 열 수 없으면 `None`.
pub(super) fn open_readonly(path: &Path) -> Option<Connection> {
    if !path.is_file() {
        return None;
    }
    Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()
}

/// 최근 활동 순 상위 `MAX_SESSIONS`개 세션 행. 테이블이 없으면 빈 벡터.
pub(super) fn read_sessions(conn: &Connection) -> Vec<SessionRow> {
    let mut out = Vec::new();
    if !table_exists(conn, "sessions") {
        return out;
    }
    let cols = columns(conn, "sessions");
    let has_model = cols.iter().any(|c| c == "model");
    let model_col = if has_model { "model" } else { "NULL" };
    let sql = format!(
        "SELECT id, title, working_directory, last_activity_at, {model_col} \
         FROM sessions WHERE hidden = 0 \
         ORDER BY last_activity_at DESC LIMIT {MAX_SESSIONS}"
    );
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(rows) = stmt.query_map([], |row| {
            Ok(SessionRow {
                id: row.get::<_, Option<String>>(0)?,
                title: row.get::<_, Option<String>>(1)?,
                working_directory: row.get::<_, Option<String>>(2)?,
                last_activity_at: sql_f64(row.get::<_, SqlValue>(3)?),
                model: row.get::<_, Option<String>>(4)?,
            })
        }) {
            out.extend(rows.flatten());
        }
    }
    out
}

/// `subagent_heads`의 (session_id, agent_id, updated_at). 테이블이 없으면 빈 벡터.
pub(super) fn read_subagent_heads(
    conn: &Connection,
    now: f64,
    max_age: f64,
) -> Vec<(Option<String>, Option<String>, f64)> {
    let mut out = Vec::new();
    if !table_exists(conn, "subagent_heads") {
        return out;
    }
    if let Ok(mut stmt) =
        conn.prepare("SELECT session_id, agent_id, updated_at FROM subagent_heads")
    {
        if let Ok(rows) = stmt.query_map([], |row| {
            Ok((
                row.get::<_, Option<String>>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, SqlValue>(2)?,
            ))
        }) {
            for row in rows.flatten() {
                let updated = sql_f64(row.2);
                // 오래된 행은 읽는 단계에서 버린다 — 이력이 긴 DB에서 스캔마다
                // 전체 subagent_heads를 메모리에 쌓지 않게 한다.
                if updated <= 0.0 || (now - updated) > max_age {
                    continue;
                }
                out.push((row.0, row.1, updated));
            }
        }
    }
    out
}

fn sql_f64(value: SqlValue) -> f64 {
    match value {
        SqlValue::Real(f) => f,
        SqlValue::Integer(i) => i as f64,
        SqlValue::Text(s) => s.parse::<f64>().unwrap_or(0.0),
        _ => 0.0,
    }
}

pub(super) fn table_exists(conn: &Connection, table: &str) -> bool {
    conn.query_row(
        "select count(*) from sqlite_master where type='table' and name=?",
        [table],
        |row| row.get::<_, i64>(0),
    )
    .map(|n| n > 0)
    .unwrap_or(false)
}

fn columns(conn: &Connection, table: &str) -> Vec<String> {
    let mut stmt = match conn.prepare(&format!("PRAGMA table_info({table})")) {
        Ok(s) => s,
        Err(_) => return Vec::new(),
    };
    stmt.query_map([], |row| row.get::<_, String>(1))
        .map(|rows| rows.flatten().collect())
        .unwrap_or_default()
}
