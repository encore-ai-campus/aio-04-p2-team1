//! 서버 전송 전 로컬 마스킹 — Python `collector_common._redact_secrets` 포팅.
//!
//! 패턴 기반 방어다. 문장 속에 형식 없이 적힌 비밀값은 잡지 못한다.

use std::sync::OnceLock;

use regex::Regex;

const REDACTED: &str = "***";

fn simple_res() -> &'static [(Regex, &'static str)] {
    static RES: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    RES.get_or_init(|| {
        [
            r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b",
            r"\b(?:sk|rk|pk)[-_][A-Za-z0-9][A-Za-z0-9_-]{7,}\b",
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{15,}\b",
            r"\bgithub_pat_[A-Za-z0-9_]{15,}\b",
            r"\bglpat-[A-Za-z0-9_-]{15,}\b",
            r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"\bASIA[0-9A-Z]{16}\b",
            r"\bAIza[0-9A-Za-z_-]{30,}\b",
            r"\bya29\.[0-9A-Za-z_-]{20,}\b",
        ]
        .iter()
        .map(|pat| (Regex::new(pat).expect("valid regex"), REDACTED))
        .collect()
    })
}

fn auth_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}").expect("valid"))
}

fn url_userinfo_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#@]+@").expect("valid"))
}

fn kv_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r#"\b([A-Za-z][A-Za-z0-9_.\-]{0,63})"?(\s*[:=]\s*)("(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|[^\s"',;)\]}]+)"#,
        )
        .expect("valid")
    })
}

fn camel_secret_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"[a-z](Key|Token|Secret|Password|Passwd|Credential)").expect("valid")
    })
}

fn windows_home_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)([A-Z]:[\\/]+Users[\\/]+)[^\\/\s]+").expect("valid"))
}

fn linux_home_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"/home/[^/\s]+").expect("valid"))
}

fn macos_home_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"/Users/[^/\s]+").expect("valid"))
}

fn is_measurement(segment: &str) -> bool {
    let base = segment.strip_suffix('s').unwrap_or(segment);
    matches!(
        base,
        "count" | "total" | "used" | "remaining" | "limit" | "budget" | "cost" | "price"
    )
}

fn is_secret_name(name: &str) -> bool {
    if camel_secret_re().is_match(name) {
        return true;
    }
    let lower = name.to_ascii_lowercase();
    let parts: Vec<&str> = lower
        .split(['_', '-'])
        .filter(|part| !part.is_empty())
        .collect();
    for (idx, part) in parts.iter().enumerate() {
        if !matches!(
            *part,
            "key"
                | "token"
                | "secret"
                | "password"
                | "passwd"
                | "credential"
                | "apikey"
                | "authkey"
        ) {
            continue;
        }
        if parts.get(idx + 1).is_some_and(|next| is_measurement(next)) {
            continue;
        }
        return true;
    }
    false
}

pub fn redact_secrets(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let mut out = text.to_string();
    for (re, replacement) in simple_res() {
        if let std::borrow::Cow::Owned(replaced) = re.replace_all(&out, *replacement) {
            out = replaced;
        }
    }
    out = auth_re()
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            format!("{} {REDACTED}", &caps[1])
        })
        .into_owned();
    out = url_userinfo_re()
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            format!("{}{REDACTED}@", &caps[1])
        })
        .into_owned();
    kv_re()
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            let name = &caps[1];
            if !is_secret_name(name) {
                return caps[0].to_string();
            }
            let sep = &caps[2];
            let value = &caps[3];
            if let Some(quote) = value.chars().next().filter(|c| matches!(c, '"' | '\'')) {
                format!("{name}{sep}{quote}{REDACTED}{quote}")
            } else {
                format!("{name}{sep}{REDACTED}")
            }
        })
        .into_owned()
}

/// 비밀값 + 개인 홈 경로 마스킹. `/Users/<name>`은 Python보다 강한 macOS 보정이다.
pub fn mask(text: &str) -> String {
    let out = redact_secrets(text);
    let out = windows_home_re()
        .replace_all(&out, |caps: &regex::Captures<'_>| {
            format!("{}<user>", &caps[1])
        })
        .into_owned();
    let out = linux_home_re()
        .replace_all(&out, "/home/<user>")
        .into_owned();
    macos_home_re()
        .replace_all(&out, "/Users/<user>")
        .into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn masks_token_prefixes_and_bearer() {
        let masked = mask("use sk-live_123456789012345 and Bearer abcdefgh123456");
        assert!(!masked.contains("sk-live_123456789012345"));
        assert!(masked.contains("***"));
        assert!(masked.contains("Bearer ***"));
    }

    #[test]
    fn masks_secret_key_values_but_not_usage_metrics() {
        assert_eq!(mask("password=hunter2"), "password=***");
        assert_eq!(mask("api_token: abc123"), "api_token: ***");
        assert_eq!(mask("token_count=42"), "token_count=42");
        assert_eq!(mask("input_tokens_total=42"), "input_tokens_total=42");
        assert_eq!(mask("myPassword=abc"), "myPassword=***");
    }

    #[test]
    fn masks_url_userinfo_and_home_paths() {
        assert_eq!(mask("postgres://u:p@host/db"), "postgres://***@host/db");
        assert_eq!(mask("/home/alice/project"), "/home/<user>/project");
        assert_eq!(mask("/Users/sec/project"), "/Users/<user>/project");
        assert_eq!(mask(r"C:\Users\Alice\repo"), r"C:\Users\<user>\repo");
    }

    #[test]
    fn masks_pem_and_jwt() {
        let pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----";
        assert_eq!(mask(pem), "***");
        let jwt = "eyJabcdef.eyJabcdef.sigabcdef";
        assert_eq!(mask(jwt), "***");
    }
}
