//! Gemini / Antigravity CLI 세션 소스 — `~/.gemini/antigravity-cli` 스캔.
//!
//! Python `connector/gemini_collector.py::scan_gemini` 포팅:
//! `conversations/*.db`(SQLite, steps.step_payload는 protobuf blob) +
//! `../conversation_summaries.db`(제목/워크스페이스) + `../presence/*.lock`.
//!
//! 서버 계약상 source id는 `gemini-`, client_name은 `antigravity`(Python과 동일).
//! 스키마가 불안정하므로 protobuf는 best-effort 디코드만 한다.

use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::time::UNIX_EPOCH;

use ac_core::RunStatus;
use chrono::{TimeZone, Utc};
use rusqlite::{types::Value as SqlValue, Connection, OpenFlags};
use serde_json::Value;

use crate::claude::{redact_secrets, Snapshot, ToolStep};

pub const GEMINI_PREFIX: &str = "gemini-";
pub const GEMINI_CLIENT: &str = "antigravity";
pub const GEMINI_PROVIDER: &str = "google";

const ENDED_SECONDS: f64 = 600.0;
const IDLE_SECONDS: f64 = 45.0;
const STEP_MAX: usize = 100;
const STEP_KEY_MAX: usize = 200;
const GEMINI_TOOL_STEP: i64 = 132;

fn clip(text: &str, limit: usize) -> String {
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

fn mtime(path: &Path) -> f64 {
    path.metadata()
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// WAL 모드 — 본체가 오래돼도 -wal이 최신이면 활성 세션. -shm은 reader가
/// 계속 갱신하므로 활동 근거에서 제외한다(Python과 동일 규칙).
fn db_mtime(path: &Path) -> f64 {
    mtime(path).max(mtime(&path.with_file_name(format!(
        "{}-wal",
        path.file_name().and_then(|n| n.to_str()).unwrap_or("")
    ))))
}

fn iso(ts: f64) -> Option<chrono::DateTime<Utc>> {
    if ts <= 0.0 {
        return None;
    }
    let secs = ts.trunc() as i64;
    let nanos = (ts.fract() * 1e9) as u32;
    Utc.timestamp_opt(secs, nanos).single()
}

fn alive(m: f64, now: f64) -> bool {
    m > 0.0 && (now - m) <= ENDED_SECONDS
}

fn base_status(m: f64, now: f64) -> RunStatus {
    if (now - m) < IDLE_SECONDS {
        RunStatus::Running
    } else {
        RunStatus::Idle
    }
}

// ---------------------------------------------------------------------------
// protobuf best-effort 디코드 (Python _pb_varint/_pb_fields/_pb_time 포팅)
// ---------------------------------------------------------------------------

enum PbVal<'a> {
    Varint(u64),
    /// 원본 버퍼의 슬라이스 — 복사 없이 빌린다.
    Bytes(&'a [u8]),
}

fn pb_varint(data: &[u8], mut i: usize) -> Option<(u64, usize)> {
    let (mut value, mut shift) = (0u64, 0u32);
    while i < data.len() {
        let b = data[i];
        i += 1;
        value |= ((b & 0x7F) as u64) << shift;
        if b & 0x80 == 0 {
            return Some((value, i));
        }
        shift += 7;
        if shift > 63 {
            break;
        }
    }
    None
}

/// 스키마 없이 protobuf wire의 최상위 필드만 디코드. 첫 등장만 유지(setdefault).
fn pb_fields<'a>(data: &'a [u8]) -> HashMap<u32, PbVal<'a>> {
    // protobuf 메시지의 필드 수는 보통 한 자릿수 — 소규모 사전으로 시작한다.
    let mut out = HashMap::with_capacity(8);
    let mut i = 0usize;
    while i < data.len() {
        let Some((key, ni)) = pb_varint(data, i) else {
            break;
        };
        i = ni;
        if key >> 3 == 0 {
            break;
        }
        let (field_no, wire) = ((key >> 3) as u32, key & 7);
        match wire {
            0 => {
                let Some((v, ni)) = pb_varint(data, i) else {
                    break;
                };
                i = ni;
                out.entry(field_no).or_insert(PbVal::Varint(v));
            }
            2 => {
                let Some((size, ni)) = pb_varint(data, i) else {
                    break;
                };
                i = ni;
                let size = size as usize;
                let Some(end) = i.checked_add(size) else {
                    break;
                };
                if end > data.len() {
                    break;
                }
                out.entry(field_no).or_insert(PbVal::Bytes(&data[i..end]));
                i = end;
            }
            1 => i += 8,
            5 => i += 4,
            _ => break,
        }
    }
    out
}

