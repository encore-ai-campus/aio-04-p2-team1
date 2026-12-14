//! omp 작업 목록 추출기 — research.md R1의 omp 정식 알고리즘
//! (`getLatestTodoPhasesFromEntries`/`resolveSessionLeafId`) Rust 포트.
//!
//! 실제 omp JSONL에서 todo 페이로드는 중첩 구조다:
//! - `type=="message"` 엔트리의 `message.role=="toolResult" && message.toolName=="todo"
//!   && message.isError!=true && message.details.op!="view"` → `message.details.phases`
//! - `type=="custom" && customType=="user_todo_edit"` → `data.phases`
//!
//! 절차: (1) 리프 해석 — 파일 순서상 마지막 체인 엔트리의 activeLeafId 우선,
//! 필드가 없으면 자기 id, 캡처된 리프가 소실됐으면 자기선택 폴백.
//! (2) 리프에서 parentId 역행(방문 집합 사이클 방어)으로 활성 분기 복원.
//! (3) 분기를 최신→과거로 스캔해 첫 정본 엔트리 채택. (4) blocked→pending 정규화.
//!
//! 순수 함수 — 파일 IO 없음. 스캔 패스에 편승하기 위해 observe/extract 두 단계다
//! (plan.md 수집기 구현 제약 1: 재읽기·재파싱 금지).

use std::collections::{HashMap, HashSet};

use ac_core::{TaskItemWire, TaskPhaseWire};
use chrono::{DateTime, Utc};
use serde_json::Value;

use super::ExtractedTasks;

/// 스캔 패스 중 라인별로 누적하는 체인 스캐너. omp 전용 — 다른 에이전트는
/// 체인 개념이 없으므로 이 타입을 공유하지 않는다.
#[derive(Debug, Default)]
pub struct OmpTaskScan {
    entries: Vec<ChainEntry>,
}

#[derive(Debug)]
struct ChainEntry {
    id: String,
    parent_id: Option<String>,
    /// activeLeafId 필드가 존재하는지 — 값이 null인 것과 부재는 다르다
    /// (null은 클리어된 세션, 부재는 자기선택 엔트리).
    has_active_leaf_id: bool,
    active_leaf_id: Option<String>,
    occurred_at: Option<DateTime<Utc>>,
    /// 정본 후보 — shape 검사를 통과한 정규화된 phases만 저장된다.
    /// 후보가 아니면 None. 메모리는 todo 갱신 횟수에 비례(실측 세션당 수십 건).
    candidate: Option<Vec<TaskPhaseWire>>,
}

impl OmpTaskScan {
    pub fn new() -> Self {
        Self::default()
    }

    /// 전방향 패스에서 파싱이 성공한 JSONL 객체 1개를 관측한다.
    /// 체인 엔트리 조건: 문자열 id + parentId 키 존재(null 허용 — 루트).
    /// session 헤더(id는 있으나 parentId 없음)와 title 라인은 체인이 아니다.
    pub fn observe(&mut self, obj: &Value) {
        let Some(id) = obj.get("id").and_then(Value::as_str) else {
            return;
        };
        if id.is_empty() || obj.get("parentId").is_none() {
            return;
        }
        let entry = ChainEntry {
            id: id.to_string(),
            parent_id: obj
                .get("parentId")
                .and_then(Value::as_str)
                .map(str::to_string),
            has_active_leaf_id: obj.get("activeLeafId").is_some(),
            active_leaf_id: obj
                .get("activeLeafId")
                .and_then(Value::as_str)
                .map(str::to_string),
            occurred_at: obj
                .get("timestamp")
                .and_then(Value::as_str)
                .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
                .map(|dt| dt.with_timezone(&Utc)),
            candidate: extract_candidate(obj),
        };
        self.entries.push(entry);
    }

