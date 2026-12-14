//! Devin CLI 세션 소스 — `~/.local/share/devin/cli` 스캔.
//!
//! Python `connector/devin_collector.py::scan_devin` 포팅:
//! `transcripts/*.json`(ATIF steps) + `session_locks/<stem>.lock` +
//! `sessions.db`(읽기 전용) + `subagent_heads` 가상 세션.
//!
//! Devin 세션은 재개 가능 — 종결 상태를 emit하지 않고 running/waiting_input/idle만 쓴다.

mod sqlite;
mod steps;
mod titles;

use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::time::UNIX_EPOCH;

use ac_core::RunStatus;
use chrono::{TimeZone, Utc};
use serde_json::Value;

use crate::claude::{redact_secrets, Snapshot};

use sqlite::{read_sessions, read_subagent_heads, SessionRow};
use steps::{devin_step_scan, transcript_enrich};
use titles::subagent_titles;

pub const DEVIN_PREFIX: &str = "devin-";
pub const DEVIN_CLIENT: &str = "devin";
pub const DEVIN_PROVIDER: &str = "cognition";

const ENDED_SECONDS: f64 = 600.0;
const SUBAGENT_BUSY_SECONDS: f64 = 180.0;
const IDLE_SECONDS: f64 = 45.0;
const MAX_TRANSCRIPT_BYTES: u64 = 32 * 1024 * 1024;
const MAX_SESSIONS: usize = 50;

