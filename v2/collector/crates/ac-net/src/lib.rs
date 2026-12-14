//! HTTP client for the collector API. Redirects are refused; 429/5xx retry.

use std::time::Duration;

use ac_config::ServerConfigDoc;
use ac_core::EventEnvelope;
use serde::{Deserialize, Serialize};
use serde_json::Value;

const MAX_ATTEMPTS: u32 = 3;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(20);
const MAX_RESPONSE_BYTES: usize = 4 * 1024 * 1024;
/// 서버가 interval을 주지 않았을 때의 기본 폴링 간격(초).
const DEFAULT_POLL_INTERVAL_SECS: u64 = 5;
/// device-code 폴링 간격 상한(초).
const MAX_POLL_INTERVAL_SECS: u64 = 15;

#[derive(Debug, thiserror::Error)]
pub enum NetError {
    #[error("http {0}: {1}")]
    Status(u16, String),
    #[error("transport: {0}")]
    Transport(String),
    #[error("decode: {0}")]
    Decode(String),
    #[error("config: {0}")]
    Config(String),
    #[error("device invalid: {0}")]
    DeviceInvalid(String),
}

impl NetError {
    /// 재시도해도 되는 오류인지 — 네트워크 실패, 429, 5xx.
    pub fn is_transient(&self) -> bool {
        match self {
            NetError::Transport(_) => true,
            NetError::Status(status, _) => retryable(*status),
            _ => false,
        }
    }
}

pub type Result<T> = std::result::Result<T, NetError>;

