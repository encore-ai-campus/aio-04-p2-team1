//! Gemini / 로컬 SQLite 소스 계약 테스트 — 실제 jsonl/SQLite 픽스처.

use std::fs;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use agentcenter_collector::events::Event;
use agentcenter_collector::sources::gemini::GeminiSource;
use agentcenter_collector::sources::sqlite_sources::SqliteSource;
use agentcenter_collector::sources::{ScanCtx, SessionSource};
use rusqlite::Connection;
use tempfile::TempDir;

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock")
        .as_secs_f64()
}

fn ctx(now: f64) -> ScanCtx<'static> {
    ScanCtx {
        now,
        org_id: "org-test".to_string(),
        collector_version: "0.2.0",
    }
}

fn write(path: &Path, content: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("create parent");
    }
    fs::write(path, content).expect("write fixture");
}

fn of_type<'a>(events: &'a [Event], etype: &str) -> Vec<&'a Event> {
    events
        .iter()
        .filter(|event| event.event_type == etype)
        .collect()
}

fn gemini_transcript() -> String {
    [
        r#"{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT","status":"DONE","created_at":"2026-12-09T10:00:00Z","content":"<USER_REQUEST>\nFix parser bug\n</USER_REQUEST>"}"#,
        r#"{"step_index":1,"source":"MODEL","type":"PLANNER_RESPONSE","status":"DONE","created_at":"2026-12-09T10:00:01Z","model":"gemini-test-model","input_tokens":100,"cache_read_tokens":20,"output_tokens":30,"content":"Reading the parser","tool_calls":[{"name":"run_command","args":{"CommandLine":"cargo test"}}]}"#,
        r#"{"step_index":2,"source":"MODEL","type":"GENERIC","status":"DONE","created_at":"2026-12-09T10:00:02Z","content":"tests passed"}"#,
    ]
    .join("\n")
        + "\n"
}

/// 1) Gemini jsonl → session_started + usage_reported + run_step, sessionId 추출.
#[test]
fn gemini_emits_session_usage_and_step() {
    let temp = TempDir::new().expect("tempdir");
    let brain = temp.path().join("brain");
    write(
        &brain
            .join("sess-g1")
            .join(".system_generated")
            .join("logs")
            .join("transcript.jsonl"),
        &gemini_transcript(),
    );

    let source = GeminiSource::new(brain.clone());
    assert_eq!(source.discover(), vec![brain.clone()]);
    let events = source.scan(&ctx(now_secs())).expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["session_id"], "sess-g1");
    assert_eq!(started[0].payload["status"], "running");
    assert_eq!(started[0].payload["title"], "Fix parser bug");
    assert_eq!(started[0].payload["response_model"], "gemini-test-model");

    let usage = of_type(&events, "usage_reported");
    assert_eq!(usage.len(), 1);
    assert_eq!(usage[0].payload["usage"]["input_tokens"], 100);
    assert_eq!(usage[0].payload["usage"]["output_tokens"], 30);
    assert_eq!(usage[0].payload["usage"]["cached_tokens"], 20);

    let steps = of_type(&events, "run_step");
    assert_eq!(steps.len(), 1);
    assert_eq!(steps[0].payload["name"], "run_command");
    assert_eq!(steps[0].payload["status"], "completed");
    assert_eq!(steps[0].payload["session_id"], "sess-g1");
}

/// 2) 빈 디렉터리 → 0건, 오류 없음.
#[test]
fn gemini_empty_directory_is_quiet() {
    let temp = TempDir::new().expect("tempdir");
    let brain = temp.path().join("brain");
    fs::create_dir_all(&brain).expect("mkdir");

    let events = GeminiSource::new(brain)
        .scan(&ctx(now_secs()))
        .expect("scan");
    assert!(events.is_empty());
}