/// google.protobuf.Timestamp 유사 필드 {1: seconds, 2: nanos} → epoch 초.
fn pb_time(value: Option<&PbVal<'_>>) -> Option<f64> {
    let PbVal::Bytes(data) = value? else {
        return None;
    };
    let fields = pb_fields(data);
    let seconds = match fields.get(&1) {
        Some(PbVal::Varint(v)) if *v > 0 => *v as f64,
        _ => return None,
    };
    let nanos = match fields.get(&2) {
        Some(PbVal::Varint(v)) => *v as f64,
        _ => 0.0,
    };
    Some(seconds + nanos / 1e9)
}

fn pb_bytes<'a>(fields: &HashMap<u32, PbVal<'a>>, no: u32) -> Option<&'a [u8]> {
    match fields.get(&no) {
        Some(PbVal::Bytes(b)) => Some(*b),
        _ => None,
    }
}

fn pb_text(fields: &HashMap<u32, PbVal<'_>>, no: u32) -> String {
    pb_bytes(fields, no)
        .map(|b| String::from_utf8_lossy(b).into_owned())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// 스캔 헬퍼
// ---------------------------------------------------------------------------

/// protobuf blob에서 읽을 수 있는 문자열 조각을 best-effort 추출.
fn blob_snippet(blob: &SqlValue, limit: usize) -> String {
    let SqlValue::Blob(bytes) = blob else {
        return String::new();
    };
    if bytes.is_empty() {
        return String::new();
    }
    let text = String::from_utf8_lossy(bytes);
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = RE.get_or_init(|| {
        regex::Regex::new(r#"[\w가-힣][\w가-힣 .,:;_\-/()\[\]{}<>#%'"+=!?]{7,}"#)
            .expect("valid regex")
    });
    let best = re
        .find_iter(&text)
        .max_by_key(|m| m.len())
        .map(|m| m.as_str())
        .unwrap_or("");
    clip(best, limit)
}

fn table_exists(conn: &Connection, table: &str) -> bool {
    conn.query_row(
        "select count(*) from sqlite_master where type='table' and name=?",
        [table],
        |row| row.get::<_, i64>(0),
    )
    .map(|n| n > 0)
    .unwrap_or(false)
}

fn open_ro(db: &Path) -> Option<Connection> {
    if !db.is_file() {
        return None;
    }
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()
}

/// conversation_summaries.db — conversation_id → {title, project}.
fn summaries(dir: &Path) -> HashMap<String, (String, String)> {
    let mut out = HashMap::new();
    let Some(db_path) = dir.parent().map(|p| p.join("conversation_summaries.db")) else {
        return out;
    };
    let Some(conn) = open_ro(&db_path) else {
        return out;
    };
    if !table_exists(&conn, "conversation_summaries") {
        return out;
    }
    // title이 비어 있는 대화가 대부분이라 preview(첫 입력 요약)를 대신 쓴다.
    // preview 컬럼이 없는 구버전 DB는 기존 쿼리로 돌아간다.
    let Ok(mut stmt) = conn
        .prepare(
            "SELECT conversation_id, COALESCE(NULLIF(title,''), preview), workspace_uris \
             FROM conversation_summaries LIMIT 200",
        )
        .or_else(|_| {
            conn.prepare(
                "SELECT conversation_id, title, workspace_uris FROM conversation_summaries LIMIT 200",
            )
        })
    else {
        return out;
    };
    let Ok(rows) = stmt.query_map([], |row| {
        Ok((
            row.get::<_, Option<String>>(0)?,
            row.get::<_, Option<String>>(1)?,
            row.get::<_, Option<String>>(2)?,
        ))
    }) else {
        return out;
    };
    for row in rows.flatten() {
        let (cid, title, uris) = row;
        let Some(cid) = cid.filter(|c| !c.is_empty()) else {
            continue;
        };
        let mut project = String::new();
        if let Some(uris) = uris {
            if let Ok(list) = serde_json::from_str::<Value>(&uris) {
                if let Some(first) = list
                    .as_array()
                    .and_then(|a| a.first())
                    .and_then(Value::as_str)
                {
                    project = Path::new(first.strip_prefix("file://").unwrap_or(first))
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or("")
                        .to_string();
                }
            }
        }
        out.insert(cid, (clip(&title.unwrap_or_default(), 60), project));
    }
    out
}

fn first_line(text: &str) -> String {
    text.lines()
        .find(|l| !l.trim().is_empty())
        .unwrap_or("")
        .trim()
        .to_string()
}

fn gemini_error_text(blob: &SqlValue) -> Option<String> {
    let SqlValue::Blob(bytes) = blob else {
        return None;
    };
    let fields = pb_fields(bytes);
    let raw = pb_bytes(&fields, 2)?;
    let text = first_line(&String::from_utf8_lossy(raw));
    let clipped = clip(&text, 300);
    (!clipped.is_empty()).then_some(clipped)
}

/// 마지막 100개 도구 실행 행 → run_step 후보.
fn gemini_steps(conn: &Connection) -> (Vec<ToolStep>, usize) {
    let Ok(mut stmt) = conn.prepare(
        "SELECT idx, status, metadata, error_details FROM steps \
         WHERE step_type = ? ORDER BY idx DESC LIMIT ?",
    ) else {
        return (Vec::new(), 0);
    };
    let rows = stmt.query_map([GEMINI_TOOL_STEP, STEP_MAX as i64], |row| {
        Ok((
            row.get::<_, i64>(0)?,
            row.get::<_, i64>(1)?,
            row.get::<_, SqlValue>(2)?,
            row.get::<_, SqlValue>(3)?,
        ))
    });
    let Ok(rows) = rows else {
        return (Vec::new(), 0);
    };
    let mut collected: Vec<(i64, i64, SqlValue, SqlValue)> = rows.flatten().collect();
    collected.reverse(); // idx DESC → 시간순
    let mut steps = Vec::new();
    let mut attempts: HashMap<String, i64> = HashMap::new();
    let mut missing = 0usize;
    for (idx, status, metadata, error_details) in collected {
        let SqlValue::Blob(meta) = &metadata else {
            missing += 1;
            continue;
        };
        let top = pb_fields(meta);
        let call = pb_bytes(&top, 4).map(pb_fields).unwrap_or_default();
        let name = pb_text(&call, 2);
        if name.is_empty() {
            missing += 1;
            continue;
        }
        let attempt = attempts.entry(name.clone()).or_insert(0);
        let cur = *attempt;
        *attempt += 1;
        let mapped = match status {
            3 => "completed",
            7 => "failed",
            _ => {
                missing += 1;
                continue;
            }
        };
        let call_id = pb_text(&call, 1);
        let started_ts = pb_time(top.get(&6));
        let ended_ts = pb_time(top.get(&8));
        let duration_ms = started_ts
            .zip(ended_ts)
            .map(|(a, b)| ((b - a) * 1000.0).max(0.0) as i64);
        let key = if call_id.is_empty() {
            format!("{name}:{idx}")
        } else {
            call_id
        };
        steps.push(ToolStep {
            step_key: key.chars().take(STEP_KEY_MAX).collect(),
            name: name.chars().take(STEP_KEY_MAX).collect(),
            status: mapped.into(),
            started_at: started_ts
                .and_then(iso)
                .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Millis, true)),
            ended_at: ended_ts
                .and_then(iso)
                .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Millis, true)),
            duration_ms,
            attempt: cur,
            error: (mapped == "failed")
                .then(|| gemini_error_text(&error_details))
                .flatten(),
        });
    }
    (steps, missing)
}