#[derive(Debug, Clone, Deserialize)]
pub struct EnrollResponse {
    pub connector_id: String,
    pub machine_id: String,
    pub organization_id: String,
    pub credential: String,
    #[serde(default)]
    pub recovery_epoch: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BatchResult {
    #[serde(default)]
    pub results: Vec<Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DeviceStartResponse {
    pub device_code: String,
    pub user_code: String,
    pub verification_uri: String,
    pub expires_at: String,
    #[serde(default = "default_poll_interval_secs")]
    pub interval: u64,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DeviceTokenApproved {
    pub connector_id: String,
    pub machine_id: String,
    #[serde(default)]
    pub organization_id: String,
    /// 서버가 생성한 경우에만 포함된다. 클라이언트가 보낸 자격증명을 쓰는
    /// 경우(재전송 응답 포함)에는 생략되므로 로컬 값으로 대체한다.
    #[serde(default)]
    pub credential: Option<String>,
    #[serde(default)]
    pub recovery_epoch: String,
}

/// 클라이언트가 생성하는 device-code 자격증명(`ac_` + 64자 URL-safe hex).
///
/// 서버가 해시를 저장하므로 응답이 유실돼도 같은 값으로 재전송하면 재시도가 성공한다.
pub fn device_credential() -> String {
    format!(
        "ac_{}{}",
        uuid::Uuid::new_v4().simple(),
        uuid::Uuid::new_v4().simple()
    )
}

#[derive(Debug, Clone)]
pub enum DeviceTokenOutcome {
    Pending,
    Approved(DeviceTokenApproved),
}

fn default_poll_interval_secs() -> u64 {
    DEFAULT_POLL_INTERVAL_SECS
}

/// 서버가 제안한 폴링 간격을 0(미지정)과 상한(15초) 사이로 보정한다.
pub fn poll_interval(seconds: u64) -> Duration {
    let secs = if seconds == 0 {
        DEFAULT_POLL_INTERVAL_SECS
    } else {
        seconds.min(MAX_POLL_INTERVAL_SECS)
    };
    Duration::from_secs(secs)
}

/// RFC 3339(`YYYY-MM-DDTHH:MM:SS[.fff](Z|±HH:MM)`) → Unix epoch 초.
pub fn parse_rfc3339_epoch(value: &str) -> Option<i64> {
    let bytes = value.as_bytes();
    if bytes.len() < 20 {
        return None;
    }
    let num = |range: std::ops::Range<usize>| -> Option<i64> {
        let slice = value.get(range)?;
        if !slice.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        slice.parse().ok()
    };
    let year = num(0..4)?;
    let month = num(5..7)?;
    let day = num(8..10)?;
    let hour = num(11..13)?;
    let minute = num(14..16)?;
    let second = num(17..19)?;
    if !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || hour > 23
        || minute > 59
        || second > 60
    {
        return None;
    }
    let mut idx = 19;
    if bytes[idx] == b'.' {
        idx += 1;
        let start = idx;
        while idx < bytes.len() && bytes[idx].is_ascii_digit() {
            idx += 1;
        }
        if idx == start {
            return None;
        }
    }
    let offset = match bytes.get(idx)? {
        b'Z' | b'z' => {
            idx += 1;
            0
        }
        sign @ (b'+' | b'-') => {
            let off_hour = num(idx + 1..idx + 3)?;
            if bytes.get(idx + 3) != Some(&b':') {
                return None;
            }
            let off_minute = num(idx + 4..idx + 6)?;
            idx += 6;
            let secs = off_hour * 3600 + off_minute * 60;
            if *sign == b'-' {
                -secs
            } else {
                secs
            }
        }
        _ => return None,
    };
    if idx != bytes.len() {
        return None;
    }
    Some(
        ac_core::days_from_civil(year, month, day) * 86_400 + hour * 3600 + minute * 60 + second
            - offset,
    )
}

/// API 오류 본문을 NetError로 바꾼다 — device_invalid는 별도 변형으로 구분.
fn response_error(status: u16, text: &str) -> NetError {
    let parsed = serde_json::from_str::<Value>(text).ok();
    let code = parsed
        .as_ref()
        .and_then(|v| v.pointer("/error/code").and_then(Value::as_str));
    let message = parsed
        .as_ref()
        .and_then(|v| v.pointer("/error/message").and_then(Value::as_str))
        .map(str::to_string)
        .unwrap_or_else(|| text.chars().take(200).collect());
    if status == 400 && code == Some("device_invalid") {
        NetError::DeviceInvalid(message)
    } else {
        NetError::Status(status, message)
    }
}

pub fn retryable(status: u16) -> bool {
    status == 429 || (500..600).contains(&status)
}

pub fn backoff(attempt: u32) -> Duration {
    Duration::from_millis(1000u64 << attempt.min(3))
}

/// 수집기 credential이 평문으로 흐르지 않도록 loopback 외에는 HTTPS만 허용한다.
/// reqwest와 같은 WHATWG URL 파서로 검사해 백슬래시·userinfo 같은
/// authority 표기 차이로 검증과 실제 접속 대상이 달라지지 않게 한다.
fn validate_base(base: &str) -> Result<()> {
    let parsed =
        url::Url::parse(base).map_err(|e| NetError::Config(format!("base url is invalid: {e}")))?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(NetError::Config(
            "base url must not contain credentials".into(),
        ));
    }
    match parsed.scheme() {
        "https" => Ok(()),
        "http" => match parsed.host() {
            Some(url::Host::Domain(host)) if host.eq_ignore_ascii_case("localhost") => Ok(()),
            Some(url::Host::Ipv4(ip)) if ip.is_loopback() => Ok(()),
            Some(url::Host::Ipv6(ip)) if ip.is_loopback() => Ok(()),
            _ => Err(NetError::Config(
                "base url must use https (http is allowed only for loopback)".into(),
            )),
        },
        _ => Err(NetError::Config(
            "base url must use https (http is allowed only for loopback)".into(),
        )),
    }
}

/// 응답 본문을 4MB까지만 읽는다 — 크기 검사 전에 전체를 메모리에 올리지 않는다.
async fn read_limited(mut resp: reqwest::Response) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    while let Some(chunk) = resp
        .chunk()
        .await
        .map_err(|e| NetError::Transport(e.to_string()))?
    {
        if out.len().saturating_add(chunk.len()) > MAX_RESPONSE_BYTES {
            return Err(NetError::Decode("response exceeds 4MB".into()));
        }
        out.extend_from_slice(&chunk);
    }
    Ok(out)
}

pub struct ApiClient {
    base: String,
    token: String,
    http: reqwest::Client,
}

/// CA 파일(사설 CA)을 반영한 HTTP 클라이언트를 만든다. `new`/`enroll`이 공유한다.
fn build_http_client(ca_file: Option<&str>) -> Result<reqwest::Client> {
    let mut builder = reqwest::Client::builder()
        .connect_timeout(CONNECT_TIMEOUT)
        .timeout(REQUEST_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none());
    if let Some(path) = ca_file.filter(|p| !p.is_empty()) {
        let pem = std::fs::read(path).map_err(|e| NetError::Config(e.to_string()))?;
        let cert =
            reqwest::Certificate::from_pem(&pem).map_err(|e| NetError::Config(e.to_string()))?;
        builder = builder.add_root_certificate(cert);
    }
    builder
        .build()
        .map_err(|e| NetError::Transport(e.to_string()))
}

impl ApiClient {
    pub fn new(base: &str, token: &str, ca_file: Option<&str>) -> Result<Self> {
        validate_base(base)?;
        let http = build_http_client(ca_file)?;
        Ok(Self {
            base: base.trim_end_matches('/').into(),
            token: token.into(),
            http,
        })
    }

