use chrono::TimeZone;
use serde_json::Value;

use crate::extract::common::{commentary, final_answer, finish_turns, new_turn, push_flag};
use crate::model::{ExtractedSession, Turn};
use crate::redact::mask;

#[derive(Debug, Clone, PartialEq)]
pub struct OpencodeMessage {
    pub id: String,
    pub message_type: String,
    pub seq: i64,
    pub time_created_ms: i64,
    pub data: Value,
}

#[derive(Debug, Clone, PartialEq)]
pub struct OpencodePart {
    pub message_id: String,
    pub ordinal: i64,
    pub part_type: String,
    pub data: Value,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct OpencodeSessionMeta {
    pub id: String,
    pub title: String,
    pub parent_id: String,
    pub time_updated_ms: i64,
}

pub fn iso_from_ms(ms: i64) -> String {
    chrono::Utc
        .timestamp_millis_opt(ms)
        .single()
        .map(|dt| dt.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
        .unwrap_or_default()
}

/// v2 schema: session_message(type=user|assistant|idle) + session_part(type=text).
pub fn parse_v2_session(
    meta: &OpencodeSessionMeta,
    messages: &[OpencodeMessage],
    parts: &[OpencodePart],
) -> ExtractedSession {
    let mut sorted_messages = messages.to_vec();
    sorted_messages.sort_by_key(|message| message.seq);
    let mut sorted_parts = parts.to_vec();
    sorted_parts.sort_by_key(|part| (part.message_id.clone(), part.ordinal));

    let mut turns: Vec<Turn> = Vec::new();
    let mut current: Option<usize> = None;
    let mut ended = false;
    for message in &sorted_messages {
        match message.message_type.as_str() {
            "user" => {
                let text = message
                    .data
                    .get("text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if text.is_empty() {
                    continue;
                }
                let turn = new_turn(
                    turns.len() as i64 + 1,
                    mask(&text),
                    message.seq,
                    iso_from_ms(message.time_created_ms),
                );
                turns.push(turn);
                current = Some(turns.len() - 1);
                ended = false;
            }
            "assistant" => {
                let Some(idx) = current else { continue };
                let finish = message
                    .data
                    .get("finish")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                for part in sorted_parts
                    .iter()
                    .filter(|part| part.message_id == message.id && part.part_type == "text")
                {
                    let text = part
                        .data
                        .get("text")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    if text.is_empty() {
                        continue;
                    }
                    let answer = if finish == "stop" {
                        final_answer(
                            mask(&text),
                            message.seq,
                            iso_from_ms(message.time_created_ms),
                        )
                    } else {
                        commentary(
                            mask(&text),
                            message.seq,
                            iso_from_ms(message.time_created_ms),
                        )
                    };
                    turns[idx].answers.push(answer);
                }
                match finish {
                    "stop" => ended = true,
                    "tool-calls" => ended = false,
                    _ => {}
                }
            }
            "idle" => {
                let outcome = message
                    .data
                    .get("outcome")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if outcome == "interrupted" {
                    if let Some(idx) = current {
                        push_flag(&mut turns[idx], "aborted");
                    }
                }
                if matches!(outcome, "interrupted" | "succeeded" | "failed") {
                    ended = true;
                }
            }
            _ => {}
        }
    }
    finish_turns(&mut turns, false);
    let last_turn_ended = ended && !turns.is_empty();
    ExtractedSession {
        tool: "opencode".into(),
        session_id: meta.id.clone(),
        title: if meta.title.is_empty() {
            turns
                .first()
                .map(|t| t.user.text.chars().take(40).collect())
                .unwrap_or_default()
        } else {
            mask(&meta.title)
        },
        turns,
        last_turn_ended,
        ..Default::default()
    }
}

/// legacy schema: message.data.role=user|assistant + part.data.type=text.
pub fn parse_legacy_session(
    meta: &OpencodeSessionMeta,
    messages: &[OpencodeMessage],
    parts: &[OpencodePart],
) -> ExtractedSession {
    let mut sorted_messages = messages.to_vec();
    sorted_messages.sort_by_key(|message| (message.time_created_ms, message.seq));
    let mut sorted_parts = parts.to_vec();
    sorted_parts.sort_by_key(|part| (part.message_id.clone(), part.ordinal));

    let mut turns: Vec<Turn> = Vec::new();
    let mut current: Option<usize> = None;
    let mut ended = false;
    for message in &sorted_messages {
        let role = message
            .data
            .get("role")
            .and_then(Value::as_str)
            .unwrap_or("");
        if role == "user" {
            let text = match message.data.get("content") {
                Some(Value::String(text)) => text.clone(),
                Some(Value::Array(blocks)) => blocks
                    .iter()
                    .filter_map(|block| block.get("text").and_then(Value::as_str))
                    .collect::<Vec<_>>()
                    .join("\n"),
                _ => message
                    .data
                    .get("text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
            }
            .trim()
            .to_string();
            if text.is_empty() {
                continue;
            }
            let pos = if message.seq > 0 {
                message.seq
            } else {
                message.time_created_ms
            };
            let turn = new_turn(
                turns.len() as i64 + 1,
                mask(&text),
                pos,
                iso_from_ms(message.time_created_ms),
            );
            turns.push(turn);
            current = Some(turns.len() - 1);
            ended = false;
            continue;
        }
        if role != "assistant" {
            continue;
        }
        let Some(idx) = current else { continue };
        let finish = message
            .data
            .get("finish")
            .or_else(|| message.data.get("finish_reason"))
            .and_then(Value::as_str)
            .unwrap_or("");
        for part in sorted_parts
            .iter()
            .filter(|part| part.message_id == message.id)
        {
            let part_type = if part.part_type.is_empty() {
                part.data.get("type").and_then(Value::as_str).unwrap_or("")
            } else {
                part.part_type.as_str()
            };
            if part_type != "text" {
                continue;
            }
            let text = part
                .data
                .get("text")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            if text.is_empty() {
                continue;
            }
            let answer = if finish == "stop" {
                final_answer(
                    mask(&text),
                    message.seq,
                    iso_from_ms(message.time_created_ms),
                )
            } else {
                commentary(
                    mask(&text),
                    message.seq,
                    iso_from_ms(message.time_created_ms),
                )
            };
            turns[idx].answers.push(answer);
        }
        match finish {
            "stop" => ended = true,
            "tool-calls" => ended = false,
            _ => {}
        }
    }
    finish_turns(&mut turns, false);
    let last_turn_ended = ended && !turns.is_empty();
    ExtractedSession {
        tool: "opencode".into(),
        session_id: meta.id.clone(),
        title: if meta.title.is_empty() {
            turns
                .first()
                .map(|t| t.user.text.chars().take(40).collect())
                .unwrap_or_default()
        } else {
            mask(&meta.title)
        },
        turns,
        last_turn_ended,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::TurnStatus;

    fn msg(id: &str, typ: &str, seq: i64, data: Value) -> OpencodeMessage {
        OpencodeMessage {
            id: id.into(),
            message_type: typ.into(),
            seq,
            time_created_ms: 1_700_000_000_000 + seq,
            data,
        }
    }

    fn part(message_id: &str, ordinal: i64, typ: &str, data: Value) -> OpencodePart {
        OpencodePart {
            message_id: message_id.into(),
            ordinal,
            part_type: typ.into(),
            data,
        }
    }

    #[test]
    fn v2_extracts_user_text_and_finish_stop_final() {
        let meta = OpencodeSessionMeta {
            id: "ses_1".into(),
            title: "db title".into(),
            ..Default::default()
        };
        let messages = vec![
            msg(
                "m1",
                "user",
                1,
                serde_json::json!({"text":"implement","time":{"created":1}}),
            ),
            msg(
                "m2",
                "assistant",
                2,
                serde_json::json!({"finish":"tool-calls"}),
            ),
            msg("m3", "assistant", 3, serde_json::json!({"finish":"stop"})),
        ];
        let parts = vec![
            part(
                "m2",
                0,
                "text",
                serde_json::json!({"type":"text","text":"working"}),
            ),
            part(
                "m2",
                1,
                "tool",
                serde_json::json!({"type":"tool","state":{"content":[{"text":"secret"}]}}),
            ),
            part(
                "m3",
                0,
                "text",
                serde_json::json!({"type":"text","text":"done"}),
            ),
        ];
        let session = parse_v2_session(&meta, &messages, &parts);
        assert_eq!(session.session_id, "ses_1");
        assert_eq!(session.turns.len(), 1);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
        assert_eq!(session.turns[0].answers[0].text, "working");
        assert_eq!(session.turns[0].answers[1].text, "done");
        assert!(!session.turns[0]
            .answers
            .iter()
            .any(|a| a.text.contains("secret")));
        assert!(session.last_turn_ended);
    }

    #[test]
    fn v2_interrupted_idle_marks_aborted() {
        let meta = OpencodeSessionMeta {
            id: "ses".into(),
            ..Default::default()
        };
        let messages = vec![
            msg("m1", "user", 1, serde_json::json!({"text":"run"})),
            msg(
                "m2",
                "idle",
                2,
                serde_json::json!({"outcome":"interrupted"}),
            ),
        ];
        let session = parse_v2_session(&meta, &messages, &[]);
        assert_eq!(session.turns[0].status, Some(TurnStatus::Aborted));
    }

    #[test]
    fn legacy_role_messages_are_supported() {
        let meta = OpencodeSessionMeta {
            id: "legacy".into(),
            ..Default::default()
        };
        let messages = vec![
            msg(
                "m1",
                "",
                1,
                serde_json::json!({"role":"user","content":"legacy u"}),
            ),
            msg(
                "m2",
                "",
                2,
                serde_json::json!({"role":"assistant","finish":"stop"}),
            ),
        ];
        let parts = vec![part(
            "m2",
            0,
            "",
            serde_json::json!({"type":"text","text":"legacy done"}),
        )];
        let session = parse_legacy_session(&meta, &messages, &parts);
        assert_eq!(session.turns[0].user.text, "legacy u");
        assert_eq!(session.turns[0].answers[0].text, "legacy done");
        assert_eq!(session.turns[0].status, Some(TurnStatus::Complete));
    }

    #[test]
    fn timestamp_ms_is_rfc3339() {
        assert_eq!(iso_from_ms(0), "1970-01-01T00:00:00Z");
    }
}
