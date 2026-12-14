//! `Masker` 수용 테스트 — 토큰 치환, 필드명 마스킹, 이메일 보존, 절단 상한.

use agentcenter_collector::mask::{Masker, MAX_TEXT_CHARS};
use serde_json::json;

#[test]
fn masks_common_token_and_key_shapes() {
    let masker = Masker::new();
    let text = concat!(
        "sk sk-abcdefghijklmnop123456 ",
        "oc oc_p_abcdefghijklmnop1234 ",
        "AKIA AKIAABCDEFGHIJKLMNOP ",
        "ghp ghp_abcdefghijklmnopqrst ",
        "xox xoxb-1234567890-abcdefghij ",
        "auth Bearer abc.def.ghi"
    );

    let out = masker.mask_text(text);

    assert!(!out.contains("sk-abcdefghijklmnop123456"));
    assert!(!out.contains("oc_p_abcdefghijklmnop1234"));
    assert!(!out.contains("AKIAABCDEFGHIJKLMNOP"));
    assert!(!out.contains("ghp_abcdefghijklmnopqrst"));
    assert!(!out.contains("xoxb-1234567890-abcdefghij"));
    assert!(!out.contains("abc.def.ghi"));
    assert!(out.contains("***"));
}

#[test]
fn masks_generic_key_value_credentials() {
    let masker = Masker::new();

    assert_eq!(masker.mask_text("password=hunter2"), "***");
    assert_eq!(masker.mask_text("api-key: s3cr3t-value"), "***");
    assert_eq!(masker.mask_text("TOKEN = abc123"), "***");
}

#[test]
fn masks_values_of_sensitive_fields_in_json() {
    let masker = Masker::new();
    let mut value = json!({
        "access_token": "opaque-value",
        "Authorization": "Bearer zzz.yyy",
        "user": {"password": "p@ssw0rd"},
        "credential": "abc",
        "note": "hello dev@example.com",
        "count": 7
    });

    masker.mask_value(&mut value);

    assert_eq!(value["access_token"], "***");
    assert_eq!(value["Authorization"], "***");
    assert_eq!(value["user"]["password"], "***");
    assert_eq!(value["credential"], "***");
    assert_eq!(value["note"], "hello dev@example.com");
    assert_eq!(value["count"], 7);
}

#[test]
fn preserves_email_addresses() {
    let masker = Masker::new();
    let text = "contact dev@example.com or ops@example.org";

    assert_eq!(masker.mask_text(text), text);
}

#[test]
fn truncates_oversized_strings() {
    let masker = Masker::new();
    let long = "a".repeat(MAX_TEXT_CHARS + 5_000);

    let out = masker.mask_text(&long);

    assert!(out.ends_with("…[truncated]"));
    assert_eq!(
        out.chars().count(),
        MAX_TEXT_CHARS + "…[truncated]".chars().count()
    );
}