    pub async fn enroll(
        base: &str,
        token: &str,
        machine_name: &str,
        fingerprint: Option<&str>,
        ca_file: Option<&str>,
    ) -> Result<EnrollResponse> {
        validate_base(base)?;
        let client = build_http_client(ca_file)?;
        let url = format!("{}/api/v1/connectors/enroll", base.trim_end_matches('/'));
        let mut machine = serde_json::json!({
            "name": machine_name, "os": std::env::consts::OS, "arch": std::env::consts::ARCH
        });
        if let Some(fp) = fingerprint.filter(|s| !s.is_empty()) {
            machine["fingerprint"] = serde_json::json!(fp);
        }
        let body = serde_json::json!({
            "token": token,
            "machine": machine
        });
        let resp = client
            .post(url)
            .json(&body)
            .send()
            .await
            .map_err(|e| NetError::Transport(e.to_string()))?;
        let status = resp.status().as_u16();
        let bytes = read_limited(resp).await?;
        let text = String::from_utf8_lossy(&bytes);
        if !(200..300).contains(&status) {
            let message = serde_json::from_str::<Value>(&text)
                .ok()
                .and_then(|v| {
                    v.pointer("/error/message")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                })
                .unwrap_or_else(|| text.chars().take(200).collect());
            return Err(NetError::Status(status, message));
        }
        serde_json::from_str(&text).map_err(|e| NetError::Decode(e.to_string()))
    }

    /// 설치 키 없이 device-code 인증을 시작한다.
    pub async fn device_start(
        base: &str,
        machine_name: &str,
        machine_os: &str,
        fingerprint: Option<&str>,
        ca_file: Option<&str>,
        install_nonce: Option<&str>,
    ) -> Result<DeviceStartResponse> {
        validate_base(base)?;
        let client = build_http_client(ca_file)?;
        let url = format!(
            "{}/api/v1/collector/device/start",
            base.trim_end_matches('/')
        );
        let mut machine = serde_json::json!({
            "name": machine_name,
            "os": machine_os
        });
        if let Some(fp) = fingerprint.filter(|s| !s.is_empty()) {
            machine["fingerprint"] = serde_json::json!(fp);
        }
        // 설치 스크립트가 심어준 난수 — 서버는 승인 조직을 다운로드 주체의
        // 조직에 결합해 타 조직 승인 가로채기(H-1)를 막는다.
        if let Some(nonce) = install_nonce.filter(|s| !s.is_empty()) {
            machine["install_nonce"] = serde_json::json!(nonce);
        }
        let resp = client
            .post(url)
            .json(&serde_json::json!({ "machine": machine }))
            .send()
            .await
            .map_err(|e| NetError::Transport(e.to_string()))?;
        let status = resp.status().as_u16();
        let bytes = read_limited(resp).await?;
        let text = String::from_utf8_lossy(&bytes);
        if !(200..300).contains(&status) {
            return Err(response_error(status, &text));
        }
        serde_json::from_slice(&bytes).map_err(|e| NetError::Decode(e.to_string()))
    }