    /// 패스 종료 후 추출 — research.md R1 의사코드 정확 이식.
    pub fn extract(&self) -> ExtractedTasks {
        let Some(last) = self.entries.last() else {
            return ExtractedTasks::NoData;
        };
        let ids: HashSet<&str> = self.entries.iter().map(|e| e.id.as_str()).collect();

        // (1) 리프 해석 — activeLeafId 우선, 소실 시 자기선택 폴백.
        let leaf: &str = if last.has_active_leaf_id {
            match last.active_leaf_id.as_deref() {
                // 명시적 null(또는 비정형) — 클리어된 세션, 분기 없음.
                None => return ExtractedTasks::NoData,
                Some(captured) if ids.contains(captured) => captured,
                // 캡처된 리프가 롤백 등으로 소실 — 뒤에서부터 activeLeafId
                // 필드가 없는(자기 자신을 선택하는) 첫 엔트리로 폴백.
                Some(_) => match self.entries.iter().rev().find(|e| !e.has_active_leaf_id) {
                    Some(entry) => entry.id.as_str(),
                    None => return ExtractedTasks::NoData,
                },
            }
        } else {
            last.id.as_str()
        };

        // (2) 분기 복원 — 리프에서 parentId를 따라 루트까지 역행.
        // 방문 집합으로 사이클 방어(손상 파일 대비). 중복 id는 나중 것이 이긴다.
        let by_id: HashMap<&str, &ChainEntry> =
            self.entries.iter().map(|e| (e.id.as_str(), e)).collect();
        let mut branch: Vec<&ChainEntry> = Vec::new();
        let mut visited: HashSet<&str> = HashSet::new();
        let mut cursor: Option<&str> = Some(leaf);
        while let Some(id) = cursor {
            if !visited.insert(id) {
                break;
            }
            let Some(entry) = by_id.get(id) else {
                break;
            };
            branch.push(entry);
            cursor = entry.parent_id.as_deref();
        }

        // (3) 분기를 최신→과거(리프→루트) 순으로 스캔 — 첫 정본 채택.
        // 정규화(blocked→pending)는 observe 시점에 이미 적용됐다.
        for entry in branch {
            if let Some(phases) = &entry.candidate {
                return ExtractedTasks::snapshot(phases.clone(), entry.occurred_at);
            }
        }
        ExtractedTasks::NoData
    }
}

/// omp withoutBlocked 동치 — 레거시 blocked는 pending으로 읽는다.
/// 그 외 상태값은 변형 없이 보존(data-model 상태 매핑 표).
fn normalize_status(status: &str) -> &str {
    if status == "blocked" {
        "pending"
    } else {
        status
    }
}

/// phases 값을 정규 구조로 — 배열이 아니면 None(후보 무효, 더 오래된
/// 정본을 찾아 계속 스캔). 비정형 phase/task 항목은 방어적으로 건너뛴다.
fn parse_phases(value: &Value) -> Option<Vec<TaskPhaseWire>> {
    let arr = value.as_array()?;
    let phases = arr
        .iter()
        .filter_map(|phase| {
            let name = phase.get("name").and_then(Value::as_str)?;
            let tasks = phase.get("tasks").and_then(Value::as_array)?;
            let items = tasks
                .iter()
                .filter_map(|t| {
                    let content = t.get("content").and_then(Value::as_str)?;
                    let status = t.get("status").and_then(Value::as_str)?;
                    Some(TaskItemWire {
                        content: content.to_string(),
                        status: normalize_status(status).to_string(),
                    })
                })
                .collect();
            Some(TaskPhaseWire {
                name: name.to_string(),
                tasks: items,
            })
        })
        .collect();
    Some(phases)
}

/// 정본 후보 shape 검사 + 정규화 추출 — 실제 omp JSONL의 중첩 구조 기준:
/// - custom/user_todo_edit → data.phases (사용자 수동 편집 — 도구 결과보다 우선)
/// - message toolResult todo, isError≠true, details.op≠"view" → details.phases
///   (view는 읽기라 상태 무관, 에러 배치는 원자적으로 폐기 — research R1)
fn extract_candidate(obj: &Value) -> Option<Vec<TaskPhaseWire>> {
    let phases_value = match obj.get("type").and_then(Value::as_str) {
        Some("custom") => {
            if obj.get("customType").and_then(Value::as_str) != Some("user_todo_edit") {
                return None;
            }
            obj.get("data")?.get("phases")?
        }
        Some("message") => {
            let msg = obj.get("message")?;
            if msg.get("role").and_then(Value::as_str) != Some("toolResult") {
                return None;
            }
            if msg.get("toolName").and_then(Value::as_str) != Some("todo") {
                return None;
            }
            if msg.get("isError").and_then(Value::as_bool).unwrap_or(false) {
                return None;
            }
            let details = msg.get("details")?;
            if details.get("op").and_then(Value::as_str) == Some("view") {
                return None;
            }
            details.get("phases")?
        }
        _ => return None,
    };
    parse_phases(phases_value)
}

