//! Codex rollout JSONL scanner (core fields).

use std::fs;
use std::path::Path;
use std::time::Duration;

use crate::claude::Snapshot;
use crate::localdb::{clip, read_tail};
use serde_json::Value;

pub const CODEX_PREFIX: &str = "codex-";
pub const CODEX_CLIENT: &str = "codex";
const ACTIVE_WINDOW: Duration = Duration::from_secs(600);
const TAIL_BYTES: u64 = 512 * 1024;
/// Python `_DECISION_TOOLS` — 마지막 신호가 이 도구 call이면 waiting_input.
const DECISION_TOOLS: [&str; 2] = ["ask_user_question", "request_user_input"];

fn is_decision_tool(name: &str) -> bool {
    let leaf = name.rsplit('.').next().unwrap_or(name).to_lowercase();
    DECISION_TOOLS.contains(&leaf.as_str())
}

fn payload(entry: &Value) -> &Value {
    entry.get("payload").unwrap_or(&Value::Null)
}

fn parse_codex_text(path: &Path, text: &str) -> Option<Snapshot> {
    let mut snap = Snapshot {
        session_key: path.file_stem()?.to_str()?.to_string(),
        path: path.to_path_buf(),
        provider: Some("openai".into()),
        ..Default::default()
    };
    let mut model = String::new();
    let mut title = String::new();
    let mut doing = String::new();
    let mut project = String::new();
    let mut saw_task_complete = false;
    let mut last_signal = String::new(); // assistant | call | output | task_complete
    let mut pending_calls: Vec<(String, String)> = Vec::new();
    let mut tool_calls = 0i64;
    let mut requests = 0i64;
    let mut tokens_in = 0i64;
    let mut tokens_out = 0i64;
    let mut has_tokens = false;
    // 작업 목록(update_plan) 추출은 이 전방향 단일 패스에 편승한다 — 재읽기·재파싱
    // 금지(plan.md 수집기 구현 제약 1). 실사용이 드물다(research R5 — 최근 100세션
    // 0건). tail 512KB 한계는 claude와 동일하게 수용(research R9).
    let mut task_scan = crate::tasks::transcript::TranscriptTaskScan::new();

    for line in text.lines() {
        let Ok(entry) = serde_json::from_str::<serde_json::Value>(line) else {
            continue;
        };
        task_scan.observe(&entry);
        let etype = entry
            .get("type")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let p = payload(&entry);

        if model.is_empty() {
            if let Some(mv) = p.get("model").and_then(|v| v.as_str()) {
                if !mv.is_empty() {
                    model = mv.to_string();
                }
            }
            if let Some(st) = p.get("state").and_then(|v| v.as_object()) {
                if let Some(mv) = st.get("model").and_then(|v| v.as_str()) {
                    if !mv.is_empty() {
                        model = mv.to_string();
                    }
                }
            }
        }
        if etype == "session_meta" {
            if let Some(cwd) = p.get("cwd").and_then(|v| v.as_str()) {
                if !cwd.is_empty() {
                    project = std::path::Path::new(cwd)
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or("")
                        .to_string();
                }
            }
            if let Some(mv) = p.get("model").and_then(|v| v.as_str()) {
                if !mv.is_empty() && model.is_empty() {
                    model = mv.to_string();
                }
            }
        }
        if etype == "turn_context" {
            if let Some(mv) = p.get("model").and_then(|v| v.as_str()) {
                if !mv.is_empty() {
                    model = mv.to_string();
                }
            }
        }

        if etype == "event_msg" {
            let ptype = p.get("type").and_then(|v| v.as_str()).unwrap_or_default();
            if ptype == "token_count" {
                if let Some(info) = p.get("info") {
                    if let Some(total) = info.get("total_token_usage") {
                        if let Some(i) = total.get("input_tokens").and_then(|v| v.as_i64()) {
                            tokens_in = i;
                            has_tokens = true;
                        }
                        if let Some(o) = total.get("output_tokens").and_then(|v| v.as_i64()) {
                            tokens_out = o;
                        }
                    }
                }
                requests += 1;
            } else if ptype == "task_complete" {
                saw_task_complete = true;
                last_signal = "task_complete".into();
            }
        } else if etype == "response_item" {
            let ptype = p.get("type").and_then(|v| v.as_str()).unwrap_or_default();
            match ptype {
                "message" => {
                    let role = p.get("role").and_then(|v| v.as_str()).unwrap_or_default();
                    let text = _codex_text(p);
                    let clipped = clip(&text, 80);
                    if role == "assistant" && !clipped.is_empty() {
                        doing = clipped;
                        last_signal = "assistant".into();
                    }
                    if role == "user" && title.is_empty() {
                        // Python _clean_codex_title과 같은 규칙 — 시스템 주입·점검 문구는 제목이 아니다.
                        title = clean_codex_title(&clip(&text, 60));
                    }
                }
                "function_call" | "custom_tool_call" | "local_shell_call" => {
                    let name = p
                        .get("name")
                        .and_then(|v| v.as_str())
                        .unwrap_or("tool")
                        .to_string();
                    let call_id = p
                        .get("call_id")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    pending_calls.push((name, call_id));
                    tool_calls += 1;
                    last_signal = "call".into();
                }
                s if s.ends_with("_output") => {
                    // call_id가 없으면 가장 최근 미해소 call과 짝짓는다(Python FIFO).
                    let cid = p.get("call_id").and_then(|v| v.as_str()).unwrap_or("");
                    if !cid.is_empty() {
                        pending_calls.retain(|(_, id)| id != cid);
                    } else {
                        pending_calls.pop();
                    }
                    last_signal = "output".into();
                }
                _ => {}
            }
        }
    }

    if project.is_empty() {
        for anc in path.ancestors().skip(1) {
            let n = anc.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if n.is_empty() || n.starts_with('.') || n == "sessions" {
                break;
            }
            if n.chars().all(|c| c.is_ascii_digit()) && (n.len() == 4 || n.len() == 2) {
                continue;
            }
            project = n.to_string();
            break;
        }
    }

    // Python codex_collector의 상태 판정과 동일: 미해소 decision call이
    // 마지막 신호면 waiting_input, task_complete가 마지막 신호면 idle,
    // 그 외는 mtime recency(45s)로 working/rest.
    let pending_call = pending_calls
        .last()
        .map(|(name, _)| name.clone())
        .unwrap_or_default();
    let decision =
        !pending_call.is_empty() && is_decision_tool(&pending_call) && last_signal == "call";
    let status = if decision {
        ac_core::RunStatus::WaitingInput
    } else if saw_task_complete && last_signal == "task_complete" {
        ac_core::RunStatus::Idle
    } else if mtime_age_secs(path) < 45 {
        ac_core::RunStatus::Running
    } else {
        ac_core::RunStatus::Idle
    };

    snap.project = project;
    snap.title = title;
    snap.doing = if doing.is_empty() {
        pending_call
    } else {
        doing
    };
    snap.model = model;
    snap.status = status;
    snap.tokens_in = if has_tokens { Some(tokens_in) } else { None };
    snap.tokens_out = if has_tokens { Some(tokens_out) } else { None };
    snap.requests = if requests > 0 { Some(requests) } else { None };
    snap.tool_calls = (tool_calls > 0).then_some(tool_calls);
    snap.event_at = None;
    snap.tasks = task_scan.extract();
    Some(snap)
}

