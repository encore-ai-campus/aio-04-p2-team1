use serde::{Deserialize, Serialize};

/// 서버가 허용하는 run 상태. 미지 값은 `Unknown`으로 투영한다.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum RunStatus {
    #[default]
    Unknown,
    Idle,
    Queued,
    Running,
    WaitingInput,
    WaitingApproval,
    Completed,
    Failed,
    Cancelled,
}

impl RunStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Unknown => "unknown",
            Self::Idle => "idle",
            Self::Queued => "queued",
            Self::Running => "running",
            Self::WaitingInput => "waiting_input",
            Self::WaitingApproval => "waiting_approval",
            Self::Completed => "completed",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }

    /// 서버 enum 밖의 문자열은 observed로 주장하지 않고 unknown으로 보낸다.
    pub fn from_wire(value: &str) -> Self {
        match value {
            "idle" => Self::Idle,
            "queued" => Self::Queued,
            "running" => Self::Running,
            "waiting_input" => Self::WaitingInput,
            "waiting_approval" => Self::WaitingApproval,
            "completed" => Self::Completed,
            "failed" => Self::Failed,
            "cancelled" => Self::Cancelled,
            _ => Self::Unknown,
        }
    }

    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Cancelled)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EventType {
    SessionStarted,
    SessionEnded,
    RunStateChanged,
    UsageReported,
    RunStep,
    TaskSnapshot,
    /// 서버가 미지 type을 이벤트 이력으로만 저장하는 확장 경로 —
    /// Python `custom:<kind>` 대응 (예: custom:host_metric).
    Custom(String),
}

impl EventType {
    pub fn as_str(&self) -> &str {
        match self {
            Self::SessionStarted => "session_started",
            Self::SessionEnded => "session_ended",
            Self::RunStateChanged => "run_state_changed",
            Self::UsageReported => "usage_reported",
            Self::RunStep => "run_step",
            Self::TaskSnapshot => "task_snapshot",
            Self::Custom(kind) => kind.as_str(),
        }
    }
}

