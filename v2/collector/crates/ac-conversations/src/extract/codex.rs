use serde_json::Value;

use crate::extract::common::{commentary, final_answer, finish_turns, new_turn, push_flag};
use crate::jsonl::LineExtractor;
use crate::model::{ExtractedSession, Turn};
use crate::redact::mask;

#[derive(Debug, Default)]
pub struct CodexExtractor {
    fallback_sid: String,
    session_id: String,
    source_subagent: bool,
    turns: Vec<Turn>,
    current: Option<usize>,
    ended: bool,
}

impl CodexExtractor {
    pub fn new(fallback_sid: impl Into<String>) -> Self {
        let fallback_sid = fallback_sid.into();
        Self {
            session_id: fallback_sid.clone(),
            fallback_sid,
            ..Default::default()
        }
    }
}

pub fn session_key_from_filename(name: &str) -> String {
    static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let re = RE.get_or_init(|| {
        regex::Regex::new(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
            .expect("valid")
    });
    re.find(name)
        .map(|m| m.as_str().to_string())
        .unwrap_or_else(|| name.to_string())
}

fn question_reply_text(text: &str) -> String {
    let body = text
        .replace("<send_user_message_question_reply>", "")
        .replace("</send_user_message_question_reply>", "")
        .trim()
        .to_string();
    let Ok(items) = serde_json::from_str::<Value>(&body) else {
        return "[AI 질문에 대한 사용자 선택] (해석 불가)".into();
    };
    let parts: Vec<String> = items
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| {
                    let question = item.get("question")?.as_str()?;
                    let answer = item.get("answer")?.as_str()?;
                    Some(format!("[AI 질문] {question}\n[사용자 답] {answer}"))
                })
                .collect()
        })
        .unwrap_or_default();
    if parts.is_empty() {
        "[AI 질문에 대한 사용자 선택] (내용 없음)".into()
    } else {
        parts.join("\n")
    }
}

impl LineExtractor for CodexExtractor {
    fn consume_line(&mut self, pos: usize, line: &str) {
        let Ok(data) = serde_json::from_str::<Value>(line) else {
            return;
        };
        let payload = data.get("payload").cloned().unwrap_or(Value::Null);
        let entry_type = data.get("type").and_then(Value::as_str).unwrap_or("");
        if entry_type == "session_meta" {
            if let Some(id) = payload.get("id").and_then(Value::as_str) {
                if !id.is_empty() {
                    self.session_id = id.to_string();
                }
            }
            self.source_subagent = payload
                .get("source")
                .and_then(Value::as_object)
                .is_some_and(|source| source.contains_key("subagent"));
            return;
        }
        if entry_type != "event_msg" {
            return;
        }
        let payload_type = payload.get("type").and_then(Value::as_str).unwrap_or("");
        match payload_type {
            "task_started" => self.ended = false,
            "task_complete" => self.ended = true,
            "turn_aborted" => {
                if let Some(idx) = self.current {
                    push_flag(&mut self.turns[idx], "aborted");
                    self.ended = true;
                }
            }
            "item_completed" => {}
            _ => return,
        }
        if payload_type != "item_completed" {
            return;
        }
        let item = payload.get("item").cloned().unwrap_or(Value::Null);
        let item_type = item.get("type").and_then(Value::as_str).unwrap_or("");
        if !matches!(item_type, "UserMessage" | "AgentMessage") {
            return;
        }
        let raw_text = match item.get("content") {
            Some(Value::Array(blocks)) => blocks
                .iter()
                .filter_map(|block| block.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join(""),
            Some(Value::String(text)) => text.clone(),
            _ => String::new(),
        };
        let text = raw_text.replace("\\\n", "\n").trim().to_string();
        let ts = data
            .get("timestamp")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if item_type == "UserMessage" {
            let text = if text.starts_with("<send_user_message_question_reply>") {
                question_reply_text(&text)
            } else {
                text
            };
            let turn = new_turn(self.turns.len() as i64 + 1, mask(&text), pos as i64, ts);
            self.turns.push(turn);
            self.current = Some(self.turns.len() - 1);
            self.ended = false;
            return;
        }
        let Some(idx) = self.current else {
            return;
        };
        if text.is_empty() {
            return;
        }
        let answer = if item.get("phase").and_then(Value::as_str) == Some("final_answer") {
            final_answer(mask(&text), pos as i64, ts)
        } else {
            commentary(mask(&text), pos as i64, ts)
        };
        self.turns[idx].answers.push(answer);
    }

    fn finish(&self) -> ExtractedSession {
        let mut turns = self.turns.clone();
        finish_turns(&mut turns, false);
        ExtractedSession {
            tool: "codex".into(),
            session_id: if self.session_id.is_empty() {
                self.fallback_sid.clone()
            } else {
                self.session_id.clone()
            },
            title: turns
                .first()
                .map(|t| t.user.text.chars().take(40).collect())
                .unwrap_or_default(),
            turns,
            helper_session: self.source_subagent,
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
    let mut extractor = CodexExtractor::new(fallback_sid);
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
    fn extracts_explicit_final_answer_without_promotion() {
        let lines = [
            r#"{"type":"session_meta","timestamp":"2026-01-01T00:00:00Z","payload":{"id":"codex-sid","source":"cli"}}"#,
            r#"{"type":"event_msg","timestamp":"2026-01-01T00:00:01Z","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"text":"fix bug"}]}}}"#,
            r#"{"type":"event_msg","timestamp":"2026-01-01T00:00:02Z","payload":{"type":"item_completed","item":{"type":"AgentMessage","phase":"commentary","content":[{"text":"looking"}]}}}"#,
            r#"{"type":"event_msg","timestamp":"2026-01-01T00:00:03Z","payload":{"type":"item_completed","item":{"type":"AgentMessage","phase":"final_answer","content":[{"text":"fixed"}]}}}"#,
            r#"{"type":"event_msg","timestamp":"2026-01-01T00:00:04Z","payload":{"type":"task_complete"}}"#,
        ];
        let session = parse_lines("fallback", lines.iter().copied());
        assert_eq!(session.session_id, "codex-sid");
        assert_eq!(session.turns[0].user.pos, 1);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
        assert_eq!(session.turns[0].answers[0].text, "looking");
        assert_eq!(session.turns[0].answers[1].text, "fixed");
        assert!(session.last_turn_ended);
    }

    #[test]
    fn commentary_only_is_no_final_in_codex() {
        let lines = [
            r#"{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"text":"u"}]}}}"#,
            r#"{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"AgentMessage","content":[{"text":"working"}]}}}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert_eq!(session.turns[0].status, Some(TurnStatus::NoFinal));
    }

    #[test]
    fn turn_aborted_marks_current_turn() {
        let lines = [
            r#"{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"text":"u"}]}}}"#,
            r#"{"type":"event_msg","payload":{"type":"turn_aborted"}}"#,
        ];
        let session = parse_lines("sid", lines.iter().copied());
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
        assert!(session.last_turn_ended);
    }

    #[test]
    fn parses_question_reply_and_session_key() {
        assert_eq!(
            session_key_from_filename(
                "rollout-2026-12-01T00-00-00-123e4567-e89b-12d3-a456-426614174000.jsonl"
            ),
            "123e4567-e89b-12d3-a456-426614174000"
        );
        let text = "<send_user_message_question_reply>[{\"question\":\"q\",\"answer\":\"a\"}]</send_user_message_question_reply>";
        assert!(question_reply_text(text).contains("[AI 질문] q"));
    }
}