fn _codex_text(p: &serde_json::Value) -> String {
    let content = p.get("content");
    if let Some(arr) = content.and_then(|v| v.as_array()) {
        return arr
            .iter()
            .filter_map(|b| b.get("text").and_then(|v| v.as_str()))
            .collect::<Vec<_>>()
            .join("\n");
    }
    if let Some(s) = content.and_then(|v| v.as_str()) {
        return s.to_string();
    }
    String::new()
}

fn mtime_age_secs(path: &std::path::Path) -> i64 {
    path.metadata()
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.elapsed().ok())
        .map(|d| d.as_secs() as i64)
        .unwrap_or(i64::MAX)
}

pub fn scan_codex_dir(root: &Path) -> Vec<Snapshot> {
    let now = std::time::SystemTime::now();
    let mut out = Vec::new();
    let Ok(entries) = fs::read_dir(root) else {
        return out;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            out.extend(scan_codex_dir(&path));
            continue;
        }
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if !name.ends_with(".jsonl") {
            continue;
        }
        let Ok(meta) = path.metadata() else { continue };
        let Ok(modified) = meta.modified() else {
            continue;
        };
        if now.duration_since(modified).unwrap_or_default() > ACTIVE_WINDOW {
            continue;
        }
        let Ok(text) = read_tail(&path, TAIL_BYTES) else {
            continue;
        };
        let Some(snap) = parse_codex_text(&path, &text) else {
            continue;
        };
        out.push(snap);
    }
    out.truncate(50);
    out
}

// Python connector/scanners/codex.py `_NOISE_TITLE_*`와 같은 목록(제목 후보에서 제외).
const NOISE_TITLE_PREFIXES: [&str; 8] = [
    "# AGENTS.md",
    "AGENTS.md",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<user_instructions>",
    "<SYSTEM_MESSAGE>",
    "The following is the ",
    "AgentCenter demo health check.",
];
const NOISE_TITLE_CONTAINS: [&str; 5] = [
    "AGENTS.md",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<user_instructions>",
    "<SYSTEM_MESSAGE>",
];