    /// device-code 폴링. 202는 대기, 200은 승인이다.
    ///
    /// `credential`은 최초 요청부터 매 폴링마다 보낸다. 서버는 해시를
    /// 커넥터에 저장하므로 응답 유실 후 재전송해도 같은 자격증명으로 복구된다.
    pub async fn device_token(
        base: &str,
        device_code: &str,
        credential: &str,
        ca_file: Option<&str>,
    ) -> Result<DeviceTokenOutcome> {
        validate_base(base)?;
        let client = build_http_client(ca_file)?;
        let url = format!(
            "{}/api/v1/collector/device/token",
            base.trim_end_matches('/')
        );
        let resp = client
            .post(url)
            .json(&serde_json::json!({
                "device_code": device_code,
                "credential": credential
            }))
            .send()
            .await
            .map_err(|e| NetError::Transport(e.to_string()))?;
        let status = resp.status().as_u16();
        let bytes = read_limited(resp).await?;
        match status {
            202 => Ok(DeviceTokenOutcome::Pending),
            200 => serde_json::from_slice(&bytes)
                .map(DeviceTokenOutcome::Approved)
                .map_err(|e| NetError::Decode(e.to_string())),
            _ => Err(response_error(status, &String::from_utf8_lossy(&bytes))),
        }
    }

    async fn send(
        &self,
        method: reqwest::Method,
        path: &str,
        body: Option<&Value>,
    ) -> Result<Value> {
        // 재시도는 같은 키를 써야 서버가 첫 시도를 중복 처리하지 않는다.
        let idempotency_key = uuid::Uuid::new_v4().to_string();
        self.send_with_idempotency(method, path, body, &idempotency_key)
            .await
    }

    /// caller가 정한 멱등 키를 쓴다. 대화 배치처럼 프로세스 재시작 후에도
    /// 내용 기반 키를 유지해야 하는 endpoint용이다.
    async fn send_with_idempotency(
        &self,
        method: reqwest::Method,
        path: &str,
        body: Option<&Value>,
        idempotency_key: &str,
    ) -> Result<Value> {
        let url = format!("{}{}", self.base, path);
        let mut last: Option<NetError> = None;
        for attempt in 0..MAX_ATTEMPTS {
            let mut request = self
                .http
                .request(method.clone(), &url)
                .bearer_auth(&self.token)
                .header("Idempotency-Key", idempotency_key);
            if let Some(body) = body {
                request = request.json(body);
            }
            match request.send().await {
                Ok(resp) => {
                    let status = resp.status().as_u16();
                    // 재시도 가능한 상태는 본문을 읽기 전에 재시도한다 —
                    // 큰/깨진 오류 본문이 재시도 기회를 없애지 않게.
                    if retryable(status) && attempt + 1 < MAX_ATTEMPTS {
                        tokio::time::sleep(backoff(attempt)).await;
                        continue;
                    }
                    let bytes = read_limited(resp).await?;
                    if !(200..300).contains(&status) {
                        return Err(NetError::Status(
                            status,
                            String::from_utf8_lossy(&bytes).chars().take(200).collect(),
                        ));
                    }
                    return serde_json::from_slice(&bytes)
                        .map_err(|e| NetError::Decode(e.to_string()));
                }
                Err(err) => {
                    last = Some(NetError::Transport(err.to_string()));
                    if attempt + 1 < MAX_ATTEMPTS {
                        tokio::time::sleep(backoff(attempt)).await;
                    }
                }
            }
        }
        Err(last.unwrap_or_else(|| NetError::Transport("request failed".into())))
    }

    pub async fn batch(&self, events: &[EventEnvelope]) -> Result<BatchResult> {
        let body = serde_json::json!({ "events": events });
        let value = self
            .send(reqwest::Method::POST, "/api/v1/events/batch", Some(&body))
            .await?;
        serde_json::from_value(value).map_err(|e| NetError::Decode(e.to_string()))
    }

    /// 대화 턴 배치 업로드. 응답은 서버의 per-turn results JSON을 그대로 돌려준다.
    pub async fn conversation_turns(&self, body: &Value, idempotency_key: &str) -> Result<Value> {
        self.send_with_idempotency(
            reqwest::Method::POST,
            "/api/v1/conversations/turns",
            Some(body),
            idempotency_key,
        )
        .await
    }

    pub async fn heartbeat(&self) -> Result<()> {
        self.send(
            reqwest::Method::POST,
            "/api/v1/heartbeats",
            Some(&serde_json::json!({})),
        )
        .await
        .map(|_| ())
    }

    pub async fn config(&self) -> Result<ServerConfigDoc> {
        let value = self
            .send(reqwest::Method::GET, "/api/v1/connectors/self/config", None)
            .await?;
        serde_json::from_value(value).map_err(|e| NetError::Decode(e.to_string()))
    }

