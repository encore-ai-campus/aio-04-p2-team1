use serde_json::Value;

use crate::extract::common::{commentary, finish_turns, new_turn, push_flag};
use crate::jsonl::LineExtractor;
use crate::model::{ExtractedSession, Turn};
use crate::redact::mask;

const END_STOPS: [&str; 2] = ["end_turn", "stop_sequence"];
const SKIP_PREFIXES: [&str; 5] = [
    "<local-command-",
    "<command-name>",
    "<command-message>",
    "<system-reminder>",
    "Caveat:",
];

#[derive(Debug, Default)]
pub struct ClaudeExtractor {
    fallback_sid: String,
    session_id: String,
    title: String,
    turns: Vec<Turn>,
    current: Option<usize>,
    ended: bool,
}

impl ClaudeExtractor {
    pub fn new(fallback_sid: impl Into<String>) -> Self {
        let fallback_sid = fallback_sid.into();
        Self {
            session_id: fallback_sid.clone(),
            fallback_sid,
            ..Default::default()
        }
    }
}

fn content_text(content: &Value) -> String {
    if let Some(text) = content.as_str() {
        return text.to_string();
    }
    content
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter(|item| item.get("type").and_then(Value::as_str) == Some("text"))
                .filter_map(|item| item.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join("")
        })
        .unwrap_or_default()
}

impl LineExtractor for ClaudeExtractor {
    fn consume_line(&mut self, pos: usize, line: &str) {
        let Ok(data) = serde_json::from_str::<Value>(line) else {
            return;
        };
        let kind = data.get("type").and_then(Value::as_str).unwrap_or("");
        if kind == "custom-title" {
            let raw = data
                .get("customTitle")
                .or_else(|| data.get("title"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if !raw.is_empty() {
                self.title = mask(raw);
            }
            return;
        }
        if !matches!(kind, "user" | "assistant") {
            return;
        }
        if let Some(sid) = data.get("sessionId").and_then(Value::as_str) {
            if !sid.is_empty() {
                self.session_id = sid.to_string();
            }
        }
        if data.get("isSidechain").and_then(Value::as_bool) == Some(true) {
            return;
        }
        let message = data.get("message").cloned().unwrap_or(Value::Null);
        let text = content_text(message.get("content").unwrap_or(&Value::Null))
            .trim()
            .to_string();
        let ts = data
            .get("timestamp")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if kind == "user" {
            if data.get("isMeta").and_then(Value::as_bool) == Some(true)
                || data.get("isCompactSummary").and_then(Value::as_bool) == Some(true)
            {
                return;
            }
            if text.is_empty() {
                return;
            }
            if text.starts_with("[Request interrupted") {
                if let Some(idx) = self.current {
                    push_flag(&mut self.turns[idx], "aborted");
                    self.ended = true;
                }
                return;
            }
            if SKIP_PREFIXES.iter().any(|prefix| text.starts_with(prefix)) {
                return;
            }
            let turn = new_turn(self.turns.len() as i64 + 1, mask(&text), pos as i64, ts);
            self.turns.push(turn);
            self.current = Some(self.turns.len() - 1);
            self.ended = false;
            return;
        }
        let Some(idx) = self.current else {
            return;
        };
        let stop = message
            .get("stop_reason")
            .and_then(Value::as_str)
            .unwrap_or("");
        self.ended = END_STOPS.contains(&stop);
        if !text.is_empty() {
            self.turns[idx]
                .answers
                .push(commentary(mask(&text), pos as i64, ts));
        }
    }

    fn finish(&self) -> ExtractedSession {
        let mut turns = self.turns.clone();
        finish_turns(&mut turns, true);
        let title = if self.title.is_empty() {
            turns
                .first()
                .map(|t| t.user.text.chars().take(40).collect())
                .unwrap_or_default()
        } else {
            self.title.clone()
        };
        ExtractedSession {
            tool: "claude".into(),
            session_id: if self.session_id.is_empty() {
                self.fallback_sid.clone()
            } else {
                self.session_id.clone()
            },
            title,
            turns,
            last_turn_ended: self.ended && !self.turns.is_empty(),
            ..Default::default()
        }
    }

    fn clear(&mut self) {
        *self = Self::new(self.fallback_sid.clone());
    }
}

pub fn parse_lines<'a>(
    fallback_sid: &str,
    lines: impl Iterator<Item = &'a str>,
) -> ExtractedSession {
    let mut extractor = ClaudeExtractor::new(fallback_sid);
    for (pos, line) in lines.enumerate() {
        extractor.consume_line(pos, line);
    }
    extractor.finish()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::TurnStatus;

    #[test]
    fn extracts_user_commentary_and_promotes_last_answer() {
        let lines = [
            r#"{"type":"user","sessionId":"sid","timestamp":"2026-01-01T00:00:00Z","message":{"content":[{"type":"text","text":"build feature"}]}}"#,
            r#"{"type":"assistant","sessionId":"sid","timestamp":"2026-01-01T00:00:01Z","message":{"stop_reason":"tool_use","content":[{"type":"text","text":"working"}]}}"#,
            r#"{"type":"assistant","sessionId":"sid","timestamp":"2026-01-01T00:00:02Z","message":{"stop_reason":"end_turn","content":[{"type":"text","text":"done"}]}}"#,
        ];
        let session = parse_lines("fallback", lines.iter().copied());
        assert_eq!(session.tool, "claude");
        assert_eq!(session.session_id, "sid");
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].user.pos, 0);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
        assert_eq!(session.turns[0].answers[0].text, "working");
        assert_eq!(session.turns[0].answers[1].text, "done");
        assert!(session.last_turn_ended);
    }

    #[test]
    fn skips_sidechain_meta_tool_result_and_command_text() {
        let lines = [
            r#"{"type":"user","isSidechain":true,"message":{"content":"hidden"}}"#,
            r#"{"type":"user","isMeta":true,"message":{"content":"meta"}}"#,
            r#"{"type":"user","message":{"content":[{"type":"tool_result","content":"x"}]}}"#,
            r#"{"type":"user","message":{"content":"<command-name>x</command-name>"}}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert!(session.turns.is_empty());
    }

    #[test]
    fn interruption_marks_current_turn_aborted() {
        let lines = [
            r#"{"type":"user","message":{"content":"do it"}}"#,
            r#"{"type":"assistant","message":{"content":"working"}}"#,
            r#"{"type":"user","message":{"content":"[Request interrupted by user]"}}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
        assert!(session.last_turn_ended);
    }

    #[test]
    fn masks_user_text_and_custom_title() {
        let lines = [
            r#"{"type":"custom-title","customTitle":"token sk-live_123456789012345"}"#,
            r#"{"type":"user","message":{"content":"password=hunter2"}}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert!(!session.title.contains("sk-live"));
        assert_eq!(session.turns[0].user.text, "password=***");
    }
}
