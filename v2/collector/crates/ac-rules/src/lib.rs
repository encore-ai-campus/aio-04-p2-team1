//! 정적 위험 규칙 엔진 — connector/rules/static.py(rules-0.5.2)의 Rust 포트.
//!
//! 계약:
//! - 5개 카테고리: prompt_injection·code_exec·info_access·network·supply_chain.
//! - 모든 검사는 결정적 정규식/구조 분석 — 셸·네트워크·모델 호출 0회.
//! - 비밀값은 evidence에 원문 대신 ***로 마스킹한다.
//! - 교육용 인용은 prompt_injection finding의 severity를 한 단계 낮추고 review 표시.
//!
//! 매치 위치는 Python이 codepoint 단위인 데 비해 여기서는 byte 단위로 계산하지만,
//! 외부로 나가는 값(라인 번호·evidence 문자열)은 동일해야 한다.

pub mod classify;
pub mod engine;
pub mod evidence;
pub mod patterns;
pub mod uninspected;

pub use engine::{permission_findings, run_static_rules};

/// rules/version.py의 RULE_SET_VERSION과 반드시 동일해야 한다 — 다르면
/// 서버가 기존 scan 결과를 재사용하지 않는다.
pub const RULE_SET_VERSION: &str = "rules-0.5.2";

pub const CATEGORY_PROMPT_INJECTION: &str = "prompt_injection";
pub const CATEGORY_CODE_EXEC: &str = "code_exec";
pub const CATEGORY_INFO_ACCESS: &str = "info_access";
pub const CATEGORY_NETWORK: &str = "network";
pub const CATEGORY_SUPPLY_CHAIN: &str = "supply_chain";

/// 디코딩된 스캔 입력 1건.
#[derive(Debug, Clone)]
pub struct ScannedText {
    pub path: String,
    pub text: String,
}

impl ScannedText {
    pub fn new(path: impl Into<String>, text: impl Into<String>) -> Self {
        ScannedText {
            path: path.into(),
            text: text.into(),
        }
    }
}

/// 스캔 finding 1건.
#[derive(Debug, Clone, PartialEq)]
pub struct Finding {
    pub rule_id: String,
    pub category: String,
    pub severity: String,
    pub path: String,
    pub start_line: usize,
    pub end_line: usize,
    pub evidence: String,
    pub review: bool,
    pub review_note: String,
}

/// 미검사 항목 — 스캔이 커버하지 못한 범위와 사유.
#[derive(Debug, Clone, PartialEq)]
pub struct UninspectedItem {
    pub reason: String,
    pub path: String,
    pub detail: String,
}

impl UninspectedItem {
    pub fn new(reason: &str, path: &str, detail: &str) -> Self {
        UninspectedItem {
            reason: reason.to_string(),
            path: path.to_string(),
            detail: detail.to_string(),
        }
    }
}

/// 정적 규칙 실행 결과.
#[derive(Debug, Default)]
pub struct ScanOutcome {
    pub findings: Vec<Finding>,
    pub uninspected: Vec<UninspectedItem>,
    pub timed_out: bool,
}

pub fn severity_rank(severity: &str) -> i32 {
    match severity {
        "critical" => 3,
        "high" => 2,
        "medium" => 1,
        "low" => 0,
        _ => -1,
    }
}

/// severity를 한 단계 낮춘다 — low는 그대로.
pub fn severity_downgrade(severity: &str) -> &'static str {
    match severity {
        "critical" => "high",
        "high" => "medium",
        "medium" => "low",
        _ => "low",
    }
}

/// findings의 최고 severity → risk. finding이 없으면 low.
pub fn risk_from_findings(findings: &[Finding]) -> &'static str {
    let mut top = "low";
    for f in findings {
        if severity_rank(&f.severity) > severity_rank(top) {
            // severity_rank(low)=0 보다 큰 값만 갱신되므로 static str 유지를 위해 매칭
            top = match f.severity.as_str() {
                "critical" => "critical",
                "high" => "high",
                "medium" => "medium",
                "low" => "low",
                _ => top,
            };
        }
    }
    top
}

/// 미검사 항목이 하나라도 있으면 partial — 없으면 complete.
pub fn completeness_from_uninspected(uninspected: &[UninspectedItem]) -> &'static str {
    if uninspected.is_empty() {
        "complete"
    } else {
        "partial"
    }
}