    pub async fn status(&self, report: &Value) -> Result<()> {
        self.send(
            reqwest::Method::POST,
            "/api/v1/connectors/self/status",
            Some(report),
        )
        .await
        .map(|_| ())
    }

    pub async fn skill_sync(&self, payload: &Value) -> Result<()> {
        self.send(
            reqwest::Method::POST,
            "/api/v1/connectors/self/skills/sync",
            Some(payload),
        )
        .await
        .map(|_| ())
    }

    pub async fn pending_ops(&self) -> Result<Value> {
        self.send(
            reqwest::Method::GET,
            "/api/v1/connectors/self/skill-ops/pending",
            None,
        )
        .await
    }

    pub async fn claim_op(&self, id: &str) -> Result<Value> {
        self.send(
            reqwest::Method::POST,
            &format!("/api/v1/connectors/self/skill-ops/{id}/claim"),
            Some(&serde_json::json!({})),
        )
        .await
    }

    pub async fn report_op(&self, id: &str, body: &Value) -> Result<()> {
        self.send(
            reqwest::Method::POST,
            &format!("/api/v1/connectors/self/skill-ops/{id}/result"),
            Some(body),
        )
        .await
        .map(|_| ())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_policy_matches_contract() {
        assert!(retryable(429));
        assert!(retryable(500));
        assert!(!retryable(400));
        assert!(!retryable(401));
        assert!(!retryable(302));
    }

    #[test]
    fn backoff_grows_and_caps() {
        assert!(backoff(0) < backoff(1));
        assert_eq!(backoff(9), backoff(3));
    }

    #[test]
    fn poll_interval_clamps_and_defaults() {
        assert_eq!(poll_interval(0), Duration::from_secs(5));
        assert_eq!(poll_interval(3), Duration::from_secs(3));
        assert_eq!(poll_interval(15), Duration::from_secs(15));
        assert_eq!(poll_interval(600), Duration::from_secs(15));
    }

    #[test]
    fn parses_rfc3339_timestamps() {
        assert_eq!(parse_rfc3339_epoch("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(
            parse_rfc3339_epoch("2026-12-07T12:34:56Z"),
            Some(1_796_646_896)
        );
        assert_eq!(
            parse_rfc3339_epoch("2026-12-07T12:34:56.123+09:00"),
            Some(1_796_646_896 - 9 * 3600)
        );
        assert_eq!(
            parse_rfc3339_epoch("2026-12-07T03:34:56-09:00"),
            Some(1_796_646_896)
        );
        assert!(parse_rfc3339_epoch("not-a-time").is_none());
        assert!(parse_rfc3339_epoch("2026-12-07T12:34:56").is_none());
    }
}

#[cfg(test)]
mod http_tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    fn serve_once(status: &str, body: &str) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let status = status.to_string();
        let body = body.to_string();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let response = format!(
                    "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn heartbeat_succeeds_on_200() {
        let base = serve_once("200 OK", "{}");
        let client = ApiClient::new(&base, "token", None).unwrap();
        assert!(client.heartbeat().await.is_ok());
    }

    #[tokio::test]
    async fn heartbeat_fails_on_4xx_without_retry() {
        let base = serve_once("400 Bad Request", "{\"error\":\"bad\"}");
        let client = ApiClient::new(&base, "token", None).unwrap();
        assert!(client.heartbeat().await.is_err());
    }

    #[tokio::test]
    async fn config_decodes_server_document() {
        let base = serve_once(
            "200 OK",
            r#"{"version":3,"updated_at":null,"config":{"min_agent_version":"0.1.0","sources":{},"poll_seconds":30,"heartbeat_seconds":60,"skill_actions":{"enabled":true},"usage_hud":{"enabled":true}}}"#,
        );
        let client = ApiClient::new(&base, "token", None).unwrap();
        let doc = client.config().await.unwrap();
        assert_eq!(doc.version, 3);
        assert_eq!(doc.config.poll_seconds, 30);
    }

    #[test]
    fn missing_ca_file_is_a_config_error() {
        assert!(ApiClient::new("http://127.0.0.1", "t", Some("/nope/ca.pem")).is_err());
    }

    #[tokio::test]
    async fn enroll_missing_ca_file_is_a_config_error() {
        assert!(matches!(
            ApiClient::enroll("http://127.0.0.1", "t", "m", None, Some("/nope/ca.pem")).await,
            Err(NetError::Config(_))
        ));
    }
}

#[cfg(test)]
mod more_http_tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    fn serve_once(body: &str) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body = body.to_string();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn batch_parses_results() {
        let base = serve_once(r#"{"results":[{"id":"a","status":"accepted"}]}"#);
        let client = ApiClient::new(&base, "t", None).unwrap();
        let result = client.batch(&[]).await.unwrap();
        assert_eq!(result.results.len(), 1);
    }

