//! `crate::events` 계약 — Python `collector_common.py` 헬퍼 패리티.

use agentcenter_collector::events::{
    base_status, clip, event_id, has_tool_result, is_decision_tool, iso, iter_jsonl, now_iso,
    read_edges, redact_secrets, run_status_for, text_of_content, tool_use_names, usage_int,
};
use serde_json::json;

#[test]
fn event_id_is_deterministic_and_prefix_scoped() {
    let a = event_id("sess", "run_state_changed", "running", 7, "tag", "evt_");
    let b = event_id("sess", "run_state_changed", "running", 7, "tag", "evt_");
    assert_eq!(a, b);
    assert!(a.starts_with("evt_"));
    assert_eq!(a.len(), "evt_".len() + 32);
    assert!(a["evt_".len()..].chars().all(|c| c.is_ascii_hexdigit()));
}

#[test]
fn event_id_changes_with_every_identity_component() {
    let base = event_id("s", "t", "st", 1, "tag", "p");
    let variants = [
        event_id("s2", "t", "st", 1, "tag", "p"),
        event_id("s", "t2", "st", 1, "tag", "p"),
        event_id("s", "t", "st2", 1, "tag", "p"),
        event_id("s", "t", "st", 2, "tag", "p"),
        event_id("s", "t", "st", 1, "tag2", "p"),
    ];
    for v in variants {
        assert_ne!(base, v, "identity component must affect id");
    }
}

#[test]
fn iso_epoch_is_exact() {
    assert_eq!(iso(0.0), "1970-01-01T00:00:00.000Z");
}

#[test]
fn iso_roundtrips_known_timestamps() {
    assert_eq!(iso(86_400.0), "1970-01-02T00:00:00.000Z");
    assert_eq!(iso(1_234_567_890.0), "2009-02-13T23:31:30.000Z");
    assert_eq!(iso(1_700_000_000.5), "2023-11-14T22:13:20.500Z");
    assert_eq!(iso(951_782_400.0), "2000-02-29T00:00:00.000Z");
}

#[test]
fn now_iso_has_millisecond_utc_shape() {
    let now = now_iso();
    assert_eq!(now.len(), "1970-01-01T00:00:00.000Z".len());
    assert!(now.ends_with('Z'));
    assert_eq!(&now[4..5], "-");
    assert_eq!(&now[19..20], ".");
}

#[test]
fn clip_collapses_whitespace_and_truncates_chars() {
    assert_eq!(clip("  hello \n\t world  ", 100), "hello world");
    assert_eq!(clip("hello world", 5), "hello");
    assert_eq!(clip("가나다라마", 3), "가나다");
    assert_eq!(clip("", 10), "");
    assert_eq!(clip("   ", 10), "");
}

#[test]
fn clip_redacts_before_truncating() {
    let out = clip("token=sk-abcdefgh12345678 and more", 200);
    assert!(!out.contains("sk-abcdefgh12345678"), "{out}");
    assert!(out.contains("token=***"), "{out}");
}

#[test]
fn iter_jsonl_skips_broken_and_non_object_lines() {
    let data = b"{\"a\":1}\n\nnot json\n[1,2]\n{\"b\":2}\r\n42\n";
    let items: Vec<_> = iter_jsonl(data).collect();
    assert_eq!(items, vec![json!({"a": 1}), json!({"b": 2})]);
}

#[test]
fn iter_jsonl_skips_invalid_utf8_lines() {
    let mut data = b"{\"ok\":1}\n".to_vec();
    data.extend_from_slice(&[0xff, 0xfe, b'\n']);
    data.extend_from_slice(b"{\"after\":2}\n");
    let items: Vec<_> = iter_jsonl(&data).collect();
    assert_eq!(items, vec![json!({"ok": 1}), json!({"after": 2})]);
}

#[test]
fn text_of_content_handles_string_and_block_arrays() {
    assert_eq!(text_of_content(&json!("plain text")), "plain text");
    let blocks = json!([
        {"type": "text", "text": "first"},
        {"type": "tool_use", "name": "x"},
        {"type": "output_text", "text": "second"},
        {"type": "text", "text": 5}
    ]);
    assert_eq!(text_of_content(&blocks), "first\nsecond");
    assert_eq!(text_of_content(&json!({"type": "text", "text": "x"})), "");
    assert_eq!(text_of_content(&json!(null)), "");
}

