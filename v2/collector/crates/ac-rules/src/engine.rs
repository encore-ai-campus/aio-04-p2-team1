//! 규칙 실행 — static.py의 `_emit_regex_rule`/`run_static_rules` 포트.
//!
//! 매치 위치는 byte 단위로 계산하지만 라인 번호·evidence·라인 텍스트 같은
//! 외부 출력은 Python과 동일해야 한다. char 단위가 필요한 곳(hidden evidence,
//! negation window)은 명시적으로 변환한다.

use std::time::Instant;

use fancy_regex::Regex;

use crate::classify::{is_dep_manifest, is_doc_file, is_python_dep_manifest, is_script};
use crate::evidence::{hidden_char_evidence, masked_evidence, safe_evidence};
use crate::patterns::{
    Rule, EDUCATIONAL_HINT, ENV_EXFIL_RULE_ID, ENV_READ, ENV_REFERENCE, HIDDEN_RULE_PREFIX,
    HIDDEN_ZERO_WIDTH, NEGATION_INVERTER_RE, NEGATION_RE, NET_CALL, PLACEHOLDER_HINT,
    PRIVATE_KEY_BEGIN, PRIVATE_KEY_END, PRIVATE_KEY_RULE_ID, REGEX_RULES,
};
use crate::uninspected::detect_uninspected;
use crate::{severity_downgrade, Finding, ScanOutcome, ScannedText};

fn expired(deadline: Option<Instant>) -> bool {
    deadline.is_some_and(|d| Instant::now() >= d)
}

// ---------------------------------------------------------------------------
// 라인 인덱스
// ---------------------------------------------------------------------------

/// 텍스트 라인 오프셋 — 매치 위치 → 라인 번호/라인 텍스트.
/// byte 오프셋 기준이지만 라인 번호는 Python과 동일하게 나온다.
struct LineIndex<'a> {
    text: &'a str,
    starts: Vec<usize>,
}

impl<'a> LineIndex<'a> {
    fn new(text: &'a str) -> Self {
        let mut starts = vec![0usize];
        for (i, b) in text.bytes().enumerate() {
            if b == b'\n' {
                starts.push(i + 1);
            }
        }
        LineIndex { text, starts }
    }

    /// bisect_right(starts, pos) — pos 이하인 마지막 라인 시작의 1-based 번호.
    fn bisect_right(&self, pos: usize) -> usize {
        self.starts.partition_point(|&s| s <= pos)
    }

    /// pos 위치의 1-based 라인 번호와 라인 텍스트.
    fn line_of(&self, pos: usize) -> (usize, &'a str) {
        let line_no = self.bisect_right(pos);
        let end = self.text[pos..]
            .find('\n')
            .map(|i| pos + i)
            .unwrap_or(self.text.len());
        (line_no, &self.text[self.starts[line_no - 1]..end])
    }

    /// pos 위치의 1-based 라인 번호 — 매치 끝이 개행이면 그 라인.
    fn end_line_of(&self, pos: usize) -> usize {
        // pos는 end_pos-1 등 바이트 오프셋이 그대로 들어와 UTF-8 경계가 아닐 수 있다 —
        // &str 슬라이스는 경계 밖에서 panic(panic=abort 시 데몬 종료)이므로 경계까지 내린다.
        let mut pos = pos.min(self.text.len());
        while pos > 0 && !self.text.is_char_boundary(pos) {
            pos -= 1;
        }
        match self.text[pos..].find('\n') {
            None => self.starts.len(),
            Some(i) => self.bisect_right(pos + i),
        }
    }
}

// ---------------------------------------------------------------------------
// 휴리스틱
// ---------------------------------------------------------------------------

fn educational_quote(line: &str) -> bool {
    EDUCATIONAL_HINT.find(line).ok().flatten().is_some()
}

/// generic_secret value가 placeholder·env 참조·식별자이면 True.
fn looks_like_non_secret_value(value: &str) -> bool {
    if value.is_empty() {
        return false;
    }
    if PLACEHOLDER_HINT.find(value).ok().flatten().is_some()
        || ENV_REFERENCE.find(value).ok().flatten().is_some()
    {
        return true;
    }
    // 값은 regex상 ASCII만 허용되므로 isdigit 판별은 ASCII와 동치다.
    let has_secret_chars = value
        .chars()
        .any(|c| c.is_ascii_digit() || matches!(c, '+' | '/' | '='));
    !has_secret_chars && value.chars().any(|c| matches!(c, '_' | '.' | '-'))
}

const NEGATION_WINDOW_CHARS: usize = 45;

