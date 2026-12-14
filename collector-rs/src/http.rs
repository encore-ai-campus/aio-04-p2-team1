//! events/batch HTTP 클라이언트 — 1회 시도 + 응답 분류.
//!
//! 재시도 루프는 호출부(스풀 소진/daemon)가 소유한다. 이 모듈은 요청 1회를
//! 보내고 결과를 `PostOutcome`으로 분류만 한다. 네트워크 타임아웃은 10초다.
//!
//! 분류:
//! - 2xx → `Accepted` (`results[].status == "rejected"`만 거부로 집계)
//! - 429/409/5xx/네트워크 → `Retryable`
//! - 그 외 3xx/4xx → `Rejected` (재시도 금지)
//!
//! 429는 4xx지만 서버 계약(protocol.md)이 재시도를 요구하고, 레이트리밋은
//! 영구 실패가 아니므로 `Retryable`로 분류한다. 409(`idempotency_conflict`)도
//! 같은 이유로 재시도 대상이다 — 영구 실패로 취급하면 스풀 head-of-line이
//! 멈춰 뒤 배치가 상한 초과로 유실된다.

use std::io::Read;
use std::time::Duration;

use serde_json::Value;

use crate::config::Config;
use crate::VERSION;

/// 배치 전송 1회 결과.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PostOutcome {
    /// 2xx — 서버가 배치를 접수했다. `results` 집계.
    Accepted { accepted: usize, rejected: usize },
    /// 3xx/4xx — 재시도해도 같은 결과다. 배치를 폐기·격리해야 한다.
    Rejected { status: u16, body: String },
    /// 429/5xx/네트워크/프로토콜 위반 — 같은 배치를 다시 보낸다.
    Retryable { status: Option<u16>, error: String },
}

/// 네트워크/응답 전체 타임아웃.
const TIMEOUT: Duration = Duration::from_secs(10);
/// 응답 본문 상한(4MB). 초과분은 잘라서 읽는다 — 메모리 고갈 방지.
const MAX_BODY_BYTES: u64 = 4 * 1024 * 1024;
/// 배치 엔드포인트 경로.
const BATCH_PATH: &str = "/api/v1/events/batch";

/// 배치를 1회 전송한다.
pub fn post_batch(cfg: &Config, batch_id: &str, events: &[Value]) -> PostOutcome {
    let url = format!("{}{BATCH_PATH}", cfg.server_url.trim_end_matches('/'));
    let agent = ureq::AgentBuilder::new()
        .timeout(TIMEOUT)
        .redirects(0)
        .build();
    let body = serde_json::json!({ "events": events });

    let response = agent
        .post(&url)
        .set("Authorization", &format!("Bearer {}", cfg.token))
        .set("Idempotency-Key", batch_id)
        .set("X-Collector-Version", VERSION)
        .set("Content-Type", "application/json")
        .send_json(body);

    match response {
        Ok(resp) => {
            let status = resp.status();
            let body = read_body(resp);
            if (200..300).contains(&status) {
                classify_accepted(status, &body)
            } else if is_retryable_status(status) {
                PostOutcome::Retryable {
                    status: Some(status),
                    error: body,
                }
            } else {
                // 리다이렉트 비활성(redirects(0)) — 3xx 원문을 그대로 거부한다.
                PostOutcome::Rejected { status, body }
            }
        }
        Err(ureq::Error::Status(status, resp)) => {
            let body = read_body(resp);
            if is_retryable_status(status) {
                PostOutcome::Retryable {
                    status: Some(status),
                    error: body,
                }
            } else {
                PostOutcome::Rejected { status, body }
            }
        }
        Err(ureq::Error::Transport(err)) => PostOutcome::Retryable {
            status: None,
            error: err.to_string(),
        },
    }
}

/// 재시도해도 성공 가능한 상태인지 — 429/409/5xx.
fn is_retryable_status(status: u16) -> bool {
    status == 429 || status == 409 || status >= 500
}

/// 2xx 본문의 `results` 배열을 집계한다. 형식 위반은 재시도(멱등 키로 안전).
fn classify_accepted(status: u16, body: &str) -> PostOutcome {
    let parsed: Value = match serde_json::from_str(body) {
        Ok(value) => value,
        Err(err) => {
            return PostOutcome::Retryable {
                status: Some(status),
                error: format!("invalid response body: {err}"),
            }
        }
    };
    let Some(results) = parsed.get("results").and_then(Value::as_array) else {
        return PostOutcome::Retryable {
            status: Some(status),
            error: "invalid response body: missing results array".to_string(),
        };
    };
    let rejected = results
        .iter()
        .filter(|result| result.get("status").and_then(Value::as_str) == Some("rejected"))
        .count();
    PostOutcome::Accepted {
        accepted: results.len() - rejected,
        rejected,
    }
}

/// 응답 본문을 상한까지 읽는다. 읽기 실패·비 UTF-8은 빈 문자열.
fn read_body(resp: ureq::Response) -> String {
    let mut body = String::new();
    let _ = resp
        .into_reader()
        .take(MAX_BODY_BYTES)
        .read_to_string(&mut body);
    body
}
