use serde_json::Value;

use crate::extract::common::{commentary, finish_turns, new_turn, push_flag};
use crate::jsonl::LineExtractor;
use crate::model::{ExtractedSession, ParentRef, Turn};
use crate::redact::mask;

#[derive(Debug, Default)]
pub struct AntigravityExtractor {
    session_id: String,
    branch_step: i64,
    turns: Vec<Turn>,
    current: Option<usize>,
    inherited_user_steps: i64,
    ended: bool,
}

impl AntigravityExtractor {
    pub fn new(session_id: impl Into<String>, branch_step: i64) -> Self {
        Self {
            session_id: session_id.into(),
            branch_step,
            ..Default::default()
        }
    }
}

fn pb_varint(data: &[u8], pos: &mut usize) -> Option<u64> {
    let mut result = 0u64;
    let mut shift = 0u32;
    while *pos < data.len() {
        let byte = data[*pos];
        *pos += 1;
        result |= u64::from(byte & 0x7f) << shift;
        if byte & 0x80 == 0 {
            return Some(result);
        }
        shift += 7;
        if shift > 63 {
            return None;
        }
    }
    None
}

pub fn parse_parent_reference(blob: &[u8]) -> Option<ParentRef> {
    let mut pos = 0usize;
    let mut branch_step = -1i64;
    let mut parent_id = String::new();
    while pos < blob.len() {
        let key = pb_varint(blob, &mut pos)?;
        let field = key >> 3;
        let wire = key & 7;
        match wire {
            0 => {
                let value = pb_varint(blob, &mut pos)?;
                if field == 2 {
                    branch_step = i64::try_from(value).ok()?;
                }
            }
            2 => {
                let len = usize::try_from(pb_varint(blob, &mut pos)?).ok()?;
                let end = pos.checked_add(len)?;
                if end > blob.len() {
                    return None;
                }
                if field == 6 {
                    parent_id = String::from_utf8_lossy(&blob[pos..end]).into_owned();
                }
                pos = end;
            }
            1 => pos = pos.checked_add(8)?.min(blob.len()),
            5 => pos = pos.checked_add(4)?.min(blob.len()),
            _ => return None,
        }
    }
    if parent_id.is_empty() && branch_step < 0 {
        None
    } else {
        Some(ParentRef {
            parent_id,
            branch_step,
        })
    }
}

impl LineExtractor for AntigravityExtractor {
    fn consume_line(&mut self, pos: usize, line: &str) {
        let Ok(data) = serde_json::from_str::<Value>(line) else {
            return;
        };
        let kind = data.get("type").and_then(Value::as_str).unwrap_or("");
        let step = data
            .get("step_index")
            .and_then(Value::as_i64)
            .unwrap_or(pos as i64);
        let inherited = step <= self.branch_step;
        if kind == "USER_INPUT" {
            static USER_REQ: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
            let re = USER_REQ.get_or_init(|| {
                regex::Regex::new(r"(?s)<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>").expect("valid")
            });
            let content = data.get("content").and_then(Value::as_str).unwrap_or("");
            let text = re
                .captures(content)
                .and_then(|caps| caps.get(1).map(|m| m.as_str()))
                .unwrap_or(content)
                .trim()
                .to_string();
            if inherited {
                self.inherited_user_steps += 1;
                self.current = None;
                return;
            }
            let ts = data
                .get("created_at")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let turn = new_turn(self.turns.len() as i64 + 1, mask(&text), step, ts);
            self.turns.push(turn);
            self.current = Some(self.turns.len() - 1);
            self.ended = false;
            return;
        }
        let Some(idx) = self.current else {
            return;
        };
        match kind {
            "PLANNER_RESPONSE" => {
                let status = data.get("status").and_then(Value::as_str).unwrap_or("");
                let has_tool_calls = data
                    .get("tool_calls")
                    .and_then(Value::as_array)
                    .is_some_and(|calls| !calls.is_empty());
                self.ended = status == "CANCELED" || (status == "DONE" && !has_tool_calls);
                if status == "CANCELED" {
                    push_flag(&mut self.turns[idx], "aborted");
                }
                let text = data
                    .get("content")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if !text.is_empty() {
                    let ts = data
                        .get("created_at")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    self.turns[idx]
                        .answers
                        .push(commentary(mask(&text), step, ts));
                    self.turns[idx].run_pending = false;
                }
            }
            "GENERIC" => {
                self.ended = false;
                match data.get("status").and_then(Value::as_str).unwrap_or("") {
                    "RUNNING" => self.turns[idx].run_pending = true,
                    "CANCELED" => push_flag(&mut self.turns[idx], "aborted"),
                    "ERROR" => push_flag(&mut self.turns[idx], "tool_error"),
                    _ => {}
                }
            }
            _ => self.ended = false,
        }
    }

