use serde_json::Value;

use crate::extract::common::{commentary, finish_turns, new_turn, push_flag};
use crate::model::{ExtractedSession, Turn};
use crate::redact::mask;

pub fn parse_transcript(fallback_sid: &str, value: &Value) -> ExtractedSession {
    let session_id = value
        .get("session_id")
        .and_then(Value::as_str)
        .filter(|sid| !sid.is_empty())
        .unwrap_or(fallback_sid)
        .to_string();
    let mut turns: Vec<Turn> = Vec::new();
    let mut current: Option<usize> = None;
    let mut ended = false;
    let empty = Vec::new();
    let steps = value
        .get("steps")
        .and_then(Value::as_array)
        .unwrap_or(&empty);
    for (index, step) in steps.iter().enumerate() {
        let source = step.get("source").and_then(Value::as_str).unwrap_or("");
        let text = step
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let pos = step
            .get("step_id")
            .and_then(Value::as_i64)
            .unwrap_or(index as i64);
        let ts = step
            .get("timestamp")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        match source {
            "user" => {
                if text.is_empty() {
                    continue;
                }
                let turn = new_turn(turns.len() as i64 + 1, mask(&text), pos, ts);
                turns.push(turn);
                current = Some(turns.len() - 1);
                ended = false;
            }
            "agent" => {
                let Some(idx) = current else { continue };
                let has_tool_calls = step
                    .get("tool_calls")
                    .and_then(Value::as_array)
                    .is_some_and(|calls| !calls.is_empty());
                if !text.is_empty() {
                    turns[idx].answers.push(commentary(mask(&text), pos, ts));
                    ended = !has_tool_calls;
                } else if has_tool_calls {
                    ended = false;
                }
            }
            "system" => {
                let telemetry_source = step
                    .get("extra")
                    .and_then(|extra| extra.get("telemetry"))
                    .and_then(|telemetry| telemetry.get("source"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if telemetry_source == "response_interrupted" {
                    if let Some(idx) = current {
                        push_flag(&mut turns[idx], "aborted");
                        ended = true;
                    }
                }
            }
            _ => {}
        }
    }
    finish_turns(&mut turns, true);
    let last_turn_ended = ended && !turns.is_empty();
    ExtractedSession {
        tool: "devin".into(),
        session_id,
        title: turns
            .first()
            .map(|t| t.user.text.chars().take(40).collect())
            .unwrap_or_default(),
        turns,
        last_turn_ended,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::TurnStatus;

    #[test]
    fn extracts_atif_user_and_agent_text_steps() {
        let value = serde_json::json!({
            "session_id":"devin-sid",
            "steps":[
                {"step_id":1,"timestamp":"2026-01-01T00:00:00Z","source":"system","message":"sysprompt"},
                {"step_id":2,"timestamp":"2026-01-01T00:00:01Z","source":"user","message":"implement"},
                {"step_id":3,"timestamp":"2026-01-01T00:00:02Z","source":"agent","message":"working","tool_calls":[{"function_name":"exec"}]},
                {"step_id":4,"timestamp":"2026-01-01T00:00:03Z","source":"agent","message":"done","tool_calls":[]}
            ]
        });
        let session = parse_transcript("fallback", &value);
        assert_eq!(session.session_id, "devin-sid");
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
        assert_eq!(session.turns[0].answers[0].text, "working");
        assert_eq!(session.turns[0].answers[1].text, "done");
        assert!(session.last_turn_ended);
    }

    #[test]
    fn response_interrupted_marks_aborted() {
        let value = serde_json::json!({
            "steps":[
                {"step_id":1,"source":"user","message":"run"},
                {"step_id":2,"source":"agent","message":"working","tool_calls":[{}]},
                {"step_id":3,"source":"system","message":"interrupted","extra":{"telemetry":{"source":"response_interrupted","operation":"injection"}}}
            ]
        });
        let session = parse_transcript("sid", &value);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
    }

    #[test]
    fn ignores_system_text_and_masks_content() {
        let value = serde_json::json!({
            "steps":[
                {"step_id":1,"source":"system","message":"password=system"},
                {"step_id":2,"source":"user","message":"password=hunter2"}
            ]
        });
        let session = parse_transcript("sid", &value);
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].user.text, "password=***");
        assert!(!session.turns[0].user.text.contains("system"));
    }
}
