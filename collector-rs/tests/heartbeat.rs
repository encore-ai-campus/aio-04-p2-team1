//! 하트비트 POST 계약 — 헤더·본문 필드, 응답 분류.

use std::io::{Read, Write};
use std::net::TcpListener;
use std::sync::{Arc, Mutex};
use std::thread;

use agentcenter_collector::config::Config;
use agentcenter_collector::heartbeat::{self, Heartbeat};
use agentcenter_collector::http::PostOutcome;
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
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
    }

    fn json(&self) -> Value {
        serde_json::from_slice(&self.body).expect("요청 본문이 JSON이어야 한다")
    }
}

/// `status`로 응답하는 목 서버를 띄운다. 요청 기록은 공유 벡터로 돌려준다.
fn mock_server(status: u16, body: &'static str) -> (String, Arc<Mutex<Vec<Request>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("목 서버 바인딩 실패");
    let addr = listener.local_addr().expect("목 서버 주소");
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&recorded);

    thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let request = read_request(&mut stream);
            if let Some(request) = request {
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

/// HTTP/1.1 요청 1건을 읽는다.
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

fn config(base_url: &str, spool_dir: std::path::PathBuf) -> Config {
    Config {
        server_url: base_url.to_string(),
        token: "test-token".to_string(),
        batch_size: 200,
        spool_dir,
        poll_secs: 1,
    }
}

fn heartbeat() -> Heartbeat {
    Heartbeat {
        sessions: 3,
        spool_items: 2,
        version: "9.9.9".to_string(),
        marks: json!({"claude": {"last_success": 1700000000.0}}),
    }
}

#[test]
fn send_posts_headers_and_body_fields() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, recorded) = mock_server(200, r#"{"ok":true}"#);
    let cfg = config(&base, dir.path().join("spool"));

    let outcome = heartbeat::send(&cfg, &heartbeat());
    assert_eq!(
        outcome,
        PostOutcome::Accepted {
            accepted: 1,
            rejected: 0
        }
    );

    let requests = recorded.lock().expect("요청 기록 락");
    assert_eq!(requests.len(), 1);
    let request = &requests[0];
    assert_eq!(request.method, "POST");
    assert_eq!(request.path, "/api/v1/heartbeats");
    assert_eq!(request.header("Authorization"), Some("Bearer test-token"));
    assert_eq!(request.header("X-Collector-Version"), Some("9.9.9"));

    let body = request.json();
    assert_eq!(body["sessions"], 3);
    assert_eq!(body["spool_items"], 2);
    assert_eq!(body["version"], "9.9.9");
    assert_eq!(body["marks"]["claude"]["last_success"], 1700000000.0);
    // 토큰은 본문에 절대 나가지 않는다.
    assert!(!request.body.windows(10).any(|w| w == b"test-token"));
}

#[test]
fn send_classifies_server_error_as_retryable() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, _recorded) = mock_server(500, r#"{"error":"boom"}"#);
    let cfg = config(&base, dir.path().join("spool"));

    match heartbeat::send(&cfg, &heartbeat()) {
        PostOutcome::Retryable { status, .. } => assert_eq!(status, Some(500)),
        other => panic!("500은 Retryable이어야 한다: {other:?}"),
    }
}

#[test]
fn send_classifies_client_error_as_rejected() {
    let dir = tempfile::tempdir().expect("임시 디렉터리");
    let (base, _recorded) = mock_server(403, r#"{"error":"forbidden"}"#);
    let cfg = config(&base, dir.path().join("spool"));

    match heartbeat::send(&cfg, &heartbeat()) {
        PostOutcome::Rejected { status, .. } => assert_eq!(status, 403),
        other => panic!("403은 Rejected이어야 한다: {other:?}"),
    }
}
