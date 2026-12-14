//! 이벤트 모델 — 서버 `/api/v1/events/batch` 봉투와 결정적 event_id.
//!
//! Python `connector/collector_common.py`의 이벤트 조립 규칙을 이식한다.
//! `_clip`이 모든 사용자 텍스트의 단일 통과 지점이므로, 그 안에서
//! 비밀값 마스킹(`_redact_secrets`)까지 수행한다.

use regex::Regex;
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::sync::LazyLock;

/// 파일이 이 시간 안에 수정됐으면 아직 작업 중으로 본다(Python `IDLE_SECONDS`).
pub const IDLE_SECONDS: f64 = 45.0;
/// 이 시간 안에 수정된 파일만 살아있는 세션으로 취급(Python `ENDED_SECONDS`).
pub const ENDED_SECONDS: f64 = 600.0;

/// 이벤트 1건 — `/api/v1/events/batch` 배열 원소.
#[derive(Debug, Clone, PartialEq)]
pub struct Event {
    pub id: String,
    pub event_type: String,
    pub occurred_at: String,
    pub payload: serde_json::Value,
}

/// 결정적 이벤트 id.
///
/// Python은 `sha1(raw).hexdigest()[:32]`을 썼지만 이 크레이트에는 sha1이
/// 없으므로 **sha256 hex 앞 32자**를 쓴다(색인 규칙: `prefix` + 32 hex).
/// raw 포맷은 Python과 동일하게 `session|etype|status|seq|tag`.
/// 같은 입력 → 같은 id, 태그가 다르면 다른 id가 되어 "같은 seq + 다른
/// payload"가 서버 conflict가 아닌 신규 이벤트로 수용된다.
pub fn event_id(
    session_key: &str,
    etype: &str,
    status: &str,
    seq: usize,
    tag: &str,
    prefix: &str,
) -> String {
    let raw = format!("{session_key}|{etype}|{status}|{seq}|{tag}");
    let digest = Sha256::digest(raw.as_bytes());
    let hex = hex::encode(digest);
    format!("{prefix}{}", &hex[..32])
}

/// Unix 초 → UTC RFC3339(밀리초 3자리). chrono 없이 days-from-civil 사용.
pub fn iso(ts: f64) -> String {
    let secs_f = ts.floor();
    let frac = ts - secs_f;
    let mut millis = (frac * 1000.0) as i64;
    // 부동소수 잔차(0.9999999 * 1000 = 999...)는 이미 999로 수렴하지만,
    // 음수 ts에서 modulo가 음수가 되는 경우를 방어한다.
    if millis >= 1000 {
        millis = 999;
    }
    if millis < 0 {
        millis = 0;
    }

    let mut secs = secs_f as i64;
    let days = secs.div_euclid(86_400);
    secs = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = secs / 3600;
    let minute = (secs % 3600) / 60;
    let second = secs % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

/// 현재 시각의 UTC RFC3339(밀리초 3자리).
pub fn now_iso() -> String {
    let now = std::time::SystemTime::now();
    let secs = match now.duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => d.as_secs_f64(),
        Err(e) => -(e.duration().as_secs_f64()),
    };
    iso(secs)
}

/// Howard Hinnant `civil_from_days` — 1970-01-01 기준 일수 → (연, 월, 일).
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365; // [0, 399]
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = doy - (153 * mp + 2) / 5 + 1; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 }; // [1, 12]
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// 공백 정규화 + 비밀값 마스킹 + 길이 제한. Python `_clip`.
pub fn clip(s: &str, limit: usize) -> String {
    if s.is_empty() {
        return String::new();
    }
    let redacted = redact_secrets(s);
    let joined = redacted.split_whitespace().collect::<Vec<_>>().join(" ");
    joined
        .chars()
        .take(limit)
        .collect::<String>()
        .trim()
        .to_string()
}

/// 텍스트의 명백한 비밀값을 마스킹한다 — 관측 payload 안전 경계.
pub fn redact_secrets(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let re = regexes();
    let mut out = re.pem.replace_all(text, "***").into_owned();
    out = re
        .auth
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            format!("{} ***", &caps[1])
        })
        .into_owned();
    out = re.jwt.replace_all(&out, "***").into_owned();
    out = re.token_prefix.replace_all(&out, "***").into_owned();
    out = re
        .url_userinfo
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            format!("{}***@", &caps[1])
        })
        .into_owned();
    re.kv
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            let name = &caps[1];
            if is_secret_name(name) {
                format!("{name}{}***", &caps[2])
            } else {
                caps[0].to_string()
            }
        })
        .into_owned()
}

