//! Python 오라클 패리티 테스트 — fixture 디렉터리마다 Python 엔진 출력과
//! Rust 엔진 출력을 비교한다. 기대값은 tests/python_oracle.py가 생성한다.
//!
//! 재생성: python3 v2/collector/crates/ac-skills/tests/python_oracle.py

use std::fs;
use std::path::{Path, PathBuf};

use ac_skills::{inspect_skill_dir, package_digest};
use serde_json::Value;

fn tests_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests")
}

#[test]
fn inspection_matches_python_oracle_for_every_fixture() {
    let tests = tests_dir();
    let mut checked = 0usize;
    for fixture in fs::read_dir(tests.join("fixtures")).expect("fixtures dir") {
        let fixture = fixture.expect("fixture entry");
        if !fixture.file_type().expect("file type").is_dir() {
            continue;
        }
        let name = fixture.file_name().to_string_lossy().into_owned();
        let expected_path = tests.join("expected").join(format!("{name}.json"));
        let expected: Value = serde_json::from_str(
            &fs::read_to_string(&expected_path)
                .unwrap_or_else(|e| panic!("{name}: read {}: {e}", expected_path.display())),
        )
        .expect("valid expected JSON");

        let digest = package_digest(&fixture.path()).unwrap_or_default();
        let actual = inspect_skill_dir(&fixture.path(), &digest);
        assert_eq!(
            actual,
            expected,
            "{name}: Rust inspection must match Python oracle\nrust={}\npython={}",
            serde_json::to_string_pretty(&actual).unwrap(),
            serde_json::to_string_pretty(&expected).unwrap()
        );
        checked += 1;
    }
    assert!(checked >= 6, "at least 6 fixtures required, got {checked}");
}

#[test]
fn scan_payload_contains_inspection_only_when_enabled() {
    // kill switch는 전역 환경변수라 이 테스트는 단일 스레드에서만 의미가 있다 —
    // Rust test harness는 기본적으로 병렬이므로 환경변수 조작 없이 기본 켜짐만 확인.
    let tests = tests_dir();
    let dir = tests.join("fixtures/benign");
    let item = ac_skills::scan_skill_dir(&dir, true, "benign");
    let json = serde_json::to_value(&item).expect("serialize SkillItem");
    assert!(
        json.get("inspection").is_some(),
        "inspection field present by default"
    );
    assert_eq!(json["inspection"]["rule_set_version"], "rules-0.5.2");
    assert_eq!(
        json["inspection"]["package_sha256"],
        item.package_sha256.unwrap_or_default()
    );
    let security = &json["inspection"]["security"];
    assert_eq!(security["status"], "inspected");
    assert_eq!(security["risk"], "low");
    assert_eq!(security["finding_count"], 0);
    assert_eq!(security["findings"], serde_json::json!([]));
}

#[test]
fn digest_unavailable_yields_unavailable_report() {
    let tests = tests_dir();
    let dir = tests.join("fixtures/benign");
    let result = inspect_skill_dir(&dir, "");
    assert_eq!(result["security"]["status"], "unavailable");
    assert_eq!(
        result["security"]["unavailable_reason"],
        "digest_unavailable"
    );
    assert_eq!(result["package_sha256"], "");
}

#[test]
fn rule_set_version_matches_python_version_file() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(4)
        .unwrap();
    let source = fs::read_to_string(root.join("connector/rules/version.py")).expect("version.py");
    let expected = source
        .lines()
        .find_map(|line| line.strip_prefix("RULE_SET_VERSION = "))
        .expect("RULE_SET_VERSION line")
        .trim_matches('"');
    assert_eq!(ac_rules::RULE_SET_VERSION, expected);
}