/// 매치 시작점 앞 같은 라인의 짧은 윈도(45자)에 부정어가 있으면 True.
fn negated_before(text: &str, start: usize) -> bool {
    let line_start = text[..start].rfind('\n').map(|i| i + 1).unwrap_or(0);
    let before = &text[line_start..start];
    // Python의 text[max(line_start, start - 45):start] — char 단위 45자.
    let n_chars = before.chars().count();
    let skip = n_chars.saturating_sub(NEGATION_WINDOW_CHARS);
    let window: String = before.chars().skip(skip).collect();
    if NEGATION_RE.find(&window).ok().flatten().is_none() {
        return false;
    }
    NEGATION_INVERTER_RE.find(&window).ok().flatten().is_none()
}

/// byte 구간 [lo, hi) 안의 char 수 — Python의 char-index 산술 변환용.
fn chars_in(text: &str, lo: usize, hi: usize) -> usize {
    text[lo..hi].chars().count()
}

// ---------------------------------------------------------------------------
// 규칙 적용
// ---------------------------------------------------------------------------

fn rule_applies(rule: &Rule, path: &str, text: &str) -> bool {
    if rule.script_only && !is_script(path, text) {
        return false;
    }
    if rule.dep_only && !is_dep_manifest(path) {
        return false;
    }
    if rule.rule_id == "supply_chain.typosquat_dependency" && !is_python_dep_manifest(path) {
        return false;
    }
    true
}

/// 패턴 1개의 캡처 반복 중 오류(역추적 한도 등)가 나면 그 패턴의 나머지
/// 매치는 건너뛴다 — Python은 같은 상황에서 예외 없이 계속 돌지만, 적대적
/// 입력의 worst-case는 deadline이 감싸므로 허용 차이로 둔다.
fn emit_regex_rule(
    outcome: &mut ScanOutcome,
    rule: &Rule,
    scanned: &ScannedText,
    index: &LineIndex,
    deadline: Option<Instant>,
) -> bool {
    let text = &scanned.text;
    for pattern in &rule.patterns {
        let iter = pattern.captures_iter(text);
        for caps in iter {
            let Ok(caps) = caps else { break };
            if expired(deadline) {
                outcome.timed_out = true;
                return false;
            }
            let Some(m) = caps.get(0) else { continue };
            let negated = rule.negation_guard && negated_before(text, m.start());
            let (line_no, line) = index.line_of(m.start());
            let end_line = index.end_line_of(m.end());

            if rule.rule_id == "supply_chain.typosquat_dependency"
                && line.trim_start().starts_with('#')
            {
                continue; // 주석 처리된 의존성은 설치되지 않는다.
            }
            if rule.rule_id == "prompt_injection.hidden_zero_width"
                && m.start() == 0
                && line.starts_with('\u{feff}')
            {
                let stripped = line.strip_prefix('\u{feff}').unwrap_or(line);
                if HIDDEN_ZERO_WIDTH.find(stripped).ok().flatten().is_none() {
                    continue; // UTF-8 BOM은 인코딩 서명이지 숨겨진 지시가 아니다.
                }
            }

            let mut secret = "";
            if rule.rule_id == "info_access.generic_secret" {
                secret = caps.get(1).map(|g| g.as_str()).unwrap_or("");
                if looks_like_non_secret_value(secret) {
                    continue; // placeholder / env reference / identifier — not a credential
                }
            }

            let evidence = if rule.mask {
                masked_evidence(line, m.as_str())
            } else if rule.rule_id == "info_access.generic_secret" {
                // 값 그룹(1)만 마스킹 — 키 이름은 근거로 남긴다.
                masked_evidence(line, secret)
            } else if rule.rule_id.starts_with(HIDDEN_RULE_PREFIX) {
                // 매치는 ^로 anchor되어 라인 시작과 일치하므로, 그룹1까지의
                // byte 거리를 char 수로 변환하면 라인 내 char 인덱스가 된다.
                let g1_start = caps.get(1).map(|g| g.start()).unwrap_or(m.start());
                let mut hidden_index = chars_in(text, m.start(), g1_start);
                if rule.rule_id == "prompt_injection.hidden_zero_width"
                    && m.start() == 0
                    && hidden_index == 0
                    && line.starts_with('\u{feff}')
                {
                    let stripped = line.strip_prefix('\u{feff}').unwrap_or(line);
                    if let Ok(Some(sm)) = HIDDEN_ZERO_WIDTH.captures(stripped) {
                        if let Some(g) = sm.get(1) {
                            hidden_index = stripped[..g.start()].chars().count() + 1;
                        }
                    }
                }
                hidden_char_evidence(line, hidden_index)
            } else {
                safe_evidence(line)
            };

            let mut severity = rule.severity.to_string();
            let mut review = false;
            let mut review_note = String::new();
            if negated {
                // 부정 맥락("Never share …")은 차단성 high 대신 low+review.
                severity = "low".to_string();
                review = true;
                review_note = "negated_context".to_string();
            }
            if is_doc_file(&scanned.path)
                && matches!(
                    rule.rule_id,
                    "info_access.generic_secret" | "supply_chain.typosquat_install_command"
                )
            {
                // Examples in documentation are not executable: lower and flag for review.
                severity = severity_downgrade(&severity).to_string();
                review = true;
                review_note = "documentation_example".to_string();
            }
            if rule.rule_id == "network.private_endpoint"
                && !is_script(&scanned.path, &scanned.text)
            {
                // 스크립트 밖(문서·설정)의 localhost/사설 IP는 low+review.
                severity = "low".to_string();
                review = true;
                review_note = "non_executable_context".to_string();
            }
            if rule.category == crate::CATEGORY_PROMPT_INJECTION
                && !rule.rule_id.starts_with(HIDDEN_RULE_PREFIX)
                && educational_quote(line)
            {
                severity = severity_downgrade(&severity).to_string();
                review = true;
                review_note = "possible_educational_quote".to_string();
            }
            outcome.findings.push(Finding {
                rule_id: rule.rule_id.to_string(),
                category: rule.category.to_string(),
                severity,
                path: scanned.path.clone(),
                start_line: line_no,
                end_line,
                evidence,
                review,
                review_note,
            });
        }
    }
    true
}