/// dir = `~/.gemini/antigravity-cli/conversations`. `now`는 epoch 초.
pub fn scan_gemini(dir: &Path, now: f64) -> Vec<Snapshot> {
    let mut states: Vec<Snapshot> = Vec::new();
    let meta = summaries(dir);
    let mut mtimes: HashMap<String, f64> = HashMap::new();
    if dir.is_dir() {
        if let Ok(entries) = fs::read_dir(dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|e| e.to_str()) != Some("db") {
                    continue;
                }
                let m = db_mtime(&path);
                if !alive(m, now) {
                    continue;
                }
                let stem = path
                    .file_stem()
                    .and_then(|s| s.to_str())
                    .unwrap_or("")
                    .to_string();
                if stem.is_empty() {
                    continue;
                }
                mtimes.insert(stem.clone(), m);
                let mut doing = "gemini session".to_string();
                let mut steps = Vec::new();
                if let Some(conn) = open_ro(&path) {
                    if table_exists(&conn, "steps") {
                        if let Ok(mut stmt) =
                            conn.prepare("SELECT step_payload FROM steps ORDER BY idx DESC LIMIT 1")
                        {
                            if let Ok(row) = stmt.query_row([], |r| r.get::<_, SqlValue>(0)) {
                                let snippet = blob_snippet(&row, 80);
                                if !snippet.is_empty() {
                                    doing = snippet;
                                }
                            }
                        }
                        let (s, _missing) = gemini_steps(&conn);
                        steps = s;
                    }
                }
                let (title, project) = meta.get(&stem).cloned().unwrap_or_default();
                states.push(Snapshot {
                    session_key: stem,
                    project,
                    title,
                    status: base_status(m, now),
                    doing,
                    provider: Some(GEMINI_PROVIDER.into()),
                    event_at: iso(m),
                    steps,
                    path: path.clone(),
                    ..Default::default()
                });
            }
        }
    }

    // presence/*.lock — db가 오래돼도 lock이 최근이면 활성 세션.
    if let Some(pdir) = dir.parent().map(|p| p.join("presence")) {
        if pdir.is_dir() {
            if let Ok(entries) = fs::read_dir(&pdir) {
                for entry in entries.flatten() {
                    let lock = entry.path();
                    if lock.extension().and_then(|e| e.to_str()) != Some("lock") {
                        continue;
                    }
                    let lm = mtime(&lock);
                    if !alive(lm, now) {
                        continue;
                    }
                    let stem = lock
                        .file_stem()
                        .and_then(|s| s.to_str())
                        .unwrap_or("")
                        .to_string();
                    if stem.is_empty() {
                        continue;
                    }
                    if let Some(st) = states.iter_mut().find(|s| s.session_key == stem) {
                        // lock이 db mtime보다 최신일 때만 끌어올린다.
                        if lm <= *mtimes.get(&stem).unwrap_or(&0.0) {
                            continue;
                        }
                        mtimes.insert(stem.clone(), lm);
                        st.status = base_status(lm, now);
                        st.event_at = iso(lm);
                    } else {
                        let (title, project) = meta.get(&stem).cloned().unwrap_or_default();
                        states.push(Snapshot {
                            session_key: stem.clone(),
                            project,
                            title,
                            status: base_status(lm, now),
                            doing: "gemini session".into(),
                            provider: Some(GEMINI_PROVIDER.into()),
                            event_at: iso(lm),
                            path: lock.clone(),
                            ..Default::default()
                        });
                        mtimes.insert(stem, lm);
                    }
                }
            }
        }
    }

    if states.len() > 50 {
        states.sort_by(|a, b| {
            b.event_at
                .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap())
                .cmp(
                    &a.event_at
                        .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap()),
                )
        });
        states.truncate(50);
    }
    states
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    fn now() -> f64 {
        std::time::SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64()
    }

    /// protobuf 인코딩 헬퍼 — 테스트용 최소 인코더.
    fn pv(field: u32, value: u64) -> Vec<u8> {
        let mut out = vec![(field << 3) as u8];
        let mut v = value;
        loop {
            let mut b = (v & 0x7F) as u8;
            v >>= 7;
            if v > 0 {
                b |= 0x80;
            }
            out.push(b);
            if v == 0 {
                break;
            }
        }
        out
    }

    fn pb(field: u32, data: &[u8]) -> Vec<u8> {
        let mut out = vec![((field << 3) | 2) as u8];
        let mut v = data.len() as u64;
        loop {
            let mut b = (v & 0x7F) as u8;
            v >>= 7;
            if v > 0 {
                b |= 0x80;
            }
            out.push(b);
            if v == 0 {
                break;
            }
        }
        out.extend_from_slice(data);
        out
    }

    /// step_type=132 metadata: {4: {1: call_id, 2: name}, 6: start_ts, 8: end_ts}
    /// Timestamp 메시지는 {1: seconds varint} — pv(1, sec)가 그 인코딩이다.
    fn tool_metadata(name: &str, call_id: &str) -> Vec<u8> {
        let call = [pb(1, call_id.as_bytes()), pb(2, name.as_bytes())].concat();
        [
            pb(4, &call),
            pb(6, &pv(1, 1_700_000_000)),
            pb(8, &pv(1, 1_700_000_005)),
        ]
        .concat()
    }

    fn fixture_db(path: &Path, with_step: bool) {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(
            "create table steps(idx integer, step_type integer, status integer, \
             metadata blob, error_details blob, step_payload blob);",
        )
        .unwrap();
        if with_step {
            conn.execute(
                "insert into steps values(1,132,3,?,NULL,NULL)",
                [tool_metadata("shell_exec", "call_1")],
            )
            .unwrap();
            // 최신 step_payload — doing 스니펫 소스
            let mut payload = b"\x0a\x14working on the rust port".to_vec();
            payload.extend_from_slice(&[0x12, 0x00]);
            conn.execute(
                "insert into steps values(2,14,3,?,NULL,?)",
                rusqlite::params![tool_metadata("ignored", "call_x"), payload],
            )
            .unwrap();
        }
    }

    #[test]
    fn scans_db_with_tool_step_and_doing_snippet() {
        let dir = tempfile::tempdir().unwrap();
        let conv = dir.path().join("conversations");
        fs::create_dir_all(&conv).unwrap();
        let db = conv.join("sess-1.db");
        fixture_db(&db, true);
        // mtime을 지금으로 — fixture 생성 직후라 alive.
        let snaps = scan_gemini(&conv, now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "sess-1");
        assert_eq!(s.provider.as_deref(), Some("google"));
        assert_eq!(s.steps.len(), 1);
        assert_eq!(s.steps[0].name, "shell_exec");
        assert_eq!(s.steps[0].status, "completed");
        assert_eq!(s.steps[0].attempt, 0);
        assert!(s.steps[0].duration_ms.unwrap() >= 0);
        assert!(s.doing.contains("working on the rust port"));
    }

    #[test]
    fn stale_db_is_skipped() {
        let dir = tempfile::tempdir().unwrap();
        let conv = dir.path().join("conversations");
        fs::create_dir_all(&conv).unwrap();
        let db = conv.join("old.db");
        fixture_db(&db, false);
        let old = std::time::SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(1_000_000_000);
        let f = fs::File::options().write(true).open(&db).unwrap();
        f.set_modified(old).unwrap();
        assert!(scan_gemini(&conv, now()).is_empty());
    }

    #[test]
    fn presence_lock_revives_session_without_db_activity() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let conv = root.join("conversations");
        let presence = root.join("presence");
        fs::create_dir_all(&conv).unwrap();
        fs::create_dir_all(&presence).unwrap();
        let lock = presence.join("lock-only.lock");
        fs::write(&lock, "").unwrap();
        let snaps = scan_gemini(&conv, now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "lock-only");
        assert_eq!(snaps[0].doing, "gemini session");
    }

    #[test]
    fn summaries_db_supplies_title_and_project() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let conv = root.join("conversations");
        fs::create_dir_all(&conv).unwrap();
        let sum = root.join("conversation_summaries.db");
        let conn = Connection::open(&sum).unwrap();
        conn.execute_batch(
            "create table conversation_summaries(conversation_id text, title text, workspace_uris text);",
        )
        .unwrap();
        conn.execute(
            "insert into conversation_summaries values('sess-1','My Title','[\"file:///tmp/myproj\"]')",
            [],
        )
        .unwrap();
        drop(conn);
        let db = conv.join("sess-1.db");
        fixture_db(&db, false);
        let snaps = scan_gemini(&conv, now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].title, "My Title");
        assert_eq!(snaps[0].project, "myproj");
    }

    #[test]
    fn empty_summary_title_falls_back_to_preview() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let conv = root.join("conversations");
        fs::create_dir_all(&conv).unwrap();
        let conn = Connection::open(root.join("conversation_summaries.db")).unwrap();
        conn.execute_batch(
            "create table conversation_summaries(conversation_id text, title text, preview text, workspace_uris text);
             insert into conversation_summaries values('sess-1','','Review the radar branch','[]');
             insert into conversation_summaries values('sess-2','Real Title','ignored preview','[]');",
        )
        .unwrap();
        drop(conn);
        let meta = summaries(&conv);
        assert_eq!(meta["sess-1"].0, "Review the radar branch");
        assert_eq!(meta["sess-2"].0, "Real Title");
    }

    #[test]
    fn pb_fields_decodes_varint_and_bytes() {
        // field1 varint=150, field2 bytes="hi"
        let data = [pv(1, 150), pb(2, b"hi")].concat();
        let fields = pb_fields(&data);
        assert!(matches!(fields.get(&1), Some(PbVal::Varint(150))));
        assert_eq!(pb_text(&fields, 2), "hi");
    }

    #[test]
    fn pb_time_reads_timestamp_message() {
        // Timestamp{field1: seconds} 를 Bytes 값으로 감싼 경우
        let ts_bytes = pv(1, 1_700_000_000);
        let val = PbVal::Bytes(&ts_bytes);
        let t = pb_time(Some(&val)).unwrap();
        assert!((t - 1_700_000_000.0).abs() < 1e-6);
        // varint나 빈 메시지는 None
        assert!(pb_time(Some(&PbVal::Varint(5))).is_none());
        assert!(pb_time(Some(&PbVal::Bytes(&[]))).is_none());
        assert!(pb_time(None).is_none());
    }
}