    fn serve_n(n: usize, body: &str) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body = body.to_string();
        std::thread::spawn(move || {
            for _ in 0..n {
                if let Ok((mut stream, _)) = listener.accept() {
                    let mut buf = [0u8; 4096];
                    let _ = stream.read(&mut buf);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.write_all(response.as_bytes());
                }
            }
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn status_skill_sync_and_ops_succeed() {
        let base = serve_n(3, "{}");
        let client = ApiClient::new(&base, "t", None).unwrap();
        assert!(client.status(&serde_json::json!({})).await.is_ok());
        assert!(client
            .skill_sync(&serde_json::json!({"sources":[]}))
            .await
            .is_ok());
        assert!(client
            .report_op("id", &serde_json::json!({"status":"done"}))
            .await
            .is_ok());
    }
}

#[cfg(test)]
mod device_tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    fn serve_once(status: u16, body: &str) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body = body.to_string();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let reason = match status {
                    200 => "OK",
                    201 => "Created",
                    202 => "Accepted",
                    400 => "Bad Request",
                    _ => "Error",
                };
                let response = format!(
                    "HTTP/1.1 {status} {reason}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        format!("http://{addr}")
    }

    /// 요청 본문을 채널로 돌려주는 단일 요청 서버.
    fn serve_capturing(status: u16, body: &str) -> (String, std::sync::mpsc::Receiver<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body = body.to_string();
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut raw = Vec::new();
                let mut buf = [0u8; 4096];
                let header_end = loop {
                    match stream.read(&mut buf) {
                        Ok(0) => break None,
                        Ok(n) => {
                            raw.extend_from_slice(&buf[..n]);
                            if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
                                break Some(pos + 4);
                            }
                        }
                        Err(_) => break None,
                    }
                };
                if let Some(header_end) = header_end {
                    let headers = String::from_utf8_lossy(&raw[..header_end]).to_ascii_lowercase();
                    let content_length = headers
                        .lines()
                        .find_map(|line| line.strip_prefix("content-length:"))
                        .and_then(|value| value.trim().parse::<usize>().ok())
                        .unwrap_or(0);
                    while raw.len() < header_end + content_length {
                        match stream.read(&mut buf) {
                            Ok(0) | Err(_) => break,
                            Ok(n) => raw.extend_from_slice(&buf[..n]),
                        }
                    }
                    let request_body = String::from_utf8_lossy(&raw[header_end..]).into_owned();
                    let _ = tx.send(request_body);
                }
                let reason = match status {
                    200 => "OK",
                    202 => "Accepted",
                    400 => "Bad Request",
                    _ => "Error",
                };
                let response = format!(
                    "HTTP/1.1 {status} {reason}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        (format!("http://{addr}"), rx)
    }

    #[test]
    fn generated_credential_is_prefixed_and_url_safe() {
        let credential = device_credential();
        let suffix = credential.strip_prefix("ac_").expect("ac_ prefix");
        assert!((20..=64).contains(&suffix.len()), "suffix={suffix}");
        assert!(suffix
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '-' || ch == '_'));
        assert_ne!(device_credential(), credential);
    }

    fn sample_start() -> &'static str {
        r#"{"device_code":"abc","user_code":"ABCD-EFGH","verification_uri":"https://x/app/#device?code=ABCD-EFGH","expires_at":"2026-12-07T12:34:56Z","interval":5}"#
    }

    #[tokio::test]
    async fn start_parses_response() {
        let base = serve_once(201, sample_start());
        let start = ApiClient::device_start(&base, "host", "macos", Some("fp"), None, None)
            .await
            .unwrap();
        assert_eq!(start.device_code, "abc");
        assert_eq!(start.user_code, "ABCD-EFGH");
        assert_eq!(start.interval, 5);
        assert!(start.verification_uri.ends_with("ABCD-EFGH"));
    }

