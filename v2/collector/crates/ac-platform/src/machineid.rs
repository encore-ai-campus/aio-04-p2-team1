//! Stable per-machine fingerprint for enroll dedup.
//!
//! macOS: IOPlatformUUID via `ioreg -rd1 -c IOPlatformExpertDevice`
//! Linux: /etc/machine-id (fallback /var/lib/dbus/machine-id)
//! Windows: HKLM\SOFTWARE\Microsoft\Cryptography MachineGuid via `reg query`

use std::sync::OnceLock;

static FINGERPRINT: OnceLock<Option<String>> = OnceLock::new();

/// Cached hardware fingerprint — None when the platform id is unavailable.
pub fn machine_fingerprint() -> Option<&'static str> {
    FINGERPRINT.get_or_init(detect).as_deref()
}

fn detect() -> Option<String> {
    #[cfg(target_os = "macos")]
    {
        // sysctl hw.uuid는 최신 macOS에서 unknown oid — ioreg가 정규 경로
        let out = std::process::Command::new("ioreg")
            .args(["-rd1", "-c", "IOPlatformExpertDevice"])
            .output()
            .ok()?;
        out.status
            .success()
            .then(|| parse_ioreg_uuid(&String::from_utf8_lossy(&out.stdout)))
            .flatten()
    }
    #[cfg(target_os = "linux")]
    {
        ["/etc/machine-id", "/var/lib/dbus/machine-id"]
            .iter()
            .find_map(|path| {
                std::fs::read_to_string(path)
                    .ok()
                    .and_then(|raw| clean_id(&raw))
            })
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        let out = std::process::Command::new("reg")
            .args([
                "query",
                r"HKLM\SOFTWARE\Microsoft\Cryptography",
                "/v",
                "MachineGuid",
            ])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .output()
            .ok()?;
        out.status
            .success()
            .then(|| parse_reg_guid(&String::from_utf8_lossy(&out.stdout)))
            .flatten()
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux", target_os = "windows")))]
    {
        None
    }
}

/// 첫 줄만 취하고 허용 문자(alnum + '-')만 남긴다 — machine-id/UUID 형태만 통과.
fn clean_id(raw: &str) -> Option<String> {
    let first = raw.lines().next()?.trim();
    let id: String = first
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-')
        .collect();
    // 실제 플랫폼 id는 8자 이상(32hex machine-id / 36자 UUID) — 짧으면 오탐
    if id.len() < 8 || id.len() > 128 {
        return None;
    }
    Some(id)
}

/// ioreg 출력에서 `"IOPlatformUUID" = "<uuid>"` 값을 파싱.
#[cfg(any(target_os = "macos", test))]
fn parse_ioreg_uuid(output: &str) -> Option<String> {
    output.lines().find_map(|line| {
        line.contains("IOPlatformUUID")
            .then(|| line.split('"').nth(3))
            .flatten()
            .and_then(clean_id)
    })
}

/// `reg query` 출력에서 MachineGuid 값을 파싱 — "    MachineGuid    REG_SZ    <guid>"
#[cfg(any(target_os = "windows", test))]
fn parse_reg_guid(output: &str) -> Option<String> {
    output.lines().find_map(|line| {
        line.contains("MachineGuid")
            .then(|| line.split_whitespace().next_back())
            .flatten()
            .and_then(clean_id)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clean_id_takes_first_line_and_trims() {
        assert_eq!(
            clean_id("  12345678-1234-1234-1234-123456789abc\nextra"),
            Some("12345678-1234-1234-1234-123456789abc".into())
        );
    }

    #[test]
    fn clean_id_rejects_short_or_empty() {
        assert_eq!(clean_id(""), None);
        assert_eq!(clean_id("abc"), None);
        assert_eq!(clean_id("   \n"), None);
    }

    #[test]
    fn clean_id_strips_disallowed_chars() {
        assert_eq!(
            clean_id("abc 1234-5678 def"),
            Some("abc1234-5678def".into())
        );
    }

    #[test]
    fn parse_ioreg_uuid_extracts_value() {
        let out = "  | \"IOPlatformUUID\" = \"11111111-2222-4333-8444-555555555555\"\n";
        assert_eq!(
            parse_ioreg_uuid(out),
            Some("11111111-2222-4333-8444-555555555555".into())
        );
    }

    #[test]
    fn parse_reg_guid_extracts_value() {
        let out = "\r\nHKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Cryptography\r\n    MachineGuid    REG_SZ    12345678-1234-1234-1234-123456789abc\r\n";
        assert_eq!(
            parse_reg_guid(out),
            Some("12345678-1234-1234-1234-123456789abc".into())
        );
    }
}