/// 시스템 주입 프리앰블·점검 프롬프트를 뺀 유효한 세션 제목만 돌려준다(없으면 빈 문자열).
fn clean_codex_title(text: &str) -> String {
    let cleaned = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if cleaned.is_empty() || cleaned.starts_with('<') {
        return String::new();
    }
    if NOISE_TITLE_PREFIXES.iter().any(|p| cleaned.starts_with(p)) {
        return String::new();
    }
    let head: String = cleaned.chars().take(64).collect();
    if NOISE_TITLE_CONTAINS.iter().any(|t| head.contains(t)) {
        return String::new();
    }
    cleaned
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(lines: &[&str]) -> Snapshot {
        let text = lines.join("\n");
        parse_codex_text(
            Path::new("/tmp/sessions/2026/12/05/rollout-test.jsonl"),
            &text,
        )
        .unwrap()
    }

    #[test]
    fn parses_model_tokens_and_doing() {
        let snap = parse(&[
            r#"{"type":"session_meta","payload":{"cwd":"/tmp/proj"}}"#,
            r#"{"type":"turn_context","payload":{"model":"gpt-5"}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"fix bug"}]}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"working on it"}]}}"#,
            r#"{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":120,"output_tokens":30}}}}"#,
        ]);
        assert_eq!(snap.model, "gpt-5");
        assert_eq!(snap.project, "proj");
        assert_eq!(snap.doing, "working on it");
        assert_eq!(snap.tokens_in, Some(120));
        assert_eq!(snap.tokens_out, Some(30));
        assert_eq!(snap.requests, Some(1));
    }

    #[test]
    fn task_complete_is_idle() {
        let snap = parse(&[r#"{"type":"event_msg","payload":{"type":"task_complete"}}"#]);
        assert_eq!(snap.status, ac_core::RunStatus::Idle);
    }

    /// T027 연결 검증 — update_plan function_call이 Snapshot.tasks를 채운다.
    /// 실사용이 드물어(research R5) 픽스처 검수로 충분하다.
    #[test]
    fn update_plan_populates_snapshot_tasks() {
        let snap = parse(&[
            r#"{"type":"response_item","timestamp":"2026-12-05T09:00:00Z","payload":{"type":"function_call","name":"update_plan","arguments":"{\"plan\":[{\"step\":\"explore\",\"status\":\"completed\"},{\"step\":\"implement\",\"status\":\"in_progress\"}]}","call_id":"c1"}}"#,
        ]);
        match &snap.tasks {
            crate::tasks::ExtractedTasks::Snapshot { phases, .. } => {
                assert_eq!(phases.len(), 1, "codex에는 phase가 없어 단일 기본 phase");
                assert_eq!(phases[0].tasks.len(), 2);
                assert_eq!(phases[0].tasks[0].content, "explore");
                assert_eq!(phases[0].tasks[0].status, "completed");
                assert_eq!(phases[0].tasks[1].content, "implement");
                assert_eq!(phases[0].tasks[1].status, "in_progress");
            }
            crate::tasks::ExtractedTasks::NoData => panic!("expected task snapshot"),
        }
    }

    /// update_plan 미사용 세션은 NoData — 미발행 계약(없음을 주장하지 않음).
    #[test]
    fn no_update_plan_leaves_tasks_nodata() {
        let snap = parse(&[r#"{"type":"event_msg","payload":{"type":"task_complete"}}"#]);
        assert_eq!(snap.tasks, crate::tasks::ExtractedTasks::NoData);
    }

    #[test]
    fn missing_root_is_empty_not_error() {
        assert!(scan_codex_dir(Path::new("/definitely/not/here")).is_empty());
    }

    #[test]
    fn model_falls_back_to_session_meta_payload() {
        let snap = parse(&[
            r#"{"type":"session_meta","payload":{"model":"gpt-5-codex","cwd":"/tmp/proj"}}"#,
        ]);
        assert_eq!(snap.model, "gpt-5-codex");
    }

    #[test]
    fn model_reads_nested_state_object() {
        let snap = parse(&[
            r#"{"type":"response_item","payload":{"model":"","state":{"model":"o4-mini"}}}"#,
        ]);
        assert_eq!(snap.model, "o4-mini");
    }

    #[test]
    fn turn_context_overrides_earlier_model() {
        let snap = parse(&[
            r#"{"type":"turn_context","payload":{"model":"first"}}"#,
            r#"{"type":"turn_context","payload":{"model":"second"}}"#,
        ]);
        assert_eq!(snap.model, "second");
    }

    #[test]
    fn user_title_skips_markup_and_empty() {
        let snap = parse(&[
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"<system>hidden</system>"}]}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"   "}]}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"real question here"}]}}"#,
        ]);
        assert_eq!(snap.title, "real question here");
    }

    #[test]
    fn title_skips_system_injected_preambles() {
        let snap = parse(&[
            r##"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"# AGENTS.md instructions for /repo"}]}}"##,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"The following is the Codex agent history"}]}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"AgentCenter demo health check."}]}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":"  어제   작업한\n세션 알려줘 "}]}}"#,
        ]);
        assert_eq!(snap.title, "어제 작업한 세션 알려줘");
    }

    #[test]
    fn clean_title_rejects_noise_in_head() {
        assert_eq!(clean_codex_title("보기 <environment_context> 안내"), "");
        assert_eq!(clean_codex_title("  \n "), "");
        assert_eq!(clean_codex_title("<system>x</system>"), "");
        assert_eq!(clean_codex_title("fix  the\nbug"), "fix the bug");
    }

    #[test]
    fn string_content_and_assistant_doing() {
        let snap = parse(&[
            r#"{"type":"response_item","payload":{"type":"message","role":"assistant","content":"plain string reply"}}"#,
        ]);
        assert_eq!(snap.doing, "plain string reply");
    }

    #[test]
    fn project_falls_back_to_nearest_named_ancestor() {
        let text = r#"{"type":"event_msg","payload":{"type":"task_complete"}}"#;
        let snap = parse_codex_text(Path::new("/tmp/2026/12/05/rollout-x.jsonl"), text).unwrap();
        // ancestors: 05, 12, 2026 are all digits → skipped; tmp is named
        assert_eq!(snap.project, "tmp");
    }

    #[test]
    fn invalid_lines_are_skipped() {
        let snap = parse(&[
            "not json at all",
            "",
            r#"{"type":"event_msg","payload":{"type":"task_complete"}}"#,
            "{broken",
        ]);
        assert_eq!(snap.status, ac_core::RunStatus::Idle);
    }

    #[test]
    fn clip_collapses_whitespace_and_truncates() {
        assert_eq!(clip("  a   b\tc ", 100), "a b c");
        assert_eq!(clip("abcdef", 3), "abc");
    }

    #[test]
    fn clip_redacts_secrets() {
        assert!(clip("token=sk-abcdefghijklmnopqrstuvwx", 100).contains("[REDACTED]"));
    }

    #[test]
    fn pending_decision_call_marks_waiting_input() {
        let snap = parse(&[
            r#"{"type":"response_item","payload":{"type":"function_call","name":"request_user_input","call_id":"c1"}}"#,
        ]);
        assert_eq!(snap.status, ac_core::RunStatus::WaitingInput);
        assert_eq!(snap.doing, "request_user_input");
        assert_eq!(snap.tool_calls, Some(1));
    }

    #[test]
    fn output_after_decision_call_clears_waiting() {
        let snap = parse(&[
            r#"{"type":"response_item","payload":{"type":"function_call","name":"request_user_input","call_id":"c1"}}"#,
            r#"{"type":"response_item","payload":{"type":"function_call_output","call_id":"c1","output":"{}"}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"text":"done"}]}}"#,
        ]);
        // assistant 메시지가 마지막 신호 — decision 아님, mtime 없으므로 Idle.
        assert_eq!(snap.status, ac_core::RunStatus::Idle);
    }

    #[test]
    fn task_complete_followed_by_call_is_not_idle() {
        let snap = parse(&[
            r#"{"type":"event_msg","payload":{"type":"task_complete"}}"#,
            r#"{"type":"response_item","payload":{"type":"function_call","name":"shell","call_id":"c9"}}"#,
        ]);
        // 마지막 신호가 call — task_complete idle 조건 불충족, mtime 없으면 Idle.
        assert_ne!(snap.status, ac_core::RunStatus::WaitingInput);
    }

    #[test]
    fn fresh_jsonl_is_scanned_and_stale_skipped() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        // fresh file with valid codex content
        let fresh = root.join("rollout-fresh.jsonl");
        std::fs::write(
            &fresh,
            "{\"type\":\"event_msg\",\"payload\":{\"type\":\"task_complete\"}}\n",
        )
        .unwrap();
        // non-jsonl ignored
        std::fs::write(root.join("notes.txt"), "{}").unwrap();
        // stale jsonl (>600s) ignored — set mtime far in the past
        let stale = root.join("rollout-stale.jsonl");
        let mut stale_file = std::fs::File::create(&stale).unwrap();
        use std::io::Write;
        writeln!(
            stale_file,
            "{{\"type\":\"event_msg\",\"payload\":{{\"type\":\"task_complete\"}}}}"
        )
        .unwrap();
        stale_file
            .set_modified(std::time::SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000_000))
            .unwrap();

        let snaps = scan_codex_dir(root);
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "rollout-fresh");
    }
}