#[test]
fn tool_use_names_and_has_tool_result() {
    let blocks = json!([
        {"type": "tool_use", "name": "Bash"},
        {"type": "tool_call", "name": "Read"},
        {"type": "function_call"},
        {"type": "tool_result", "content": "ok"},
        {"type": "text", "text": "hi"}
    ]);
    assert_eq!(tool_use_names(&blocks), vec!["Bash", "Read", "tool"]);
    assert!(has_tool_result(&blocks));
    assert!(!has_tool_result(&json!([{"type": "text"}])));
    assert!(tool_use_names(&json!("str")).is_empty());
}

#[test]
fn base_status_uses_idle_boundary() {
    assert_eq!(base_status(100.0, 144.9), "working");
    assert_eq!(base_status(100.0, 145.0), "rest");
    assert_eq!(base_status(100.0, 100.0), "working");
}

#[test]
fn read_edges_reads_small_middle_and_large_files() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("log.txt");

    std::fs::write(&path, b"0123456789").unwrap();
    let (head, tail) = read_edges(&path, 4, 4).unwrap();
    assert_eq!(head, b"0123");
    assert_eq!(tail, b"6789");

    // 작은 파일 — 전체가 head, tail 없음
    let (head, tail) = read_edges(&path, 64, 64).unwrap();
    assert_eq!(head, b"0123456789");
    assert!(tail.is_empty());

    // 중간 크기 — head 이후 전체가 tail(중간 구간 유실 없음)
    let (head, tail) = read_edges(&path, 4, 64).unwrap();
    assert_eq!(head, b"0123");
    assert_eq!(tail, b"456789");

    // 없는 파일 — 에러 대신 빈 결과
    let (head, tail) = read_edges(&dir.path().join("missing"), 4, 4).unwrap();
    assert!(head.is_empty() && tail.is_empty());
}

#[test]
fn redact_secrets_covers_common_credential_shapes() {
    let cases = [
        ("Authorization: Bearer abcdefgh12345678", "abcdefgh12345678"),
        (
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature12345",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature12345",
        ),
        ("api_key = sk-abcdefgh12345678", "sk-abcdefgh12345678"),
        (
            "DATABASE_URL=postgres://user:pass@host:5432/db",
            "user:pass@",
        ),
        ("password=hunter2supersecret", "hunter2supersecret"),
        ("apiKey: abcdef123456", "abcdef123456"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
            "MIIEow",
        ),
    ];
    for (input, leaked) in cases {
        let out = redact_secrets(input);
        assert!(!out.contains(leaked), "input={input:?} out={out:?}");
    }
    assert_eq!(redact_secrets(""), "");
}

#[test]
fn redact_secrets_leaves_usage_metrics_alone() {
    for text in [
        "token_count = 5",
        "input_tokens=42",
        "output_token_total: 9",
        "max_tokens=100",
    ] {
        assert_eq!(redact_secrets(text), text);
    }
}

#[test]
fn run_status_and_decision_tool_mapping() {
    assert_eq!(run_status_for("working"), "running");
    assert_eq!(run_status_for("decision"), "waiting_input");
    assert_eq!(run_status_for("rest"), "idle");
    assert_eq!(run_status_for("ended"), "unknown");
    assert!(is_decision_tool("ask_user_question"));
    assert!(is_decision_tool("Some.Ask_User_Question"));
    assert!(!is_decision_tool("Bash"));
}

#[test]
fn usage_int_accepts_non_negative_integers_only() {
    assert_eq!(usage_int(Some(&json!(0))), Some(0));
    assert_eq!(usage_int(Some(&json!(123))), Some(123));
    assert_eq!(usage_int(Some(&json!(-1))), None);
    assert_eq!(usage_int(Some(&json!(1.5))), None);
    assert_eq!(usage_int(Some(&json!(true))), None);
    assert_eq!(usage_int(Some(&json!("5"))), None);
    assert_eq!(usage_int(None), None);
}
