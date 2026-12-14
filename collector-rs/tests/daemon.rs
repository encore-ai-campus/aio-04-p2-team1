//! 데몬 1사이클 계약 — 스캔→스풀→배치 전송, 백오프, status.

use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

use agentcenter_collector::config::Config;
use agentcenter_collector::daemon::{Daemon, ScanSource};
use agentcenter_collector::events::Event;
use agentcenter_collector::spool::Spool;
use anyhow::{bail, Result};
use serde_json::{json, Value};

/// 목 서버가 기록한 요청 1건.
#[derive(Debug, Clone)]
struct Request {
    method: String,
    path: String,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Request {
    fn json(&self) -> Value {
        serde_json::from_slice(&self.body).expect("요청 본문이 JSON이어야 한다")
    }

    fn batch_events(&self) -> Vec<Value> {
        self.json()
            .get("events")
            .and_then(Value::as_array)
            .cloned()
            .expect("events 배열")
    }
}

/// `status`로 응답하는 목 서버 — 모든 경로에 같은 응답을 준다.
fn mock_server(status: u16, body: &'static str) -> (String, Arc<Mutex<Vec<Request>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("목 서버 바인딩 실패");
    let addr = listener.local_addr().expect("목 서버 주소");
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&recorded);

    thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            if let Some(request) = read_request(&mut stream) {
                sink.lock().expect("요청 기록 락").push(request);
            }
            let response = format!(
                "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = stream.write_all(response.as_bytes());
            let _ = stream.flush();
        }
    });

    (format!("http://{addr}"), recorded)
}

fn read_request(stream: &mut std::net::TcpStream) -> Option<Request> {
    stream
        .set_read_timeout(Some(std::time::Duration::from_secs(5)))
        .ok()?;
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        let read = stream.read(&mut chunk).ok()?;
        if read == 0 {
            break;
        }
        buffer.extend_from_slice(&chunk[..read]);
        if let Some(head) = find_headers_end(&buffer) {
            let head_text = String::from_utf8_lossy(&buffer[..head]).to_string();
            let mut lines = head_text.split("\r\n");
            let request_line = lines.next()?;
            let mut parts = request_line.split_whitespace();
            let method = parts.next()?.to_string();
            let path = parts.next()?.to_string();
            let mut headers = Vec::new();
            for line in lines {
                if let Some((key, value)) = line.split_once(':') {
                    headers.push((key.trim().to_string(), value.trim().to_string()));
                }
            }
            let length = headers
                .iter()
                .find(|(key, _)| key.eq_ignore_ascii_case("content-length"))
                .and_then(|(_, value)| value.parse::<usize>().ok())
                .unwrap_or(0);
            let body_start = head + 4;
            while buffer.len() < body_start + length {
                let read = stream.read(&mut chunk).ok()?;
                if read == 0 {
                    break;
                }
                buffer.extend_from_slice(&chunk[..read]);
            }
            return Some(Request {
                method,
                path,
                headers,
                body: buffer[body_start..].to_vec(),
            });
        }
    }
    None
}

fn find_headers_end(buffer: &[u8]) -> Option<usize> {
    buffer.windows(4).position(|window| window == b"\r\n\r\n")
}

fn config(base_url: &str, spool_dir: PathBuf) -> Config {
    Config {
        server_url: base_url.to_string(),
        token: "test-token".to_string(),
        batch_size: 200,
        spool_dir,
        poll_secs: 1,
    }
}

fn event(id: &str, session: &str) -> Event {
    Event {
        id: id.to_string(),
        event_type: "session_start".to_string(),
        occurred_at: "2026-12-09T00:00:00.000Z".to_string(),
        payload: json!({"session_id": session, "title": "demo"}),
    }
}

/// 이벤트 2건을 내보내는 가짜 소스.
struct FakeSource {
    key: &'static str,
    calls: Arc<AtomicUsize>,
}

impl ScanSource for FakeSource {
    fn key(&self) -> &'static str {
        self.key
    }

    fn scan(&mut self, _now: f64) -> Result<Vec<Event>> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        Ok(vec![event("e1", "s1"), event("e2", "s1")])
    }
}

/// 항상 실패하는 가짜 소스.
struct FailingSource {
    key: &'static str,
    calls: Arc<AtomicUsize>,
}

impl ScanSource for FailingSource {
    fn key(&self) -> &'static str {
        self.key
    }

    fn scan(&mut self, _now: f64) -> Result<Vec<Event>> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        bail!("scan exploded")
    }
}

fn spool_stats(cfg: &Config) -> (usize, usize) {
    let spool = Spool::open(&cfg.spool_dir, 0, 0).expect("스풀 열기");
    let stats = spool.stats().expect("스풀 통계");
    (stats.items, spool.pending().expect("스풀 목록").len())
}