// ── 픽스처 골든 테스트 (UT-TASK-01~06) ──

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn scan_fixture(name: &str) -> ExtractedTasks {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("src/tasks/fixtures")
            .join(name);
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("fixture {name} unreadable: {e}"));
        scan_str(&text)
    }

    fn scan_str(text: &str) -> ExtractedTasks {
        let mut scan = OmpTaskScan::new();
        for line in text.lines() {
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            if let Ok(obj) = serde_json::from_str::<Value>(line) {
                scan.observe(&obj);
            }
        }
        scan.extract()
    }

    /// 테스트 비교용 평탄 형태 — (phase명, [(content, status)]) 나열.
    type FlatShape = Vec<(String, Vec<(String, String)>)>;

    fn expect_snapshot(tasks: &ExtractedTasks) -> (FlatShape, String) {
        match tasks {
            ExtractedTasks::Snapshot {
                phases,
                fingerprint,
                ..
            } => {
                let shape: FlatShape = phases
                    .iter()
                    .map(|p| {
                        (
                            p.name.clone(),
                            p.tasks
                                .iter()
                                .map(|t| (t.content.clone(), t.status.clone()))
                                .collect(),
                        )
                    })
                    .collect();
                (shape, fingerprint.clone())
            }
            ExtractedTasks::NoData => panic!("expected Snapshot, got NoData"),
        }
    }

    fn occurred_at(tasks: &ExtractedTasks) -> Option<DateTime<Utc>> {
        match tasks {
            ExtractedTasks::Snapshot { occurred_at, .. } => *occurred_at,
            ExtractedTasks::NoData => None,
        }
    }

    fn ts(iso: &str) -> DateTime<Utc> {
        DateTime::parse_from_rfc3339(iso)
            .unwrap()
            .with_timezone(&Utc)
    }

    /// UT-TASK-01: 선형 단일 분기 — 최신 스냅샷 정확 추출.
    /// view-op 읽기와 isError 폐기 배치는 정본이 아니므로 건너뛰고
    /// a0000005(done op)의 phases를 채택해야 한다.
    #[test]
    fn linear_two_updates_adopts_latest_commit_skipping_view_and_error() {
        let tasks = scan_fixture("linear_two_updates.jsonl");
        let (shape, fingerprint) = expect_snapshot(&tasks);
        assert_eq!(
            shape,
            vec![
                (
                    "Setup".to_string(),
                    vec![
                        ("scaffold project".to_string(), "completed".to_string()),
                        ("write tests".to_string(), "in_progress".to_string()),
                    ],
                ),
                (
                    "Ship".to_string(),
                    vec![("deploy".to_string(), "pending".to_string())],
                ),
            ],
        );
        assert_eq!(fingerprint.len(), 64);
        // 정본 엔트리 a0000005의 timestamp.
        assert_eq!(occurred_at(&tasks), Some(ts("2026-12-12T01:00:05.000Z")),);
    }

    /// UT-TASK-02 (SC-004): fork 후 구 분기에만 todo 존재 — 활성 분기가
    /// 아닌 곳의 todo는 절대 채택하지 않는다. 이 픽스처는 활성 분기에
    /// 정본이 없으므로 NoData여야 한다(비워짐이 아니라 미수집).
    #[test]
    fn fork_old_branch_todo_is_never_adopted() {
        let tasks = scan_fixture("fork_old_branch_todo.jsonl");
        assert_eq!(tasks, ExtractedTasks::NoData);
    }

    /// UT-TASK-03: user_todo_edit이 toolResult보다 최신 — 사용자 수동 편집이 이긴다.
    #[test]
    fn user_edit_newer_wins_over_tool_result() {
        let tasks = scan_fixture("user_edit_newer.jsonl");
        let (shape, _) = expect_snapshot(&tasks);
        assert_eq!(
            shape,
            vec![(
                "Plan".to_string(),
                vec![
                    ("alpha".to_string(), "completed".to_string()),
                    ("beta".to_string(), "pending".to_string()),
                    ("gamma".to_string(), "pending".to_string()),
                ],
            )],
        );
        assert_eq!(occurred_at(&tasks), Some(ts("2026-12-12T01:00:05.000Z")),);
    }

    /// UT-TASK-04: phases=[] 커밋은 "목록 비워짐" — NoData와 구분되는
    /// Snapshot(빈 배열)이어야 한다. 빈 배열도 지문을 가진다.
    #[test]
    fn emptied_list_is_snapshot_with_empty_phases_not_nodata() {
        let tasks = scan_fixture("emptied_list.jsonl");
        match &tasks {
            ExtractedTasks::Snapshot {
                phases,
                fingerprint,
                ..
            } => {
                assert!(phases.is_empty(), "empty commit means empty phases");
                assert_eq!(fingerprint.len(), 64);
            }
            ExtractedTasks::NoData => panic!("emptied list must not be NoData"),
        }
    }

    /// UT-TASK-05: 레거시 blocked 상태는 pending으로 정규화(omp withoutBlocked 동치).
    /// 그 외 상태값은 변형 없이 보존.
    #[test]
    fn legacy_blocked_normalizes_to_pending() {
        let tasks = scan_fixture("legacy_blocked.jsonl");
        let (shape, _) = expect_snapshot(&tasks);
        assert_eq!(
            shape,
            vec![(
                "Migration".to_string(),
                vec![
                    ("old blocked task".to_string(), "pending".to_string()),
                    ("running task".to_string(), "in_progress".to_string()),
                    ("done task".to_string(), "completed".to_string()),
                    ("dropped task".to_string(), "abandoned".to_string()),
                    ("queued task".to_string(), "pending".to_string()),
                ],
            )],
        );
    }

    /// UT-TASK-06: activeLeafId를 보유한 꼬리 엔트리(늦게 도착한 usage 등)가
    /// 리프 해석을 오염시키지 않는다 — 캡처된 리프가 id 집합에 있으면 그것이 리프.
    /// linear 픽스처의 마지막 엔트리는 activeLeafId 보유 model_usage인데,
    /// naive "마지막 엔트리가 리프" 규칙이었다면 view-op 앞에서 멈추거나
    /// 잘못 해석될 수 있다 — 정확한 스냅샷이 나오는 것 자체가 증거.
    /// 여기서는 캡처된 리프가 롤백으로 소실된 합성 케이스로 폴백 경로를 검증한다.
    #[test]
    fn missing_captured_leaf_falls_back_to_latest_self_selecting_entry() {
        // f03은 activeLeafId="missing-leaf"(존재하지 않는 id)를 캡처했다.
        // 폴백: 뒤에서부터 activeLeafId 필드가 없는 첫 엔트리 = f02.
        // 분기 f01→f02 위의 todo 정본(f02)이 채택되어야 한다.
        let text = concat!(
            "{\"type\":\"message\",\"id\":\"f01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"go\"}]}}\n",
            "{\"type\":\"message\",\"id\":\"f02\",\"parentId\":\"f01\",\"timestamp\":\"2026-12-12T01:00:02.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"op\":\"init\",\"phases\":[{\"name\":\"P\",\"tasks\":[{\"content\":\"kept\",\"status\":\"in_progress\"}]}]}}}\n",
            "{\"type\":\"model_usage\",\"id\":\"f03\",\"parentId\":\"f02\",\"timestamp\":\"2026-12-12T01:00:03.000Z\",\"usage\":{\"input\":1,\"output\":1},\"activeLeafId\":\"missing-leaf\"}\n",
        );
        let tasks = scan_str(text);
        let (shape, _) = expect_snapshot(&tasks);
        assert_eq!(
            shape,
            vec![(
                "P".to_string(),
                vec![("kept".to_string(), "in_progress".to_string())],
            )],
        );
    }

    /// activeLeafId가 명시적 null이면 클리어된 세션 — 추출 중단(NoData).
    #[test]
    fn null_active_leaf_id_means_cleared_session() {
        let text = concat!(
            "{\"type\":\"message\",\"id\":\"n01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"op\":\"init\",\"phases\":[{\"name\":\"P\",\"tasks\":[{\"content\":\"x\",\"status\":\"pending\"}]}]}}}\n",
            "{\"type\":\"model_usage\",\"id\":\"n02\",\"parentId\":\"n01\",\"timestamp\":\"2026-12-12T01:00:02.000Z\",\"usage\":{\"input\":1,\"output\":1},\"activeLeafId\":null}\n",
        );
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// 사이클이 있어도 종료한다 — 방문 집합 방어(손상 파일 대비).
    #[test]
    fn parent_cycle_terminates() {
        let text = concat!(
            "{\"type\":\"message\",\"id\":\"c01\",\"parentId\":\"c02\",\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"op\":\"init\",\"phases\":[{\"name\":\"P\",\"tasks\":[{\"content\":\"x\",\"status\":\"pending\"}]}]}}}\n",
            "{\"type\":\"message\",\"id\":\"c02\",\"parentId\":\"c01\",\"timestamp\":\"2026-12-12T01:00:02.000Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"loop\"}]}}\n",
        );
        // 마지막 엔트리 c02가 리프 — c02→c01→(c02 재방문 차단) 종료.
        // c01이 분기에 포함되므로 정본 채택.
        let tasks = scan_str(text);
        let (shape, _) = expect_snapshot(&tasks);
        assert_eq!(
            shape,
            vec![(
                "P".to_string(),
                vec![("x".to_string(), "pending".to_string())],
            )],
        );
    }

    /// view op은 읽기 — 정본이 아니다. view만 있으면 NoData.
    #[test]
    fn view_only_is_not_canonical() {
        let text = "{\"type\":\"message\",\"id\":\"v01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"op\":\"view\",\"phases\":[{\"name\":\"P\",\"tasks\":[{\"content\":\"x\",\"status\":\"pending\"}]}]}}}\n";
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// isError 배치는 원자적으로 폐기 — 정본이 아니다.
    #[test]
    fn error_batch_is_not_canonical() {
        let text = "{\"type\":\"message\",\"id\":\"e01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"fail\"}],\"details\":{\"op\":\"done\",\"phases\":[{\"name\":\"P\",\"tasks\":[{\"content\":\"x\",\"status\":\"pending\"}]}]},\"isError\":true}}\n";
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// todo가 아닌 toolResult는 무관 — 후보가 아니다.
    #[test]
    fn non_todo_tool_result_is_ignored() {
        let text = "{\"type\":\"message\",\"id\":\"b01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"bash\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"exitCode\":0}}}\n";
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// 체인에 없는 고아 엔트리(부모가 다른 분기)는 채택하지 않는다.
    #[test]
    fn orphan_candidate_off_branch_not_adopted() {
        let text = concat!(
            "{\"type\":\"message\",\"id\":\"g01\",\"parentId\":null,\"timestamp\":\"2026-12-12T01:00:01.000Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"go\"}]}}\n",
            "{\"type\":\"message\",\"id\":\"g02\",\"parentId\":\"g01\",\"timestamp\":\"2026-12-12T01:00:02.000Z\",\"message\":{\"role\":\"toolResult\",\"toolName\":\"todo\",\"content\":[{\"type\":\"text\",\"text\":\"ok\"}],\"details\":{\"op\":\"init\",\"phases\":[{\"name\":\"OffBranch\",\"tasks\":[{\"content\":\"stale\",\"status\":\"pending\"}]}]}}}\n",
            // g03은 g01에서 분기 — g02는 활성 분기 밖.
            "{\"type\":\"message\",\"id\":\"g03\",\"parentId\":\"g01\",\"timestamp\":\"2026-12-12T01:00:03.000Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"new branch\"}]}}\n",
        );
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }
}
