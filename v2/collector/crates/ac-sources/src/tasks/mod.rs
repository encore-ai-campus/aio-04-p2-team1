//! 에이전트 작업 목록(task list) 내부 모델 — specs/014-agent-task-list.
//!
//! 단일 권위는 `contracts/task-snapshot-event.md`:
//! - fingerprint 규격: 절단 적용 전 정규 구조의 compact JSON을 sha256 hex로.
//! - 절단 절차: 5단계 순서 고정 (필드 캡 → task 수 캡(closed-first) →
//!   phase 수 캡 → 직렬화 바이트 캡 → truncated 플래그).
//! - 캡 값은 계약서 "상한 캡" 표 인용.
//!
//! 파서는 순수 함수 — 이 모듈은 파일 IO를 하지 않는다. omp/transcript/opencode
//! 추출기(Wave 2)가 `ExtractedTasks`를 채우고, diff가 fingerprint로 dedupe한 뒤
//! `truncate_phases`를 거쳐 wire로 발행한다.

pub mod omp;
pub mod opencode;
pub mod transcript;

use ac_core::{sha256_hex, TaskItemWire, TaskPhaseWire};
use chrono::{DateTime, Utc};

/// phase 개념이 없는 에이전트(opencode/claude/codex)의 단일 기본 phase명
/// (data-model.md §정규 모델 — 단계 없는 에이전트는 단일 기본 phase로 정규화).
pub(crate) const DEFAULT_PHASE_NAME: &str = "Tasks";

// 계약서 상한 캡 표 (단위는 모두 UTF-8 바이트 또는 Unicode scalar 수).
/// phases 직렬화 상한 — 서버 총 payload 32,768B에서 fingerprint·메타·envelope
/// 오버헤드(~4KB)를 뺀 값.
pub const MAX_PHASES_SERIALIZED_BYTES: usize = 28 * 1024;
pub const MAX_PHASES: usize = 50;
pub const MAX_TASKS_PER_PHASE: usize = 200;
pub const MAX_TASKS_TOTAL: usize = 500;
/// Rust `chars()`/Python `len()` 모두 codepoint 기준 — 동치.
pub const MAX_CONTENT_CHARS: usize = 500;
pub const MAX_PHASE_NAME_CHARS: usize = 200;
pub const MAX_STATUS_CHARS: usize = 50;

/// 추출 결과 3치 — 발행 의미론의 핵심(계약서 "발행 의미론" 절):
/// - `NoData`: 정본 엔트리가 한 번도 없음 → 이벤트 미발행 (없음을 주장하지 않음)
/// - `Snapshot` + phases 빈 배열: 목록이 비워짐 → 발행 (수집된 사실)
/// - `Snapshot` + 내용 있음: 발행
///
/// occurred_at은 정본 엔트리의 timestamp(추출 수준 관측값). 발행 시에는 쓰이지
/// 않는다 — 이벤트 occurred_at은 undo 시 단조성이 깨지지 않는 스캔 시각이다(F1).
#[derive(Debug, Clone, PartialEq, Default)]
pub enum ExtractedTasks {
    #[default]
    NoData,
    Snapshot {
        phases: Vec<TaskPhaseWire>,
        fingerprint: String,
        occurred_at: Option<DateTime<Utc>>,
    },
}

impl ExtractedTasks {
    /// 추출기용 생성자 — fingerprint를 항상 같은 규격으로 계산하도록 강제한다.
    /// phases는 절단 전 원본이어야 한다(fingerprint는 절단 전 값 기준).
    pub fn snapshot(phases: Vec<TaskPhaseWire>, occurred_at: Option<DateTime<Utc>>) -> Self {
        let fingerprint = fingerprint_phases(&phases);
        Self::Snapshot {
            phases,
            fingerprint,
            occurred_at,
        }
    }
}

/// fingerprint 입력 — 정규 구조의 compact JSON.
/// `[{"name":<name>,"tasks":[{"content":<c>,"status":<s>},…]},…]`
/// 키 순서는 wire struct의 필드 선언 순서(name→tasks, content→status)가
/// 보장 — serde는 선언 순서대로 직렬화한다. 공백 없는 compact 형태.
pub fn phases_compact_json(phases: &[TaskPhaseWire]) -> String {
    // serde_json::to_string은 compact(공백 없음)이고 non-ASCII를 이스케이프하지
    // 않는다 — fingerprint는 수집기 내부 dedupe 키이고 서버가 재계산하지 않으므로
    // 결정적이기만 하면 된다(계약서 fingerprint 규격).
    serde_json::to_string(phases).expect("TaskPhaseWire serialization is infallible")
}