struct Regexes {
    pem: Regex,
    auth: Regex,
    jwt: Regex,
    token_prefix: Regex,
    url_userinfo: Regex,
    kv: Regex,
}

fn regexes() -> &'static Regexes {
    static RE: LazyLock<Regexes> = LazyLock::new(|| {
        Regexes {
        pem: Regex::new(
            r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        )
        .expect("pem regex"),
        auth: Regex::new(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}").expect("auth regex"),
        jwt: Regex::new(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")
            .expect("jwt regex"),
        token_prefix: Regex::new(
            r"\b(?:sk|rk|pk)[-_][A-Za-z0-9][A-Za-z0-9_-]{7,}|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{15,}|\bgithub_pat_[A-Za-z0-9_]{15,}|\bglpat-[A-Za-z0-9_-]{15,}|\bxox[baprs]-[A-Za-z0-9-]{8,}|\bAKIA[0-9A-Z]{16}|\bASIA[0-9A-Z]{16}|\bAIza[0-9A-Za-z_-]{30,}|\bya29\.[0-9A-Za-z_-]{20,}",
        )
        .expect("token prefix regex"),
        url_userinfo: Regex::new(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#@]+@")
            .expect("url userinfo regex"),
        kv: Regex::new(r#"\b([A-Za-z][A-Za-z0-9_.\-]{0,63})"?(\s*[:=]\s*)"?([^\s"',;)\]}]+)"#)
            .expect("kv regex"),
    }
    });
    &RE
}

const SECRET_KEYWORDS: [&str; 8] = [
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "apikey",
    "authkey",
];
const METRIC_WORDS: [&str; 8] = [
    "count",
    "total",
    "used",
    "remaining",
    "limit",
    "budget",
    "cost",
    "price",
];
const CAMEL_SECRETS: [&str; 6] = ["Key", "Token", "Secret", "Password", "Passwd", "Credential"];

fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// Python `_SECRET_NAME_RE`의 lookahead 없는 재현.
/// 키워드가 `^|[_\-]` 뒤에 오고, 뒤가 `$|[_\-]`이며, 키워드 직후가
/// `[_\-]?(metric)s?\b`로 이어지지 않을 때만 민감 이름으로 본다.
fn is_secret_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    for kw in SECRET_KEYWORDS {
        let mut start = 0;
        while let Some(pos) = lower[start..].find(kw) {
            let i = start + pos;
            let j = i + kw.len();
            let before_ok = i == 0 || matches!(bytes[i - 1], b'_' | b'-');
            let after_ok = j == bytes.len() || matches!(bytes[j], b'_' | b'-');
            if before_ok && after_ok && !metric_excluded(&lower[j..]) {
                return true;
            }
            start = i + 1;
        }
    }

    // camelCase: `[a-z](Key|Token|...)`
    for (i, _) in name.char_indices().skip(1) {
        let prev_is_lower = name[..i]
            .chars()
            .next_back()
            .is_some_and(|c| c.is_ascii_lowercase());
        if !prev_is_lower {
            continue;
        }
        let tail = &name[i..];
        if CAMEL_SECRETS.iter().any(|kw| tail.starts_with(kw)) {
            return true;
        }
    }
    false
}

/// `keyword_count` 같은 계량 접미사는 비밀이 아니다.
fn metric_excluded(rest_after_kw: &str) -> bool {
    let r = rest_after_kw
        .strip_prefix('_')
        .or_else(|| rest_after_kw.strip_prefix('-'))
        .unwrap_or(rest_after_kw);
    for metric in METRIC_WORDS {
        let Some(tail) = r.strip_prefix(metric) else {
            continue;
        };
        let tail = tail.strip_prefix('s').unwrap_or(tail);
        let boundary = tail.is_empty() || !is_word_byte(tail.as_bytes()[0]);
        if boundary && (tail.is_empty() || matches!(tail.as_bytes()[0], b'_' | b'-')) {
            return true;
        }
    }
    false
}

/// 파일 앞/뒤 일부만 읽는다. 작은 파일은 전체를 head로 반환.
/// (Python `_read_edges` — 실패 시 빈 벡터, 예외 전파 없음)
pub fn read_edges(path: &Path, head: usize, tail: usize) -> std::io::Result<(Vec<u8>, Vec<u8>)> {
    let size = match std::fs::metadata(path) {
        Ok(meta) => meta.len(),
        Err(_) => return Ok((Vec::new(), Vec::new())),
    };
    let mut file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Ok((Vec::new(), Vec::new())),
    };
    let size = size as usize;
    let head_len = head.min(size);
    let mut head_buf = vec![0u8; head_len];
    if file.read_exact(&mut head_buf).is_err() {
        return Ok((Vec::new(), Vec::new()));
    }
    if size <= head {
        return Ok((head_buf, Vec::new()));
    }
    let tail_start = if size <= head + tail {
        head
    } else {
        size - tail
    };
    let tail_len = size - tail_start;
    let mut tail_buf = vec![0u8; tail_len];
    if file.seek(SeekFrom::Start(tail_start as u64)).is_err() {
        return Ok((Vec::new(), Vec::new()));
    }
    if file.read_exact(&mut tail_buf).is_err() {
        return Ok((Vec::new(), Vec::new()));
    }
    Ok((head_buf, tail_buf))
}

