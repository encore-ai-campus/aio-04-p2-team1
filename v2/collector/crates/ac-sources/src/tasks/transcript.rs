//! 트랜스크립트 "최신 호출 상태" 추출기 — claude TodoWrite / codex update_plan
//! 공통 (research.md R5: 구현은 claude와 동형 — 최신 호출 상태).
//!
//! 두 포맷 모두 phase 개념이 없으므로 단일 기본 phase로 정규화한다
//! (data-model.md §정규 모델). 상태값은 원시 보존 — 정규화 테이블에
//! claude/codex 전용 매핑은 없다.
//!
//! 감지 shape:
//! - claude: `type=="assistant"` 엔트리의 `message.content[]` 중
//!   `type=="tool_use" && name=="TodoWrite"` → `input.todos[{content,status}]`
//! - codex: `type=="response_item"` 엔트리의 `payload.type=="function_call"
//!   && payload.name=="update_plan"` → `arguments`(문자열 인코딩 JSON)의
//!   `plan[{step,status}]` — step이 정규 content에 대응한다.
//!
//! 최신-호출-만 채택: 유효한 호출이 관측될 때마다 이전 상태를 덮어쓴다.
//! 형식이 깨진 호출(비배열 todos/arguments JSON 파싱 실패)은 무시하고 직전
//! 유효 상태를 유지한다 — 깨진 호출의 의미를 알 수 없어 추측하지 않는다.
//!
//! 수용된 한계(research.md R9): claude.rs/codex.rs 스캔은 tail 512KB만 읽는다.
//! 최신 TodoWrite/update_plan이 이 창 밖에 있으면 그 스캔에서는 미수집(NoData)이다.
//! 세션은 성장하며 최신 호출은 통상 최근부에 있고, 한계 초과 시 허위 표시가 아니라
//! not_available로 떨어져 정직성은 유지된다.
//!
//! 순수 함수 — 파일 IO 없음. 스캔 패스에 편승하는 observe/extract 두 단계다
//! (plan.md 수집기 구현 제약 1: 재읽기·재파싱 금지).

use chrono::{DateTime, Utc};
use serde_json::Value;

use ac_core::{TaskItemWire, TaskPhaseWire};

use super::{ExtractedTasks, DEFAULT_PHASE_NAME};

/// claude/codex 트랜스크립트 공용 스캐너. 두 shape은 서로 충돌하지 않는다
/// (한 transcript에 두 포맷이 섞이지 않으므로) 단일 타입으로 충분하다.
#[derive(Debug, Default)]
pub struct TranscriptTaskScan {
    latest: Option<LatestCall>,
}

#[derive(Debug)]
struct LatestCall {
    /// (content, status) 나열 — 호출 내 순서 보존.
    items: Vec<(String, String)>,
    occurred_at: Option<DateTime<Utc>>,
}

fn parse_timestamp(obj: &Value) -> Option<DateTime<Utc>> {
    obj.get("timestamp")
        .and_then(Value::as_str)
        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
        .map(|dt| dt.with_timezone(&Utc))
}

/// todos/plan 배열 값 → (content_key, 배열) 아이템 나열. 배열이 아니면 None
/// (형식 깨진 호출 — 상태를 덮어쓰지 않는다). 비정형 항목은 건너뛴다.
fn parse_items(arr: &Value, content_key: &str) -> Option<Vec<(String, String)>> {
    let items = arr
        .as_array()?
        .iter()
        .filter_map(|item| {
            let content = item.get(content_key).and_then(Value::as_str)?;
            let status = item.get("status").and_then(Value::as_str)?;
            Some((content.to_string(), status.to_string()))
        })
        .collect();
    Some(items)
}

