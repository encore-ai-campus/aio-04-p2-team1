//! goose 세션 소스 — `<root>/sessions/sessions.db` SQLite 스캔.
//!
//! Python `connector/local_session_sources.py::scan_goose` 포팅.
//! root = goose 데이터 디렉터리(`~/.local/share/goose`).

use std::path::Path;

use rusqlite::types::Value as SqlValue;

use crate::claude::Snapshot;
use crate::localdb;

pub const GOOSE_PREFIX: &str = "goose-";
pub const GOOSE_CLIENT: &str = "goose";
pub const GOOSE_PROVIDER: &str = "goose";

/// 스키마 드리프트 방어 — optional 컬럼은 존재할 때만 SELECT에 넣는다.
fn col<'a>(cols: &std::collections::HashSet<String>, name: &str, sql: &'a str) -> &'a str {
    if cols.contains(name) {
        sql
    } else {
        "NULL"
    }
}

/// root = goose 데이터 디렉터리. DB가 없거나 스키마가 다르면 빈 vec.
pub fn scan_goose(root: &Path, now: f64) -> Vec<Snapshot> {
    let db_path = root.join("sessions").join("sessions.db");
    if !db_path.is_file() {
        return Vec::new();
    }
    let Ok(conn) = localdb::open_ro(&db_path) else {
        return Vec::new();
    };
    if !localdb::table_exists(&conn, "sessions") {
        return Vec::new();
    }
    let cols = localdb::column_set(&conn, "sessions");
    if !cols.contains("id") || !cols.contains("updated_at") {
        return Vec::new();
    }
    // name/description 우선순위 — Python과 동일 (둘 다 → COALESCE, 없으면 '').
    let name_col: &str = if cols.contains("name") && cols.contains("description") {
        "COALESCE(NULLIF(name, ''), NULLIF(description, ''), '')"
    } else if cols.contains("name") {
        "name"
    } else if cols.contains("description") {
        "description"
    } else {
        "''"
    };
    let sql = format!(
        "SELECT id, {name_col}, {}, updated_at, {}, {}, {}, {}, {}, {} \
         FROM sessions ORDER BY updated_at DESC LIMIT {}",
        col(&cols, "working_dir", "working_dir"),
        col(&cols, "model_config_json", "model_config_json"),
        col(&cols, "parent_session_id", "parent_session_id"),
        col(&cols, "session_type", "session_type"),
        col(&cols, "archived_at", "archived_at"),
        col(&cols, "input_tokens", "input_tokens"),
        col(&cols, "output_tokens", "output_tokens"),
        localdb::ROW_LIMIT,
    );
    let mut stmt = match conn.prepare(&sql) {
        Ok(s) => s,
        Err(_) => return Vec::new(),
    };
    let rows = stmt.query_map([], |row| {
        Ok((
            row.get::<_, Option<String>>(0)?,
            row.get::<_, Option<String>>(1)?,
            row.get::<_, Option<String>>(2)?,
            row.get::<_, SqlValue>(3)?,
            row.get::<_, Option<String>>(4)?,
            row.get::<_, Option<String>>(5)?,
            row.get::<_, Option<String>>(6)?,
            row.get::<_, SqlValue>(7)?,
            row.get::<_, SqlValue>(8)?,
            row.get::<_, SqlValue>(9)?,
        ))
    });
    let Ok(rows) = rows else { return Vec::new() };

    let mut states = Vec::new();
    for row in rows.flatten() {
        let (sid, name, working_dir, updated, model_json, parent, stype, archived, tin, tout) = row;
        let Some(sid) = sid.filter(|s| !s.is_empty()) else {
            continue;
        };
        // 서브에이전트 세션·아카이브 제외 (Python truthiness).
        if parent.as_deref().is_some_and(|p| !p.is_empty()) || localdb::sql_truthy(&archived) {
            continue;
        }
        if stype
            .as_deref()
            .is_some_and(|t| matches!(t.to_lowercase().as_str(), "hidden" | "subagent"))
        {
            continue;
        }
        let recency = localdb::epoch_seconds(&updated);
        let project = working_dir
            .as_deref()
            .filter(|w| !w.is_empty())
            .and_then(|w| Path::new(w).file_name())
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string();
        let model = model_json
            .as_deref()
            .map(localdb::model_from_json)
            .unwrap_or_default();
        if let Some(snap) = localdb::alive_snapshot(
            &sid,
            recency,
            now,
            name.as_deref().unwrap_or(""),
            &project,
            "",
            &model,
            GOOSE_PROVIDER,
            localdb::sql_tokens(tin),
            localdb::sql_tokens(tout),
            &db_path,
        ) {
            states.push(snap);
        }
    }
    localdb::trim_by_recency(&mut states);
    states
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn now() -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64()
    }

    fn fixture() -> (tempfile::TempDir, Connection) {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("sessions").join("sessions.db");
        std::fs::create_dir_all(db.parent().unwrap()).unwrap();
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table sessions(id text, name text, description text, working_dir text, \
             updated_at text, model_config_json text, parent_session_id text, \
             session_type text, archived_at text, input_tokens integer, output_tokens integer);",
        )
        .unwrap();
        (dir, conn)
    }

    #[test]
    fn epoch_seconds_handles_epoch_ms_and_text() {
        assert_eq!(
            localdb::epoch_seconds(&SqlValue::Integer(1_700_000_000)),
            1_700_000_000.0
        );
        // 1e10 초과는 밀리초로 환산.
        assert_eq!(
            localdb::epoch_seconds(&SqlValue::Integer(1_700_000_000_000)),
            1_700_000_000.0
        );
        // "YYYY-MM-DD HH:MM:SS" UTC 텍스트.
        let v = localdb::epoch_seconds(&SqlValue::Text("2026-12-05 12:00:00".into()));
        assert!(v > 1_700_000_000.0 && v < 1_800_000_000.0);
        // 해석 불가 → 0.
        assert_eq!(localdb::epoch_seconds(&SqlValue::Text("bogus".into())), 0.0);
        assert_eq!(localdb::epoch_seconds(&SqlValue::Null), 0.0);
    }

    #[test]
    fn model_from_json_extracts_id_and_plain_text() {
        assert_eq!(
            localdb::model_from_json(r#"{"id":"goose-1","provider":"x"}"#),
            "goose-1"
        );
        assert_eq!(localdb::model_from_json(r#"{"model_name":"m2"}"#), "m2");
        assert_eq!(localdb::model_from_json("plain-model"), "plain-model");
        assert_eq!(localdb::model_from_json("{bad json"), "");
        assert_eq!(localdb::model_from_json(""), "");
    }

    #[test]
    fn scans_live_session_and_skips_subagent_archived() {
        let (dir, conn) = fixture();
        let t = now();
        conn.execute(
            "insert into sessions values('g1','Goose Task','', '/tmp/goose-proj',?,?,?,'',NULL,10,5)",
            [
                rusqlite::types::Value::Text(
                    chrono::DateTime::from_timestamp(t as i64, 0)
                        .unwrap()
                        .format("%Y-%m-%d %H:%M:%S")
                        .to_string(),
                ),
                SqlValue::Text(r#"{"id":"gm-1"}"#.into()),
                SqlValue::Null,
            ],
        )
        .unwrap();
        conn.execute(
            "insert into sessions (id,name,working_dir,updated_at,parent_session_id) \
             values('g2','sub','/tmp',?,'parent-1')",
            [SqlValue::Real(t)],
        )
        .unwrap();
        conn.execute(
            "insert into sessions (id,name,working_dir,updated_at,session_type) \
             values('g3','hidden','/tmp',?,'hidden')",
            [SqlValue::Real(t)],
        )
        .unwrap();
        conn.execute(
            "insert into sessions (id,name,working_dir,updated_at,archived_at) \
             values('g4','archived','/tmp',?,'2026-01-01')",
            [SqlValue::Real(t)],
        )
        .unwrap();
        drop(conn);

        let snaps = scan_goose(dir.path(), now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "g1");
        assert_eq!(s.title, "Goose Task");
        assert_eq!(s.project, "goose-proj");
        assert_eq!(s.model, "gm-1");
        assert_eq!(s.tokens_in, Some(10));
        assert_eq!(s.tokens_out, Some(5));
        assert_eq!(s.provider.as_deref(), Some("goose"));
        assert_eq!(s.status, ac_core::RunStatus::Running);
    }

    #[test]
    fn missing_db_and_bad_schema_return_empty() {
        let dir = tempfile::tempdir().unwrap();
        assert!(scan_goose(dir.path(), now()).is_empty());
        // DB는 있지만 sessions 테이블 없음.
        let db = dir.path().join("sessions/sessions.db");
        std::fs::create_dir_all(db.parent().unwrap()).unwrap();
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch("create table other(x text);").unwrap();
        drop(conn);
        assert!(scan_goose(dir.path(), now()).is_empty());
    }

    #[test]
    fn stale_session_is_not_alive() {
        let (dir, conn) = fixture();
        conn.execute(
            "insert into sessions values('old','t','', '/tmp',?,?,?,'',NULL,NULL,NULL)",
            [
                SqlValue::Real(now() - 3600.0),
                SqlValue::Null,
                SqlValue::Null,
            ],
        )
        .unwrap();
        drop(conn);
        assert!(scan_goose(dir.path(), now()).is_empty());
    }

    #[test]
    fn name_falls_back_to_description() {
        let (dir, conn) = fixture();
        conn.execute(
            "insert into sessions values('g1',NULL,'Desc Title','/tmp',?,?,?,'',NULL,NULL,NULL)",
            [SqlValue::Real(now()), SqlValue::Null, SqlValue::Null],
        )
        .unwrap();
        // name만 있고 description 없으면 name 사용 — fixture에 둘 다 있으므로
        // description이 채워진 케이스는 name='' 일 때 검증.
        conn.execute(
            "insert into sessions values('g2','','Only Desc','/tmp',?,?,?,'',NULL,NULL,NULL)",
            [SqlValue::Real(now()), SqlValue::Null, SqlValue::Null],
        )
        .unwrap();
        drop(conn);
        let snaps = scan_goose(dir.path(), now());
        let g2 = snaps.iter().find(|s| s.session_key == "g2").unwrap();
        assert_eq!(g2.title, "Only Desc");
    }
}