fn clip(text: &str, limit: usize) -> String {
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

fn mtime(path: &Path) -> f64 {
    path.metadata()
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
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

/// working|decision|rest → 서버 run status (collector_common 매핑).
fn base_status(m: f64, now: f64) -> RunStatus {
    if (now - m) < IDLE_SECONDS {
        RunStatus::Running
    } else {
        RunStatus::Idle
    }
}

/// root = `~/.local/share/devin/cli`. `now`는 epoch 초.
pub fn scan_devin(root: &Path, now: f64) -> Vec<Snapshot> {
    let mut states: Vec<Snapshot> = Vec::new();
    let tdir = root.join("transcripts");
    let ldir = root.join("session_locks");
    let mut mtimes: HashMap<String, f64> = HashMap::new();
    if tdir.is_dir() {
        let lock_supported = ldir.is_dir();
        if let Ok(entries) = fs::read_dir(&tdir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|e| e.to_str()) != Some("json") {
                    continue;
                }
                let m = mtime(&path);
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
                // lock 미지원 버전은 transcript를 ended로 수렴 — 수집하지 않는다.
                if !lock_supported || !ldir.join(format!("{stem}.lock")).exists() {
                    continue;
                }
                let Ok(meta) = path.metadata() else { continue };
                if meta.len() > MAX_TRANSCRIPT_BYTES {
                    continue;
                }
                let Ok(text) = fs::read_to_string(&path) else {
                    continue;
                };
                let Ok(data) = serde_json::from_str::<Value>(&text) else {
                    continue;
                };
                let Some(steps) = data.get("steps").and_then(Value::as_array) else {
                    continue;
                };
                mtimes.insert(stem.clone(), m);
                let scan = devin_step_scan(steps);
                let status = if scan.decision {
                    RunStatus::WaitingInput
                } else {
                    base_status(m, now)
                };
                states.push(Snapshot {
                    session_key: stem,
                    title: scan.title,
                    status,
                    doing: if scan.doing.is_empty() {
                        scan.pending_tool
                    } else {
                        scan.doing
                    },
                    model: scan.model,
                    provider: Some(DEVIN_PROVIDER.into()),
                    tokens_in: scan.tokens_in,
                    tokens_out: scan.tokens_out,
                    requests: scan.requests,
                    tool_calls: scan.tool_calls,
                    event_at: iso(m),
                    path: path.clone(),
                    ..Default::default()
                });
            }
        }
    }

    // sessions.db — transcript 없이도 최근 활동 세션을 잡고 메타를 채운다.
    let db_path = root.join("sessions.db");
    let mut by_key: HashMap<String, usize> = HashMap::new();
    for (i, s) in states.iter().enumerate() {
        by_key.insert(s.session_key.clone(), i);
    }
    let mut sub_heads: Vec<(String, String, f64)> = Vec::new(); // (sid, agent_id, upd)
    let mut titles: HashMap<String, HashMap<String, String>> = HashMap::new();
    if let Some(conn) = sqlite::open_readonly(&db_path) {
        for row in read_sessions(&conn) {
            let SessionRow {
                id: sid,
                title,
                working_directory: wd,
                last_activity_at: act,
                model: db_model,
            } = row;
            let Some(sid) = sid.filter(|s| !s.is_empty()) else {
                continue;
            };
            if act <= 0.0 || (now - act) > ENDED_SECONDS {
                continue;
            }
            let project = wd
                .as_deref()
                .filter(|w| !w.is_empty())
                .and_then(|w| Path::new(w).file_name())
                .and_then(|n| n.to_str())
                .unwrap_or("")
                .to_string();
            match by_key.get(&sid).copied() {
                Some(i) => {
                    let st = &mut states[i];
                    if st.project.is_empty() {
                        st.project = project;
                    }
                    if st.title.is_empty() {
                        if let Some(t) = title.as_deref() {
                            st.title = clip(t, 60);
                        }
                    }
                    if st.model.is_empty() {
                        if let Some(m) = db_model.as_deref() {
                            st.model = m.to_string();
                        }
                    }
                    // db 활동 시각이 transcript mtime보다 최신이면 recency를 끌어올린다.
                    if act > *mtimes.get(&sid).unwrap_or(&0.0) {
                        mtimes.insert(sid.clone(), act);
                        if st.status != RunStatus::WaitingInput {
                            st.status = base_status(act, now);
                        }
                        st.event_at = iso(act);
                    }
                    if st.tokens_in.is_none() || st.model.is_empty() {
                        transcript_enrich(&tdir.join(format!("{sid}.json")), st);
                    }
                }
                None => {
                    let mut st = Snapshot {
                        session_key: sid.clone(),
                        project,
                        title: title.as_deref().map(|t| clip(t, 60)).unwrap_or_default(),
                        status: base_status(act, now),
                        event_at: iso(act),
                        provider: Some(DEVIN_PROVIDER.into()),
                        path: db_path.clone(),
                        model: db_model.unwrap_or_default(),
                        ..Default::default()
                    };
                    transcript_enrich(&tdir.join(format!("{sid}.json")), &mut st);
                    by_key.insert(sid.clone(), states.len());
                    states.push(st);
                }
            }
        }
        for (sid, agent, upd) in read_subagent_heads(&conn, now, ENDED_SECONDS) {
            let (Some(sid), Some(agent)) = (sid, agent) else {
                continue;
            };
            if sid.is_empty() || agent.is_empty() {
                continue;
            }
            if upd <= 0.0 || (now - upd) > ENDED_SECONDS {
                continue;
            }
            sub_heads.push((sid, agent, upd));
        }
        let head_sids: Vec<String> = {
            let mut seen = std::collections::HashSet::new();
            sub_heads
                .iter()
                .map(|(s, _, _)| s.clone())
                .filter(|s| seen.insert(s.clone()))
                .collect()
        };
        titles = subagent_titles(&conn, &head_sids);
    }

    // subagent_heads — 백그라운드 서브에이전트를 가상 세션으로 노출하고,
    // 활동 중인 서브에이전트가 있으면 부모를 working으로 승격한다.
    let mut active_by_parent: HashMap<String, usize> = HashMap::new();
    let mut emitted: std::collections::HashSet<String> = std::collections::HashSet::new();
    for (sid, agent_id, upd) in &sub_heads {
        let Some(&parent_idx) = by_key.get(sid) else {
            continue;
        };
        let busy = (now - upd) <= SUBAGENT_BUSY_SECONDS;
        if busy {
            *active_by_parent.entry(sid.clone()).or_insert(0) += 1;
        }
        let vkey = format!("{sid}:sub:{agent_id}");
        if !emitted.insert(vkey.clone()) {
            continue;
        }
        let project = states[parent_idx].project.clone();
        let title = titles
            .get(sid)
            .and_then(|m| m.get(agent_id))
            .filter(|t| !t.is_empty())
            .cloned()
            .unwrap_or_else(|| format!("subagent {agent_id}"));
        states.push(Snapshot {
            session_key: vkey,
            project,
            title,
            status: if busy {
                RunStatus::Running
            } else {
                RunStatus::Idle
            },
            event_at: iso(*upd),
            provider: Some(DEVIN_PROVIDER.into()),
            path: db_path.clone(),
            ..Default::default()
        });
    }
    for (sid, n) in active_by_parent {
        if let Some(&idx) = by_key.get(&sid) {
            let parent = &mut states[idx];
            if parent.status == RunStatus::Idle {
                parent.status = RunStatus::Running;
                let suffix = format!("sub×{n}");
                parent.doing = if parent.doing.is_empty() {
                    suffix
                } else {
                    clip(&format!("{} · {suffix}", parent.doing), 80)
                };
            }
        }
    }

    if states.len() > MAX_SESSIONS {
        states.sort_by(|a, b| {
            b.event_at
                .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap())
                .cmp(
                    &a.event_at
                        .unwrap_or_else(|| Utc.timestamp_opt(0, 0).unwrap()),
                )
        });
        states.truncate(MAX_SESSIONS);
    }
    states
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use serde_json::json;
    use std::io::Write;
    use std::time::SystemTime;

    fn now() -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64()
    }

    fn write_transcript(dir: &Path, stem: &str, steps: Value) {
        fs::create_dir_all(dir.join("transcripts")).unwrap();
        fs::create_dir_all(dir.join("session_locks")).unwrap();
        let mut f = fs::File::create(dir.join("transcripts").join(format!("{stem}.json"))).unwrap();
        write!(f, "{}", json!({"steps": steps})).unwrap();
        fs::write(dir.join("session_locks").join(format!("{stem}.lock")), "").unwrap();
    }

    #[test]
    fn transcript_with_lock_and_decision_tool_is_waiting_input() {
        let dir = tempfile::tempdir().unwrap();
        write_transcript(
            dir.path(),
            "sess-1",
            json!([
                {"source":"user","message":"fix the bug"},
                {"source":"agent","model_name":"devin-1","metrics":{"prompt_tokens":10,"completion_tokens":5},
                 "message":"checking","tool_calls":[{"function_name":"ask_user_question"}]},
            ]),
        );
        let snaps = scan_devin(dir.path(), now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "sess-1");
        assert_eq!(s.title, "fix the bug");
        assert_eq!(s.status, RunStatus::WaitingInput);
        assert_eq!(s.model, "devin-1");
        assert_eq!(s.tokens_in, Some(10));
        assert_eq!(s.tokens_out, Some(5));
        assert_eq!(s.requests, Some(1));
        assert_eq!(s.provider.as_deref(), Some("cognition"));
    }

    #[test]
    fn transcript_without_lock_is_ended_and_skipped() {
        let dir = tempfile::tempdir().unwrap();
        write_transcript(dir.path(), "sess-1", json!([]));
        fs::remove_file(dir.path().join("session_locks/sess-1.lock")).unwrap();
        assert!(scan_devin(dir.path(), now()).is_empty());
    }

    #[test]
    fn missing_locks_dir_treats_transcripts_as_ended() {
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(dir.path().join("transcripts")).unwrap();
        fs::write(
            dir.path().join("transcripts/s.json"),
            r#"{"steps":[{"source":"user","message":"hi"}]}"#,
        )
        .unwrap();
        assert!(scan_devin(dir.path(), now()).is_empty());
    }

    #[test]
    fn sessions_db_row_without_transcript_is_scanned() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("sessions.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table sessions(id text, title text, working_directory text, \
             last_activity_at real, model text, hidden integer);",
        )
        .unwrap();
        conn.execute(
            "insert into sessions values('sess-db','db title','/tmp/proj',?, 'gpt-x',0)",
            [now()],
        )
        .unwrap();
        drop(conn);
        let snaps = scan_devin(dir.path(), now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "sess-db");
        assert_eq!(snaps[0].project, "proj");
        assert_eq!(snaps[0].title, "db title");
        assert_eq!(snaps[0].model, "gpt-x");
        assert_eq!(snaps[0].status, RunStatus::Running);
    }

    #[test]
    fn stale_sessions_db_row_is_skipped() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("sessions.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table sessions(id text, title text, working_directory text, \
             last_activity_at real, hidden integer);",
        )
        .unwrap();
        conn.execute(
            "insert into sessions values('old','t','/tmp',?,0)",
            [now() - 3600.0],
        )
        .unwrap();
        drop(conn);
        assert!(scan_devin(dir.path(), now()).is_empty());
    }

    /// 실제 devin CLI transcript에서 추출한 fixture — 스키마/필드명이 실데이터와 동일.
    const REAL_TRANSCRIPT: &str = include_str!("../tests/fixtures/devin_transcript_sample.json");

    /// fixture transcript + 실제 sessions.db 스키마를 조합해 live 세션으로 스캔.
    #[test]
    fn real_fixture_with_live_db_schema_scans_as_running_session() {
        let dir = tempfile::tempdir().unwrap();
        write_transcript_raw(dir.path(), "fixture-session", REAL_TRANSCRIPT);
        let db = dir.path().join("sessions.db");
        let conn = Connection::open(&db).unwrap();
        // 실제 ~/.local/share/devin/cli/sessions.db의 CREATE TABLE 그대로.
        conn.execute_batch(
            "CREATE TABLE sessions (
              id TEXT PRIMARY KEY,
              working_directory TEXT NOT NULL,
              backend_type TEXT NOT NULL,
              model TEXT NOT NULL,
              agent_mode TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              last_activity_at INTEGER NOT NULL, title TEXT,
              main_chain_id INTEGER, shell_last_seen_index INTEGER DEFAULT 0,
              cogs_json TEXT, workspace_dirs TEXT,
              hidden INTEGER NOT NULL DEFAULT 0, metadata TEXT);
             CREATE TABLE subagent_heads (
                session_id    TEXT    NOT NULL,
                agent_id      TEXT    NOT NULL,
                chain_node_id INTEGER NOT NULL,
                updated_at    INTEGER NOT NULL,
                PRIMARY KEY (session_id, agent_id));",
        )
        .unwrap();
        conn.execute(
            "INSERT INTO sessions (id, working_directory, backend_type, model, \
             agent_mode, created_at, last_activity_at, title, hidden) \
             VALUES ('fixture-session','/tmp/fixture-project','cli','', \
             'normal',?,?,'',0)",
            [now() as i64 - 60, now() as i64],
        )
        .unwrap();
        drop(conn);

        let snaps = scan_devin(dir.path(), now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "fixture-session");
        assert_eq!(s.status, RunStatus::Running);
        assert_eq!(s.project, "fixture-project");
        // transcript가 db 행의 빈 model을 실제 모델로 채운다.
        assert_eq!(s.model, "swe-2-flash-medium");
        assert_eq!(s.tokens_in, Some(905771));
    }

    fn write_transcript_raw(dir: &Path, stem: &str, raw: &str) {
        fs::create_dir_all(dir.join("transcripts")).unwrap();
        fs::create_dir_all(dir.join("session_locks")).unwrap();
        fs::write(dir.join("transcripts").join(format!("{stem}.json")), raw).unwrap();
        fs::write(dir.join("session_locks").join(format!("{stem}.lock")), "").unwrap();
    }

    /// 실제 `~/.local/share/devin/cli`를 스캔해 현재 세션 상태를 관측한다.
    /// `cargo test -p ac-sources live_devin -- --ignored --nocapture`
    #[test]
    #[ignore = "requires live devin cli data"]
    fn live_devin_root_scan_reports_current_sessions() {
        let home = std::env::var("HOME").unwrap();
        let root = Path::new(&home).join(".local/share/devin/cli");
        if !root.is_dir() {
            eprintln!("skip: {} not found", root.display());
            return;
        }
        // 두 번 스캔해 mtime/상태 변화를 관측한다.
        for round in 0..2 {
            let snaps = scan_devin(&root, now());
            eprintln!("--- scan {round}: {} sessions ---", snaps.len());
            for s in &snaps {
                eprintln!(
                    "{:<40} {:<14?} model={:<22} tokens={:?}/{:?} doing={}",
                    s.session_key,
                    s.status,
                    s.model,
                    s.tokens_in,
                    s.tokens_out,
                    s.doing.chars().take(50).collect::<String>()
                );
            }
            std::thread::sleep(std::time::Duration::from_secs(3));
        }
        let snaps = scan_devin(&root, now());
        assert!(!snaps.is_empty(), "live devin root should have sessions");
    }

    #[test]
    fn subagent_head_becomes_virtual_session_and_promotes_parent() {
        let dir = tempfile::tempdir().unwrap();
        // 부모는 sessions.db에만 존재 — last_activity_at이 100초 전이라 rest(Idle).
        let db = dir.path().join("sessions.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "create table sessions(id text, title text, working_directory text, \
             last_activity_at real, hidden integer); \
             create table subagent_heads(session_id text, agent_id text, updated_at real);",
        )
        .unwrap();
        conn.execute(
            "insert into sessions values('parent-1','p','/tmp',?,0)",
            [now() - 100.0],
        )
        .unwrap();
        conn.execute(
            "insert into subagent_heads values('parent-1','abcd1234',?)",
            [now()],
        )
        .unwrap();
        drop(conn);
        let snaps = scan_devin(dir.path(), now());
        assert_eq!(snaps.len(), 2);
        let sub = snaps
            .iter()
            .find(|s| s.session_key == "parent-1:sub:abcd1234")
            .unwrap();
        assert_eq!(sub.status, RunStatus::Running);
        assert!(sub.title.starts_with("subagent"));
        let parent = snaps.iter().find(|s| s.session_key == "parent-1").unwrap();
        assert_eq!(parent.status, RunStatus::Running);
        assert!(parent.doing.contains("sub×1"));
    }
}
