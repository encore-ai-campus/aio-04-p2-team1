//! ATIF steps 스캔 — transcript 단계에서 제목/진행/모델/토큰을 뽑아낸다.

use std::fs;
use std::path::Path;

use serde_json::Value;

use super::{clip, MAX_TRANSCRIPT_BYTES};
use crate::claude::Snapshot;

const DECISION_TOOLS: [&str; 2] = ["ask_user_question", "request_user_input"];

fn usage_int(value: Option<&Value>) -> Option<i64> {
    value.and_then(Value::as_i64).filter(|v| *v >= 0)
}

pub(super) fn is_decision_tool(name: &str) -> bool {
    let leaf = name.rsplit('.').next().unwrap_or(name).to_lowercase();
    DECISION_TOOLS.contains(&leaf.as_str())
}

pub(super) struct StepScan {
    pub(super) title: String,
    pub(super) doing: String,
    pub(super) pending_tool: String,
    pub(super) decision: bool,
    pub(super) model: String,
    pub(super) tokens_in: Option<i64>,
    pub(super) tokens_out: Option<i64>,
    pub(super) requests: Option<i64>,
    pub(super) tool_calls: Option<i64>,
}

/// ATIF steps → title/doing/model/토큰 집계. metrics는 step별 비누적이라 합산한다.
pub(super) fn devin_step_scan(steps: &[Value]) -> StepScan {
    let (mut title, mut doing, mut pending_tool, mut model) =
        (String::new(), String::new(), String::new(), String::new());
    let (mut tin, mut tout, mut requests, mut tool_calls, mut saw_metrics) =
        (0i64, 0i64, 0i64, 0i64, false);

    for s in steps {
        if !s.is_object() {
            continue;
        }
        let src = s.get("source").and_then(Value::as_str).unwrap_or("");
        let msg = s.get("message").and_then(Value::as_str).unwrap_or("");
        if src == "user" && title.is_empty() {
            title = clip(msg, 60);
        }
        if src != "agent" {
            continue;
        }
        if let Some(mn) = s.get("model_name").and_then(Value::as_str) {
            if !mn.is_empty() {
                model = mn.to_string();
            }
        }
        if let Some(mt) = s.get("metrics").and_then(Value::as_object) {
            saw_metrics = true;
            requests += 1;
            tin += usage_int(mt.get("prompt_tokens")).unwrap_or(0);
            tout += usage_int(mt.get("completion_tokens")).unwrap_or(0);
        }
        let calls = s.get("tool_calls").and_then(Value::as_array);
        let observation = s.get("observation");
        let has_result = observation.is_some_and(|o| {
            !(o.is_null()
                || o.as_str().is_some_and(|t| t.is_empty())
                || o.as_object().is_some_and(|m| m.is_empty())
                || o.as_array().is_some_and(|a| a.is_empty()))
        });
        if calls.is_some_and(|c| !c.is_empty()) && !has_result {
            let fns: Vec<String> = calls
                .unwrap()
                .iter()
                .filter_map(|c| {
                    c.get("function_name")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                })
                .collect();
            pending_tool = fns
                .iter()
                .find(|f| is_decision_tool(f))
                .cloned()
                .or_else(|| fns.first().cloned())
                .unwrap_or_else(|| "tool".into());
        } else {
            pending_tool.clear();
        }
        if let Some(calls) = calls {
            tool_calls += calls.len() as i64;
        }
        let clipped = clip(msg, 80);
        if !clipped.is_empty() {
            doing = clipped;
        }
    }

    StepScan {
        title,
        doing,
        decision: is_decision_tool(&pending_tool),
        pending_tool,
        model,
        tokens_in: saw_metrics.then_some(tin),
        tokens_out: saw_metrics.then_some(tout),
        requests: saw_metrics.then_some(requests),
        tool_calls: (tool_calls > 0).then_some(tool_calls),
    }
}

/// sessions.db 활성 세션의 transcript로 model/토큰/제목을 보강 (빈 필드만).
pub(super) fn transcript_enrich(path: &Path, snap: &mut Snapshot) {
    let Ok(meta) = path.metadata() else { return };
    if !path.is_file() || meta.len() > MAX_TRANSCRIPT_BYTES {
        return;
    }
    let Ok(text) = fs::read_to_string(path) else {
        return;
    };
    let Ok(data) = serde_json::from_str::<Value>(&text) else {
        return;
    };
    let Some(steps) = data.get("steps").and_then(Value::as_array) else {
        return;
    };
    let scan = devin_step_scan(steps);
    if snap.tokens_in.is_none() && scan.tokens_in.is_some() {
        snap.tokens_in = scan.tokens_in;
        snap.tokens_out = scan.tokens_out;
        snap.requests = scan.requests;
    }
    if snap.model.is_empty() && !scan.model.is_empty() {
        snap.model = scan.model;
    }
    if snap.tool_calls.is_none() {
        snap.tool_calls = scan.tool_calls;
    }
    if snap.title.is_empty() {
        snap.title = scan.title;
    }
    if snap.doing.is_empty() {
        snap.doing = scan.doing;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn step_scan_aggregates_metrics_and_pending_tool() {
        let steps = json!([
            {"source":"agent","metrics":{"prompt_tokens":3,"completion_tokens":1},
             "message":"first","tool_calls":[{"function_name":"Bash"}]},
            {"source":"agent","metrics":{"prompt_tokens":4,"completion_tokens":2},
             "message":"second","observation":{"ok":true}},
        ]);
        let scan = devin_step_scan(steps.as_array().unwrap());
        assert_eq!(scan.tokens_in, Some(7));
        assert_eq!(scan.requests, Some(2));
        assert_eq!(scan.tool_calls, Some(1));
        assert_eq!(scan.doing, "second");
        assert!(!scan.decision);
    }

    #[test]
    fn is_decision_tool_matches_last_segment_case_insensitive() {
        // Python: name.rsplit(".",1)[-1].lower() ∈ {ask_user_question, request_user_input}
        assert!(is_decision_tool("mcp.ask_user_question"));
        assert!(is_decision_tool("Request_User_Input"));
        assert!(!is_decision_tool("bash"));
        // camelCase/언더스코어 없는 이름은 Python과 마찬가지로 미매칭.
        assert!(!is_decision_tool("AskUserQuestion"));
    }

    /// 실제 devin CLI transcript에서 추출한 fixture — 스키마/필드명이 실데이터와 동일.
    const REAL_TRANSCRIPT: &str = include_str!("../../tests/fixtures/devin_transcript_sample.json");

    /// 실데이터 fixture의 step 스캔 — title/model/토큰 합계가 실측값과 일치해야 한다.
    #[test]
    fn real_transcript_fixture_step_scan_matches_observed_values() {
        let data: Value = serde_json::from_str(REAL_TRANSCRIPT).unwrap();
        let steps = data.get("steps").and_then(Value::as_array).unwrap();
        let scan = devin_step_scan(steps);
        assert_eq!(
            scan.title,
            "/docs/localcenter의 문서를 참고해서 잘 구현되었는지 적대적 리뷰해"
        );
        assert_eq!(scan.model, "swe-2-flash-medium");
        assert_eq!(scan.tokens_in, Some(905771));
        assert_eq!(scan.tokens_out, Some(6172));
        assert_eq!(scan.requests, Some(5));
        assert_eq!(scan.tool_calls, Some(8));
        assert!(scan.doing.contains("ecc:blueprint"));
        assert!(!scan.decision);
    }
}
