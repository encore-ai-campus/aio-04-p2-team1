//! evidence 마스킹 — static.py의 evidence 헬퍼 포트.
//!
//! 문자열 인덱싱은 Python이 codepoint 단위이므로 여기서도 char 단위로 맞춘다 —
//! 출력 evidence 문자열이 동일해야 하기 때문이다.

use crate::patterns::{CRED_BEARER_RE, CRED_QUERY_RE, CRED_USERINFO_RE, HIDDEN_CODEPOINT_RE};

const EVIDENCE_MAX_CHARS: usize = 200;
const HIDDEN_EVIDENCE_CONTEXT: usize = 16;

/// hidden evidence 창에서 가려지는 ASCII secret alphabet.
fn is_mask_alphabet(c: char) -> bool {
    matches!(c, 'A'..='Z' | 'a'..='z' | '0'..='9' | '_' | '+' | '/' | '=' | '-')
}

/// `_HIDDEN_EVIDENCE_CHARS` — 탐지 대상 숨겨진 유니코드 문자.
fn is_hidden_evidence_char(c: char) -> bool {
    matches!(c,
        '\u{200b}' | '\u{200c}' | '\u{200d}' | '\u{2060}' | '\u{feff}'
        | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}'
        | '\u{e0000}'..='\u{e007f}'
    )
}

/// codepoint 기준 길이 제한 — 200자를 넘으면 199자 + '…'.
/// Python str.strip()과 Rust trim()의 공백 집합 차이는 evidence 출력에 영향이
/// 없는 범위라 Rust 표준 trim을 쓴다.
pub fn clip(text: &str) -> String {
    let trimmed = text.trim();
    if trimmed.chars().count() <= EVIDENCE_MAX_CHARS {
        return trimmed.to_string();
    }
    let mut out: String = trimmed.chars().take(EVIDENCE_MAX_CHARS - 1).collect();
    out.push('…');
    out
}

/// 값은 ***로 가리되 hidden codepoint 표기(<U+XXXX>)는 위치 정보로 남긴다.
fn mask_value_preserving_markers(value: &str) -> String {
    let mut rendered = String::new();
    let mut pos = 0usize;
    for m in HIDDEN_CODEPOINT_RE.find_iter(value).flatten() {
        if m.start() > pos {
            rendered.push_str("***");
        }
        rendered.push_str(m.as_str());
        pos = m.end();
    }
    if pos < value.len() {
        rendered.push_str("***");
    }
    rendered
}

/// 줄 단위 자격증명 마스킹 — userinfo·Bearer·쿼리 비밀 파라미터.
pub fn mask_credential_leak(text: &str) -> String {
    // ://<userinfo>@ — userinfo 부분만 마스킹하고 구분자는 보존한다.
    let mut stage = String::with_capacity(text.len());
    let mut pos = 0usize;
    for caps in CRED_USERINFO_RE.captures_iter(text).flatten() {
        let Some(m) = caps.get(0) else { continue };
        stage.push_str(&text[pos..m.start()]);
        if let Some(g) = caps.get(1) {
            stage.push_str("://");
            stage.push_str(&mask_value_preserving_markers(g.as_str()));
            stage.push('@');
        } else {
            stage.push_str(m.as_str());
        }
        pos = m.end();
    }
    stage.push_str(&text[pos..]);

    // Bearer <token>
    let text = stage;
    let mut stage = String::with_capacity(text.len());
    let mut pos = 0usize;
    for caps in CRED_BEARER_RE.captures_iter(&text).flatten() {
        let Some(m) = caps.get(0) else { continue };
        stage.push_str(&text[pos..m.start()]);
        if let Some(g) = caps.get(1) {
            stage.push_str("Bearer ");
            stage.push_str(&mask_value_preserving_markers(g.as_str()));
        } else {
            stage.push_str(m.as_str());
        }
        pos = m.end();
    }
    stage.push_str(&text[pos..]);

    // ?key=value — key 부분(group 1)은 보존, 값(group 2)만 마스킹.
    let text = stage;
    let mut stage = String::with_capacity(text.len());
    let mut pos = 0usize;
    for caps in CRED_QUERY_RE.captures_iter(&text).flatten() {
        let Some(m) = caps.get(0) else { continue };
        stage.push_str(&text[pos..m.start()]);
        match (caps.get(1), caps.get(2)) {
            (Some(k), Some(v)) => {
                stage.push_str(k.as_str());
                stage.push_str(&mask_value_preserving_markers(v.as_str()));
            }
            _ => stage.push_str(m.as_str()),
        }
        pos = m.end();
    }
    stage.push_str(&text[pos..]);
    stage
}

/// 라인 내 비밀값을 ***로 치환 — 부분 문자열과 자격증명 형태도 함께 가린다.
pub fn masked_evidence(line: &str, secret: &str) -> String {
    let line = if secret.is_empty() {
        line.to_string()
    } else {
        line.replace(secret, "***")
    };
    clip(&mask_credential_leak(&line))
}

/// 비밀 규칙이 아닌 finding의 evidence — 자격증명 형태 마스킹 후 클리핑.
pub fn safe_evidence(line: &str) -> String {
    clip(&mask_credential_leak(line))
}

/// hidden은 <U+XXXX>로, ASCII alphabet run은 ***로 시각화한다.
/// start/end는 line의 char 인덱스.
fn render_hidden_window(chars: &[char], start: usize, end: usize) -> String {
    let mut rendered = String::new();
    let mut in_run = false;
    for &c in &chars[start..end] {
        if is_hidden_evidence_char(c) {
            in_run = false;
            rendered.push_str(&format!("<U+{:04X}>", c as u32));
        } else if is_mask_alphabet(c) {
            if !in_run {
                rendered.push_str("***");
                in_run = true;
            }
        } else {
            in_run = false;
            rendered.push(c);
        }
    }
    rendered
}

/// evidence 길이를 제한하되 <U+XXXX> marker는 절반으로 자르지 않는다.
fn clip_preserving_hidden_markers(text: &str) -> String {
    if text.chars().count() <= EVIDENCE_MAX_CHARS {
        return text.to_string();
    }
    let chars: Vec<char> = text.chars().collect();
    let mut cut = EVIDENCE_MAX_CHARS - 1;
    // cut이 <U+ 내부에 떨어지면 미완결 marker를 남기지 않는다 — 마지막 '<'가
    // cut 안에서 닫히지 않으면 그 위치에서 자른다.
    let tail = &chars[..cut];
    if let Some(lt) = tail.iter().rposition(|&c| c == '<') {
        if !tail[lt..].contains(&'>') {
            cut = lt;
        }
    }
    let mut out: String = chars[..cut].iter().collect();
    out.push('…');
    out
}

/// 탐지된 숨겨진 문자 위치 주변 창만 codepoint와 uniform mask로 시각화한다.
/// hidden_index는 line의 char 인덱스.
pub fn hidden_char_evidence(line: &str, hidden_index: usize) -> String {
    let chars: Vec<char> = line.chars().collect();
    let len = chars.len();
    let start = hidden_index.saturating_sub(HIDDEN_EVIDENCE_CONTEXT);
    let end = (hidden_index + 1 + HIDDEN_EVIDENCE_CONTEXT).min(len);
    let prefix = if start > 0 { "…" } else { "" };
    let suffix = if end < len { "…" } else { "" };
    let rendered = format!(
        "{}{}{}",
        prefix,
        render_hidden_window(&chars, start.min(len), end),
        suffix
    );
    clip_preserving_hidden_markers(&mask_credential_leak(&rendered))
}