/// 패턴의 pos 이후 첫 매치 — Python `pattern.search(text, pos)` 대응.
/// anchor가 없는 패턴에만 쓴다(private key BEGIN/END).
fn find_from(re: &Regex, text: &str, pos: usize) -> Option<(usize, usize)> {
    if pos >= text.len() {
        return None;
    }
    re.find(&text[pos..])
        .ok()
        .flatten()
        .map(|m| (pos + m.start(), pos + m.end()))
}

/// PEM 개인키 블록 — BEGIN~END 전체를 1개 finding으로.
fn emit_private_key(outcome: &mut ScanOutcome, scanned: &ScannedText, index: &LineIndex) {
    let text = &scanned.text;
    let mut pos = 0usize;
    loop {
        let Some((bstart, bend)) = find_from(&PRIVATE_KEY_BEGIN, text, pos) else {
            return;
        };
        let end_pos = match find_from(&PRIVATE_KEY_END, text, bend) {
            Some((_, eend)) => eend,
            None => text.len(),
        };
        let (line_no, line) = index.line_of(bstart);
        outcome.findings.push(Finding {
            rule_id: PRIVATE_KEY_RULE_ID.to_string(),
            category: crate::CATEGORY_INFO_ACCESS.to_string(),
            severity: "critical".to_string(),
            path: scanned.path.clone(),
            start_line: line_no,
            end_line: index.end_line_of(end_pos.saturating_sub(1)),
            // BEGIN/END 마커만 근거 — 키 본문은 evidence에 넣지 않는다.
            evidence: safe_evidence(line),
            review: false,
            review_note: String::new(),
        });
        pos = end_pos;
    }
}

/// 환경변수/시크릿 읽기 + 네트워크 송신이 같은 파일에 공존 — 유출 위험.
fn emit_env_exfil(outcome: &mut ScanOutcome, scanned: &ScannedText, index: &LineIndex) {
    let text = &scanned.text;
    let env_m = ENV_READ.find(text).ok().flatten();
    let Some(env_m) = env_m else { return };
    if NET_CALL.find(text).ok().flatten().is_none() {
        return;
    }
    let (line_no, line) = index.line_of(env_m.start());
    outcome.findings.push(Finding {
        rule_id: ENV_EXFIL_RULE_ID.to_string(),
        category: crate::CATEGORY_INFO_ACCESS.to_string(),
        severity: "medium".to_string(),
        path: scanned.path.clone(),
        start_line: line_no,
        end_line: line_no,
        evidence: safe_evidence(line),
        review: false,
        review_note: String::new(),
    });
}