/// claude shape 감지 — 유효한 TodoWrite 호출의 todos 나열.
fn claude_call_items(obj: &Value) -> Option<Vec<(String, String)>> {
    if obj.get("type").and_then(Value::as_str) != Some("assistant") {
        return None;
    }
    let content = obj.get("message")?.get("content")?.as_array()?;
    // 한 엔트리에 여러 tool_use가 있을 수 있다 — 마지막 TodoWrite가 이긴다.
    let mut found = None;
    for item in content {
        if item.get("type").and_then(Value::as_str) != Some("tool_use") {
            continue;
        }
        if item.get("name").and_then(Value::as_str) != Some("TodoWrite") {
            continue;
        }
        if let Some(items) = item
            .get("input")
            .and_then(|input| input.get("todos"))
            .and_then(|todos| parse_items(todos, "content"))
        {
            found = Some(items);
        }
    }
    found
}

/// codex shape 감지 — 유효한 update_plan 호출의 plan 나열.
/// arguments는 문자열 인코딩 JSON이다(rollout function_call 관례).
fn codex_call_items(obj: &Value) -> Option<Vec<(String, String)>> {
    if obj.get("type").and_then(Value::as_str) != Some("response_item") {
        return None;
    }
    let payload = obj.get("payload")?;
    if payload.get("type").and_then(Value::as_str) != Some("function_call") {
        return None;
    }
    if payload.get("name").and_then(Value::as_str) != Some("update_plan") {
        return None;
    }
    let arguments = payload.get("arguments").and_then(Value::as_str)?;
    let parsed: Value = serde_json::from_str(arguments).ok()?;
    parse_items(parsed.get("plan")?, "step")
}

impl TranscriptTaskScan {
    pub fn new() -> Self {
        Self::default()
    }

    /// 전방향 패스에서 파싱이 성공한 JSONL 객체 1개를 관측한다.
    pub fn observe(&mut self, obj: &Value) {
        let items = claude_call_items(obj).or_else(|| codex_call_items(obj));
        if let Some(items) = items {
            self.latest = Some(LatestCall {
                items,
                occurred_at: parse_timestamp(obj),
            });
        }
    }

    /// 패스 종료 후 추출 — 최신 호출 상태만 채택. 호출이 한 번도 없으면
    /// NoData(미수집 — 없음을 주장하지 않음), 빈 목록 호출은 빈 phases
    /// Snapshot(목록 비워짐 — 수집된 사실).
    pub fn extract(&self) -> ExtractedTasks {
        let Some(latest) = &self.latest else {
            return ExtractedTasks::NoData;
        };
        let phases = if latest.items.is_empty() {
            Vec::new()
        } else {
            vec![TaskPhaseWire {
                name: DEFAULT_PHASE_NAME.to_string(),
                tasks: latest
                    .items
                    .iter()
                    .map(|(content, status)| TaskItemWire {
                        content: content.clone(),
                        status: status.clone(),
                    })
                    .collect(),
            }]
        };
        ExtractedTasks::snapshot(phases, latest.occurred_at)
    }
}

