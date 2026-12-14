use serde_json::Value;

use crate::extract::common::{commentary, finish_turns, new_turn, push_flag};
use crate::jsonl::LineExtractor;
use crate::model::{ExtractedSession, Turn};
use crate::redact::mask;

#[derive(Debug, Default)]
pub struct OmpExtractor {
    fallback_sid: String,
    session_id: String,
    title: String,
    turns: Vec<Turn>,
    current: Option<usize>,
    ended: bool,
}

impl OmpExtractor {
    pub fn new(fallback_sid: impl Into<String>) -> Self {
        let fallback_sid = fallback_sid.into();
        Self {
            session_id: fallback_sid.clone(),
            fallback_sid,
            ..Default::default()
        }
    }
}

pub fn session_id_from_stem(stem: &str) -> String {
    stem.split_once('_')
        .map(|(_, id)| id)
        .unwrap_or(stem)
        .to_string()
}

impl LineExtractor for OmpExtractor {
    fn consume_line(&mut self, pos: usize, line: &str) {
        let Ok(data) = serde_json::from_str::<Value>(line) else {
            return;
        };
        let kind = data.get("type").and_then(Value::as_str).unwrap_or("");
        match kind {
            "session" => {
                if let Some(id) = data.get("id").and_then(Value::as_str) {
                    if !id.is_empty() {
                        self.session_id = id.to_string();
                    }
                }
            }
            "title" | "title_change" => {
                if let Some(title) = data.get("title").and_then(Value::as_str) {
                    if !title.is_empty() {
                        self.title = mask(title);
                    }
                }
            }
            "message" => {
                let message = data.get("message").cloned().unwrap_or(Value::Null);
                let role = message.get("role").and_then(Value::as_str).unwrap_or("");
                if !matches!(role, "user" | "assistant") {
                    return;
                }
                let text = match message.get("content") {
                    Some(Value::Array(parts)) => parts
                        .iter()
                        .filter(|part| part.get("type").and_then(Value::as_str) == Some("text"))
                        .filter_map(|part| part.get("text").and_then(Value::as_str))
                        .collect::<Vec<_>>()
                        .join("\n"),
                    Some(Value::String(text)) => text.clone(),
                    _ => String::new(),
                }
                .trim()
                .to_string();
                if text.is_empty() {
                    return;
                }
                let ts = data
                    .get("timestamp")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                if role == "user" {
                    let turn = new_turn(self.turns.len() as i64 + 1, mask(&text), pos as i64, ts);
                    self.turns.push(turn);
                    self.current = Some(self.turns.len() - 1);
                    self.ended = false;
                } else if let Some(idx) = self.current {
                    self.turns[idx]
                        .answers
                        .push(commentary(mask(&text), pos as i64, ts));
                }
            }
            "model_usage" => match data.get("stopReason").and_then(Value::as_str).unwrap_or("") {
                "aborted" => {
                    if let Some(idx) = self.current {
                        push_flag(&mut self.turns[idx], "aborted");
                    }
                    self.ended = true;
                }
                "stop" => self.ended = true,
                "toolUse" | "error" | "length" => self.ended = false,
                _ => {}
            },
            _ => {}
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
            tool: "omp".into(),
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
    let mut extractor = OmpExtractor::new(fallback_sid);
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
    fn extracts_user_and_assistant_text_not_thinking_or_tool_result() {
        let lines = [
            r#"{"type":"session","id":"omp-sid","timestamp":"2026-01-01T00:00:00Z"}"#,
            r#"{"type":"message","timestamp":"2026-01-01T00:00:01Z","message":{"role":"user","content":[{"type":"text","text":"implement"}]}}"#,
            r#"{"type":"message","timestamp":"2026-01-01T00:00:02Z","message":{"role":"assistant","content":[{"type":"thinking","text":"hidden"},{"type":"text","text":"working"},{"type":"toolCall","name":"exec"}]}}"#,
            r#"{"type":"message","timestamp":"2026-01-01T00:00:03Z","message":{"role":"toolResult","content":[{"type":"text","text":"secret output"}]}}"#,
            r#"{"type":"message","timestamp":"2026-01-01T00:00:04Z","message":{"role":"assistant","content":[{"type":"text","text":"done"}]}}"#,
            r#"{"type":"model_usage","timestamp":"2026-01-01T00:00:05Z","stopReason":"stop"}"#,
        ];
        let session = parse_lines("fallback", lines.iter().copied());
        assert_eq!(session.session_id, "omp-sid");
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].answers[0].text, "working");
        assert_eq!(session.turns[0].answers[1].text, "done");
        assert!(!session.turns[0]
            .answers
            .iter()
            .any(|a| a.text.contains("secret output")));
        assert!(session.last_turn_ended);
    }

    #[test]
    fn aborted_stop_reason_marks_aborted() {
        let lines = [
            r#"{"type":"message","timestamp":"t","message":{"role":"user","content":[{"type":"text","text":"run"}]}}"#,
            r#"{"type":"model_usage","stopReason":"aborted"}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
    }

    #[test]
    fn title_and_session_fallback_are_read() {
        assert_eq!(session_id_from_stem("2026-01-01_x-y"), "x-y");
        let lines = [
            r#"{"type":"title","title":"initial"}"#,
            r#"{"type":"title_change","title":"changed"}"#,
            r#"{"type":"message","message":{"role":"user","content":[{"type":"text","text":"u"}]}}"#,
        ];
        let session = parse_lines("fallback", lines.iter().copied());
        assert_eq!(session.title, "changed");
    }
}