/// 계약서 fingerprint 규격: sha256 hex of 절단 전 정규 구조의 compact JSON.
pub fn fingerprint_phases(phases: &[TaskPhaseWire]) -> String {
    sha256_hex(phases_compact_json(phases).as_bytes())
}

// ── 절단 절차 (계약서 "절단(truncation) 절차 — 수집기 측, 순서 고정") ──

fn is_closed(status: &str) -> bool {
    status == "completed" || status == "abandoned"
}

fn cap_chars(value: &str, max: usize, truncated: &mut bool) -> String {
    if value.chars().count() <= max {
        return value.to_string();
    }
    *truncated = true;
    value.chars().take(max).collect()
}

/// 한 task vec을 cap 이하로 — closed(completed/abandoned)를 앞에서부터 먼저
/// 버리고, 그래도 넘치면 꼬리를 자른다. 진행 중·대기 작업을 최대한 보존.
/// 절단이 일어났으면 true.
fn enforce_task_count_cap(tasks: &mut Vec<TaskItemWire>, cap: usize) -> bool {
    if tasks.len() <= cap {
        return false;
    }
    while tasks.len() > cap {
        if let Some(pos) = tasks.iter().position(|t| is_closed(&t.status)) {
            tasks.remove(pos);
        } else {
            tasks.truncate(cap);
            break;
        }
    }
    true
}

