use crate::model::{AnswerKind, Turn, TurnStatus};

pub fn push_flag(turn: &mut Turn, flag: &str) {
    turn.flags.push(flag.to_string());
}

pub fn has_flag(turn: &Turn, flag: &str) -> bool {
    turn.flags.iter().any(|f| f == flag)
}

/// Python `_finish`: 마지막 answer를 final로 승격(도구별 promote 정책)하고 상태를 정한다.
pub fn finish_turns(turns: &mut [Turn], promote: bool) {
    for turn in turns {
        if promote
            && !turn.answers.is_empty()
            && !turn
                .answers
                .iter()
                .any(|answer| answer.kind == AnswerKind::FinalAnswer)
        {
            if let Some(last) = turn.answers.last_mut() {
                last.kind = AnswerKind::FinalAnswer;
            }
        }
        let has_final = turn
            .answers
            .iter()
            .any(|answer| answer.kind == AnswerKind::FinalAnswer);
        turn.status = Some(if has_flag(turn, "aborted") {
            TurnStatus::Aborted
        } else if has_flag(turn, "tool_incomplete") {
            if has_final {
                TurnStatus::IncompleteTool
            } else {
                TurnStatus::NoFinalIncompleteTool
            }
        } else if has_final {
            TurnStatus::Complete
        } else {
            TurnStatus::NoFinal
        });
        turn.flags.sort();
        turn.flags.dedup();
    }
}

pub fn new_turn(turn_no: i64, text: String, pos: i64, ts: String) -> Turn {
    Turn {
        turn_no,
        user: crate::model::UserEvent { text, pos, ts },
        ..Default::default()
    }
}

pub fn commentary(text: String, pos: i64, ts: String) -> crate::model::Answer {
    crate::model::Answer {
        kind: AnswerKind::Commentary,
        text,
        pos,
        ts,
    }
}

pub fn final_answer(text: String, pos: i64, ts: String) -> crate::model::Answer {
    crate::model::Answer {
        kind: AnswerKind::FinalAnswer,
        text,
        pos,
        ts,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::UserEvent;

    fn turn() -> Turn {
        Turn {
            turn_no: 1,
            user: UserEvent {
                text: "u".into(),
                pos: 1,
                ts: String::new(),
            },
            ..Default::default()
        }
    }

    #[test]
    fn promotes_last_answer_and_completes() {
        let mut turns = vec![turn()];
        turns[0]
            .answers
            .push(commentary("c".into(), 2, String::new()));
        finish_turns(&mut turns, true);
        assert_eq!(turns[0].answers[0].kind, AnswerKind::FinalAnswer);
        assert_eq!(turns[0].status, Some(TurnStatus::Complete));
    }

    #[test]
    fn no_promote_leaves_no_final() {
        let mut turns = vec![turn()];
        turns[0]
            .answers
            .push(commentary("c".into(), 2, String::new()));
        finish_turns(&mut turns, false);
        assert_eq!(turns[0].status, Some(TurnStatus::NoFinal));
    }

    #[test]
    fn aborted_wins_over_other_states() {
        let mut turns = vec![turn()];
        push_flag(&mut turns[0], "aborted");
        finish_turns(&mut turns, true);
        assert_eq!(turns[0].status, Some(TurnStatus::Aborted));
    }

    #[test]
    fn incomplete_tool_combines_with_missing_final() {
        let mut turns = vec![turn()];
        push_flag(&mut turns[0], "tool_incomplete");
        finish_turns(&mut turns, true);
        assert_eq!(turns[0].status, Some(TurnStatus::NoFinalIncompleteTool));
    }
}
