//! opencode local session source (session_v2 SQLite schema).
//!
//! 읽기 전용 DB 접근. 진행 상태는 `session_v2.time_updated`(600s 윈도우)와
//! `time_busy`/`time_idle` 비교에서 파생한다. 최근 텍스트/도구 파트에서
//! doing/step을 추출한다 (Python `scan_opencode` 포팅).

use std::path::Path;

use chrono::{TimeZone, Utc};
use rusqlite::types::Value as SqlValue;
use rusqlite::Connection;
use serde_json::Value;

use crate::claude::{Snapshot, ToolStep};
use crate::localdb::{self, clip};

pub const OPENCODE_PREFIX: &str = "opencode-";
pub const OPENCODE_CLIENT: &str = "opencode";
/// Python `_alive`(ENDED_SECONDS=600s)와 동일 — time_updated 기준.
/// Python IDLE_SECONDS=45s — busy>idle이면 recency와 무관하게 working.
const RUNNING_WINDOW_MS: i64 = 45_000;
const DB_ROW_LIMIT: i64 = 200;

fn open(db: &Path) -> Result<Connection, String> {
    if !db.is_file() {
        return Err(format!("opencode db not found: {}", db.display()));
    }
    localdb::open_ro(db)
}

fn table_exists(conn: &Connection, table: &str) -> bool {
    localdb::table_exists(conn, table)
}

fn sql_text(value: &SqlValue) -> String {
    match value {
        SqlValue::Text(s) => s.clone(),
        SqlValue::Integer(i) => i.to_string(),
        SqlValue::Real(f) => f.to_string(),
        _ => String::new(),
    }
}

fn last_text(conn: &Connection, table: &str, session_id: &str) -> Option<String> {
    let sql = format!(
        "select data from {table} where session_id=? and type='text' \
         order by cast(time_created as integer) desc limit 1"
    );
    let raw: String = conn.query_row(&sql, [session_id], |row| row.get(0)).ok()?;
    let value: Value = serde_json::from_str(&raw).ok()?;
    let text = value.get("text")?.as_str()?;
    let first = text.lines().find(|line| !line.trim().is_empty())?.trim();
    Some(clip(first, 80))
}

fn model_and_provider(raw: &str) -> (Option<String>, Option<String>) {
    let Ok(value) = serde_json::from_str::<Value>(raw) else {
        return (None, None);
    };
    let model = value.get("id").and_then(Value::as_str).map(str::to_string);
    let provider = value
        .get("providerID")
        .and_then(Value::as_str)
        .map(str::to_string);
    (model, provider)
}

fn tool_steps(conn: &Connection, table: &str, session_id: &str) -> Vec<ToolStep> {
    let sql = format!(
        "select call_id,data,cast(time_created as text),cast(time_updated as text) from {table} \
         where session_id=? and type='tool' order by cast(time_updated as integer) desc limit 50"
    );
    let mut stmt = match conn.prepare(&sql) {
        Ok(stmt) => stmt,
        Err(_) => return Vec::new(),
    };
    let rows = stmt.query_map([session_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, String>(2)?,
            row.get::<_, String>(3)?,
        ))
    });
    let Ok(rows) = rows else { return Vec::new() };
    let mut steps = Vec::new();
    for (call_id, data, created, updated) in rows.flatten() {
        let Ok(value) = serde_json::from_str::<Value>(&data) else {
            continue;
        };
        let state = value.get("state").cloned().unwrap_or(Value::Null);
        let Some(status) = state.get("status").and_then(Value::as_str) else {
            continue;
        };
        let status = match status {
            "completed" => "completed",
            "error" | "failed" => "failed",
            _ => continue, // running 등은 아직 결과가 아니다.
        };
        let name = value.get("name").and_then(Value::as_str).unwrap_or("tool");
        let error = state
            .get("error")
            .and_then(Value::as_str)
            .map(|e| clip(e, 300));
        let started = localdb::epoch_seconds(&SqlValue::Text(created));
        let ended = localdb::epoch_seconds(&SqlValue::Text(updated));
        let (started_at, ended_at) = if started > 0.0 && ended > 0.0 {
            let to_iso = |secs: f64| {
                let s = secs.trunc() as i64;
                let n = (secs.fract() * 1e9) as u32;
                Utc.timestamp_opt(s, n).single().map(|t| t.to_rfc3339())
            };
            (to_iso(started), to_iso(ended))
        } else {
            (None, None)
        };
        let duration = started_at
            .as_deref()
            .zip(ended_at.as_deref())
            .and_then(|(a, b)| {
                chrono::DateTime::parse_from_rfc3339(a)
                    .ok()
                    .zip(chrono::DateTime::parse_from_rfc3339(b).ok())
            })
            .map(|(a, b)| (b - a).num_milliseconds())
            .filter(|ms| *ms >= 0);
        steps.push(ToolStep {
            step_key: call_id,
            name: clip(name, 200),
            status: status.into(),
            started_at,
            ended_at,
            duration_ms: duration,
            attempt: 0,
            error,
        });
    }
    steps
}

