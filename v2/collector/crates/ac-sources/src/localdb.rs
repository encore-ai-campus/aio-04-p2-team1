//! local_agent 하위 SQLite 세션 소스(goose/crush) 공용 헬퍼.
//!
//! Python `connector/local_session_sources.py`의 `_epoch_seconds`/`_model_from_json`/
//! `_alive_snapshot` 포팅 — 스키마 드리프트에 견디는 best-effort 읽기.

use std::fs;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

use ac_core::RunStatus;
use chrono::{NaiveDateTime, TimeZone, Utc};
use rusqlite::{types::Value as SqlValue, Connection, OpenFlags};
use serde_json::Value;

use crate::claude::{redact_secrets, Snapshot};

/// Python ENDED_SECONDS — 이 시간보다 오래된 recency는 세션으로 취급하지 않는다.
pub const ENDED_SECONDS: f64 = 600.0;
const IDLE_SECONDS: f64 = 45.0;
/// epoch 초/밀리초 판별 기준 — Python _MS_THRESHOLD와 동일.
const MS_THRESHOLD: f64 = 10_000_000_000.0;
const MAX_SESSIONS: usize = 50;
const DB_ROW_LIMIT: i64 = 200;

pub(crate) fn clip(text: &str, limit: usize) -> String {
    // Python _clip: redact → whitespace collapse → limit → trim.
    redact_secrets(text)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(limit)
        .collect::<String>()
        .trim()
        .to_string()
}

/// sqlite 시각 값 → epoch 초. best-effort — 해석 불가 시 0.0.
pub fn epoch_seconds(value: &SqlValue) -> f64 {
    let raw = match value {
        SqlValue::Null => return 0.0,
        SqlValue::Integer(i) => return epoch_num(*i as f64),
        SqlValue::Real(f) => return epoch_num(*f),
        SqlValue::Text(s) => s.trim(),
        _ => return 0.0,
    };
    if raw.is_empty() {
        return 0.0;
    }
    if let Ok(v) = raw.parse::<f64>() {
        if v >= 0.0 {
            return epoch_num(v);
        }
    }
    // ISO8601/RFC3339 먼저 — 오프셋을 보존해야 한다. naive는 UTC 간주.
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(raw) {
        return dt.with_timezone(&Utc).timestamp() as f64
            + dt.with_timezone(&Utc).timestamp_subsec_nanos() as f64 / 1e9;
    }
    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"] {
        // Python s[:19]는 문자 기준 — 바이트 슬라이스는 UTF-8 경계에서 패닉한다.
        let head: String = raw.chars().take(19).collect();
        if let Ok(dt) = NaiveDateTime::parse_from_str(&head, fmt) {
            return chrono::DateTime::<Utc>::from_naive_utc_and_offset(dt, Utc).timestamp() as f64;
        }
    }
    0.0
}

fn epoch_num(v: f64) -> f64 {
    if v > MS_THRESHOLD {
        v / 1000.0
    } else {
        v
    }
}

/// opencode/goose의 model 컬럼(JSON 문자열 또는 평문) → 모델 id.
pub fn model_from_json(raw: &str) -> String {
    let s = raw.trim();
    if s.is_empty() {
        return String::new();
    }
    if s.starts_with('{') {
        let Ok(obj) = serde_json::from_str::<Value>(s) else {
            return String::new();
        };
        let Some(map) = obj.as_object() else {
            return String::new();
        };
        for key in ["id", "model_name", "model", "name"] {
            if let Some(v) = map.get(key).and_then(Value::as_str) {
                if !v.trim().is_empty() {
                    return clip(v.trim(), 80);
                }
            }
        }
        return String::new();
    }
    clip(s, 80)
}

/// sqlite 값 → 양의 정수 토큰. bool/음수/파싱 실패는 None.
pub fn sql_tokens(value: SqlValue) -> Option<i64> {
    let v = match value {
        SqlValue::Integer(i) => i as f64,
        SqlValue::Real(f) => f,
        SqlValue::Text(s) => s.trim().parse::<f64>().ok()?,
        _ => return None,
    };
    (v >= 0.0).then_some(v as i64)
}