    fn finish(&self) -> ExtractedSession {
        let mut turns = self.turns.clone();
        for turn in &mut turns {
            if turn.run_pending {
                push_flag(turn, "tool_incomplete");
                turn.run_pending = false;
            }
        }
        finish_turns(&mut turns, true);
        ExtractedSession {
            tool: "antigravity".into(),
            session_id: self.session_id.clone(),
            title: turns
                .first()
                .map(|t| t.user.text.chars().take(40).collect())
                .unwrap_or_default(),
            turns,
            inherited_user_steps: self.inherited_user_steps,
            last_turn_ended: self.ended && !self.turns.is_empty(),
            ..Default::default()
        }
    }

    fn clear(&mut self) {
        *self = Self::new(self.session_id.clone(), self.branch_step);
    }
}

pub fn parse_lines<'a>(
    session_id: &str,
    branch_step: i64,
    lines: impl Iterator<Item = &'a str>,
) -> ExtractedSession {
    let mut extractor = AntigravityExtractor::new(session_id, branch_step);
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
    fn extracts_user_request_and_done_answer() {
        let lines = [
            r#"{"type":"USER_INPUT","step_index":3,"created_at":"2026-01-01T00:00:00Z","content":"<USER_REQUEST>hello</USER_REQUEST>"}"#,
            r#"{"type":"PLANNER_RESPONSE","step_index":4,"created_at":"2026-01-01T00:00:01Z","status":"DONE","content":"answer"}"#,
        ];
        let session = parse_lines("agy", -1, lines.iter().copied());
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].user.pos, 3);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
        assert!(session.last_turn_ended);
    }

    #[test]
    fn inherited_user_steps_are_counted_but_not_uploaded() {
        let lines = [
            r#"{"type":"USER_INPUT","step_index":1,"content":"<USER_REQUEST>old</USER_REQUEST>"}"#,
            r#"{"type":"USER_INPUT","step_index":2,"content":"<USER_REQUEST>new</USER_REQUEST>"}"#,
            r#"{"type":"PLANNER_RESPONSE","step_index":3,"status":"DONE","content":"answer"}"#,
        ];
        let session = parse_lines("agy", 1, lines.iter().copied());
        assert_eq!(session.inherited_user_steps, 1);
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].user.text, "new");
    }

    #[test]
    fn running_generic_marks_tool_incomplete_and_cancel_aborts() {
        let running = [
            r#"{"type":"USER_INPUT","step_index":1,"content":"u"}"#,
            r#"{"type":"GENERIC","step_index":2,"status":"RUNNING"}"#,
        ];
        let session = parse_lines("agy", -1, running.iter().copied());
        assert_eq!(
            session.turns[0].status,
            Some(TurnStatus::NoFinalIncompleteTool)
        );

        let canceled = [
            r#"{"type":"USER_INPUT","step_index":1,"content":"u"}"#,
            r#"{"type":"PLANNER_RESPONSE","step_index":2,"status":"CANCELED","content":"partial"}"#,
        ];
        let session = parse_lines("agy", -1, canceled.iter().copied());
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
    }

    #[test]
    fn parses_parent_reference_protobuf_fields() {
        // field 2 varint 5, field 6 length-delimited "parent"
        let blob = [0x10, 0x05, 0x32, 0x06, b'p', b'a', b'r', b'e', b'n', b't'];
        let parent = parse_parent_reference(&blob).expect("parent");
        assert_eq!(parent.branch_step, 5);
        assert_eq!(parent.parent_id, "parent");
    }
}
