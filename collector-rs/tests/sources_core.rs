//! 세션 소스 스캐너 계약 테스트 — 실제 jsonl/SQLite 픽스처로 검증한다.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use agentcenter_collector::events::Event;
use agentcenter_collector::sources::claude::ClaudeSource;
use agentcenter_collector::sources::codex::CodexSource;
use agentcenter_collector::sources::{ScanCtx, SessionSource};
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

fn set_age(path: &Path, seconds: u64) {
    let file = fs::File::options().write(true).open(path).expect("open");
    let modified = SystemTime::now()
        .checked_sub(Duration::from_secs(seconds))
        .expect("time");
    file.set_modified(modified).expect("set mtime");
}

fn of_type<'a>(events: &'a [Event], etype: &str) -> Vec<&'a Event> {
    events
        .iter()
        .filter(|event| event.event_type == etype)
        .collect()
}

fn claude_fixture() -> String {
    [
        r#"{"type":"user","sessionId":"sess-1","cwd":"/tmp/demo-project","timestamp":"2026-12-09T10:00:00Z","message":{"role":"user","content":"Fix the failing test"}}"#,
        r#"{"type":"assistant","sessionId":"sess-1","timestamp":"2026-12-09T10:00:01Z","message":{"model":"claude-sonnet-4","content":[{"type":"text","text":"Running the test"},{"type":"tool_use","id":"tu-1","name":"Bash","input":{"command":"cargo test"}}],"usage":{"input_tokens":100,"output_tokens":20,"cache_read_input_tokens":5}}}"#,
        r#"{"type":"user","sessionId":"sess-1","timestamp":"2026-12-09T10:00:02Z","message":{"content":[{"type":"tool_result","tool_use_id":"tu-1","content":[{"type":"text","text":"tests passed"}],"is_error":false}]}}"#,
    ]
    .join("\n")
        + "\n"
}

/// 1) session_started 1건 + run_step, sessionId/status 판정.
#[test]
fn claude_emits_session_started_and_run_step() {
    let temp = TempDir::new().expect("tempdir");
    let projects = temp.path().join("projects");
    let transcript = projects.join("-tmp-demo-project").join("sess-1.jsonl");
    write(&transcript, &claude_fixture());

    let source = ClaudeSource::new(projects);
    let events = source.scan(&ctx(now_secs())).expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["session_id"], "sess-1");
    assert_eq!(started[0].payload["status"], "running");
    assert_eq!(started[0].payload["title"], "Fix the failing test");
    assert_eq!(started[0].payload["project"], "demo-project");

    let steps = of_type(&events, "run_step");
    assert_eq!(steps.len(), 1);
    assert_eq!(steps[0].payload["name"], "Bash");
    assert_eq!(steps[0].payload["status"], "completed");
    assert_eq!(steps[0].payload["step_key"], "tu-1");
    assert_eq!(steps[0].payload["duration_ms"], 1000);
}

/// 2) tool_use → tool_call, tool_result → tool_result.
#[test]
fn claude_emits_tool_call_and_result() {
    let temp = TempDir::new().expect("tempdir");
    let projects = temp.path().join("projects");
    write(
        &projects.join("-tmp-demo-project").join("sess-1.jsonl"),
        &claude_fixture(),
    );

    let events = ClaudeSource::new(projects)
        .scan(&ctx(now_secs()))
        .expect("scan");

    let calls = of_type(&events, "tool_call");
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].payload["name"], "Bash");
    assert_eq!(calls[0].payload["tool_use_id"], "tu-1");

    let results = of_type(&events, "tool_result");
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].payload["status"], "completed");
    assert_eq!(results[0].payload["tool_use_id"], "tu-1");
    assert_eq!(results[0].payload["result_summary"], "tests passed");
}

/// 3) `~/.claude/sessions/*.json`의 실행 중 세션이 recency를 끌어올린다.
#[test]
fn claude_sessions_dir_reflects_running_session() {
    let temp = TempDir::new().expect("tempdir");
    let projects = temp.path().join("projects");
    let transcript = projects.join("-tmp-demo-project").join("sess-1.jsonl");
    write(&transcript, &claude_fixture());
    // idle 창(45s) 밖, 종료 창(600s) 안 → 파일만 보면 idle.
    set_age(&transcript, 120);
    write(
        &temp.path().join("sessions").join("sess-1.json"),
        r#"{"sessionId":"sess-1","pid":1234}"#,
    );

    let events = ClaudeSource::new(projects)
        .scan(&ctx(now_secs()))
        .expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["status"], "running");
}