    #[tokio::test]
    async fn start_forwards_install_nonce_when_present() {
        let (base, rx) = serve_capturing(201, sample_start());
        ApiClient::device_start(&base, "host", "macos", Some("fp"), None, Some("nonce-1"))
            .await
            .unwrap();
        let body = rx.recv().unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["machine"]["install_nonce"], "nonce-1");

        let (base, rx) = serve_capturing(201, sample_start());
        ApiClient::device_start(&base, "host", "macos", Some("fp"), None, None)
            .await
            .unwrap();
        let body = rx.recv().unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert!(parsed["machine"].get("install_nonce").is_none());
    }

    #[tokio::test]
    async fn token_pending_on_202() {
        let base = serve_once(202, r#"{"status":"pending"}"#);
        let outcome = ApiClient::device_token(&base, "abc", "ac_local", None)
            .await
            .unwrap();
        assert!(matches!(outcome, DeviceTokenOutcome::Pending));
    }

    #[tokio::test]
    async fn token_request_includes_device_code_and_credential() {
        let (base, rx) = serve_capturing(202, r#"{"status":"pending"}"#);
        ApiClient::device_token(&base, "abc", "ac_localcredential", None)
            .await
            .unwrap();
        let body = rx.recv().unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["device_code"], "abc");
        assert_eq!(parsed["credential"], "ac_localcredential");
    }

    #[tokio::test]
    async fn token_approved_on_200() {
        let base = serve_once(
            200,
            r#"{"status":"approved","connector_id":"c1","machine_id":"m1","organization_id":"o1","credential":"secret","recovery_epoch":"7"}"#,
        );
        match ApiClient::device_token(&base, "abc", "ac_local", None)
            .await
            .unwrap()
        {
            DeviceTokenOutcome::Approved(a) => {
                assert_eq!(a.connector_id, "c1");
                assert_eq!(a.machine_id, "m1");
                assert_eq!(a.organization_id, "o1");
                assert_eq!(a.credential.as_deref(), Some("secret"));
                assert_eq!(a.recovery_epoch, "7");
            }
            DeviceTokenOutcome::Pending => panic!("expected approved"),
        }
    }

    #[tokio::test]
    async fn token_replay_without_credential_parses_same_ids() {
        let base = serve_once(
            200,
            r#"{"status":"approved","connector_id":"c1","machine_id":"m1","organization_id":"o1","recovery_epoch":"7"}"#,
        );
        match ApiClient::device_token(&base, "abc", "ac_local", None)
            .await
            .unwrap()
        {
            DeviceTokenOutcome::Approved(a) => {
                assert_eq!(a.connector_id, "c1");
                assert_eq!(a.machine_id, "m1");
                assert_eq!(a.organization_id, "o1");
                assert_eq!(a.credential, None);
            }
            DeviceTokenOutcome::Pending => panic!("expected approved"),
        }
    }

    #[tokio::test]
    async fn token_maps_device_invalid_error() {
        let base = serve_once(
            400,
            r#"{"error":{"code":"device_invalid","message":"expired"}}"#,
        );
        match ApiClient::device_token(&base, "abc", "ac_local", None).await {
            Err(NetError::DeviceInvalid(message)) => assert_eq!(message, "expired"),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[tokio::test]
    async fn oversized_response_is_rejected_before_full_buffering() {
        let body = "x".repeat(MAX_RESPONSE_BYTES + 1);
        let base = serve_once(200, &body);
        let client = ApiClient::new(&base, "token", None).unwrap();
        let err = client.heartbeat().await.unwrap_err();
        assert!(matches!(err, NetError::Decode(_)), "unexpected: {err:?}");
    }

    #[test]
    fn base_url_requires_https_except_loopback() {
        assert!(ApiClient::new("https://agentcenter.example.com", "t", None).is_ok());
        assert!(ApiClient::new("http://127.0.0.1:8000", "t", None).is_ok());
        assert!(ApiClient::new("http://localhost:8000", "t", None).is_ok());
        assert!(ApiClient::new("HTTP://LOCALHOST:8000", "t", None).is_ok());
        assert!(ApiClient::new("http://[::1]:8000", "t", None).is_ok());
        assert!(ApiClient::new("http://agentcenter.example.com", "t", None).is_err());
        assert!(ApiClient::new("http://evil.com\\@127.0.0.1/", "t", None).is_err());
        assert!(ApiClient::new("https://user:secret@agentcenter.example.com", "t", None).is_err());
        assert!(ApiClient::new("ftp://agentcenter.example.com", "t", None).is_err());
        assert!(ApiClient::new("agentcenter.example.com", "t", None).is_err());
    }

    #[tokio::test]
    async fn retry_keeps_idempotency_and_ignores_oversized_error_body() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut keys = Vec::new();
            for attempt in 0..2 {
                let Ok((mut stream, _)) = listener.accept() else {
                    break;
                };
                let mut buf = [0u8; 8192];
                let n = stream.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase();
                let key = req
                    .lines()
                    .find_map(|line| line.strip_prefix("idempotency-key:"))
                    .unwrap_or("")
                    .trim()
                    .to_string();
                keys.push(key);
                if attempt == 0 {
                    let body = "x".repeat(MAX_RESPONSE_BYTES + 1);
                    let _ = write!(
                        stream,
                        "HTTP/1.1 500 Internal Server Error\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                } else {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}"
                    );
                }
            }
            let _ = tx.send(keys);
        });
        let client = ApiClient::new(&format!("http://{addr}"), "token", None).unwrap();
        assert!(client.heartbeat().await.is_ok());
        let keys = rx.recv_timeout(Duration::from_secs(10)).unwrap();
        assert_eq!(keys.len(), 2);
        assert!(!keys[0].is_empty());
        assert_eq!(keys[0], keys[1]);
    }

