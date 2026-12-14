//! crush 세션 소스 — `projects.json` 레지스트리 → 프로젝트별 `crush.db`.
//!
//! Python `connector/local_session_sources.py::scan_crush` 포팅.
//! root = crush 데이터 디렉터리(`~/.local/share/crush`, projects.json 위치).

use std::path::{Path, PathBuf};

use rusqlite::types::Value as SqlValue;

use crate::claude::Snapshot;
use crate::localdb;

pub const CRUSH_PREFIX: &str = "crush-";
pub const CRUSH_CLIENT: &str = "crush";
pub const CRUSH_PROVIDER: &str = "crush";

fn col<'a>(cols: &std::collections::HashSet<String>, name: &str, sql: &'a str) -> &'a str {
    if cols.contains(name) {
        sql
    } else {
        "NULL"
    }
}

/// Python `Path.expanduser`의 `~`/`~/` 부분만 지원.
fn expanduser(raw: &str) -> PathBuf {
    if raw == "~" {
        return PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into()));
    }
    if let Some(rest) = raw.strip_prefix("~/") {
        return PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(rest);
    }
    PathBuf::from(raw)
}

/// projects.json → [(프로젝트 루트, crush.db 경로)]. 방어적 파싱 — dict가
/// 아닌 항목·path 없는 항목·db 없는 항목은 건너뛴다.
fn registry_entries(root: &Path) -> Vec<(PathBuf, PathBuf)> {
    let reg_path = root.join("projects.json");
    let Ok(text) = std::fs::read_to_string(&reg_path) else {
        return Vec::new();
    };
    let Ok(data) = serde_json::from_str::<serde_json::Value>(&text) else {
        return Vec::new();
    };
    let Some(entries) = data.as_array() else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in entries {
        let Some(obj) = entry.as_object() else {
            continue;
        };
        let Some(raw_path) = obj.get("path").and_then(|v| v.as_str()) else {
            continue;
        };
        if raw_path.trim().is_empty() {
            continue;
        }
        let proj = expanduser(raw_path.trim());
        let dd = obj
            .get("data_dir")
            .and_then(|v| v.as_str())
            .map(expanduser)
            .unwrap_or_else(|| PathBuf::from(".crush"));
        let db_dir = if dd.is_absolute() { dd } else { proj.join(dd) };
        let db_path = db_dir.join("crush.db");
        if db_path.is_file() {
            out.push((proj, db_path));
        }
    }
    out
}