/// 절단 절차 5단계를 순서대로 적용 — (정제된 phases, truncated) 반환.
/// 입력은 절단 전 원본, 반환값은 wire 발행용. fingerprint는 이 함수를
/// 거치기 전의 원본으로 계산해야 한다(계약서 fingerprint 규격).
pub fn truncate_phases(phases: &[TaskPhaseWire]) -> (Vec<TaskPhaseWire>, bool) {
    let mut truncated = false;

    // 1. content·name·status 개별 필드 캡 적용 (문자 단위)
    let mut out: Vec<TaskPhaseWire> = phases
        .iter()
        .map(|phase| TaskPhaseWire {
            name: cap_chars(&phase.name, MAX_PHASE_NAME_CHARS, &mut truncated),
            tasks: phase
                .tasks
                .iter()
                .map(|task| TaskItemWire {
                    content: cap_chars(&task.content, MAX_CONTENT_CHARS, &mut truncated),
                    status: cap_chars(&task.status, MAX_STATUS_CHARS, &mut truncated),
                })
                .collect(),
        })
        .collect();

    // 2. task 수 캡 — phase당 200을 먼저, 전체 500을 다음에.
    //    closed를 가장 앞 phase부터 버리고, 그래도 넘치면 마지막 phase의
    //    꼬리부터 버린다 — 진행 중·대기 작업을 최대한 보존.
    for phase in out.iter_mut() {
        if enforce_task_count_cap(&mut phase.tasks, MAX_TASKS_PER_PHASE) {
            truncated = true;
        }
    }
    let total = |phases: &[TaskPhaseWire]| phases.iter().map(|p| p.tasks.len()).sum::<usize>();
    // closed를 가장 앞 phase부터 하나씩 — overflow 수만큼만 제거한다.
    while total(&out) > MAX_TASKS_TOTAL {
        let victim = out.iter_mut().find_map(|phase| {
            phase
                .tasks
                .iter()
                .position(|t| is_closed(&t.status))
                .map(|pos| (phase, pos))
        });
        match victim {
            Some((phase, pos)) => {
                phase.tasks.remove(pos);
                truncated = true;
            }
            None => break,
        }
    }
    // 그래도 넘치면 마지막 비어있지 않은 phase의 꼬리부터 버린다.
    while total(&out) > MAX_TASKS_TOTAL {
        match out.iter_mut().rfind(|p| !p.tasks.is_empty()) {
            Some(phase) => {
                phase.tasks.pop();
                truncated = true;
            }
            None => break,
        }
    }

    // 3. phases 수 캡 초과 시 뒤 phase부터 버림
    if out.len() > MAX_PHASES {
        out.truncate(MAX_PHASES);
        truncated = true;
    }

    // 4. phases 직렬화가 28KB 초과면 마지막 비어있지 않은 phase의 꼬리
    //    task부터 하나씩 버리며 반복. task가 모두 소진돼도 멀티바이트 phase
    //    이름만으로(최대 50 × 200자 × 4B) 캡을 넘을 수 있으므로, 그 경우에는
    //    꼬리 phase 자체를 버린다 — 빈 phases 직렬화는 수백 바이트라 종료 보장.
    while phases_compact_json(&out).len() > MAX_PHASES_SERIALIZED_BYTES {
        match out.iter_mut().rfind(|p| !p.tasks.is_empty()) {
            Some(phase) => {
                phase.tasks.pop();
                truncated = true;
            }
            None => {
                if out.pop().is_none() {
                    break;
                }
                truncated = true;
            }
        }
    }

    // 5. 어떤 절단이든 발생하면 truncated: true (위 단계들이 플래그를 세운다)
    (out, truncated)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn task(content: &str, status: &str) -> TaskItemWire {
        TaskItemWire {
            content: content.into(),
            status: status.into(),
        }
    }

    fn phase(name: &str, tasks: Vec<TaskItemWire>) -> TaskPhaseWire {
        TaskPhaseWire {
            name: name.into(),
            tasks,
        }
    }

    // ── fingerprint (UT-TASK-07~08) ──

    #[test]
    fn fingerprint_compact_json_matches_contract_shape() {
        let phases = vec![phase(
            "Backend",
            vec![task("Enforce verified email on OIDC login", "completed")],
        )];
        // 계약서 fingerprint 규격의 compact JSON — 키 생성 순서 고정.
        assert_eq!(
            phases_compact_json(&phases),
            r#"[{"name":"Backend","tasks":[{"content":"Enforce verified email on OIDC login","status":"completed"}]}]"#
        );
    }

    #[test]
    fn fingerprint_is_sha256_of_compact_json() {
        let phases = vec![phase("P", vec![task("a", "pending")])];
        let expected = sha256_hex(phases_compact_json(&phases).as_bytes());
        assert_eq!(fingerprint_phases(&phases), expected);
        assert_eq!(fingerprint_phases(&phases).len(), 64);
    }

    #[test]
    fn fingerprint_is_stable_for_same_input() {
        let phases = vec![
            phase("One", vec![task("a", "pending"), task("b", "completed")]),
            phase("Two", vec![task("c", "in_progress")]),
        ];
        assert_eq!(fingerprint_phases(&phases), fingerprint_phases(&phases));
    }

    #[test]
    fn fingerprint_changes_on_trivial_status_change() {
        let before = vec![phase("One", vec![task("a", "pending")])];
        let after = vec![phase("One", vec![task("a", "in_progress")])];
        assert_ne!(fingerprint_phases(&before), fingerprint_phases(&after));
    }

    #[test]
    fn fingerprint_empty_phases_is_not_error() {
        // 빈 배열("목록 비워짐")도 지문을 가진다 — NoData와 구분되는 근거.
        assert_eq!(fingerprint_phases(&[]).len(), 64);
    }

    #[test]
    fn extracted_tasks_snapshot_computes_fingerprint() {
        let phases = vec![phase("P", vec![task("x", "pending")])];
        let snap = ExtractedTasks::snapshot(phases.clone(), None);
        match snap {
            ExtractedTasks::Snapshot {
                phases: got,
                fingerprint,
                occurred_at,
            } => {
                assert_eq!(got, phases);
                assert_eq!(fingerprint, fingerprint_phases(&phases));
                assert_eq!(occurred_at, None);
            }
            ExtractedTasks::NoData => panic!("expected Snapshot"),
        }
    }

    // ── 절단 절차 (UT-TASK-09) ──

    #[test]
    fn truncate_noop_when_within_caps() {
        let phases = vec![phase("P", vec![task("a", "pending")])];
        let (out, truncated) = truncate_phases(&phases);
        assert!(!truncated);
        assert_eq!(out, phases);
    }

    #[test]
    fn truncate_applies_field_caps_in_chars() {
        let long_content: String = "c".repeat(MAX_CONTENT_CHARS + 10);
        let long_name: String = "n".repeat(MAX_PHASE_NAME_CHARS + 10);
        let long_status: String = "s".repeat(MAX_STATUS_CHARS + 10);
        let phases = vec![phase(&long_name, vec![task(&long_content, &long_status)])];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out[0].name.chars().count(), MAX_PHASE_NAME_CHARS);
        assert_eq!(out[0].tasks[0].content.chars().count(), MAX_CONTENT_CHARS);
        assert_eq!(out[0].tasks[0].status.chars().count(), MAX_STATUS_CHARS);
    }

    #[test]
    fn truncate_field_caps_count_unicode_scalars_not_bytes() {
        // 한글 501자 — 바이트로는 1503이지만 codepoint 기준 500자에서 잘려야 한다.
        let content: String = "가".repeat(MAX_CONTENT_CHARS + 1);
        let phases = vec![phase("P", vec![task(&content, "pending")])];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out[0].tasks[0].content.chars().count(), MAX_CONTENT_CHARS);
    }

    #[test]
    fn truncate_per_phase_cap_drops_closed_before_open() {
        // 200개 open + 30개 closed = 230 → closed 30개만 버려져 200개 open 전부 생존.
        let mut tasks: Vec<TaskItemWire> = (0..200)
            .map(|i| task(&format!("open-{i}"), "pending"))
            .collect();
        tasks.extend((0..30).map(|i| task(&format!("closed-{i}"), "completed")));
        let phases = vec![phase("P", tasks)];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out[0].tasks.len(), MAX_TASKS_PER_PHASE);
        assert!(out[0].tasks.iter().all(|t| t.status == "pending"));
    }

    #[test]
    fn truncate_per_phase_cap_falls_back_to_tail_when_no_closed() {
        let tasks: Vec<TaskItemWire> = (0..210)
            .map(|i| task(&format!("t-{i:03}"), "in_progress"))
            .collect();
        let phases = vec![phase("P", tasks)];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out[0].tasks.len(), MAX_TASKS_PER_PHASE);
        // 꼬리가 잘리고 앞 200개가 살아남는다.
        assert_eq!(out[0].tasks[0].content, "t-000");
        assert_eq!(out[0].tasks[199].content, "t-199");
    }

    #[test]
    fn truncate_total_cap_drops_closed_from_earliest_phase_first() {
        // phase A: closed 100 + open 50, B: open 200, C: open 200 → 총 550
        // (phase당 200 이하라 per-phase 캡은 발동하지 않는다).
        // 초과분 50은 가장 앞 phase의 closed에서 나와야 한다.
        let mut a_tasks: Vec<TaskItemWire> = (0..100)
            .map(|i| task(&format!("a-closed-{i}"), "completed"))
            .collect();
        a_tasks.extend((0..50).map(|i| task(&format!("a-open-{i}"), "pending")));
        let phases = vec![
            phase("A", a_tasks),
            phase(
                "B",
                (0..200)
                    .map(|i| task(&format!("b-{i}"), "pending"))
                    .collect(),
            ),
            phase(
                "C",
                (0..200)
                    .map(|i| task(&format!("c-{i}"), "in_progress"))
                    .collect(),
            ),
        ];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(
            out[0]
                .tasks
                .iter()
                .filter(|t| t.status == "completed")
                .count(),
            50,
            "overflow 50 removed from earliest phase closed"
        );
        assert_eq!(
            out[0]
                .tasks
                .iter()
                .filter(|t| t.status == "pending")
                .count(),
            50,
            "open tasks in earliest phase preserved"
        );
        assert_eq!(out[1].tasks.len(), 200, "open tasks preserved");
        assert_eq!(out[2].tasks.len(), 200, "open tasks preserved");
    }

    #[test]
    fn truncate_total_cap_partial_closed_removal() {
        // A: closed 30 + open 170 = 200, B: open 200, C: open 120 → 총 520.
        // 초과분 20만 제거되어 closed 10개가 남는다.
        let mut a_tasks: Vec<TaskItemWire> = (0..30)
            .map(|i| task(&format!("closed-{i}"), "abandoned"))
            .collect();
        a_tasks.extend((0..170).map(|i| task(&format!("open-{i}"), "pending")));
        let phases = vec![
            phase("A", a_tasks),
            phase(
                "B",
                (0..200)
                    .map(|i| task(&format!("b-{i}"), "pending"))
                    .collect(),
            ),
            phase(
                "C",
                (0..120)
                    .map(|i| task(&format!("c-{i}"), "pending"))
                    .collect(),
            ),
        ];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        let total: usize = out.iter().map(|p| p.tasks.len()).sum();
        assert_eq!(total, MAX_TASKS_TOTAL);
        assert_eq!(
            out[0]
                .tasks
                .iter()
                .filter(|t| t.status == "abandoned")
                .count(),
            10
        );
    }

    #[test]
    fn truncate_total_cap_tail_drops_when_no_closed_anywhere() {
        // 3 phase × 200 open = 600 → 캡까지 마지막 phase 꼬리부터 제거.
        let phases = vec![
            phase(
                "A",
                (0..200)
                    .map(|i| task(&format!("a-{i}"), "pending"))
                    .collect(),
            ),
            phase(
                "B",
                (0..200)
                    .map(|i| task(&format!("b-{i}"), "pending"))
                    .collect(),
            ),
            phase(
                "C",
                (0..200)
                    .map(|i| task(&format!("c-{i}"), "pending"))
                    .collect(),
            ),
        ];
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out[0].tasks.len(), 200);
        assert_eq!(out[1].tasks.len(), 200);
        assert_eq!(out[2].tasks.len(), 100, "tail of last phase dropped");
    }

    #[test]
    fn truncate_phase_count_cap_drops_trailing() {
        let phases: Vec<TaskPhaseWire> = (0..60)
            .map(|i| phase(&format!("phase-{i}"), vec![task("t", "pending")]))
            .collect();
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert_eq!(out.len(), MAX_PHASES);
        assert_eq!(out[0].name, "phase-0");
        assert_eq!(
            out[MAX_PHASES - 1].name,
            format!("phase-{}", MAX_PHASES - 1)
        );
    }

    #[test]
    fn truncate_byte_cap_drops_tail_tasks_until_under() {
        // task content 400자 × 100개 ≈ 42KB — 28KB 초과 유도.
        // (총 task 수 캡 500·phase당 200 아래라 수 캡은 발동하지 않는다)
        let content = "x".repeat(400);
        let phases = vec![phase(
            "big",
            (0..100).map(|_| task(&content, "pending")).collect(),
        )];
        let before = phases_compact_json(&phases).len();
        assert!(before > MAX_PHASES_SERIALIZED_BYTES);
        let (out, truncated) = truncate_phases(&phases);
        assert!(truncated);
        assert!(phases_compact_json(&out).len() <= MAX_PHASES_SERIALIZED_BYTES);
        assert!(!out[0].tasks.is_empty(), "drops only as many as needed");
    }

    #[test]
    fn truncate_byte_cap_terminates_when_all_tasks_dropped() {
        // 극단: 이름 자체가 큰 phase — task를 다 버려도 종료해야 한다.
        let name = "n".repeat(MAX_PHASE_NAME_CHARS);
        let content = "x".repeat(MAX_CONTENT_CHARS);
        let phases = vec![phase(
            &name,
            (0..50).map(|_| task(&content, "pending")).collect(),
        )];
        let (out, _) = truncate_phases(&phases);
        assert!(phases_compact_json(&out).len() <= MAX_PHASES_SERIALIZED_BYTES);
    }

    #[test]
    fn truncate_byte_cap_drops_phases_when_multibyte_names_alone_exceed_cap() {
        // 회귀(F2): 4바이트 문자 200자 이름 × 50 phase는 task가 전무해도
        // 직렬화가 28KB를 넘는다(≈40KB). task 소진 후에는 phase 자체를
        // 버려 캡 이하로 수렴해야 한다.
        let name = "\u{1f600}".repeat(MAX_PHASE_NAME_CHARS); // emoji 4B × 200자
        let phases: Vec<_> = (0..MAX_PHASES).map(|_| phase(&name, vec![])).collect();
        let (out, truncated) = truncate_phases(&phases);
        assert!(phases_compact_json(&out).len() <= MAX_PHASES_SERIALIZED_BYTES);
        assert!(truncated);
    }

    #[test]
    fn truncate_preserves_order_of_survivors() {
        let phases = vec![phase(
            "P",
            vec![
                task("first-done", "completed"),
                task("second", "in_progress"),
                task("third", "pending"),
            ],
        )];
        let (out, truncated) = truncate_phases(&phases);
        assert!(!truncated);
        let contents: Vec<&str> = out[0].tasks.iter().map(|t| t.content.as_str()).collect();
        assert_eq!(contents, vec!["first-done", "second", "third"]);
    }

    // ── T002 픽스처 구조 검증 ──
    // T010(Wave 2) 골든 테스트의 기대값:
    //   linear_two_updates.jsonl  — 최신 커밋 a0000005의 phases (view·error 스킵)
    //   fork_old_branch_todo.jsonl — NoData (구 분기 todo 채택 금지, SC-004)
    //   user_edit_newer.jsonl     — c0000005 user_todo_edit의 data.phases
    //   emptied_list.jsonl        — Snapshot(phases=[]) — NoData와 구분
    //   legacy_blocked.jsonl      — blocked → pending 정규화

    const FIXTURES: [(&str, &str); 5] = [
        (
            "linear_two_updates.jsonl",
            include_str!("fixtures/linear_two_updates.jsonl"),
        ),
        (
            "fork_old_branch_todo.jsonl",
            include_str!("fixtures/fork_old_branch_todo.jsonl"),
        ),
        (
            "user_edit_newer.jsonl",
            include_str!("fixtures/user_edit_newer.jsonl"),
        ),
        (
            "emptied_list.jsonl",
            include_str!("fixtures/emptied_list.jsonl"),
        ),
        (
            "legacy_blocked.jsonl",
            include_str!("fixtures/legacy_blocked.jsonl"),
        ),
    ];

    #[test]
    fn fixtures_are_valid_jsonl_with_intact_chains() {
        for (name, body) in FIXTURES {
            let mut ids = std::collections::HashSet::new();
            let mut chain_entries = 0usize;
            for (lineno, line) in body.lines().enumerate() {
                let parsed: serde_json::Value = serde_json::from_str(line)
                    .unwrap_or_else(|e| panic!("{name}:{lineno} invalid JSON: {e}"));
                let id = parsed
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(str::to_string);
                let parent = parsed
                    .get("parentId")
                    .and_then(|v| v.as_str())
                    .map(str::to_string);
                if let Some(id) = id {
                    chain_entries += 1;
                    assert!(ids.insert(id.clone()), "{name}:{lineno} duplicate id {id}");
                }
                if let Some(parent) = parent {
                    assert!(
                        ids.contains(&parent),
                        "{name}:{lineno} parentId {parent} does not reference a prior entry"
                    );
                }
            }
            assert!(chain_entries >= 4, "{name} has too few chain entries");
        }
    }

    #[test]
    fn fixtures_end_with_active_leaf_bearing_usage_entry() {
        // research.md R1: 마지막 엔트리의 activeLeafId가 리프 해석의 입력 —
        // 모든 픽스처는 이 패턴을 가져야 리프 해석 경로를 검증할 수 있다.
        for (name, body) in FIXTURES {
            let last_line = body.lines().last().expect("fixture non-empty");
            let parsed: serde_json::Value = serde_json::from_str(last_line).unwrap();
            assert_eq!(
                parsed.get("type").and_then(|v| v.as_str()),
                Some("model_usage"),
                "{name} last entry must be model_usage"
            );
            let leaf = parsed
                .get("activeLeafId")
                .and_then(|v| v.as_str())
                .map(str::to_string)
                .unwrap_or_else(|| panic!("{name} last entry missing activeLeafId"));
            let ids: std::collections::HashSet<String> = body
                .lines()
                .filter_map(|l| serde_json::from_str::<serde_json::Value>(l).ok())
                .filter_map(|v| v.get("id").and_then(|i| i.as_str()).map(str::to_string))
                .collect();
            assert!(
                ids.contains(&leaf),
                "{name} activeLeafId {leaf} not present in chain ids"
            );
        }
    }

    #[test]
    fn fixtures_carry_expected_todo_shapes() {
        // 각 픽스처가 의도한 시나리오의 신호를 실제로 포함하는지 확인.
        let linear: Vec<serde_json::Value> = FIXTURES[0]
            .1
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        let todo_results: Vec<&serde_json::Value> = linear
            .iter()
            .filter(|e| {
                e.get("type").and_then(|v| v.as_str()) == Some("message")
                    && e.pointer("/message/role").and_then(|v| v.as_str()) == Some("toolResult")
                    && e.pointer("/message/toolName").and_then(|v| v.as_str()) == Some("todo")
            })
            .collect();
        // 2회 커밋 + view 1건 + error 1건.
        assert_eq!(todo_results.len(), 4);
        assert!(todo_results.iter().any(|e| {
            e.pointer("/message/details/op").and_then(|v| v.as_str()) == Some("view")
        }));
        assert!(todo_results
            .iter()
            .any(|e| e.pointer("/message/isError").and_then(|v| v.as_bool()) == Some(true)));

        let fork = FIXTURES[1].1;
        assert!(fork.contains("\"activeLeafId\":\"b0000007\""));
        // 구 분기의 todo 커밋은 b0000002를 부모로 — 신 분기 리프에서는 도달 불가.
        assert!(fork.contains("\"parentId\":\"b0000002\""));

        let edit = FIXTURES[2].1;
        assert!(edit.contains("\"customType\":\"user_todo_edit\""));

        let emptied = FIXTURES[3].1;
        assert!(emptied.contains("\"phases\":[]"));

        let legacy = FIXTURES[4].1;
        assert!(legacy.contains("\"status\":\"blocked\""));
    }
}