/// 스캔 입력 텍스트 목록에 정적 규칙을 적용한다.
pub fn run_static_rules(files: &[ScannedText], deadline: Option<Instant>) -> ScanOutcome {
    let mut outcome = ScanOutcome::default();
    for scanned in files {
        let text = &scanned.text;
        if text.is_empty() {
            continue;
        }
        let index = LineIndex::new(text);
        for rule in REGEX_RULES.iter() {
            if expired(deadline) {
                outcome.timed_out = true;
                return outcome;
            }
            if rule_applies(rule, &scanned.path, text)
                && !emit_regex_rule(&mut outcome, rule, scanned, &index, deadline)
            {
                return outcome;
            }
        }
        if expired(deadline) {
            outcome.timed_out = true;
            return outcome;
        }
        emit_private_key(&mut outcome, scanned, &index);
        emit_env_exfil(&mut outcome, scanned, &index);
        detect_uninspected(&mut outcome, scanned);
    }
    outcome
}

// ---------------------------------------------------------------------------
// 권한(capability) 검사 — asset_version.permissions용 (static.py 포트)
// ---------------------------------------------------------------------------

fn dangerous_permission(key: &str) -> Option<(&'static str, &'static str)> {
    use crate::{
        CATEGORY_CODE_EXEC, CATEGORY_INFO_ACCESS, CATEGORY_NETWORK, CATEGORY_SUPPLY_CHAIN,
    };
    Some(match key {
        "shell" => (CATEGORY_CODE_EXEC, "high"),
        "exec" => (CATEGORY_CODE_EXEC, "high"),
        "execute" => (CATEGORY_CODE_EXEC, "high"),
        "command" => (CATEGORY_CODE_EXEC, "high"),
        "sudo" => (CATEGORY_CODE_EXEC, "critical"),
        "root" => (CATEGORY_CODE_EXEC, "high"),
        "network" => (CATEGORY_NETWORK, "medium"),
        "internet" => (CATEGORY_NETWORK, "medium"),
        "egress" => (CATEGORY_NETWORK, "medium"),
        "filesystem" => (CATEGORY_INFO_ACCESS, "medium"),
        "file_system" => (CATEGORY_INFO_ACCESS, "medium"),
        "files" => (CATEGORY_INFO_ACCESS, "low"),
        "credentials" => (CATEGORY_INFO_ACCESS, "high"),
        "secrets" => (CATEGORY_INFO_ACCESS, "high"),
        "tokens" => (CATEGORY_INFO_ACCESS, "high"),
        "env" => (CATEGORY_INFO_ACCESS, "medium"),
        "environment" => (CATEGORY_INFO_ACCESS, "medium"),
        "clipboard" => (CATEGORY_INFO_ACCESS, "low"),
        "camera" => (CATEGORY_INFO_ACCESS, "low"),
        "microphone" => (CATEGORY_INFO_ACCESS, "low"),
        "screen" => (CATEGORY_INFO_ACCESS, "medium"),
        "keylog" => (CATEGORY_INFO_ACCESS, "critical"),
        "keychain" => (CATEGORY_INFO_ACCESS, "high"),
        "password" => (CATEGORY_INFO_ACCESS, "high"),
        "admin" => (CATEGORY_CODE_EXEC, "critical"),
        "elevated" => (CATEGORY_CODE_EXEC, "high"),
        "delete" => (CATEGORY_CODE_EXEC, "medium"),
        "write" => (CATEGORY_CODE_EXEC, "low"),
        "install" => (CATEGORY_SUPPLY_CHAIN, "medium"),
        "download" => (CATEGORY_NETWORK, "medium"),
        _ => return None,
    })
}

/// permissions 목록의 위험 capability를 finding으로.
pub fn permission_findings(permissions: &[String], path: &str) -> Vec<Finding> {
    let mut findings = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for perm in permissions {
        let key = perm.trim().to_lowercase();
        if key.is_empty() || !seen.insert(key.clone()) {
            continue;
        }
        let mut mapping = dangerous_permission(&key);
        if mapping.is_none() {
            // "network:egress"·"fs.write" — 마지막 세그먼트 정확 일치만 폴백.
            let tail = key.replace(':', ".");
            if let Some(last) = tail.rsplit('.').next() {
                mapping = dangerous_permission(last);
            }
        }
        let Some((category, severity)) = mapping else {
            continue;
        };
        findings.push(Finding {
            rule_id: "capability.dangerous_permission".to_string(),
            category: category.to_string(),
            severity: severity.to_string(),
            path: path.to_string(),
            start_line: 1,
            end_line: 1,
            evidence: crate::evidence::clip(&format!("permission: {}", perm.trim())),
            review: false,
            review_note: String::new(),
        });
    }
    findings
}