    #[tokio::test]
    async fn token_network_failure_is_transient() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);
        let err = ApiClient::device_token(&format!("http://{addr}"), "abc", "ac_local", None)
            .await
            .unwrap_err();
        assert!(err.is_transient());
    }
}

#[cfg(test)]
mod conversation_http_tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    /// 요청 헤더+본문을 채널로 돌려주는 1회 서버.
    fn serve_capture(status: u16, body: &str) -> (String, std::sync::mpsc::Receiver<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body = body.to_string();
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut raw = Vec::new();
                let mut buf = [0u8; 4096];
                let header_end = loop {
                    match stream.read(&mut buf) {
                        Ok(0) => break None,
                        Ok(n) => {
                            raw.extend_from_slice(&buf[..n]);
                            if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
                                break Some(pos + 4);
                            }
                        }
                        Err(_) => break None,
                    }
                };
                if let Some(header_end) = header_end {
                    let headers = String::from_utf8_lossy(&raw[..header_end]).to_ascii_lowercase();
                    let len = headers
                        .lines()
                        .find_map(|line| {
                            line.strip_prefix("content-length:")?
                                .trim()
                                .parse::<usize>()
                                .ok()
                        })
                        .unwrap_or(0);
                    while raw.len() < header_end + len {
                        let Ok(n) = stream.read(&mut buf) else { break };
                        if n == 0 {
                            break;
                        }
                        raw.extend_from_slice(&buf[..n]);
                    }
                    let _ = tx.send(String::from_utf8_lossy(&raw).into_owned());
                    let reason = if status == 200 { "OK" } else { "Error" };
                    let response = format!(
                        "HTTP/1.1 {status} {reason}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.write_all(response.as_bytes());
                }
            }
        });
        (format!("http://{addr}"), rx)
    }

    #[tokio::test]
    async fn conversation_turns_uses_caller_idempotency_key_and_contract_path() {
        let (base, rx) = serve_capture(
            200,
            r#"{"results":[{"turn_key":"p1","status":"inserted"}],"summary":{"inserted":1}}"#,
        );
        let client = ApiClient::new(&base, "token", None).unwrap();
        let body = serde_json::json!({"session_id":"s","turns":[{"turn_key":"p1"}]});
        let value = client
            .conversation_turns(&body, "conv-test-key")
            .await
            .unwrap();
        assert_eq!(value["results"][0]["status"], "inserted");
        let request = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(request.starts_with("POST /api/v1/conversations/turns "));
        assert!(request
            .to_ascii_lowercase()
            .contains("idempotency-key: conv-test-key"));
        assert!(request.contains(r#""session_id":"s"#));
        assert!(request.contains(r#""turn_key":"p1"#));
    }
}
