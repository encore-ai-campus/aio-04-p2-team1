//! 세션 소스 — 도구별 스캐너(Claude Code, Codex, Gemini, 로컬 SQLite).
//!
//! 각 소스는 자기 스캔 루트(`discover`)와 `scan`을 제공한다. `scan`은 로컬
//! transcript/SQLite를 읽어 `crate::events::Event`로 투영한다 — Python
//! `connector/collector_common.py`의 스냅샷·이벤트 조립 규칙을 따른다.
//! 상태 저장(diff)은 소스 밖(데몬)의 책임이며, 여기서는 관측만 한다.

pub mod claude;
pub mod codex;
pub mod gemini;
pub mod sqlite_sources;

use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use anyhow::Result;
use serde_json::Value;

use crate::events::{event_id, iter_jsonl, read_edges, Event};

/// 스캔 1회 컨텍스트.
pub struct ScanCtx<'a> {
    /// Unix 초 단위 현재 시각.
    pub now: f64,
    /// 조직 식별자(수집기 credential에서 도출).
    pub org_id: String,
    /// 수집기 버전 문자열.
    pub collector_version: &'a str,
}

/// 도구별 세션 소스.
pub trait SessionSource {
    /// 소스 키 — `"claude" | "codex" | "gemini" | "sqlite"`.
    fn key(&self) -> &'static str;
    /// 스캔 루트 목록.
    fn discover(&self) -> Vec<PathBuf>;
    /// 루트를 스캔해 이벤트를 만든다.
    fn scan(&self, ctx: &ScanCtx) -> Result<Vec<Event>>;
}

/// 홈 디렉터리 — Windows는 `USERPROFILE`, 그 외는 `HOME`.
pub fn home_dir() -> Result<PathBuf> {
    #[cfg(target_os = "windows")]
    let value = std::env::var_os("USERPROFILE");
    #[cfg(not(target_os = "windows"))]
    let value = std::env::var_os("HOME");

    match value {
        Some(home) if !home.is_empty() => Ok(PathBuf::from(home)),
        _ => Err(anyhow::anyhow!("home directory is not set")),
    }
}

/// 환경 변수가 있으면 그 경로, 없으면 `home_dir()/default_rel`.
///
/// 홈 디렉터리도 결정할 수 없으면 `default_rel`만 반환한다(Python
/// `Path.home()` 실패와 같은 fail-safe).
pub fn env_or_home(var: &str, default_rel: &str) -> PathBuf {
    if let Some(raw) = std::env::var_os(var) {
        if !raw.is_empty() {
            return PathBuf::from(raw);
        }
    }
    match home_dir() {
        Ok(home) => home.join(default_rel),
        Err(_) => PathBuf::from(default_rel),
    }
}

/// 파일 mtime(Unix 초). 없거나 오류면 0.
pub fn mtime(path: &Path) -> f64 {
    std::fs::metadata(path)
        .and_then(|meta| meta.modified())
        .ok()
        .and_then(|modified| modified.duration_since(UNIX_EPOCH).ok())
        .map(|delta| delta.as_secs_f64())
        .unwrap_or(0.0)
}

/// 파일 앞/뒤를 잘라 JSONL 객체로 파싱한다 — tail 첫 줄은 잘렸을 수 있어 버린다.
pub fn read_jsonl_edges(path: &Path, head: usize, tail: usize) -> (Vec<Value>, Vec<Value>) {
    let (head_buf, tail_buf) = read_edges(path, head, tail).unwrap_or_default();
    let head_entries: Vec<Value> = iter_jsonl(&head_buf).collect();
    let tail_entries: Vec<Value> = if tail_buf.is_empty() {
        Vec::new()
    } else {
        let rest = match tail_buf.iter().position(|b| *b == b'\n') {
            Some(index) => &tail_buf[index + 1..],
            None => &[][..],
        };
        iter_jsonl(rest).collect()
    };
    (head_entries, tail_entries)
}