/// root = crush 데이터 디렉터리. 레지스트리/DB가 없으면 빈 vec.
pub fn scan_crush(root: &Path, now: f64) -> Vec<Snapshot> {
    let mut states = Vec::new();
    for (proj, db_path) in registry_entries(root) {
        let project = proj
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string();
        let Ok(conn) = localdb::open_ro(&db_path) else {
            continue;
        };
        if !localdb::table_exists(&conn, "sessions") {
            continue;
        }
        let cols = localdb::column_set(&conn, "sessions");
        if !cols.contains("id") || !cols.contains("updated_at") {
            continue;
        }
        let title_col = if cols.contains("title") {
            "title"
        } else {
            "''"
        };
        let parent_col = col(&cols, "parent_session_id", "parent_session_id");
        let sql = format!(
            "SELECT id, {title_col}, updated_at, {parent_col}, {}, {} \
             FROM sessions WHERE {parent_col} IS NULL \
             ORDER BY updated_at DESC LIMIT {}",
            col(&cols, "prompt_tokens", "prompt_tokens"),
            col(&cols, "completion_tokens", "completion_tokens"),
            localdb::ROW_LIMIT,
        );
        let Ok(mut stmt) = conn.prepare(&sql) else {
            continue;
        };
        let rows = stmt.query_map([], |row| {
            Ok((
                row.get::<_, Option<String>>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, SqlValue>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, SqlValue>(4)?,
                row.get::<_, SqlValue>(5)?,
            ))
        });
        let Ok(rows) = rows else { continue };
        for row in rows.flatten() {
            let (sid, title, updated, _parent, tin, tout) = row;
            let Some(sid) = sid.filter(|s| !s.is_empty()) else {
                continue;
            };
            if let Some(snap) = localdb::alive_snapshot(
                &sid,
                localdb::epoch_seconds(&updated),
                now,
                title.as_deref().unwrap_or(""),
                &project,
                "",
                "",
                CRUSH_PROVIDER,
                localdb::sql_tokens(tin),
                localdb::sql_tokens(tout),
                &db_path,
            ) {
                states.push(snap);
            }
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

    /// 프로젝트 루트 + .crush/crush.db fixture를 만들고 (root, proj) 반환.
    fn fixture_with_project(name: &str) -> (tempfile::TempDir, PathBuf) {
        let dir = tempfile::tempdir().unwrap();
        let proj = dir.path().join(name);
        let db_dir = proj.join(".crush");
        std::fs::create_dir_all(&db_dir).unwrap();
        let conn = Connection::open(db_dir.join("crush.db")).unwrap();
        conn.execute_batch(
            "create table sessions(id text, title text, updated_at real, \
             parent_session_id text, prompt_tokens integer, completion_tokens integer);",
        )
        .unwrap();
        drop(conn);
        (dir, proj)
    }

    fn write_registry(root: &Path, entries: serde_json::Value) {
        std::fs::write(root.join("projects.json"), entries.to_string()).unwrap();
    }

    #[test]
    fn scans_sessions_from_registered_project() {
        let (tmp, proj) = fixture_with_project("myproj");
        let root = tmp.path().join("crushdata");
        std::fs::create_dir_all(&root).unwrap();
        write_registry(
            &root,
            serde_json::json!([{"path": proj.to_string_lossy(), "data_dir": ".crush"}]),
        );
        let db = proj.join(".crush/crush.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute(
            "insert into sessions values('c1','Crush Task',?,NULL,100,40)",
            [now()],
        )
        .unwrap();
        // parent가 있는 행은 제외.
        conn.execute(
            "insert into sessions values('c2','child',?,'c1',1,1)",
            [now()],
        )
        .unwrap();
        drop(conn);

        let snaps = scan_crush(&root, now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "c1");
        assert_eq!(s.title, "Crush Task");
        assert_eq!(s.project, "myproj");
        assert_eq!(s.tokens_in, Some(100));
        assert_eq!(s.tokens_out, Some(40));
        assert_eq!(s.provider.as_deref(), Some("crush"));
    }

    #[test]
    fn absolute_data_dir_and_missing_registry() {
        let (tmp, proj) = fixture_with_project("absproj");
        let root = tmp.path().join("crushdata");
        std::fs::create_dir_all(&root).unwrap();
        // data_dir 절대경로 — .crush가 아니라 직접 지정.
        let abs_db_dir = tmp.path().join("custom-db");
        std::fs::create_dir_all(&abs_db_dir).unwrap();
        let conn = Connection::open(abs_db_dir.join("crush.db")).unwrap();
        conn.execute_batch("create table sessions(id text, updated_at real);")
            .unwrap();
        conn.execute("insert into sessions values('c9',?)", [now()])
            .unwrap();
        drop(conn);
        write_registry(
            &root,
            serde_json::json!([{"path": proj.to_string_lossy(), "data_dir": abs_db_dir.to_string_lossy()}]),
        );
        let snaps = scan_crush(&root, now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "c9");
        // projects.json 없음 → 빈 결과.
        assert!(scan_crush(&tmp.path().join("nonexistent"), now()).is_empty());
    }

    #[test]
    fn non_list_registry_and_bad_entries_skipped() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("projects.json"), "{}").unwrap();
        assert!(scan_crush(dir.path(), now()).is_empty());
        write_registry(
            dir.path(),
            serde_json::json!([42, {"no_path": 1}, {"path": ""}, {"path": "/nonexistent-proj-xyz"}]),
        );
        assert!(scan_crush(dir.path(), now()).is_empty());
    }

    #[test]
    fn epoch_ms_updated_at_supported() {
        let (tmp, proj) = fixture_with_project("msproj");
        let root = tmp.path().join("crushdata");
        std::fs::create_dir_all(&root).unwrap();
        write_registry(&root, serde_json::json!([{"path": proj.to_string_lossy()}]));
        let conn = Connection::open(proj.join(".crush/crush.db")).unwrap();
        // updated_at이 밀리초 epoch — MS_THRESHOLD 초과 → 초로 환산.
        conn.execute(
            "insert into sessions values('cms','ms',?,NULL,NULL,NULL)",
            [now() * 1000.0],
        )
        .unwrap();
        drop(conn);
        let snaps = scan_crush(&root, now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "cms");
        assert_eq!(snaps[0].status, ac_core::RunStatus::Running);
    }
}