/// Python truthiness — NULL/빈 문자열/0은 false.
pub fn sql_truthy(value: &SqlValue) -> bool {
    match value {
        SqlValue::Null => false,
        SqlValue::Integer(i) => *i != 0,
        SqlValue::Real(f) => *f != 0.0,
        SqlValue::Text(s) => !s.trim().is_empty(),
        _ => true,
    }
}

pub fn open_ro(db: &Path) -> Result<Connection, String> {
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| format!("open {}: {e}", db.display()))
}

pub fn table_exists(conn: &Connection, table: &str) -> bool {
    conn.query_row(
        "select count(*) from sqlite_master where type='table' and name=?",
        [table],
        |row| row.get::<_, i64>(0),
    )
    .map(|n| n > 0)
    .unwrap_or(false)
}

/// PRAGMA table_info 컬럼명 집합 — 스키마 드리프트 방어용.
pub fn column_set(conn: &Connection, table: &str) -> std::collections::HashSet<String> {
    let mut stmt = match conn.prepare(&format!("PRAGMA table_info({table})")) {
        Ok(s) => s,
        Err(_) => return std::collections::HashSet::new(),
    };
    stmt.query_map([], |row| row.get::<_, String>(1))
        .map(|rows| rows.flatten().collect())
        .unwrap_or_default()
}

/// recency가 살아있으면 스냅샷, 아니면 None (Python `_alive_snapshot`).
#[allow(clippy::too_many_arguments)]
pub fn alive_snapshot(
    session_key: &str,
    recency: f64,
    now: f64,
    title: &str,
    project: &str,
    doing: &str,
    model: &str,
    provider: &str,
    tokens_in: Option<i64>,
    tokens_out: Option<i64>,
    path: &Path,
) -> Option<Snapshot> {
    if recency <= 0.0 || now - recency > ENDED_SECONDS {
        return None;
    }
    let secs = recency.trunc() as i64;
    let nanos = (recency.fract() * 1e9) as u32;
    Some(Snapshot {
        session_key: session_key.to_string(),
        title: clip(title, 60),
        status: if now - recency < IDLE_SECONDS {
            RunStatus::Running
        } else {
            RunStatus::Idle
        },
        doing: clip(doing, 80),
        project: project.to_string(),
        model: model.to_string(),
        provider: Some(provider.to_string()),
        tokens_in,
        tokens_out,
        event_at: Utc.timestamp_opt(secs, nanos).single(),
        path: path.to_path_buf(),
        ..Default::default()
    })
}

/// Python `_trim_by_recency` — 최근 활동순 max_sessions 상한.
pub fn trim_by_recency(snaps: &mut Vec<Snapshot>) {
    if snaps.len() <= MAX_SESSIONS {
        return;
    }
    snaps.sort_by(|a, b| {
        b.event_at
            .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap())
            .cmp(
                &a.event_at
                    .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap()),
            )
    });
    snaps.truncate(MAX_SESSIONS);
}

/// JSONL 꼬리 `tail_bytes`만 읽는다 — claude/codex 공용.
/// 잘린 첫 라인은 버리고, 손상된 UTF-8은 치환한다. 할당은 실제 읽을
/// 바이트 수(min(파일 크기, tail_bytes))에 비례한다.
pub(crate) fn read_tail(path: &Path, tail_bytes: u64) -> std::io::Result<String> {
    let mut file = fs::File::open(path)?;
    let len = file.metadata()?.len();
    let start = len.saturating_sub(tail_bytes);
    file.seek(SeekFrom::Start(start))?;
    let mut bytes = Vec::with_capacity((len - start) as usize);
    file.take(tail_bytes).read_to_end(&mut bytes)?;
    let mut text = String::from_utf8_lossy(&bytes).into_owned();
    if start > 0 {
        if let Some(pos) = text.find('\n') {
            text = text[pos + 1..].to_string();
        }
    }
    Ok(text)
}

pub const ROW_LIMIT: i64 = DB_ROW_LIMIT;