/// 이벤트 1건 조립 — seq는 관측 기반 스캔이라 항상 0이고, tag가 내용을 담는다.
#[allow(clippy::too_many_arguments)]
pub fn make_event(
    prefix: &str,
    session_id: &str,
    event_type: &str,
    status: &str,
    tag: &str,
    occurred_at: String,
    payload: Value,
) -> Event {
    Event {
        id: event_id(session_id, event_type, status, 0, tag, prefix),
        event_type: event_type.to_string(),
        occurred_at,
        payload,
    }
}

/// JSON 객체에서 문자열 필드를 꺼낸다.
pub fn str_field<'a>(value: &'a Value, key: &str) -> Option<&'a str> {
    value.get(key).and_then(Value::as_str)
}

/// content(str | block 배열)에서 텍스트 블록을 이어 붙인다 — `tool_result.content`용.
pub fn content_text(content: &Value) -> String {
    match content {
        Value::String(s) => s.clone(),
        Value::Array(blocks) => blocks
            .iter()
            .filter_map(|block| block.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        Value::Object(map) => map
            .get("text")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string(),
        _ => String::new(),
    }
}

/// 텍스트의 첫 비어있지 않은 줄.
pub fn first_line(text: &str) -> String {
    text.lines()
        .find(|line| !line.trim().is_empty())
        .map(|line| line.trim().to_string())
        .unwrap_or_default()
}

/// ISO8601 → Unix 초(UTC). 파싱 실패는 None.
///
/// `Z`, `+00:00`, 소수초를 지원한다. 그 외 오프셋은 None(추정하지 않는다).
pub fn parse_iso_ts(value: &str) -> Option<f64> {
    let trimmed = value.trim();
    if trimmed.is_empty() || trimmed.len() > 64 {
        return None;
    }
    let body = trimmed
        .strip_suffix('Z')
        .or_else(|| trimmed.strip_suffix("+00:00"))
        .or_else(|| trimmed.strip_suffix("-00:00"))?;
    // YYYY-MM-DDTHH:MM:SS[.fff]
    let (date, time) = body.split_once(['T', ' '])?;
    let mut date_parts = date.split('-');
    let year: i64 = date_parts.next()?.parse().ok()?;
    let month: i64 = date_parts.next()?.parse().ok()?;
    let day: i64 = date_parts.next()?.parse().ok()?;
    let mut time_parts = time.split(':');
    let hour: i64 = time_parts.next()?.parse().ok()?;
    let minute: i64 = time_parts.next()?.parse().ok()?;
    let seconds_part = time_parts.next()?;
    let (second_str, frac_str) = match seconds_part.split_once('.') {
        Some((s, f)) => (s, Some(f)),
        None => (seconds_part, None),
    };
    let second: i64 = second_str.parse().ok()?;
    let frac: f64 = match frac_str {
        Some(f) => {
            let digits: String = f.chars().take(9).collect();
            let numerator: f64 = if digits.is_empty() {
                0.0
            } else {
                digits.parse::<f64>().ok()? / 10f64.powi(digits.len() as i32)
            };
            numerator
        }
        None => 0.0,
    };
    let days = days_from_civil(year, month, day);
    Some((days * 86_400 + hour * 3600 + minute * 60 + second) as f64 + frac)
}

/// Howard Hinnant `days_from_civil` — (연, 월, 일) → 1970-01-01 기준 일수.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// 최근 활동순 정렬 후 상한 적용. `max=0`이면 무제한.
pub fn take_recent<T>(mut items: Vec<T>, max: usize, at: impl Fn(&T) -> f64) -> Vec<T> {
    if max > 0 && items.len() > max {
        items.sort_by(|a, b| {
            at(b)
                .partial_cmp(&at(a))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        items.truncate(max);
    }
    items
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_iso_matches_epoch() {
        assert_eq!(parse_iso_ts("1970-01-01T00:00:00Z"), Some(0.0));
        assert_eq!(
            parse_iso_ts("2026-12-09T00:00:00.500Z"),
            Some(1_796_774_400.5)
        );
        assert_eq!(parse_iso_ts("nope"), None);
    }

    #[test]
    fn first_line_skips_blank() {
        assert_eq!(first_line("\n  \nhello\nworld"), "hello");
    }
}