pub fn scan_opencode_db(db: &Path, now_ms: i64) -> Result<Vec<Snapshot>, String> {
    let conn = open(db)?;
    let (sessions, parts) = if table_exists(&conn, "session_v2") {
        ("session_v2", "session_part")
    } else if table_exists(&conn, "session") {
        ("session", "part")
    } else {
        return Ok(Vec::new());
    };
    // Python `scan_opencode`와 동일: 컬럼 존재 확인 후 NULL 폴백,
    // 최신 200행을 가져와 recency로 생존 여부를 판정한다.
    let cols = localdb::column_set(&conn, sessions);
    if !cols.contains("id") || !cols.contains("time_updated") {
        return Ok(Vec::new());
    }
    let col = |name: &str| {
        if cols.contains(name) {
            name.to_string()
        } else {
            "NULL".to_string()
        }
    };
    let sql = format!(
        "select id, {}, {}, {}, {}, time_updated, {}, {}, {}, {} from {sessions} \
         order by cast(time_updated as integer) desc limit {DB_ROW_LIMIT}",
        col("title"),
        col("directory"),
        col("agent"),
        col("model"),
        col("tokens_input"),
        col("tokens_output"),
        col("time_busy"),
        col("time_idle"),
    );
    let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
    let rows = stmt
        .query_map([], |row| {
            (0..10)
                .map(|i| row.get::<_, SqlValue>(i))
                .collect::<Result<Vec<_>, _>>()
        })
        .map_err(|e| e.to_string())?;

    let now_secs = now_ms as f64 / 1000.0;
    let mut out = Vec::new();
    for row in rows.flatten() {
        let id = sql_text(&row[0]);
        if id.is_empty() {
            continue;
        }
        let recency = localdb::epoch_seconds(&row[5]);
        if recency <= 0.0 || now_secs - recency > localdb::ENDED_SECONDS {
            continue;
        }
        let title = clip(&sql_text(&row[1]), 60);
        let directory = sql_text(&row[2]);
        let agent = sql_text(&row[3]);
        let model_raw = sql_text(&row[4]);
        let (model_id, provider_id) = model_and_provider(&model_raw);
        // time_busy > time_idle이면 마지막 전이가 busy 시작 — 아직 작업 중.
        let busy = localdb::epoch_seconds(&row[8]);
        let idle = localdb::epoch_seconds(&row[9]);
        let updated_ms = recency * 1000.0;
        let secs = recency.trunc() as i64;
        let nanos = (recency.fract() * 1e9) as u32;
        let mut snapshot = Snapshot {
            session_key: id.clone(),
            title,
            project: Path::new(&directory)
                .file_name()
                .and_then(|n| n.to_str())
                .filter(|n| !n.is_empty())
                .unwrap_or(&directory)
                .to_string(),
            doing: last_text(&conn, parts, &id).unwrap_or_default(),
            model: model_id.clone().unwrap_or_default(),
            provider: provider_id,
            status: if (busy > 0.0 && busy > idle)
                || now_ms - updated_ms as i64 <= RUNNING_WINDOW_MS
            {
                ac_core::RunStatus::Running
            } else {
                ac_core::RunStatus::Idle
            },
            tokens_in: localdb::sql_tokens(row[6].clone()),
            tokens_out: localdb::sql_tokens(row[7].clone()),
            event_at: Utc.timestamp_opt(secs, nanos).single(),
            steps: tool_steps(&conn, parts, &id),
            // 작업 목록 — todo 테이블 직접 조회(research R10). 같은 커넥션의
            // 읽기 전용 쿼리라 세션당 인덱스 조회 1회 추가뿐이다.
            tasks: crate::tasks::opencode::scan_session_todos(&conn, &id),
            ..Default::default()
        };
        if snapshot.model.is_empty() {
            snapshot.model = agent;
        }
        out.push(snapshot);
    }
    localdb::trim_by_recency(&mut out);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    fn fixture() -> (tempfile::TempDir, i64) {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table session_v2(id text, parent_id text, title text, directory text, agent text, \
             model text, tokens_input text, tokens_output text, time_updated text);\
             create table session_part(message_id text, session_id text, ordinal int, type text, \
             call_id text, time_created text, time_updated text, data text);\
             create table todo(session_id text not null, content text not null, status text not null, \
             priority text not null, position integer not null, time_created integer not null, \
             time_updated integer not null, primary key(session_id, position));",
        )
        .unwrap();
        let now = 1_700_000_000_000i64;
        conn.execute(
            "insert into session_v2 values('ses_1',null,'demo','/tmp/proj','build', \
             '{\"id\":\"m1\",\"providerID\":\"p1\"}','10','2',?)",
            [now.to_string()],
        )
        .unwrap();
        conn.execute(
            "insert into session_part values('msg_1','ses_1',0,'text',null,?,?,?)",
            [
                (now - 1000).to_string(),
                now.to_string(),
                r#"{"type":"text","text":"working on it"}"#.to_string(),
            ],
        )
        .unwrap();
        conn.execute(
            "insert into session_part values('msg_2','ses_1',1,'tool','call_1',?,?,?)",
            [
                (now - 2000).to_string(),
                now.to_string(),
                r#"{"type":"tool","name":"shell","state":{"status":"completed"}}"#.to_string(),
            ],
        )
        .unwrap();
        (dir, now)
    }

    #[test]
    fn scans_active_session_progress_and_steps() {
        let (dir, now) = fixture();
        let snaps = scan_opencode_db(&dir.path().join("opencode.db"), now).unwrap();
        assert_eq!(snaps.len(), 1);
        let snap = &snaps[0];
        assert_eq!(snap.session_key, "ses_1");
        assert_eq!(snap.title, "demo");
        assert_eq!(snap.status, ac_core::RunStatus::Running);
        assert_eq!(snap.tokens_in, Some(10));
        assert_eq!(snap.steps.len(), 1);
        assert_eq!(snap.steps[0].status, "completed");
        assert!(snap.doing.contains("working"));
    }

    #[test]
    fn missing_db_is_an_error_not_empty() {
        assert!(scan_opencode_db(Path::new("/nope/opencode.db"), 0).is_err());
    }

    /// T024 연결 검증 — 스캔이 Snapshot.tasks를 채운다(todo row가 있는 세션).
    #[test]
    fn scan_populates_tasks_from_todo_table() {
        let (dir, now) = fixture();
        let db = dir.path().join("opencode.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "insert into todo values('ses_1','implement feature','in_progress','high',0,?,?)",
            [now, now],
        )
        .unwrap();
        conn.execute(
            "insert into todo values('ses_1','write tests','pending','high',1,?,?)",
            [now, now],
        )
        .unwrap();
        drop(conn);
        let snaps = scan_opencode_db(&db, now).unwrap();
        match &snaps[0].tasks {
            crate::tasks::ExtractedTasks::Snapshot { phases, .. } => {
                assert_eq!(phases.len(), 1);
                assert_eq!(phases[0].tasks.len(), 2);
                assert_eq!(phases[0].tasks[0].content, "implement feature");
                assert_eq!(phases[0].tasks[0].status, "in_progress");
                assert_eq!(phases[0].tasks[1].content, "write tests");
            }
            crate::tasks::ExtractedTasks::NoData => panic!("expected task snapshot"),
        }
    }

    /// todo row가 없는 세션은 NoData — 미발행 계약(없음을 주장하지 않음).
    #[test]
    fn scan_without_todo_rows_leaves_tasks_nodata() {
        let (dir, now) = fixture();
        let snaps = scan_opencode_db(&dir.path().join("opencode.db"), now).unwrap();
        assert_eq!(snaps[0].tasks, crate::tasks::ExtractedTasks::NoData);
    }

    #[test]
    fn redacts_secrets_in_title_and_doing() {
        let (dir, now) = fixture();
        let db = dir.path().join("opencode.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "update session_v2 set title='use api_key=sk-abcdefghijklmnopqrstuvwx' where id='ses_1'",
            [],
        )
        .unwrap();
        conn.execute(
            "update session_part set data=? where session_id='ses_1' and type='text'",
            [r#"{"type":"text","text":"password=hunter2 do it"}"#],
        )
        .unwrap();
        let snaps = scan_opencode_db(&db, now).unwrap();
        assert!(!snaps[0].title.contains("sk-"));
        assert!(snaps[0].title.contains("[REDACTED]"));
        assert!(!snaps[0].doing.contains("hunter2"));
    }

    #[test]
    fn old_schema_without_optional_columns_still_scans() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("opencode.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table session(id text, time_updated text);\
             insert into session values('old_1','1700000000000');",
        )
        .unwrap();
        // session_v2가 없으므로 legacy session 폴백 — title/model 등 없으면 NULL.
        let snaps = scan_opencode_db(&db, 1_700_000_000_000).unwrap();
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "old_1");
        assert!(snaps[0].title.is_empty());
    }

    #[test]
    fn stale_session_beyond_alive_window_is_dropped() {
        let (dir, now) = fixture();
        let db = dir.path().join("opencode.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "update session_v2 set time_updated=? where id='ses_1'",
            [(now - 700_000).to_string()],
        )
        .unwrap();
        let snaps = scan_opencode_db(&db, now).unwrap();
        assert!(snaps.is_empty());
    }
}