fn codex_fixture() -> String {
    [
        r#"{"timestamp":"2026-12-09T10:00:00Z","type":"session_meta","payload":{"id":"thread-1","originator":"codex_cli_rs","cwd":"/tmp/codex-project"}}"#,
        r#"{"timestamp":"2026-12-09T10:00:00Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"do the thing"}]}}"#,
        r#"{"timestamp":"2026-12-09T10:00:01Z","type":"response_item","payload":{"type":"function_call","name":"shell","call_id":"call-1","arguments":"{}"}}"#,
        r#"{"timestamp":"2026-12-09T10:00:02Z","type":"response_item","payload":{"type":"function_call_output","call_id":"call-1","output":"hello"}}"#,
        r#"{"timestamp":"2026-12-09T10:00:03Z","type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":120,"output_tokens":30,"cached_input_tokens":10}}}}"#,
    ]
    .join("\n")
        + "\n"
}

/// 4) Codex jsonl 세션 파싱 + 사용량(tokens) 추출 + call/output 단계.
#[test]
fn codex_parses_jsonl_and_usage() {
    let temp = TempDir::new().expect("tempdir");
    let root = temp.path().join("codex").join("sessions");
    let rollout = root
        .join("2026")
        .join("12")
        .join("09")
        .join("rollout-2026-12-09T10-00-00-11111111-1111-1111-1111-111111111111.jsonl");
    write(&rollout, &codex_fixture());

    let events = CodexSource::new(root).scan(&ctx(now_secs())).expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(
        started[0].payload["session_id"],
        "11111111-1111-1111-1111-111111111111"
    );
    assert_eq!(started[0].payload["project"], "codex-project");
    assert_eq!(started[0].payload["title"], "do the thing");

    let usage = of_type(&events, "usage_reported");
    assert_eq!(usage.len(), 1);
    assert_eq!(usage[0].payload["usage"]["input_tokens"], 120);
    assert_eq!(usage[0].payload["usage"]["output_tokens"], 30);
    assert_eq!(usage[0].payload["usage"]["cached_tokens"], 10);

    let steps = of_type(&events, "run_step");
    assert_eq!(steps.len(), 1);
    assert_eq!(steps[0].payload["step_key"], "call-1");
    assert_eq!(steps[0].payload["status"], "completed");
    assert_eq!(steps[0].payload["result_summary"], "hello");
    assert_eq!(of_type(&events, "tool_call").len(), 1);
    assert_eq!(of_type(&events, "tool_result").len(), 1);
}

/// 5) Codex sqlite `local_thread_catalog` 읽기(픽스처 DB).
#[test]
fn codex_reads_sqlite_catalog() {
    let temp = TempDir::new().expect("tempdir");
    let codex = temp.path().join("codex");
    let root = codex.join("sessions");
    fs::create_dir_all(&root).expect("sessions dir");
    let sqlite_dir = codex.join("sqlite");
    fs::create_dir_all(&sqlite_dir).expect("sqlite dir");
    let db_path = sqlite_dir.join("codex.db");
    let conn = rusqlite::Connection::open(&db_path).expect("open db");
    conn.execute_batch(
        "CREATE TABLE local_thread_catalog (
            thread_id TEXT PRIMARY KEY,
            display_title TEXT,
            cwd TEXT,
            source_kind TEXT,
            source_recency_at REAL,
            missing_candidate INTEGER NOT NULL DEFAULT 0
        );",
    )
    .expect("schema");
    conn.execute(
        "INSERT INTO local_thread_catalog \
         (thread_id, display_title, cwd, source_kind, source_recency_at, missing_candidate) \
         VALUES (?1, ?2, ?3, ?4, ?5, 0)",
        rusqlite::params![
            "thread-desktop",
            "Desktop thread",
            "/tmp/desk-project",
            "chatgpt",
            now_secs(),
        ],
    )
    .expect("insert");
    drop(conn);

    let events = CodexSource::new(root).scan(&ctx(now_secs())).expect("scan");

    let started = of_type(&events, "session_started");
    assert_eq!(started.len(), 1);
    assert_eq!(started[0].payload["session_id"], "thread-desktop");
    assert_eq!(started[0].payload["title"], "Desktop thread");
    assert_eq!(started[0].payload["project"], "desk-project");
    assert_eq!(started[0].event_type, "session_started");
}

/// 6) 빈 디렉터리 → 이벤트 0, 오류 0.
#[test]
fn empty_roots_yield_no_events() {
    let temp = TempDir::new().expect("tempdir");
    let claude_root = temp.path().join("claude");
    let codex_root = temp.path().join("codex");
    fs::create_dir_all(&claude_root).expect("claude dir");
    fs::create_dir_all(&codex_root).expect("codex dir");
    let context = ctx(now_secs());

    let claude_events = ClaudeSource::new(claude_root)
        .scan(&context)
        .expect("claude");
    let codex_events = CodexSource::new(codex_root).scan(&context).expect("codex");

    assert!(claude_events.is_empty());
    assert!(codex_events.is_empty());
}

/// 추가) discover는 각 소스의 스캔 루트를 그대로 돌려준다.
#[test]
fn discover_returns_root() {
    let root = PathBuf::from("/tmp/agentcenter-discover");
    assert_eq!(
        ClaudeSource::new(root.clone()).discover(),
        vec![root.clone()]
    );
    assert_eq!(CodexSource::new(root.clone()).discover(), vec![root]);
}