// wire 표현은 항상 평문 문자열 — 알려진 type은 snake_case, 그 외는
// "custom:*" 등 원문 그대로 통과시킨다(serde derive로는 newtype variant를
// 문자열로 평탄화할 수 없어 수동 구현).
impl serde::Serialize for EventType {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<'de> serde::Deserialize<'de> for EventType {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = String::deserialize(deserializer)?;
        Ok(match raw.as_str() {
            "session_started" => Self::SessionStarted,
            "session_ended" => Self::SessionEnded,
            "run_state_changed" => Self::RunStateChanged,
            "usage_reported" => Self::UsageReported,
            "run_step" => Self::RunStep,
            "task_snapshot" => Self::TaskSnapshot,
            _ => Self::Custom(raw),
        })
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Usage {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub input_tokens: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_tokens: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cached_tokens: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub estimated_cost: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub currency: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pricing_version: Option<String>,
}

// task_snapshot wire 타입 — specs/014-agent-task-list/contracts/task-snapshot-event.md
// 필드 규격표가 단일 권위. omp 원본의 details/notes는 수집하지 않는다(FR-012
// 최소 수집 — 화이트리스트는 content·status뿐).
//
// 필드 선언 순서는 wire/fingerprint 직렬화 순서와 일치해야 한다:
// serde는 선언 순서대로 직렬화하므로 name→tasks, content→status 고정이
// 계약서 fingerprint 규격의 "키 생성 순서 고정"을 그대로 만족한다.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct TaskItemWire {
    pub content: String,
    pub status: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct TaskPhaseWire {
    pub name: String,
    pub tasks: Vec<TaskItemWire>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct TaskSnapshotWire {
    pub phases: Vec<TaskPhaseWire>,
    /// sha256 hex 64자 — 절단 적용 전 정규 구조의 compact JSON.
    /// 서버는 불투명 키로만 쓰고 재계산하지 않는다(계약서 fingerprint 규격).
    pub fingerprint: String,
    /// 수집기 플래그는 참고값 — 서버가 재계산한 값이 권위다.
    #[serde(default)]
    pub truncated: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent_vocab: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_observed_at: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct EventPayload {
    pub client_name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<RunStatus>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub doing: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub project: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub requested_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub response_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider_family: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub surface: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub usage: Option<Usage>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub evidence: Option<String>,
    // run_step 전용 — 서버는 payload 최상위 필드로 검증한다.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub step_key: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ended_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub duration_ms: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attempt: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result_summary: Option<String>,
    /// custom:* 이벤트의 수치 페이로드 — Python LocalAgentAdapter의
    // metrics 패스스루 대응. 숫자 값만, 최대 32키(수집기 측에서 필터).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub metrics: Option<serde_json::Value>,
    /// task_snapshot 전용 — contracts/task-snapshot-event.md의 flat payload
    /// 규격을 맞추기 위해 flatten으로 payload 최상위에 펼친다.
    #[serde(flatten)]
    pub task_snapshot: Option<TaskSnapshotWire>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EventEnvelope {
    pub id: String,
    #[serde(rename = "type")]
    pub etype: EventType,
    pub occurred_at: String,
    pub session_id: String,
    pub run_id: String,
    pub source_epoch: String,
    pub source_sequence: i64,
    pub project_id: String,
    pub payload: EventPayload,
}

/// Python 수집기와 바이트 단위로 동일한 결정적 이벤트 id.
pub fn event_id(
    prefix: &str,
    session_key: &str,
    etype: &str,
    status: &str,
    seq: i64,
    tag: &str,
) -> String {
    use sha1::{Digest, Sha1};
    let raw = format!("{session_key}|{etype}|{status}|{seq}|{tag}");
    let mut hasher = Sha1::new();
    hasher.update(raw.as_bytes());
    let digest = hex::encode(hasher.finalize());
    format!("{prefix}{}", &digest[..32])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn event_id_matches_python_golden() {
        // Python: prefix+sha1(f"{session}|{etype}|{status}|{seq}|{tag}")[:32]
        assert_eq!(
            event_id(
                "claude-",
                "sess-1",
                "run_state_changed",
                "running",
                7,
                "running|doing"
            ),
            "claude-90464cd0df2520868f967a745815d440"
        );
        assert_eq!(
            event_id("codex-", "s", "usage_reported", "", 3, "in:10"),
            "codex-af5414c370247cae8888b3a63a894363"
        );
        assert_eq!(
            event_id("local-", "abc", "session_started", "", 1, "started"),
            "local-a96aab1a535009ea809bda5e8c800900"
        );
    }

    #[test]
    fn unknown_status_maps_to_unknown() {
        assert_eq!(RunStatus::from_wire("running"), RunStatus::Running);
        assert_eq!(RunStatus::from_wire("blocked"), RunStatus::Unknown);
        assert_eq!(RunStatus::from_wire("__proto__"), RunStatus::Unknown);
    }

    #[test]
    fn event_payload_omits_none_fields() {
        let payload = EventPayload {
            client_name: "claude-code".into(),
            ..Default::default()
        };
        let json = serde_json::to_string(&payload).unwrap();
        assert_eq!(json, r#"{"client_name":"claude-code"}"#);
    }

    #[test]
    fn runstatus_wire_roundtrip_all_variants() {
        for status in [
            RunStatus::Unknown,
            RunStatus::Idle,
            RunStatus::Queued,
            RunStatus::Running,
            RunStatus::WaitingInput,
            RunStatus::WaitingApproval,
            RunStatus::Completed,
            RunStatus::Failed,
            RunStatus::Cancelled,
        ] {
            assert_eq!(RunStatus::from_wire(status.as_str()), status);
        }
    }

    #[test]
    fn runstatus_terminal_set() {
        assert!(RunStatus::Completed.is_terminal());
        assert!(RunStatus::Failed.is_terminal());
        assert!(RunStatus::Cancelled.is_terminal());
        for status in [
            RunStatus::Unknown,
            RunStatus::Idle,
            RunStatus::Queued,
            RunStatus::Running,
            RunStatus::WaitingInput,
            RunStatus::WaitingApproval,
        ] {
            assert!(!status.is_terminal(), "{status:?} must not be terminal");
        }
    }

    #[test]
    fn eventtype_as_str_matches_serde_name() {
        for etype in [
            EventType::SessionStarted,
            EventType::SessionEnded,
            EventType::RunStateChanged,
            EventType::UsageReported,
            EventType::RunStep,
            EventType::TaskSnapshot,
        ] {
            let json = serde_json::to_string(&etype).unwrap();
            assert_eq!(json, format!("\"{}\"", etype.as_str()));
        }
    }

    #[test]
    fn task_snapshot_event_type_roundtrip_golden() {
        // as_str 계약 — contracts/task-snapshot-event.md의 type 문자열.
        assert_eq!(EventType::TaskSnapshot.as_str(), "task_snapshot");
        let json = serde_json::to_string(&EventType::TaskSnapshot).unwrap();
        assert_eq!(json, "\"task_snapshot\"");
        let back: EventType = serde_json::from_str(&json).unwrap();
        assert_eq!(back, EventType::TaskSnapshot);
    }

    #[test]
    fn task_snapshot_wire_serializes_in_contract_key_order() {
        // fingerprint 규격의 키 생성 순서 고정: name→tasks, content→status.
        let snap = TaskSnapshotWire {
            phases: vec![TaskPhaseWire {
                name: "Backend".into(),
                tasks: vec![TaskItemWire {
                    content: "Enforce verified email on OIDC login".into(),
                    status: "completed".into(),
                }],
            }],
            fingerprint: "abc123".into(),
            truncated: false,
            agent_vocab: Some("omp".into()),
            source_observed_at: Some("2026-12-12T05:14:03Z".into()),
        };
        let json = serde_json::to_string(&snap).unwrap();
        assert_eq!(
            json,
            r#"{"phases":[{"name":"Backend","tasks":[{"content":"Enforce verified email on OIDC login","status":"completed"}]}],"fingerprint":"abc123","truncated":false,"agent_vocab":"omp","source_observed_at":"2026-12-12T05:14:03Z"}"#
        );
        let back: TaskSnapshotWire = serde_json::from_str(&json).unwrap();
        assert_eq!(back, snap);
    }

    #[test]
    fn task_snapshot_wire_omits_optional_fields() {
        let snap = TaskSnapshotWire {
            phases: vec![],
            fingerprint: "f".into(),
            truncated: true,
            agent_vocab: None,
            source_observed_at: None,
        };
        let json = serde_json::to_string(&snap).unwrap();
        assert_eq!(json, r#"{"phases":[],"fingerprint":"f","truncated":true}"#);
    }

    #[test]
    fn payload_with_task_snapshot_roundtrips() {
        let payload = EventPayload {
            client_name: "omp".into(),
            task_snapshot: Some(TaskSnapshotWire {
                phases: vec![],
                fingerprint: "9f2c".into(),
                truncated: false,
                agent_vocab: Some("omp".into()),
                source_observed_at: None,
            }),
            ..Default::default()
        };
        let json = serde_json::to_string(&payload).unwrap();
        // contract flat payload — 중첩 task_snapshot 키가 아니라 최상위 필드로 펼쳐진다.
        assert!(json.contains("\"phases\":[]"), "flat phases: {json}");
        assert!(!json.contains("task_snapshot"), "no nested key: {json}");
        let back: EventPayload = serde_json::from_str(&json).unwrap();
        assert_eq!(back, payload);
        // None이면 키 자체가 빠진다 — 다른 이벤트 타입의 payload를 오염시키지 않는다.
        let plain = EventPayload {
            client_name: "omp".into(),
            ..Default::default()
        };
        assert!(!serde_json::to_string(&plain)
            .unwrap()
            .contains("task_snapshot"));
    }

    #[test]
    fn envelope_roundtrips_through_json() {
        let envelope = EventEnvelope {
            id: "claude-abc".into(),
            etype: EventType::RunStateChanged,
            occurred_at: "2026-12-05T00:00:00Z".into(),
            session_id: "sess-1".into(),
            run_id: "run-1".into(),
            source_epoch: "1".into(),
            source_sequence: 42,
            project_id: "proj".into(),
            payload: EventPayload {
                client_name: "claude-code".into(),
                status: Some(RunStatus::Running),
                doing: Some("editing".into()),
                ..Default::default()
            },
        };
        let json = serde_json::to_string(&envelope).unwrap();
        let back: EventEnvelope = serde_json::from_str(&json).unwrap();
        assert_eq!(back.id, envelope.id);
        assert_eq!(back.etype, EventType::RunStateChanged);
        assert_eq!(back.payload.status, Some(RunStatus::Running));
        assert_eq!(back.payload.doing.as_deref(), Some("editing"));
        assert!(json.contains("\"type\":\"run_state_changed\""));
    }

    #[test]
    fn usage_omits_all_empty_fields() {
        let usage = Usage::default();
        assert_eq!(serde_json::to_string(&usage).unwrap(), "{}");
        let full = Usage {
            input_tokens: Some(1),
            output_tokens: Some(2),
            cached_tokens: Some(3),
            estimated_cost: Some("0.01".into()),
            currency: Some("USD".into()),
            pricing_version: Some("v1".into()),
        };
        let json = serde_json::to_string(&full).unwrap();
        assert!(json.contains("\"input_tokens\":1"));
        assert!(json.contains("\"pricing_version\":\"v1\""));
    }
}
