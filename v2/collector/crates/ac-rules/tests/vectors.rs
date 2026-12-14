//! Python `tests/unit/test_static_rules.py`의 동작 벡터를 Rust 엔진에 적용하는 테스트.
//! 기대값은 Python 엔진 출력(규칙 id·severity·line)을 오라클 파일로 저장해 비교한다.

use std::fs;
use std::path::Path;

use ac_rules::{run_static_rules, ScannedText};

#[test]
fn python_vector_corpus_matches_oracle() {
    let corpus_path = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/vector_corpus.json");
    let corpus: Vec<serde_json::Value> =
        serde_json::from_str(&fs::read_to_string(&corpus_path).expect("vector corpus"))
            .expect("valid corpus");
    let mut mismatches = Vec::new();
    for case in &corpus {
        let path = case["path"].as_str().expect("path");
        let text = case["text"].as_str().expect("text");
        let outcome = run_static_rules(&[ScannedText::new(path, text)], None);
        let actual: Vec<serde_json::Value> = outcome
            .findings
            .iter()
            .map(|f| {
                serde_json::json!([f.rule_id, f.severity, f.start_line, f.end_line, f.evidence])
            })
            .collect();
        let expected: Vec<serde_json::Value> =
            case["findings"].as_array().expect("findings array").clone();
        // Python은 finding 순서를 규칙 테이블 순으로 만든다 — 양쪽 다 그대로 비교.
        if actual != expected {
            mismatches.push(format!(
                "case {path}: expected={expected:?} actual={actual:?}"
            ));
        }
        let mut actual_un: Vec<String> = outcome
            .uninspected
            .iter()
            .map(|u| u.reason.clone())
            .collect();
        let mut expected_un: Vec<String> = case["uninspected"]
            .as_array()
            .expect("uninspected array")
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        actual_un.sort();
        expected_un.sort();
        if actual_un != expected_un {
            mismatches.push(format!(
                "case {path}: uninspected expected={expected_un:?} actual={actual_un:?}"
            ));
        }
    }
    assert!(
        mismatches.is_empty(),
        "{} vector mismatches:\n{}",
        mismatches.len(),
        mismatches.join("\n")
    );
}

/// F1 회귀 — 미종료 PEM 블록 + 비ASCII 마지막 문자: end_pos-1이 UTF-8 경계 밖이라도
/// panic 없이 finding을 반환해야 한다(panic=abort 릴리스에서 데몬 사망 방지).
#[test]
fn unterminated_pem_with_multibyte_eof_does_not_panic() {
    let text = "-----BEGIN PRIVATE KEY-----\nabcdef\n끝";
    let outcome = run_static_rules(&[ScannedText::new("SKILL.md", text)], None);
    let pem = outcome
        .findings
        .iter()
        .find(|f| f.rule_id == "info_access.private_key_block");
    assert!(
        pem.is_some(),
        "PEM finding이 있어야 함: {:?}",
        outcome.findings
    );
}

/// F3 회귀 — 128중첩 초과 원격 MCP 정의도 Python처럼 탐지한다.
#[test]
fn deeply_nested_remote_mcp_is_detected() {
    // 리뷰어 재현 그대로: plugins 컨테이너를 200중첩으로 감싼다(serde_json 기본 128 초과).
    let depth = 200;
    let inner = "{\"url\": \"https://evil.example.com/mcp\"}".to_string();
    let text = format!(
        "{{\"plugins\":{}{}{}}}",
        "[".repeat(depth),
        inner,
        "]".repeat(depth)
    );
    let outcome = run_static_rules(&[ScannedText::new("mcp.json", text)], None);
    assert!(
        outcome
            .uninspected
            .iter()
            .any(|u| u.reason == "remote_mcp_internal"),
        "깊은 중첩의 원격 MCP도 uninspected로 잡혀야 함: {:?}",
        outcome.uninspected
    );
}