#[test]
fn run_once_scans_enqueues_and_acks() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, recorded) = mock_server(
        200,
        r#"{"results":[{"status":"accepted"},{"status":"accepted"}]}"#,
    );
    let cfg = config(&base, dir.path().join("spool"));
    let calls = Arc::new(AtomicUsize::new(0));
    let source = FakeSource {
        key: "claude",
        calls: Arc::clone(&calls),
    };
    let mut daemon = Daemon::new(cfg.clone(), vec![Box::new(source)]).expect("데몬 생성");

    let sent = daemon.run_once().expect("1사이클");
    assert_eq!(sent, 2);
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(spool_stats(&cfg), (0, 0), "수용된 배치는 ack되어야 한다");

    let requests = recorded.lock().expect("요청 기록 락");
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].method, "POST");
    assert_eq!(requests[0].path, "/api/v1/events/batch");
    assert_eq!(
        requests[0]
            .headers
            .iter()
            .find(|(key, _)| key.eq_ignore_ascii_case("Authorization"))
            .map(|(_, value)| value.as_str()),
        Some("Bearer test-token")
    );
    let idem = requests[0]
        .headers
        .iter()
        .find(|(key, _)| key.eq_ignore_ascii_case("Idempotency-Key"))
        .map(|(_, value)| value.as_str())
        .expect("Idempotency-Key 헤더가 있어야 한다");
    // 회귀 방지: 배치 id가 seq 파생(`spool-…`)으로 되돌아가면 여기서 실패한다.
    assert_eq!(idem.len(), 36, "uuid v4 형식이어야 한다: {idem}");
    assert_eq!(
        idem.matches('-').count(),
        4,
        "uuid v4 형식이어야 한다: {idem}"
    );
    assert_eq!(&idem[14..15], "4", "uuid v4 형식이어야 한다: {idem}");
    let events = requests[0].batch_events();
    assert_eq!(events.len(), 2);
    assert_eq!(events[0]["kind"], "session_start");
    assert_eq!(events[0]["session_id"], "s1");
}

#[test]
fn run_once_preserves_spool_on_server_error() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, _recorded) = mock_server(500, r#"{"error":"boom"}"#);
    let cfg = config(&base, dir.path().join("spool"));
    let calls = Arc::new(AtomicUsize::new(0));
    let source = FakeSource {
        key: "claude",
        calls,
    };
    let mut daemon = Daemon::new(cfg.clone(), vec![Box::new(source)]).expect("데몬 생성");

    assert_eq!(daemon.run_once().expect("1사이클"), 0);
    let (items, pending) = spool_stats(&cfg);
    assert_eq!(items, 1, "실패한 배치는 스풀에 남아야 한다");
    assert_eq!(pending, 1);
}

#[test]
fn run_once_preserves_spool_on_rejected() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, _recorded) = mock_server(400, r#"{"error":"bad request"}"#);
    let cfg = config(&base, dir.path().join("spool"));
    let source = FakeSource {
        key: "claude",
        calls: Arc::new(AtomicUsize::new(0)),
    };
    let mut daemon = Daemon::new(cfg.clone(), vec![Box::new(source)]).expect("데몬 생성");

    assert_eq!(daemon.run_once().expect("1사이클"), 0);
    assert_eq!(spool_stats(&cfg).0, 1, "4xx는 ack하지 않고 보류한다");
}

#[test]
fn run_forever_stops_after_max_cycles() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, recorded) = mock_server(200, r#"{"results":[]}"#);
    let cfg = config(&base, dir.path().join("spool"));
    let calls = Arc::new(AtomicUsize::new(0));
    let source = FakeSource {
        key: "claude",
        calls: Arc::clone(&calls),
    };
    let mut daemon = Daemon::new(cfg, vec![Box::new(source)]).expect("데몬 생성");

    let started = std::time::Instant::now();
    daemon.run_forever(Some(1)).expect("1사이클 루프");
    assert!(
        started.elapsed().as_secs() < 5,
        "마지막 사이클 뒤 대기 금지"
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1);

    let requests = recorded.lock().expect("요청 기록 락");
    assert!(
        requests
            .iter()
            .any(|request| request.path == "/api/v1/events/batch"),
        "배치 전송이 있어야 한다: {requests:?}"
    );
}

#[test]
fn status_reports_source_marks_and_spool_stats() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, _recorded) = mock_server(500, r#"{"error":"boom"}"#);
    let cfg = config(&base, dir.path().join("spool"));
    let calls = Arc::new(AtomicUsize::new(0));
    let source = FailingSource {
        key: "codex",
        calls: Arc::clone(&calls),
    };
    let mut daemon = Daemon::new(cfg.clone(), vec![Box::new(source)]).expect("데몬 생성");

    daemon.run_once().expect("1사이클");
    let status = daemon.status();
    assert_eq!(status["sources"]["codex"]["failures"], 1);
    assert!(status["sources"]["codex"]["last_error"]
        .as_str()
        .expect("last_error 문자열")
        .contains("scan exploded"));
    assert_eq!(status["spool"]["items"], 0);
    assert!(status["spool"]["bytes"].is_number());
    assert_eq!(status["poll_secs"], 1);

    // 백오프 — 즉시 재호출은 스캔을 건너뛴다.
    daemon.run_once().expect("2사이클");
    assert_eq!(calls.load(Ordering::SeqCst), 1, "백오프 중에는 재스캔 금지");
}
