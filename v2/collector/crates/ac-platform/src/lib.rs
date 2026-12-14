//! Platform boundaries: credential storage and default paths.
//!
//! Phase 1 (macOS) stores the credential in a 0600 file under the config dir.
//! Keychain/Credential Manager integration lands with the Windows/Linux phases.

pub mod credential;
pub mod machineid;
pub mod paths;

pub use credential::{Credential, CredentialStore};
pub use machineid::machine_fingerprint;

/// 표시용 호스트명 — 세션키/머신명에 안전한 문자만 남기고 128자로 제한한다.
pub fn hostname() -> String {
    sanitize(&raw_hostname(), |name| name.to_string(), "unknown")
}

/// 짧은 호스트명 — 기존 procscan::hostname과 동일한 첫 라벨(도트 앞).
pub fn hostname_short() -> String {
    // 기존 procscan::hostname과 동일하게 첫 라벨이 비면 'localhost'.
    sanitize(
        &raw_hostname(),
        |name| name.split('.').next().unwrap_or("").to_string(),
        "localhost",
    )
}

/// 호스트명은 프로세스 수명 동안 한 번만 조회한다 — 틱마다 `hostname`을 spawn하면
/// 콘솔 없는 Windows 프로세스에서 창이 주기적으로 깜빡인다.
fn raw_hostname() -> String {
    static RAW: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    RAW.get_or_init(detect_hostname).clone()
}

fn detect_hostname() -> String {
    std::env::var("HOSTNAME")
        .ok()
        .filter(|h| !h.trim().is_empty())
        .or_else(|| {
            std::env::var("COMPUTERNAME")
                .ok()
                .filter(|h| !h.trim().is_empty())
        })
        .or_else(|| {
            let mut cmd = std::process::Command::new("hostname");
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW — 콘솔 없는 프로세스에서 창 깜빡임 방지
            }
            cmd.output()
                .ok()
                .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
                .filter(|h| !h.is_empty())
        })
        .unwrap_or_default()
}

fn sanitize(raw: &str, pick: impl Fn(&str) -> String, fallback: &str) -> String {
    let name = pick(raw);
    let cleaned: String = name
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '-'
            }
        })
        .take(128)
        .collect();
    if cleaned.is_empty() {
        fallback.into()
    } else {
        cleaned
    }
}

#[cfg(test)]
mod hostname_tests {
    use super::*;

    #[test]
    fn hostname_is_safe_and_nonempty() {
        for h in [hostname(), hostname_short()] {
            assert!(!h.is_empty());
            assert!(h
                .chars()
                .all(|c| c.is_alphanumeric() || matches!(c, '.' | '_' | '-')));
        }
    }

    #[test]
    fn sanitize_replaces_unsafe_and_caps_length() {
        let long = "a".repeat(200);
        assert_eq!(
            sanitize("bad host!", |n| n.to_string(), "unknown"),
            "bad-host-"
        );
        assert_eq!(sanitize("", |n| n.to_string(), "unknown"), "unknown");
        assert_eq!(sanitize("", |n| n.to_string(), "localhost"), "localhost");
        assert_eq!(
            sanitize(&long, |n| n.to_string(), "unknown")
                .chars()
                .count(),
            128
        );
        let short = |n: &str| n.split('.').next().unwrap_or("").to_string();
        assert_eq!(
            sanitize("Mac-Studio.local", short, "localhost"),
            "Mac-Studio"
        );
        assert_eq!(sanitize(".local", short, "localhost"), "localhost");
    }
}
