//! `post_batch` 계약 테스트 — 실제 TCP 목 서버로 헤더·본문·응답 분류를 검증한다.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::mpsc;
use std::thread::JoinHandle;

use agentcenter_collector::config::Config;
use agentcenter_collector::http::{self, PostOutcome};
use serde_json::json;

struct Captured {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body: String,
}

fn config_for(base_url: &str) -> Config {
    Config {
        server_url: base_url.to_string(),
        token: "test-token".to_string(),
        batch_size: 200,
        spool_dir: PathBuf::from("/tmp/agentcenter-test-spool"),
        poll_secs: 15,
    }
}

/// 1회 요청을 받고 고정 응답을 돌려주는 목 서버. (base_url, 캡처 수신자, 스레드)
fn serve_once(
    status: u16,
    body: &'static str,
) -> (String, mpsc::Receiver<Captured>, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind mock server");
    let addr = listener.local_addr().expect("mock addr");
    let (tx, rx) = mpsc::channel();

    let handle = std::thread::spawn(move || {
        let (stream, _) = listener.accept().expect("accept request");
        let mut reader = BufReader::new(stream.try_clone().expect("clone stream"));

        let mut request_line = String::new();
        reader.read_line(&mut request_line).expect("request line");
        let mut parts = request_line.split_whitespace();
        let method = parts.next().unwrap_or_default().to_string();
        let path = parts.next().unwrap_or_default().to_string();

        let mut headers = HashMap::new();
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).expect("header line");
            let line = line.trim_end_matches(['\r', '\n']);
            if line.is_empty() {
                break;
            }
            if let Some((key, value)) = line.split_once(':') {
                headers.insert(key.trim().to_ascii_lowercase(), value.trim().to_string());
            }
        }

        let len: usize = headers
            .get("content-length")
            .and_then(|v| v.parse().ok())
            .unwrap_or(0);
        let mut buf = vec![0u8; len];
        reader.read_exact(&mut buf).expect("request body");
        tx.send(Captured {
            method,
            path,
            headers,
            body: String::from_utf8(buf).expect("utf-8 body"),
        })
        .expect("capture request");

        let reason = match status {
            200 => "OK",
            302 => "Found",
            400 => "Bad Request",
            409 => "Conflict",
            429 => "Too Many Requests",
            500 => "Internal Server Error",
            _ => "Status",
        };
        let response = format!(
            "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let mut stream = stream;
        stream
            .write_all(response.as_bytes())
            .expect("write response");
        stream.flush().expect("flush response");
    });

    (format!("http://{addr}"), rx, handle)
}

#[test]
fn sends_required_headers_and_wraps_events() {
    let (base, rx, handle) = serve_once(200, r#"{"results":[{"status":"accepted"}]}"#);
    let cfg = config_for(&base);
    let events = vec![json!({"id": "e1", "type": "session_started"})];

    let outcome = http::post_batch(&cfg, "batch-abc", &events);
    assert_eq!(
        outcome,
        PostOutcome::Accepted {
            accepted: 1,
            rejected: 0
        }
    );

    let captured = rx.recv().expect("captured request");
    handle.join().expect("mock server");

    assert_eq!(captured.method, "POST");
    assert_eq!(captured.path, "/api/v1/events/batch");
    assert_eq!(
        captured.headers.get("authorization").map(String::as_str),
        Some("Bearer test-token")
    );
    assert_eq!(
        captured.headers.get("idempotency-key").map(String::as_str),
        Some("batch-abc")
    );
    assert_eq!(
        captured
            .headers
            .get("x-collector-version")
            .map(String::as_str),
        Some(agentcenter_collector::VERSION)
    );
    assert!(
        captured
            .headers
            .get("content-type")
            .is_some_and(|v| v.starts_with("application/json")),
        "content-type: {:?}",
        captured.headers.get("content-type")
    );

    let body: serde_json::Value = serde_json::from_str(&captured.body).expect("json body");
    assert_eq!(
        body,
        json!({"events": [{"id": "e1", "type": "session_started"}]})
    );
}

#[test]
fn accepted_counts_rejected_results() {
    let (base, rx, handle) = serve_once(
        200,
        r#"{"results":[
            {"event_id":"a","status":"accepted"},
            {"event_id":"b","status":"duplicate"},
            {"event_id":"c","status":"conflict"},
            {"event_id":"d","status":"rejected"}
        ]}"#,
    );
    let cfg = config_for(&base);

    let outcome = http::post_batch(&cfg, "b1", &[json!({"id": "a"})]);
    assert_eq!(
        outcome,
        PostOutcome::Accepted {
            accepted: 3,
            rejected: 1
        }
    );
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn http_400_is_rejected_without_retry() {
    let (base, rx, handle) = serve_once(
        400,
        r#"{"error":{"code":"validation_failed","message":"bad"}}"#,
    );
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b2", &[json!({"id": "a"})]) {
        PostOutcome::Rejected { status, body } => {
            assert_eq!(status, 400);
            assert!(body.contains("validation_failed"), "body: {body}");
        }
        other => panic!("expected Rejected, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn http_500_is_retryable() {
    let (base, rx, handle) = serve_once(500, r#"{"error":{"code":"internal_error"}}"#);
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b3", &[json!({"id": "a"})]) {
        PostOutcome::Retryable { status, error } => {
            assert_eq!(status, Some(500));
            assert!(error.contains("internal_error"), "error: {error}");
        }
        other => panic!("expected Retryable, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn http_429_is_retryable() {
    let (base, rx, handle) = serve_once(429, r#"{"error":{"code":"rate_limited"}}"#);
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b4", &[json!({"id": "a"})]) {
        PostOutcome::Retryable { status, .. } => assert_eq!(status, Some(429)),
        other => panic!("expected Retryable, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn http_409_is_retryable() {
    let (base, rx, handle) = serve_once(409, r#"{"error":{"code":"idempotency_conflict"}}"#);
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b409", &[json!({"id": "a"})]) {
        PostOutcome::Retryable { status, error } => {
            assert_eq!(status, Some(409));
            assert!(error.contains("idempotency_conflict"), "error: {error}");
        }
        other => panic!("expected Retryable for 409, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn redirect_is_rejected_not_followed() {
    let (base, rx, handle) = serve_once(302, "");
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b5", &[json!({"id": "a"})]) {
        PostOutcome::Rejected { status, .. } => assert_eq!(status, 302),
        other => panic!("expected Rejected for 302, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn malformed_2xx_body_is_retryable() {
    let (base, rx, handle) = serve_once(200, "not-json");
    let cfg = config_for(&base);

    match http::post_batch(&cfg, "b6", &[json!({"id": "a"})]) {
        PostOutcome::Retryable { status, .. } => assert_eq!(status, Some(200)),
        other => panic!("expected Retryable for malformed body, got {other:?}"),
    }
    let _ = rx.recv().expect("captured request");
    handle.join().expect("mock server");
}

#[test]
fn network_failure_is_retryable_without_status() {
    // 연결을 받을 수 없는 주소를 확보한 뒤 리스너를 닫아 connection refused를 만든다.
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    drop(listener);

    let cfg = config_for(&format!("http://{addr}"));
    match http::post_batch(&cfg, "b7", &[json!({"id": "a"})]) {
        PostOutcome::Retryable { status, error } => {
            assert_eq!(status, None);
            assert!(!error.is_empty());
        }
        other => panic!("expected Retryable network failure, got {other:?}"),
    }
}
