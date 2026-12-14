//! 하트비트 — `POST /api/v1/heartbeats`.
//!
//! Python `collector_common.CollectorHTTP.post_heartbeat`를 이식한다.
//! 하트비트는 상태 스냅샷이라 이력이 없으므로 재시도 루프는 호출부
//! (`Daemon::run_forever`)가 소유한다. 429/5xx/네트워크는 `Retryable`,
//! 그 외 3xx/4xx는 `Rejected`로 분류한다(`http::PostOutcome`와 동일 계약).
//!
//! 헤더:
//! - `Authorization: Bearer <token>`
//! - `X-Collector-Version: <version>`
//!
//! 토큰·credential은 오류 메시지에도 남기지 않는다.

use std::io::Read;
use std::time::Duration;

use serde::Serialize;

use crate::config::Config;
use crate::http::PostOutcome;

/// 하트비트 경로.
pub const HEARTBEAT_PATH: &str = "/api/v1/heartbeats";
/// 요청 전체 타임아웃.
const TIMEOUT: Duration = Duration::from_secs(10);
/// 오류 본문 상한(64KiB) — 로그·메모리 보호.
const MAX_BODY_BYTES: u64 = 64 * 1024;

/// 하트비트 본문.
///
/// `marks`는 소스별 마지막 수집 지점 등 서버가 해석하지 않는 부가 상태다.
/// 서버는 알 수 없는 필드를 무시한다.
#[derive(Debug, Clone, Serialize)]
pub struct Heartbeat {
    /// 추적 중인 세션 수.
    pub sessions: usize,
    /// 스풀에 남은 미전송 배치 수.
    pub spool_items: usize,
    /// 수집기 버전.
    pub version: String,
    /// 소스별 마크(마지막 성공 시각 등).
    pub marks: serde_json::Value,
}

/// 하트비트를 1회 전송한다. 결과 분류만 하고 재시도하지 않는다.
pub fn send(cfg: &Config, hb: &Heartbeat) -> PostOutcome {
    let url = format!("{}{HEARTBEAT_PATH}", cfg.server_url.trim_end_matches('/'));
    let agent = ureq::AgentBuilder::new()
        .timeout(TIMEOUT)
        .redirects(0)
        .build();

    let response = agent
        .post(&url)
        .set("Authorization", &format!("Bearer {}", cfg.token))
        .set("X-Collector-Version", &hb.version)
        .set("Content-Type", "application/json")
        .send_json(hb);

    match response {
        Ok(resp) => {
            let status = resp.status();
            let body = read_body(resp);
            if (200..300).contains(&status) {
                PostOutcome::Accepted {
                    accepted: 1,
                    rejected: 0,
                }
            } else {
                PostOutcome::Rejected { status, body }
            }
        }
        Err(ureq::Error::Status(status, resp)) => {
            let body = read_body(resp);
            if status == 429 || status >= 500 {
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

/// 응답 본문을 상한까지 읽는다. 읽기 실패·비 UTF-8은 빈 문자열.
fn read_body(resp: ureq::Response) -> String {
    let mut body = String::new();
    let _ = resp
        .into_reader()
        .take(MAX_BODY_BYTES)
        .read_to_string(&mut body);
    body
}
