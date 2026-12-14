//! opencode SQLite 읽기 경계 — 파서는 `extract::opencode`의 순수 함수에 둔다.

use std::path::Path;

use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

use crate::extract::opencode::{OpencodeMessage, OpencodePart, OpencodeSessionMeta};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpencodeSchema {
    V2,
    Legacy,
}

pub fn open_readonly(path: &Path) -> Result<Connection, String> {
    Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|err| err.to_string())
}

fn table_exists(conn: &Connection, table: &str) -> bool {
    conn.query_row(
        "select count(*) from sqlite_master where type='table' and name=?",
        [table],
        |row| row.get::<_, i64>(0),
    )
    .map(|count| count > 0)
    .unwrap_or(false)
}

pub fn schema(conn: &Connection) -> Option<OpencodeSchema> {
    if table_exists(conn, "session_v2")
        && table_exists(conn, "session_message")
        && table_exists(conn, "session_part")
    {
        Some(OpencodeSchema::V2)
    } else if table_exists(conn, "session") && table_exists(conn, "message") {
        Some(OpencodeSchema::Legacy)
    } else {
        None
    }
}

pub fn session_metas(
    conn: &Connection,
    schema: OpencodeSchema,
) -> Result<Vec<OpencodeSessionMeta>, String> {
    let sql = match schema {
        OpencodeSchema::V2 => {
            "select id, coalesce(title,''), coalesce(parent_id,''), cast(time_updated as integer) \
             from session_v2 order by cast(time_updated as integer) asc"
        }
        OpencodeSchema::Legacy => {
            "select id, coalesce(title,''), coalesce(parent_id,''), cast(time_updated as integer) \
             from session order by cast(time_updated as integer) asc"
        }
    };
    let mut stmt = conn.prepare(sql).map_err(|err| err.to_string())?;
    let rows = stmt
        .query_map([], |row| {
            Ok(OpencodeSessionMeta {
                id: row.get(0)?,
                title: row.get(1)?,
                parent_id: row.get(2)?,
                time_updated_ms: row.get(3)?,
            })
        })
        .map_err(|err| err.to_string())?;
    Ok(rows.flatten().filter(|meta| !meta.id.is_empty()).collect())
}

fn json_value(raw: String) -> Option<Value> {
    serde_json::from_str(&raw).ok()
}

pub fn load_session_rows(
    conn: &Connection,
    schema: OpencodeSchema,
    session_id: &str,
) -> Result<(Vec<OpencodeMessage>, Vec<OpencodePart>), String> {
    match schema {
        OpencodeSchema::V2 => load_v2_rows(conn, session_id),
        OpencodeSchema::Legacy => load_legacy_rows(conn, session_id),
    }
}

fn load_v2_rows(
    conn: &Connection,
    session_id: &str,
) -> Result<(Vec<OpencodeMessage>, Vec<OpencodePart>), String> {
    let mut msg_stmt = conn
        .prepare(
            "select id, type, seq, cast(time_created as integer), data from session_message \
             where session_id=? order by seq asc",
        )
        .map_err(|err| err.to_string())?;
    let messages = msg_stmt
        .query_map([session_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, String>(4)?,
            ))
        })
        .map_err(|err| err.to_string())?
        .flatten()
        .filter_map(|(id, message_type, seq, time_created_ms, raw)| {
            json_value(raw).map(|data| OpencodeMessage {
                id,
                message_type,
                seq,
                time_created_ms,
                data,
            })
        })
        .collect();

    let mut part_stmt = conn
        .prepare(
            "select message_id, ordinal, type, data from session_part \
             where session_id=? order by message_id asc, ordinal asc",
        )
        .map_err(|err| err.to_string())?;
    let parts = part_stmt
        .query_map([session_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })
        .map_err(|err| err.to_string())?
        .flatten()
        .filter_map(|(message_id, ordinal, part_type, raw)| {
            json_value(raw).map(|data| OpencodePart {
                message_id,
                ordinal,
                part_type,
                data,
            })
        })
        .collect();
    Ok((messages, parts))
}

fn load_legacy_rows(
    conn: &Connection,
    session_id: &str,
) -> Result<(Vec<OpencodeMessage>, Vec<OpencodePart>), String> {
    let mut msg_stmt = conn
        .prepare(
            "select id, cast(time_created as integer), data from message \
             where session_id=? order by cast(time_created as integer) asc, id asc",
        )
        .map_err(|err| err.to_string())?;
    let messages = msg_stmt
        .query_map([session_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, String>(2)?,
            ))
        })
        .map_err(|err| err.to_string())?
        .flatten()
        .filter_map(|(id, time_created_ms, raw)| {
            json_value(raw).map(|data| OpencodeMessage {
                id,
                message_type: String::new(),
                // legacy에는 seq가 없다 — time_created는 immutable하고 안정적이므로 위치로 쓴다.
                seq: time_created_ms,
                time_created_ms,
                data,
            })
        })
        .collect();

    let mut part_stmt = conn
        .prepare(
            "select message_id, cast(time_created as integer), data from part \
             where session_id=? order by cast(time_created as integer) asc, id asc",
        )
        .map_err(|err| err.to_string())?;
    let parts = part_stmt
        .query_map([session_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, String>(2)?,
            ))
        })
        .map_err(|err| err.to_string())?
        .flatten()
        .filter_map(|(message_id, ordinal, raw)| {
            json_value(raw).map(|data| OpencodePart {
                message_id,
                ordinal,
                part_type: String::new(),
                data,
            })
        })
        .collect();
    Ok((messages, parts))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v2_fixture() -> (tempfile::TempDir, std::path::PathBuf) {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("opencode.db");
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(
            "create table session_v2(id text primary key, title text, parent_id text, time_updated integer);
             create table session_message(id text primary key, session_id text, type text, seq integer, time_created integer, time_updated integer, data text);
             create table session_part(message_id text, session_id text, ordinal integer, type text, call_id text, time_created integer, time_updated integer, data text);
             insert into session_v2 values('ses','title',null,1000);
             insert into session_message values('m1','ses','user',1,1000,1000,'{\"text\":\"u\"}');
             insert into session_part values('m1','ses',0,'text',null,1000,1000,'{\"type\":\"text\",\"text\":\"u\"}');",
        )
        .unwrap();
        (dir, path)
    }

    #[test]
    fn reads_v2_meta_and_rows() {
        let (_dir, path) = v2_fixture();
        let conn = open_readonly(&path).unwrap();
        assert_eq!(schema(&conn), Some(OpencodeSchema::V2));
        let metas = session_metas(&conn, OpencodeSchema::V2).unwrap();
        assert_eq!(metas[0].id, "ses");
        let (messages, parts) = load_session_rows(&conn, OpencodeSchema::V2, "ses").unwrap();
        assert_eq!(messages[0].message_type, "user");
        assert_eq!(parts[0].part_type, "text");
    }
}