/// 3) opencode SQLite → 세션·토큰 이벤트.
#[test]
fn sqlite_opencode_emits_session_and_usage() {
    let temp = TempDir::new().expect("tempdir");
    let root = temp.path().join("opencode");
    fs::create_dir_all(&root).expect("mkdir");
    let now = now_secs();
    let now_ms = (now * 1000.0) as i64;
    {
        let conn = Connection::open(root.join("opencode.db")).expect("open db");
        conn.pragma_update(None, "journal_mode", "WAL")
            .expect("wal");
        conn.execute_batch(
            "CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                title TEXT,
                directory TEXT,
                model TEXT,
                time_updated INTEGER,
                tokens_input INTEGER,
                tokens_output INTEGER,
                time_busy INTEGER,
                time_idle INTEGER
            );",
        )
        .expect("schema");
        conn.execute(
            "INSERT INTO session_v2 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            rusqlite::params![
                "ses-oc1",
                "Fix the login flow",
                "/tmp/proj-dir",
                r#"{"id":"glm-5","providerID":"opencode"}"#,
                now_ms,
                120,
                45,
                now_ms - 1_000,
                now_ms - 2_000,
            ],
        )
        .expect("insert");
    }

    let source = SqliteSource::new(vec![root.clone()]);
    assert_eq!(source.discover(), vec![root]);
    let events = source.scan(&ctx(now)).expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["session_id"], "ses-oc1");
    assert_eq!(started[0].payload["client_name"], "opencode");
    assert_eq!(started[0].payload["status"], "running");
    assert_eq!(started[0].payload["project"], "proj-dir");
    assert_eq!(started[0].payload["response_model"], "glm-5");

    let usage = of_type(&events, "usage_reported");
    assert_eq!(usage.len(), 1);
    assert_eq!(usage[0].payload["usage"]["input_tokens"], 120);
    assert_eq!(usage[0].payload["usage"]["output_tokens"], 45);
}

/// 4) 존재하지 않는 DB 경로 → 0건(패닉 없음).
#[test]
fn sqlite_missing_path_is_quiet() {
    let temp = TempDir::new().expect("tempdir");
    let missing = temp.path().join("not-here");
    let source = SqliteSource::new(vec![missing]);

    assert!(source.discover().is_empty());
    let events = source.scan(&ctx(now_secs())).expect("scan");
    assert!(events.is_empty());
}

/// 5) crush SQLite 픽스처 → 이벤트 생성, 긴 제목/본문은 clip(60자).
#[test]
fn sqlite_crush_clips_long_text() {
    let temp = TempDir::new().expect("tempdir");
    let root = temp.path().join("crush");
    let project = temp.path().join("demo-project");
    let crush_dir = project.join(".crush");
    fs::create_dir_all(&crush_dir).expect("mkdir");
    write(
        &root.join("projects.json"),
        &serde_json::json!([{"path": project.to_string_lossy(), "data_dir": ".crush"}]).to_string(),
    );
    let now = now_secs();
    let long_title = "x".repeat(200);
    {
        let conn = Connection::open(crush_dir.join("crush.db")).expect("open db");
        conn.execute_batch(
            "CREATE TABLE sessions (
                id TEXT,
                title TEXT,
                updated_at INTEGER,
                parent_session_id TEXT,
                prompt_tokens INTEGER,
                completion_tokens INTEGER
            );",
        )
        .expect("schema");
        conn.execute(
            "INSERT INTO sessions VALUES (?1, ?2, ?3, NULL, 10, 5)",
            rusqlite::params!["sess-crush1", long_title, (now * 1000.0) as i64 / 1000],
        )
        .expect("insert");
    }

    let events = SqliteSource::new(vec![root]).scan(&ctx(now)).expect("scan");
    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["client_name"], "crush");
    assert_eq!(started[0].payload["project"], "demo-project");

    let title = started[0].payload["title"].as_str().expect("title");
    assert_eq!(title.chars().count(), 60, "긴 제목은 60자로 clip");
    assert!(title.chars().all(|ch| ch == 'x'));

    let usage = of_type(&events, "usage_reported");
    assert_eq!(usage.len(), 1);
    assert_eq!(usage[0].payload["usage"]["input_tokens"], 10);
    assert_eq!(usage[0].payload["usage"]["output_tokens"], 5);
}