// ── UT-TASK-15: transcript 추출 — claude 형식 픽스처 왕복 + 최신-호출-만 채택 ──

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn scan_str(text: &str) -> ExtractedTasks {
        let mut scan = TranscriptTaskScan::new();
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

    fn scan_fixture(name: &str) -> ExtractedTasks {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("src/tasks/fixtures")
            .join(name);
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("fixture {name} unreadable: {e}"));
        scan_str(&text)
    }

    fn expect_items(tasks: &ExtractedTasks) -> Vec<(String, String)> {
        match tasks {
            ExtractedTasks::Snapshot { phases, .. } => {
                assert_eq!(phases.len(), 1, "phase 없는 에이전트는 단일 기본 phase");
                assert_eq!(phases[0].name, DEFAULT_PHASE_NAME);
                phases[0]
                    .tasks
                    .iter()
                    .map(|t| (t.content.clone(), t.status.clone()))
                    .collect()
            }
            ExtractedTasks::NoData => panic!("expected Snapshot, got NoData"),
        }
    }

    /// claude TodoWrite 왕복 — input.todos의 content/status가 정확히 추출되고
    /// 단일 기본 phase로 정규화된다. TodoWrite가 아닌 도구 호출은 무시된다.
    #[test]
    fn claude_todowrite_round_trip() {
        let tasks = scan_fixture("claude_todowrite.jsonl");
        assert_eq!(
            expect_items(&tasks),
            vec![
                ("scan existing parser".to_string(), "completed".to_string()),
                ("write tests".to_string(), "in_progress".to_string()),
                ("refactor".to_string(), "pending".to_string()),
            ],
        );
    }

    /// 정본 엔트리 시각 — 최신 TodoWrite 호출의 timestamp.
    #[test]
    fn occurred_at_is_latest_call_timestamp() {
        let tasks = scan_fixture("claude_todowrite.jsonl");
        match tasks {
            ExtractedTasks::Snapshot { occurred_at, .. } => {
                assert_eq!(
                    occurred_at,
                    Some(
                        DateTime::parse_from_rfc3339("2026-12-12T02:05:00.000Z")
                            .unwrap()
                            .with_timezone(&Utc)
                    )
                );
            }
            ExtractedTasks::NoData => panic!("expected Snapshot"),
        }
    }

    /// 최신-호출-만 채택 — 이전 호출의 항목이 더 많아도 최신 상태가 이긴다.
    #[test]
    fn latest_call_wins_over_earlier_richer_call() {
        let text = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-12-12T02:00:00.000Z\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"TodoWrite\",\"input\":{\"todos\":[{\"content\":\"a\",\"status\":\"pending\"},{\"content\":\"b\",\"status\":\"pending\"},{\"content\":\"c\",\"status\":\"pending\"}]}}]}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-12-12T02:01:00.000Z\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"id\":\"t2\",\"name\":\"TodoWrite\",\"input\":{\"todos\":[{\"content\":\"only\",\"status\":\"in_progress\"}]}}]}}\n",
        );
        assert_eq!(
            expect_items(&scan_str(text)),
            vec![("only".to_string(), "in_progress".to_string())],
        );
    }

    /// 빈 todos 호출은 "목록 비워짐" — NoData가 아니라 빈 phases Snapshot이다.
    #[test]
    fn empty_todos_call_is_empty_snapshot_not_nodata() {
        let text = "{\"type\":\"assistant\",\"timestamp\":\"2026-12-12T02:00:00.000Z\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"TodoWrite\",\"input\":{\"todos\":[]}}]}}\n";
        match scan_str(text) {
            ExtractedTasks::Snapshot {
                phases,
                fingerprint,
                ..
            } => {
                assert!(phases.is_empty(), "empty todos means emptied list");
                assert_eq!(fingerprint.len(), 64);
            }
            ExtractedTasks::NoData => panic!("emptied list must not be NoData"),
        }
    }

    /// 호출이 한 번도 없으면 NoData — 없음을 주장하지 않는다.
    #[test]
    fn no_todowrite_call_is_nodata() {
        let text = concat!(
            "{\"type\":\"user\",\"timestamp\":\"2026-12-12T02:00:00.000Z\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"hi\"}]}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-12-12T02:00:01.000Z\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"Bash\",\"input\":{\"command\":\"ls\"}}]}}\n",
        );
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// codex update_plan — arguments 문자열 인코딩 JSON 파싱, step→content 매핑.
    #[test]
    fn codex_update_plan_round_trip() {
        let tasks = scan_fixture("codex_update_plan.jsonl");
        assert_eq!(
            expect_items(&tasks),
            vec![
                ("explore codebase".to_string(), "completed".to_string()),
                ("implement extractor".to_string(), "in_progress".to_string()),
                ("run gates".to_string(), "pending".to_string()),
            ],
        );
    }

    /// codex 최신 호출만 채택.
    #[test]
    fn codex_latest_call_wins() {
        let text = concat!(
            "{\"type\":\"response_item\",\"timestamp\":\"2026-12-12T03:00:00.000Z\",\"payload\":{\"type\":\"function_call\",\"name\":\"update_plan\",\"arguments\":\"{\\\"plan\\\":[{\\\"step\\\":\\\"old\\\",\\\"status\\\":\\\"pending\\\"}]}\",\"call_id\":\"c1\"}}\n",
            "{\"type\":\"response_item\",\"timestamp\":\"2026-12-12T03:01:00.000Z\",\"payload\":{\"type\":\"function_call\",\"name\":\"update_plan\",\"arguments\":\"{\\\"plan\\\":[{\\\"step\\\":\\\"new\\\",\\\"status\\\":\\\"in_progress\\\"}]}\",\"call_id\":\"c2\"}}\n",
        );
        assert_eq!(
            expect_items(&scan_str(text)),
            vec![("new".to_string(), "in_progress".to_string())],
        );
    }

    /// 형식 깨진 호출(파싱 불가 arguments)은 무시하고 직전 유효 상태를 유지한다.
    #[test]
    fn malformed_call_does_not_clobber_last_good_state() {
        let text = concat!(
            "{\"type\":\"response_item\",\"timestamp\":\"2026-12-12T03:00:00.000Z\",\"payload\":{\"type\":\"function_call\",\"name\":\"update_plan\",\"arguments\":\"{\\\"plan\\\":[{\\\"step\\\":\\\"good\\\",\\\"status\\\":\\\"pending\\\"}]}\",\"call_id\":\"c1\"}}\n",
            "{\"type\":\"response_item\",\"timestamp\":\"2026-12-12T03:01:00.000Z\",\"payload\":{\"type\":\"function_call\",\"name\":\"update_plan\",\"arguments\":\"{not-json\",\"call_id\":\"c2\"}}\n",
        );
        assert_eq!(
            expect_items(&scan_str(text)),
            vec![("good".to_string(), "pending".to_string())],
        );
    }

    /// update_plan이 아닌 function_call은 무관 — 후보가 아니다.
    #[test]
    fn non_update_plan_function_call_is_ignored() {
        let text = "{\"type\":\"response_item\",\"timestamp\":\"2026-12-12T03:00:00.000Z\",\"payload\":{\"type\":\"function_call\",\"name\":\"shell\",\"arguments\":\"{\\\"command\\\":\\\"ls\\\"}\",\"call_id\":\"c1\"}}\n";
        assert_eq!(scan_str(text), ExtractedTasks::NoData);
    }

    /// 미지 원시 상태값은 변형 없이 보존한다(data-model 상태 매핑 표 —
    /// claude/codex에는 전용 정규화가 없다).
    #[test]
    fn unknown_statuses_are_preserved_verbatim() {
        let text = "{\"type\":\"assistant\",\"timestamp\":\"2026-12-12T02:00:00.000Z\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"TodoWrite\",\"input\":{\"todos\":[{\"content\":\"x\",\"status\":\"some_future_status\"}]}}]}}\n";
        assert_eq!(
            expect_items(&scan_str(text)),
            vec![("x".to_string(), "some_future_status".to_string())],
        );
    }

    /// activeForm 등 claude 고유 부가 필드는 수집하지 않는다 — 화이트리스트는
    /// content·status뿐(FR-012 최소 수집). shape 검증으로 고정.
    #[test]
    fn extra_fields_like_activeform_are_not_collected() {
        let tasks = scan_fixture("claude_todowrite.jsonl");
        match tasks {
            ExtractedTasks::Snapshot { phases, .. } => {
                let json = serde_json::to_string(&phases).unwrap();
                assert!(
                    !json.contains("activeForm"),
                    "whitelist is content+status only"
                );
                assert!(
                    !json.contains("Scanning"),
                    "activeForm values must not leak"
                );
            }
            ExtractedTasks::NoData => panic!("expected Snapshot"),
        }
    }
}
