use serde_json::Value;
use sha2::{Digest, Sha256};

pub const EXTRACTOR_VERSION: &str = "conv-ext-1";
pub const MAX_TEXT_CHARS: usize = 100_000;
pub const MAX_TITLE_CHARS: usize = 200;
pub const MAX_OCCURRED_AT_CHARS: usize = 64;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TurnStatus {
    Complete,
    Aborted,
    NoFinal,
    IncompleteTool,
    NoFinalIncompleteTool,
    InProgress,
}

impl TurnStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Complete => "complete",
            Self::Aborted => "aborted",
            Self::NoFinal => "no_final",
            Self::IncompleteTool => "incomplete_tool",
            Self::NoFinalIncompleteTool => "no_final_incomplete_tool",
            Self::InProgress => "in_progress",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AnswerKind {
    Commentary,
    FinalAnswer,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct UserEvent {
    pub text: String,
    pub pos: i64,
    pub ts: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Answer {
    pub kind: AnswerKind,
    pub text: String,
    pub pos: i64,
    pub ts: String,
}

impl Default for Answer {
    fn default() -> Self {
        Self {
            kind: AnswerKind::Commentary,
            text: String::new(),
            pos: 0,
            ts: String::new(),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Turn {
    pub turn_no: i64,
    pub user: UserEvent,
    pub answers: Vec<Answer>,
    pub flags: Vec<String>,
    pub status: Option<TurnStatus>,
    pub run_pending: bool,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct ParentRef {
    pub parent_id: String,
    pub branch_step: i64,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct ExtractedSession {
    pub tool: String,
    pub session_id: String,
    pub title: String,
    pub turns: Vec<Turn>,
    pub parent: Option<ParentRef>,
    pub inherited_user_steps: i64,
    pub last_turn_ended: bool,
    pub helper_session: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct WireTurn {
    pub turn_key: String,
    pub turn_no: i64,
    pub user_text: String,
    pub commentary_text: Vec<String>,
    pub final_answer_text: String,
    pub status: TurnStatus,
    pub occurred_at: String,
    pub parent_external_session_id: String,
    pub branch_turn_no: Option<i64>,
}

impl WireTurn {
    /// Python `_turn_hash`와 같은 필드 순서/목록 표현 — 로컬 dedupe·멱등 키 전용.
    pub fn content_hash(&self) -> String {
        let raw = serde_json::json!([
            self.user_text,
            self.commentary_text,
            self.final_answer_text,
            self.status.as_str(),
            self.parent_external_session_id,
            self.branch_turn_no,
        ]);
        let bytes = serde_json::to_vec(&raw).unwrap_or_default();
        hex_sha256(&bytes)[..32].to_string()
    }

    pub fn to_json(&self) -> Value {
        serde_json::json!({
            "turn_key": self.turn_key,
            "turn_no": self.turn_no,
            "user_text": self.user_text,
            "commentary_text": self.commentary_text,
            "final_answer_text": self.final_answer_text,
            "status": self.status.as_str(),
            "occurred_at": self.occurred_at,
            "extractor_version": EXTRACTOR_VERSION,
            "parent_external_session_id": self.parent_external_session_id,
            "branch_turn_no": self.branch_turn_no,
        })
    }
}

pub fn hex_sha256(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn cap_chars(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    text.chars().take(limit).collect()
}

/// 서버는 commentary list를 `\n\n`으로 합친 뒤 100k자를 검증한다.
/// 합친 길이가 상한을 넘지 않도록 마지막 항목만 자른다.
pub fn cap_commentary(parts: &[String], limit: usize) -> Vec<String> {
    let mut out = Vec::new();
    let mut used = 0usize;
    for part in parts {
        let separator = if out.is_empty() { 0 } else { 2 };
        let Some(remaining) = limit.checked_sub(used.saturating_add(separator)) else {
            break;
        };
        if remaining == 0 {
            break;
        }
        let count = part.chars().count();
        if count <= remaining {
            used += separator + count;
            out.push(part.clone());
        } else {
            let clipped: String = part.chars().take(remaining).collect();
            used += separator + remaining;
            out.push(clipped);
            break;
        }
    }
    let _ = used;
    out
}

pub fn to_wire_turns(session: &ExtractedSession) -> Vec<WireTurn> {
    let parent_id = session
        .parent
        .as_ref()
        .map(|p| p.parent_id.clone())
        .unwrap_or_default();
    let branch_no = if parent_id.is_empty() {
        None
    } else {
        Some(session.inherited_user_steps)
    };
    session
        .turns
        .iter()
        .map(|turn| {
            let commentary: Vec<String> = turn
                .answers
                .iter()
                .filter(|a| a.kind == AnswerKind::Commentary)
                .map(|a| a.text.clone())
                .collect();
            let final_answer = turn
                .answers
                .iter()
                .filter(|a| a.kind == AnswerKind::FinalAnswer)
                .map(|a| a.text.as_str())
                .collect::<Vec<_>>()
                .join("\n\n");
            WireTurn {
                turn_key: format!("p{}", turn.user.pos),
                turn_no: turn.turn_no,
                user_text: cap_chars(&turn.user.text, MAX_TEXT_CHARS),
                commentary_text: cap_commentary(&commentary, MAX_TEXT_CHARS),
                final_answer_text: cap_chars(&final_answer, MAX_TEXT_CHARS),
                status: turn.status.unwrap_or(TurnStatus::Complete),
                occurred_at: cap_chars(&turn.user.ts, MAX_OCCURRED_AT_CHARS),
                parent_external_session_id: parent_id.clone(),
                branch_turn_no: branch_no,
            }
        })
        .collect()
}

pub fn tool_identity(tool: &str) -> (&'static str, &'static str, &'static str) {
    match tool {
        "claude" => ("claude-unknown", "anthropic", "unknown"),
        "codex" => ("codex", "openai", "codex-cli"),
        "antigravity" => ("antigravity", "google", "antigravity-cli"),
        "devin" => ("devin", "cognition", "devin-cli"),
        "opencode" => ("opencode", "opencode", "opencode"),
        "omp" => ("omp", "omp", "omp-cli"),
        // 확장 도구는 이름을 그대로 쓰되 provider/surface를 unknown으로 둔다.
        _ => ("unknown", "unknown", "unknown"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn session_with_turn() -> ExtractedSession {
        ExtractedSession {
            tool: "claude".into(),
            session_id: "s1".into(),
            title: "title".into(),
            turns: vec![Turn {
                turn_no: 1,
                user: UserEvent {
                    text: "u".into(),
                    pos: 12,
                    ts: "2026-01-01T00:00:00Z".into(),
                },
                answers: vec![
                    Answer {
                        kind: AnswerKind::Commentary,
                        text: "c".into(),
                        pos: 13,
                        ts: String::new(),
                    },
                    Answer {
                        kind: AnswerKind::FinalAnswer,
                        text: "f".into(),
                        pos: 14,
                        ts: String::new(),
                    },
                ],
                status: Some(TurnStatus::Complete),
                ..Default::default()
            }],
            ..Default::default()
        }
    }

    #[test]
    fn wire_turn_matches_server_field_contract() {
        let wire = to_wire_turns(&session_with_turn());
        assert_eq!(wire.len(), 1);
        assert_eq!(wire[0].turn_key, "p12");
        assert_eq!(wire[0].turn_no, 1);
        assert_eq!(wire[0].commentary_text, vec!["c"]);
        assert_eq!(wire[0].final_answer_text, "f");
        let json = wire[0].to_json();
        for key in [
            "turn_key",
            "turn_no",
            "user_text",
            "commentary_text",
            "final_answer_text",
            "status",
            "occurred_at",
            "extractor_version",
            "parent_external_session_id",
            "branch_turn_no",
        ] {
            assert!(json.get(key).is_some(), "missing {key}");
        }
        assert!(json.get("tool_result").is_none());
    }

    #[test]
    fn content_hash_is_stable_and_status_sensitive() {
        let wire = to_wire_turns(&session_with_turn());
        let mut changed = wire.clone();
        assert_eq!(wire[0].content_hash(), wire[0].content_hash());
        changed[0].status = TurnStatus::InProgress;
        assert_ne!(wire[0].content_hash(), changed[0].content_hash());
    }

    #[test]
    fn commentary_cap_applies_to_joined_length() {
        let parts = vec!["a".repeat(99_999), "bcdef".into()];
        let capped = cap_commentary(&parts, 100_000);
        assert_eq!(capped.len(), 1);
        assert!(capped.join("\n\n").chars().count() <= 100_000);
    }

    #[test]
    fn identity_matches_source_registry() {
        assert_eq!(tool_identity("devin"), ("devin", "cognition", "devin-cli"));
        assert_eq!(tool_identity("omp"), ("omp", "omp", "omp-cli"));
        assert_eq!(
            tool_identity("opencode"),
            ("opencode", "opencode", "opencode")
        );
    }
}