/// JSONL 바이트 스트림 → 객체만 yield. 깨진 줄/비객체/빈 줄은 건너뛴다.
pub fn iter_jsonl(data: &[u8]) -> impl Iterator<Item = serde_json::Value> + '_ {
    data.split(|b| *b == b'\n').filter_map(|line| {
        let line = trim_ascii_whitespace(line);
        if line.is_empty() {
            return None;
        }
        let text = std::str::from_utf8(line).ok()?;
        match serde_json::from_str::<serde_json::Value>(text) {
            Ok(v) if v.is_object() => Some(v),
            _ => None,
        }
    })
}

fn trim_ascii_whitespace(mut bytes: &[u8]) -> &[u8] {
    while let [first, rest @ ..] = bytes {
        if first.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    while let [rest @ .., last] = bytes {
        if last.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    bytes
}

/// `message.content`(str | block 배열)에서 텍스트 추출. Python `_text_of_content`.
pub fn text_of_content(v: &serde_json::Value) -> String {
    match v {
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Array(items) => {
            let mut parts: Vec<&str> = Vec::new();
            for block in items {
                let Some(obj) = block.as_object() else {
                    continue;
                };
                let kind = obj.get("type").and_then(|t| t.as_str());
                if matches!(kind, Some("text") | Some("output_text")) {
                    if let Some(text) = obj.get("text").and_then(|t| t.as_str()) {
                        parts.push(text);
                    }
                }
            }
            parts.join("\n")
        }
        _ => String::new(),
    }
}

fn blocks(
    v: &serde_json::Value,
) -> impl Iterator<Item = &serde_json::Map<String, serde_json::Value>> {
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|b| b.as_object())
}

/// `tool_use`/`tool_call`/`function_call` 블록의 이름 목록.
pub fn tool_use_names(v: &serde_json::Value) -> Vec<String> {
    blocks(v)
        .filter(|b| {
            matches!(
                b.get("type").and_then(|t| t.as_str()),
                Some("tool_use") | Some("tool_call") | Some("function_call")
            )
        })
        .map(|b| match b.get("name") {
            Some(serde_json::Value::String(s)) if !s.is_empty() => s.clone(),
            _ => "tool".to_string(),
        })
        .collect()
}

/// `tool_result` 블록 존재 여부.
pub fn has_tool_result(v: &serde_json::Value) -> bool {
    blocks(v).any(|b| b.get("type").and_then(|t| t.as_str()) == Some("tool_result"))
}

/// 파일 mtime 기준 상태 — 최근 수정이면 working, 아니면 rest.
pub fn base_status(mtime: f64, now: f64) -> &'static str {
    if (now - mtime) < IDLE_SECONDS {
        "working"
    } else {
        "rest"
    }
}

/// 스캔 상태 → 서버 run status. 종결 상태는 의도적으로 매핑하지 않는다.
pub fn run_status_for(scan_status: &str) -> &'static str {
    match scan_status {
        "working" => "running",
        "decision" => "waiting_input",
        "rest" => "idle",
        _ => "unknown",
    }
}

/// 도구 이름이 사용자 결정 대기 도구인지. 네임스페이스 접두는 무시한다.
pub fn is_decision_tool(name: &str) -> bool {
    let short = name.rsplit('.').next().unwrap_or(name);
    matches!(
        short.to_ascii_lowercase().as_str(),
        "ask_user_question" | "request_user_input"
    )
}

/// 음이 아닌 정수 토큰 값만 통과(bool/float/음수는 None). Python `_usage_int`.
pub fn usage_int(value: Option<&serde_json::Value>) -> Option<i64> {
    let n = value?.as_number()?;
    if n.is_f64() {
        return None;
    }
    let v = n
        .as_i64()
        .or_else(|| n.as_u64().and_then(|u| i64::try_from(u).ok()))?;
    if v >= 0 {
        Some(v)
    } else {
        None
    }
}
