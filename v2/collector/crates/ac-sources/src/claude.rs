//! Claude Code transcript(JSONL) scanner and state diff.

use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

use ac_core::{event_id, EventEnvelope, EventPayload, EventType, RunStatus, Usage};
use ac_state::SourceState;
use chrono::{DateTime, TimeZone, Utc};
use serde_json::Value;

pub const SOURCE_ID: &str = "claude";
pub const PREFIX: &str = "claude-";
pub const CLIENT_NAME: &str = "claude-code";
const ACTIVE_WINDOW: Duration = Duration::from_secs(600);
const TAIL_BYTES: u64 = 512 * 1024;
const HEAD_BYTES: u64 = 128 * 1024;
const DECISION_TOOLS: [&str; 2] = ["AskUserQuestion", "ExitPlanMode"];

#[derive(Debug, Clone, Default, PartialEq)]
pub struct ToolStep {
    pub step_key: String,
    pub name: String,
    pub status: String, // completed | failed
    pub started_at: Option<String>,
    pub ended_at: Option<String>,
    pub duration_ms: Option<i64>,
    pub attempt: i64,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct Snapshot {
    pub session_key: String,
    pub path: PathBuf,
    pub project: String,
    pub title: String,
    pub doing: String,
    pub model: String,
    pub provider: Option<String>,
    pub status: RunStatus,
    pub tokens_in: Option<i64>,
    pub tokens_out: Option<i64>,
    pub requests: Option<i64>,
    pub tool_calls: Option<i64>,
    pub event_at: Option<DateTime<Utc>>,
    pub steps: Vec<ToolStep>,
    /// 에이전트 작업 목록 추출 결과 — specs/014-agent-task-list.
    /// 모든 에이전트 어댑터가 공유하므로 omp 전용 경로를 만들지 않는다
    /// (research R8). 스캔이 채우지 않는 에이전트는 NoData — diff는 미발행.
    pub tasks: crate::tasks::ExtractedTasks,
}

#[derive(Debug, Clone)]
pub struct ClaudeDiff {
    pub events: Vec<EventEnvelope>,
    pub state: SourceState,
}

fn parse_time(value: &Value) -> Option<DateTime<Utc>> {
    value
        .as_str()
        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
        .map(|dt| dt.with_timezone(&Utc))
}

/// content 배열의 비어 있지 않은 text만 순서대로 내보내는 지연 이터레이터.
/// 호출부는 첫/마지막 유효 요소만 필요로 하므로 Vec 수집 없이
/// `next()`/`next_back()`으로 조기 종료한다.
fn texts_of(content: &Value) -> impl DoubleEndedIterator<Item = String> + '_ {
    // Claude Code는 일반 프롬프트의 user content를 배열이 아닌 문자열로 쓴다.
    let plain = content
        .as_str()
        .map(str::trim)
        .filter(|t| !t.is_empty())
        .map(str::to_string);
    content
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|item| {
            item.get("text")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|t| !t.is_empty())
                .map(str::to_string)
        })
        .chain(plain)
}

/// (pattern, replacement) — 적용 순서는 Python _redact_secrets와 동일.
/// 호출마다 컴파일하지 않도록 프로세스당 1회만 만든다.
fn secret_res() -> &'static [(regex::Regex, &'static str)] {
    static RES: std::sync::OnceLock<Vec<(regex::Regex, &'static str)>> = std::sync::OnceLock::new();
    RES.get_or_init(|| {
        [
            // PEM 블록
            (
                r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
                "[REDACTED]",
            ),
            // Authorization/Bearer/Basic 토큰
            (r"(?i)(authorization|bearer|basic)\s+\S+", "$1 [REDACTED]"),
            // JWT (3 base64url 세그먼트)
            (
                r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
                "[REDACTED]",
            ),
            // 토큰 프리픽스
            ("sk-[A-Za-z0-9_-]{20,}", "[REDACTED]"),
            ("ghp_[A-Za-z0-9]{36}", "[REDACTED]"),
            ("glpat-[A-Za-z0-9_-]{20,}", "[REDACTED]"),
            ("AKIA[0-9A-Z]{16}", "[REDACTED]"),
            ("AIza[0-9A-Za-z_-]{35}", "[REDACTED]"),
            // URL userinfo
            (r"://[^/\s]*:[^/\s]*@", "://[REDACTED]@"),
            // 민감 key=value
            (
                r"(?i)(password|passwd|token|api[_-]?key|secret|authorization)\s*[:=]\s*\S+",
                "$1=[REDACTED]",
            ),
        ]
        .iter()
        .map(|(pat, rep)| (regex::Regex::new(pat).expect("valid regex"), *rep))
        .collect()
    })
}

pub fn redact_secrets(text: &str) -> String {
    // Python _redact_secrets 포팅 — 관측 payload 안전 경계.
    let mut out = text.to_string();
    for (re, rep) in secret_res() {
        // 매치가 없으면 Cow::Borrowed — 불필요한 재할당을 피한다.
        if let std::borrow::Cow::Owned(replaced) = re.replace_all(&out, *rep) {
            out = replaced;
        }
    }
    out
}

fn first_line(text: &str, limit: usize) -> Option<String> {
    let line = text.lines().find(|l| !l.trim().is_empty())?.trim();
    Some(redact_secrets(line).chars().take(limit).collect())
}

fn result_text(content: &Value) -> String {
    match content {
        Value::String(s) => s.clone(),
        Value::Array(items) => items
            .iter()
            .filter_map(|item| item.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}

/// JSONL 라인들을 파싱해 세션 스냅샷을 만든다. 순수 함수(IO 없음).
pub fn parse_claude_lines<'a>(
    session_key: &str,
    path: &Path,
    lines: impl Iterator<Item = &'a str>,
    mtime: Option<DateTime<Utc>>,
) -> Snapshot {
    let mut snap = Snapshot {
        session_key: session_key.to_string(),
        path: path.to_path_buf(),
        provider: Some("anthropic".into()),
        ..Default::default()
    };
    let mut pending: HashMap<String, (String, Option<String>, i64)> = HashMap::new();
    let mut results: HashMap<String, (bool, String, Option<String>)> = HashMap::new();
    let mut attempts: HashMap<String, i64> = HashMap::new();
    let (mut tin, mut tout, mut requests, mut tool_calls) = (0i64, 0i64, 0i64, 0i64);
    // 작업 목록(TodoWrite) 추출은 이 전방향 단일 패스에 편승한다 — 재읽기·재파싱
    // 금지(plan.md 수집기 구현 제약 1). 수용된 한계: 스캔은 tail 512KB만 읽으므로
    // 최신 TodoWrite가 창 밖에 있으면 그 스캔에서는 미수집이다(research R9 —
    // 허위 표시가 아니라 not_available로 떨어져 정직성 유지).
    let mut task_scan = crate::tasks::transcript::TranscriptTaskScan::new();

    for line in lines {
        let Ok(entry) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if entry
            .get("isSidechain")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            continue;
        }
        task_scan.observe(&entry);
        if let Some(cwd) = entry.get("cwd").and_then(Value::as_str) {
            if let Some(name) = Path::new(cwd).file_name().and_then(|n| n.to_str()) {
                snap.project = name.to_string();
            }
        }
        let etype = entry
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let message = entry.get("message").cloned().unwrap_or(Value::Null);
        let content = message.get("content").cloned().unwrap_or(Value::Null);
        match etype {
            "assistant" => {
                requests += 1;
                if let Some(model) = message.get("model").and_then(Value::as_str) {
                    if !model.is_empty() {
                        snap.model = model.to_string();
                    }
                }
                if let Some(usage) = message.get("usage") {
                    tin += usage
                        .get("input_tokens")
                        .and_then(Value::as_i64)
                        .unwrap_or(0);
                    tout += usage
                        .get("output_tokens")
                        .and_then(Value::as_i64)
                        .unwrap_or(0);
                }
                if let Some(items) = content.as_array() {
                    for item in items {
                        if item.get("type").and_then(Value::as_str) != Some("tool_use") {
                            continue;
                        }
                        let name = item
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("tool")
                            .to_string();
                        let attempt = attempts.entry(name.clone()).or_insert(0);
                        let id = item
                            .get("id")
                            .and_then(Value::as_str)
                            .map(str::to_string)
                            .unwrap_or_else(|| format!("{name}:{}", *attempt));
                        pending.insert(
                            id,
                            (
                                name,
                                parse_time(&entry.get("timestamp").cloned().unwrap_or(Value::Null))
                                    .map(|t| t.to_rfc3339()),
                                *attempt,
                            ),
                        );
                        *attempt += 1;
                        tool_calls += 1;
                    }
                }
                if let Some(text) = texts_of(&content).next_back() {
                    snap.doing = crate::localdb::clip(&text, 80);
                }
            }
            "user" => {
                // Python _claude_title: isMeta 항목과 `<`로 시작하는 메타 프롬프트는 제목이 아니다.
                let is_meta = entry
                    .get("isMeta")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if snap.title.is_empty() && !is_meta {
                    if let Some(text) = texts_of(&content).next() {
                        let text = text.trim();
                        if !text.is_empty()
                            && !text.starts_with('<')
                            && !text.starts_with("[Request interrupted")
                        {
                            snap.title = crate::localdb::clip(text, 60);
                        }
                    }
                }
                if let Some(items) = content.as_array() {
                    for item in items {
                        if item.get("type").and_then(Value::as_str) != Some("tool_result") {
                            continue;
                        }
                        let Some(id) = item.get("tool_use_id").and_then(Value::as_str) else {
                            continue;
                        };
                        let is_error = item
                            .get("is_error")
                            .and_then(Value::as_bool)
                            .unwrap_or(false);
                        let text = result_text(item.get("content").unwrap_or(&Value::Null));
                        results.insert(
                            id.to_string(),
                            (
                                is_error,
                                text,
                                parse_time(&entry.get("timestamp").cloned().unwrap_or(Value::Null))
                                    .map(|t| t.to_rfc3339()),
                            ),
                        );
                    }
                }
            }
            _ => {}
        }
    }

    snap.tokens_in = (tin > 0).then_some(tin);
    snap.tokens_out = (tout > 0).then_some(tout);
    snap.requests = (requests > 0).then_some(requests);
    snap.tool_calls = (tool_calls > 0).then_some(tool_calls);
    snap.event_at = mtime;
    snap.tasks = task_scan.extract();

    let has_decision = pending.iter().any(|(id, (name, _, _))| {
        DECISION_TOOLS.contains(&name.as_str()) && !results.contains_key(id)
    });

    let mut steps = Vec::new();
    for (id, (name, started, attempt)) in pending {
        let Some((is_error, text, ended)) = results.get(&id) else {
            continue;
        };
        let duration_ms = started
            .as_deref()
            .and_then(|a| DateTime::parse_from_rfc3339(a).ok())
            .zip(
                ended
                    .as_deref()
                    .and_then(|b| DateTime::parse_from_rfc3339(b).ok()),
            )
            .map(|(a, b)| (b - a).num_milliseconds())
            .filter(|ms| *ms >= 0);
        steps.push(ToolStep {
            step_key: id,
            name,
            status: if *is_error {
                "failed".into()
            } else {
                "completed".into()
            },
            started_at: started,
            ended_at: ended.clone(),
            duration_ms,
            attempt,
            error: is_error.then(|| first_line(text, 300)).flatten(),
        });
    }
    snap.steps = steps;

    snap.status = if has_decision {
        RunStatus::WaitingInput
    } else if mtime
        .map(|t| (Utc::now() - t).num_seconds() <= 120)
        .unwrap_or(false)
    {
        RunStatus::Running
    } else {
        RunStatus::Idle
    };
    snap
}

/// 사용자가 바꾼 세션 제목 — 없으면 빈 문자열(Python `_claude_custom_title` 대응).
///
/// 우선순위: `<세션id>/custom-title.json`의 `customTitle` → transcript의 마지막
/// `type=custom-title` 줄. 이름을 여러 번 바꿀 수 있어 마지막 값이 이긴다.
/// 큰 파일도 놓치지 않도록 해당 문자열이 든 줄만 파싱하며 파일 끝까지 훑는다.
fn claude_custom_title(path: &Path) -> String {
    use std::io::{BufRead, BufReader};
    fn title_text(value: Option<&Value>) -> String {
        match value.and_then(Value::as_str) {
            Some(s) if !s.trim().is_empty() => crate::localdb::clip(s.trim(), 60),
            _ => String::new(),
        }
    }
    let companion = path.with_extension("").join("custom-title.json");
    if let Ok(text) = fs::read_to_string(&companion) {
        if let Ok(data) = serde_json::from_str::<Value>(&text) {
            let title = title_text(data.get("customTitle"));
            if !title.is_empty() {
                return title;
            }
        }
    }
    let Ok(file) = fs::File::open(path) else {
        return String::new();
    };
    const NEEDLE: &[u8] = b"\"custom-title\"";
    let mut title = String::new();
    for raw in BufReader::new(file).split(b'\n') {
        let Ok(raw) = raw else {
            return title;
        };
        if !raw.windows(NEEDLE.len()).any(|w| w == NEEDLE) {
            continue;
        }
        let Ok(entry) = serde_json::from_slice::<Value>(&raw) else {
            continue;
        };
        if entry.get("type").and_then(Value::as_str) == Some("custom-title") {
            let next = title_text(entry.get("customTitle"));
            if !next.is_empty() {
                title = next;
            }
        }
    }
    title
}

fn head_title(path: &Path) -> String {
    use std::io::Read;
    let mut bytes = Vec::new();
    let read = fs::File::open(path).and_then(|f| f.take(HEAD_BYTES).read_to_end(&mut bytes));
    if read.is_err() {
        return String::new();
    }
    let text = String::from_utf8_lossy(&bytes);
    // 머리 구간 끝줄은 잘렸을 수 있으나 파싱 실패 줄은 무시된다.
    parse_claude_lines("", path, text.lines(), None).title
}

pub fn scan_claude_dir(root: &Path) -> std::io::Result<Vec<Snapshot>> {
    let now = SystemTime::now();
    let mut out = Vec::new();
    // 루트 부재(NotFound)만 미설치 — 권한/IO 오류는 전파해 세션을
    // 잘못 종료 처리하지 않는다.
    let projects = match fs::read_dir(root) {
        Ok(dir) => dir,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(out),
        Err(err) => return Err(err),
    };
    for project in projects.flatten() {
        let Ok(files) = fs::read_dir(project.path()) else {
            continue;
        };
        for file in files.flatten() {
            let path = file.path();
            if path.extension().and_then(|e| e.to_str()) != Some("jsonl")
                || path.file_name().and_then(|n| n.to_str()) == Some("memory.jsonl")
            {
                continue;
            }
            let Ok(meta) = file.metadata() else { continue };
            let Ok(modified) = meta.modified() else {
                continue;
            };
            if now.duration_since(modified).unwrap_or_default() > ACTIVE_WINDOW {
                continue;
            }
            let mtime = modified
                .duration_since(SystemTime::UNIX_EPOCH)
                .ok()
                .and_then(|d| {
                    Utc.timestamp_opt(d.as_secs() as i64, d.subsec_nanos())
                        .single()
                });
            let Ok(text) = crate::localdb::read_tail(&path, TAIL_BYTES) else {
                continue;
            };
            let key = path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("session")
                .to_string();
            let mut snap = parse_claude_lines(&key, &path, text.lines(), mtime);
            // 사용자가 직접 바꾼 제목이 있으면 첫 프롬프트보다 우선한다(Python과 같은 우선순위).
            let custom = claude_custom_title(&path);
            if !custom.is_empty() {
                snap.title = custom;
            }
            // 꼬리 구간에서 잘려 나간 첫 프롬프트 — 긴 세션은 머리 구간에서 제목을 찾는다.
            if snap.title.is_empty() && meta.len() > TAIL_BYTES {
                snap.title = head_title(&path);
            }
            out.push(snap);
        }
    }
    Ok(out)
}

fn signature(snap: &Snapshot) -> String {
    // Python _signature(status|doing|title|project|model) 대응 —
    // title-only 변경도 run_state_changed로 emit되어야 한다.
    format!(
        "{}|{}|{}|{}|{}",
        snap.status.as_str(),
        snap.doing,
        snap.title,
        snap.project,
        snap.model
    )
}

#[allow(clippy::too_many_arguments)]
fn push(
    state: &mut SourceState,
    events: &mut Vec<EventEnvelope>,
    prefix: &str,
    epoch: &str,
    _client_name: &str,
    snap: &Snapshot,
    etype: EventType,
    status: &str,
    seq: i64,
    tag: &str,
    payload: EventPayload,
) {
    let id = event_id(prefix, &snap.session_key, etype.as_str(), status, seq, tag);
    if state.seen(&id) {
        return;
    }
    state.remember(id.clone());
    events.push(EventEnvelope {
        id,
        etype,
        occurred_at: snap
            .event_at
            .unwrap_or_else(Utc::now)
            .to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
        session_id: snap.session_key.clone(),
        run_id: snap.session_key.clone(),
        source_epoch: epoch.to_string(),
        source_sequence: seq,
        project_id: String::new(),
        payload,
    });
}

/// 이전 상태 + 스냅샷 → 새 이벤트와 갱신된 상태. 전송 성공 전에는 저장하지 않는다.
pub fn diff_claude(prev: SourceState, snaps: &[Snapshot], prefix: &str, epoch: &str) -> ClaudeDiff {
    diff_snapshots(prev, snaps, prefix, epoch, CLIENT_NAME)
}

pub fn diff_snapshots(
    prev: SourceState,
    snaps: &[Snapshot],
    prefix: &str,
    epoch: &str,
    client_name: &str,
) -> ClaudeDiff {
    let mut state = prev;
    state.epoch = epoch.to_string();
    let mut events = Vec::new();
    let current: BTreeMap<&str, &Snapshot> =
        snaps.iter().map(|s| (s.session_key.as_str(), s)).collect();

    for snap in snaps {
        let key = snap.session_key.as_str();
        let mut track = state.sessions.get(key).cloned().unwrap_or_default();
        let reappeared = track.ended;
        if reappeared {
            track.seq += 1;
            track.signature.clear();
            track.ended = false;
        }
        let is_new = track.seq == 0 && track.signature.is_empty();
        let sig = signature(snap);

        if is_new || reappeared {
            track.seq += 1;
            push(
                &mut state,
                &mut events,
                prefix,
                epoch,
                client_name,
                snap,
                EventType::SessionStarted,
                "",
                track.seq,
                &sig,
                EventPayload {
                    client_name: client_name.to_string(),
                    ..Default::default()
                },
            );
        }
        if is_new || reappeared || track.signature != sig {
            track.seq += 1;
            push(
                &mut state,
                &mut events,
                prefix,
                epoch,
                client_name,
                snap,
                EventType::RunStateChanged,
                snap.status.as_str(),
                track.seq,
                &sig,
                EventPayload {
                    client_name: client_name.to_string(),
                    status: Some(snap.status),
                    doing: (!snap.doing.is_empty()).then(|| snap.doing.clone()),
                    title: (!snap.title.is_empty()).then(|| snap.title.clone()),
                    project: (!snap.project.is_empty()).then(|| snap.project.clone()),
                    model_label: (!snap.model.is_empty()).then(|| snap.model.clone()),
                    requested_model: (!snap.model.is_empty()).then(|| snap.model.clone()),
                    response_model: (!snap.model.is_empty()).then(|| snap.model.clone()),
                    provider_family: snap.provider.clone(),
                    surface: Some(client_name.to_string()),
                    ..Default::default()
                },
            );
            track.signature = sig;
            track.status = snap.status.as_str().to_string();
            track.title = snap.title.clone();
            track.project = snap.project.clone();
            track.model = snap.model.clone();
        }

        let delta = |new: Option<i64>, old: Option<i64>| new.unwrap_or(0) - old.unwrap_or(0);
        let din = delta(snap.tokens_in, track.tokens_in);
        let dout = delta(snap.tokens_out, track.tokens_out);
        let dreq = delta(snap.requests, track.requests);
        let dtools = delta(snap.tool_calls, track.tool_calls);
        if din > 0 || dout > 0 || dreq > 0 || dtools > 0 {
            track.seq += 1;
            let mut usage_map = serde_json::Map::new();
            if din > 0 {
                usage_map.insert("input_tokens".into(), serde_json::json!(din));
            }
            if dout > 0 {
                usage_map.insert("output_tokens".into(), serde_json::json!(dout));
            }
            if dreq > 0 {
                usage_map.insert("requests".into(), serde_json::json!(dreq));
            }
            if dtools > 0 {
                usage_map.insert("tool_calls".into(), serde_json::json!(dtools));
            }
            let tag = format!(
                "u:{}",
                serde_json::to_string(&serde_json::Value::Object(usage_map)).unwrap_or_default()
            );
            push(
                &mut state,
                &mut events,
                prefix,
                epoch,
                client_name,
                snap,
                EventType::UsageReported,
                "",
                track.seq,
                &tag,
                EventPayload {
                    client_name: client_name.to_string(),
                    usage: Some(Usage {
                        input_tokens: (din > 0).then_some(din),
                        output_tokens: (dout > 0).then_some(dout),
                        cached_tokens: None,
                        estimated_cost: None,
                        currency: None,
                        pricing_version: None,
                    }),
                    ..Default::default()
                },
            );
        }
        track.tokens_in = snap.tokens_in;
        track.tokens_out = snap.tokens_out;
        track.requests = snap.requests;
        track.tool_calls = snap.tool_calls;

        // task_snapshot 발행 — specs/014-agent-task-list/contracts/task-snapshot-event.md.
        // fingerprint가 직전 스캔과 다를 때만 발행(변경 시에만). NoData는
        // "없음을 주장하지 않음"이라 미발행, 빈 phases는 "비워짐"이라 발행.
        if let crate::tasks::ExtractedTasks::Snapshot {
            phases,
            fingerprint,
            occurred_at: _,
        } = &snap.tasks
        {
            if track.task_fingerprint.as_deref() != Some(fingerprint.as_str()) {
                track.seq += 1;
                // wire 변환 시 절단 절차 적용 — fingerprint는 절단 전 값을
                // 그대로 싣는다(계약서 fingerprint 규격: dedupe은 실제 상태
                // 변화를 따라야 하고 절단 흔들림은 상태 변화가 아니다).
                let (wire_phases, truncated) = crate::tasks::truncate_phases(phases);
                let now = Utc::now();
                let wire = ac_core::TaskSnapshotWire {
                    phases: wire_phases,
                    fingerprint: fingerprint.clone(),
                    truncated,
                    agent_vocab: Some(client_name.to_string()),
                    source_observed_at: Some(
                        now.to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                    ),
                };
                // 정체성 규칙: status=""+tag="task", seq는 공용 카운터 공유.
                let id = event_id(
                    prefix,
                    &snap.session_key,
                    EventType::TaskSnapshot.as_str(),
                    "",
                    track.seq,
                    "task",
                );
                if !state.seen(&id) {
                    state.remember(id.clone());
                    events.push(EventEnvelope {
                        id,
                        etype: EventType::TaskSnapshot,
                        // occurred_at은 스캔 시각 — undo/분기 전환 시 정본 엔트리
                        // 시각은 과거로 돌아가 서버 upsert(신선도 비교)가 최신 상태를
                        // 영구 거부하는 결함이 있었다(F1). 스캔 시각은 발행마다 단조
                        // 증가하므로 순서 보장이 성립한다. 정본 시각은 서버가 무시하는
                        // source_observed_at 계약과도 일치.
                        occurred_at: now.to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                        session_id: snap.session_key.clone(),
                        run_id: snap.session_key.clone(),
                        source_epoch: epoch.to_string(),
                        source_sequence: track.seq,
                        project_id: String::new(),
                        payload: EventPayload {
                            client_name: client_name.to_string(),
                            task_snapshot: Some(wire),
                            ..Default::default()
                        },
                    });
                }
                track.task_fingerprint = Some(fingerprint.clone());
            }
        }

        for step in &snap.steps {
            // step_key는 SourceState 전체에서 공유 — 세션을 포함해야
            // 다른 세션의 동일 tool_use id와 충돌하지 않는다.
            let step_key = format!("{}:{}:{}", snap.session_key, step.step_key, step.status);
            if state.seen_step(&step_key) {
                continue;
            }
            track.seq += 1;
            let _tag = format!("{}:{}", step.step_key, step.status);
            let payload = EventPayload {
                client_name: client_name.to_string(),
                status: Some(if step.status == "failed" {
                    RunStatus::Failed
                } else {
                    RunStatus::Completed
                }),
                step_key: Some(step.step_key.clone()),
                name: Some(step.name.clone()),
                kind: Some("tool".into()),
                started_at: step.started_at.clone(),
                ended_at: step.ended_at.clone(),
                duration_ms: step.duration_ms,
                attempt: Some(step.attempt),
                error: step.error.clone(),
                ..Default::default()
            };
            // 상태 전이(completed→failed 등)가 새 이벤트로 emit되도록 status 포함.
            let id = format!(
                "step:{}:{}:{}",
                snap.session_key, step.step_key, step.status
            );
            if !state.seen(&id) {
                state.remember(id.clone());
                state.remember_step(step_key.clone());
                events.push(EventEnvelope {
                    id,
                    etype: EventType::RunStep,
                    occurred_at: snap
                        .event_at
                        .unwrap_or_else(Utc::now)
                        .to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                    session_id: snap.session_key.clone(),
                    run_id: snap.session_key.clone(),
                    source_epoch: epoch.to_string(),
                    source_sequence: track.seq,
                    project_id: String::new(),
                    payload,
                });
            }
        }
        track.last_emit_at = Some(Utc::now());
        state.sessions.insert(key.to_string(), track);
    }

    let ended: Vec<String> = state
        .sessions
        .iter()
        .filter(|(key, track)| !track.ended && !current.contains_key(key.as_str()))
        .map(|(key, _)| key.clone())
        .collect();
    for key in ended {
        let seq = state.sessions.get(&key).map(|t| t.seq + 1).unwrap_or(1);
        let id = event_id(
            prefix,
            &key,
            EventType::SessionEnded.as_str(),
            "",
            seq,
            "ended",
        );
        if !state.seen(&id) {
            state.remember(id.clone());
            events.push(EventEnvelope {
                id,
                etype: EventType::SessionEnded,
                occurred_at: Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                session_id: key.clone(),
                run_id: key.clone(),
                source_epoch: epoch.to_string(),
                source_sequence: seq,
                project_id: String::new(),
                payload: EventPayload {
                    client_name: client_name.to_string(),
                    ..Default::default()
                },
            });
        }
        if let Some(track) = state.sessions.get_mut(&key) {
            track.seq = seq;
            track.ended = true;
        }
    }

    ClaudeDiff { events, state }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(items: &[&str]) -> Snapshot {
        parse_claude_lines(
            "sess-1",
            Path::new("/tmp/s.jsonl"),
            items.iter().copied(),
            None,
        )
    }

    #[test]
    fn parses_model_tokens_and_doing() {
        let snap = parse(&[
            r#"{"type":"assistant","timestamp":"2026-12-05T09:00:00Z","message":{"model":"claude-sonnet-4","content":[{"type":"text","text":"working on it"}],"usage":{"input_tokens":10,"output_tokens":5}}}"#,
        ]);
        assert_eq!(snap.model, "claude-sonnet-4");
        assert_eq!(snap.tokens_in, Some(10));
        assert_eq!(snap.tokens_out, Some(5));
        assert_eq!(snap.doing, "working on it");
        assert_eq!(snap.requests, Some(1));
    }

    #[test]
    fn title_from_plain_string_user_content() {
        let snap = parse(&[
            r#"{"type":"user","message":{"role":"user","content":"  fix the login bug  "}}"#,
        ]);
        assert_eq!(snap.title, "fix the login bug");
    }

    #[test]
    fn custom_title_prefers_last_rename_in_transcript() {
        let dir = std::env::temp_dir().join(format!("ac-claude-title-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("s1.jsonl");
        std::fs::write(
            &path,
            "{\"type\":\"user\",\"message\":{\"content\":\"first prompt\"}}\n\
             {\"type\":\"custom-title\",\"customTitle\":\"old name\"}\n\
             {\"type\":\"custom-title\",\"customTitle\":\"  new   name \"}\n",
        )
        .unwrap();
        assert_eq!(claude_custom_title(&path), "new name");
        let no_custom = dir.join("s2.jsonl");
        std::fs::write(
            &no_custom,
            "{\"type\":\"user\",\"message\":{\"content\":\"hi\"}}\n",
        )
        .unwrap();
        assert_eq!(claude_custom_title(&no_custom), "");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn title_skips_meta_entries() {
        let snap = parse_claude_lines(
            "",
            Path::new("x.jsonl"),
            [
                r#"{"type":"user","isMeta":true,"message":{"content":"caveat text"}}"#,
                r#"{"type":"user","message":{"content":"real prompt"}}"#,
            ]
            .into_iter(),
            None,
        );
        assert_eq!(snap.title, "real prompt");
    }

    #[test]
    fn title_skips_interrupt_marker_and_markup() {
        let snap = parse(&[
            r#"{"type":"user","message":{"content":"[Request interrupted by user]"}}"#,
            r#"{"type":"user","message":{"content":"<command-name>/clear</command-name>"}}"#,
            r#"{"type":"user","message":{"content":"real prompt"}}"#,
        ]);
        assert_eq!(snap.title, "real prompt");
    }

    #[test]
    fn title_survives_transcript_longer_than_tail() {
        let dir = tempfile::tempdir().unwrap();
        let proj = dir.path().join("proj");
        std::fs::create_dir_all(&proj).unwrap();
        let mut body =
            String::from("{\"type\":\"user\",\"message\":{\"content\":\"first prompt title\"}}\n");
        let filler = "{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"x\"}]}}\n";
        while (body.len() as u64) < TAIL_BYTES * 2 {
            body.push_str(filler);
        }
        std::fs::write(proj.join("sess-long.jsonl"), body).unwrap();
        let snaps = scan_claude_dir(dir.path()).unwrap();
        assert_eq!(snaps[0].title, "first prompt title");
    }

    #[test]
    fn pairs_tool_use_and_result_into_step() {
        let snap = parse(&[
            r#"{"type":"assistant","timestamp":"2026-12-05T09:00:00Z","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{}}]}}"#,
            r#"{"type":"user","timestamp":"2026-12-05T09:00:02Z","message":{"content":[{"type":"tool_result","tool_use_id":"t1","content":"ok","is_error":false}]}}"#,
        ]);
        assert_eq!(snap.steps.len(), 1);
        assert_eq!(snap.steps[0].status, "completed");
        assert_eq!(snap.steps[0].duration_ms, Some(2000));
    }

    /// T026 연결 검증 — TodoWrite tool_use가 Snapshot.tasks를 채운다.
    #[test]
    fn todowrite_populates_snapshot_tasks() {
        let snap = parse(&[
            r#"{"type":"assistant","timestamp":"2026-12-05T09:00:00Z","message":{"content":[{"type":"tool_use","id":"t1","name":"TodoWrite","input":{"todos":[{"content":"scan parser","status":"completed","activeForm":"Scanning"},{"content":"write tests","status":"in_progress","activeForm":"Writing"}]}}]}}"#,
        ]);
        match &snap.tasks {
            crate::tasks::ExtractedTasks::Snapshot { phases, .. } => {
                assert_eq!(phases.len(), 1, "claude에는 phase가 없어 단일 기본 phase");
                assert_eq!(phases[0].tasks.len(), 2);
                assert_eq!(phases[0].tasks[0].content, "scan parser");
                assert_eq!(phases[0].tasks[0].status, "completed");
                assert_eq!(phases[0].tasks[1].status, "in_progress");
            }
            crate::tasks::ExtractedTasks::NoData => panic!("expected task snapshot"),
        }
    }

    /// TodoWrite 미사용 세션은 NoData — 미발행 계약(없음을 주장하지 않음).
    #[test]
    fn no_todowrite_leaves_tasks_nodata() {
        let snap = parse(&[
            r#"{"type":"assistant","timestamp":"2026-12-05T09:00:00Z","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{}}]}}"#,
        ]);
        assert_eq!(snap.tasks, crate::tasks::ExtractedTasks::NoData);
    }

    /// 사이드체인(서브에이전트)의 TodoWrite는 메인 목록이 아니다 — 본문 루프의
    /// sidechain 스킵과 동일한 의미론을 따른다.
    #[test]
    fn sidechain_todowrite_is_not_observed() {
        let snap = parse(&[
            r#"{"type":"assistant","isSidechain":true,"timestamp":"2026-12-05T09:00:00Z","message":{"content":[{"type":"tool_use","id":"t1","name":"TodoWrite","input":{"todos":[{"content":"sub","status":"pending"}]}}]}}"#,
        ]);
        assert_eq!(snap.tasks, crate::tasks::ExtractedTasks::NoData);
    }

    #[test]
    fn pending_decision_tool_marks_waiting_input() {
        let snap = parse(&[
            r#"{"type":"assistant","message":{"content":[{"type":"tool_use","id":"q1","name":"AskUserQuestion","input":{}}]}}"#,
        ]);
        assert_eq!(snap.status, RunStatus::WaitingInput);
    }

    #[test]
    fn diff_emits_started_then_no_duplicates() {
        let snap = parse(&[
            r#"{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}],"usage":{"input_tokens":3}}}"#,
        ]);
        let first = diff_claude(
            SourceState::new("claude", "e"),
            std::slice::from_ref(&snap),
            "claude-",
            "e",
        );
        // started + state + 첫 usage 델타
        assert_eq!(first.events.len(), 3);
        assert!(first.events[0].id.starts_with("claude-"));
        assert!(first
            .events
            .iter()
            .any(|e| e.etype == EventType::UsageReported));
        let second = diff_claude(first.state, &[snap], "claude-", "e");
        assert!(second.events.is_empty());
    }

    #[test]
    fn reappearing_session_emits_new_started_event() {
        let snap = parse(&[r#"{"type":"assistant","message":{"content":[]}}"#]);
        let first = diff_claude(
            SourceState::new("claude", "e"),
            std::slice::from_ref(&snap),
            "claude-",
            "e",
        );
        let ended = diff_claude(first.state, &[], "claude-", "e");
        assert!(ended
            .events
            .iter()
            .any(|e| e.etype == EventType::SessionEnded));
        let again = diff_claude(ended.state, std::slice::from_ref(&snap), "claude-", "e");
        assert!(again
            .events
            .iter()
            .any(|e| e.etype == EventType::SessionStarted));
    }

    // ── task_snapshot diff 발행 (T016) ──

    use crate::tasks::ExtractedTasks;
    use ac_core::TaskPhaseWire;

    fn task_snap_session(phases: Vec<(&str, Vec<(&str, &str)>)>) -> Snapshot {
        let wire: Vec<TaskPhaseWire> = phases
            .into_iter()
            .map(|(name, tasks)| TaskPhaseWire {
                name: name.into(),
                tasks: tasks
                    .into_iter()
                    .map(|(content, status)| ac_core::TaskItemWire {
                        content: content.into(),
                        status: status.into(),
                    })
                    .collect(),
            })
            .collect();
        Snapshot {
            session_key: "sess-1".into(),
            path: Path::new("/tmp/s.jsonl").to_path_buf(),
            tasks: ExtractedTasks::snapshot(wire, None),
            ..Default::default()
        }
    }

    fn task_events(diff: &ClaudeDiff) -> Vec<&EventEnvelope> {
        diff.events
            .iter()
            .filter(|e| e.etype == EventType::TaskSnapshot)
            .collect()
    }

    #[test]
    fn diff_publishes_task_snapshot_when_fingerprint_new() {
        let snap = task_snap_session(vec![("P", vec![("alpha", "in_progress")])]);
        let diff = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let events = task_events(&diff);
        assert_eq!(events.len(), 1);
        let payload = events[0]
            .payload
            .task_snapshot
            .as_ref()
            .expect("task_snapshot payload");
        assert_eq!(payload.fingerprint.len(), 64);
        assert_eq!(payload.phases.len(), 1);
        assert_eq!(payload.phases[0].name, "P");
        assert_eq!(payload.phases[0].tasks[0].content, "alpha");
        assert!(!payload.truncated);
        assert_eq!(payload.agent_vocab.as_deref(), Some("omp"));
        assert!(payload.source_observed_at.is_some());
        // 정체성 규칙: seq는 세션 공용 카운터 공유 — started/state보다 크다.
        let max_other_seq = diff
            .events
            .iter()
            .filter(|e| e.etype != EventType::TaskSnapshot)
            .map(|e| e.source_sequence)
            .max()
            .unwrap_or(0);
        assert!(events[0].source_sequence > max_other_seq);
        // track 갱신 — 같은 지문 재스캔 시 미발행의 근거.
        assert!(diff.state.sessions["sess-1"].task_fingerprint.is_some());
    }

    #[test]
    fn diff_does_not_republish_same_fingerprint() {
        let snap = task_snap_session(vec![("P", vec![("alpha", "in_progress")])]);
        let first = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let second = diff_snapshots(first.state, std::slice::from_ref(&snap), "omp-", "e", "omp");
        assert!(task_events(&second).is_empty());
    }

    #[test]
    fn diff_republishes_when_fingerprint_changes() {
        let snap = task_snap_session(vec![("P", vec![("alpha", "in_progress")])]);
        let first = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let updated = task_snap_session(vec![("P", vec![("alpha", "completed")])]);
        let second = diff_snapshots(
            first.state,
            std::slice::from_ref(&updated),
            "omp-",
            "e",
            "omp",
        );
        let events = task_events(&second);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].payload.task_snapshot.as_ref().unwrap().phases[0].tasks[0].status,
            "completed"
        );
    }

    #[test]
    fn diff_publishes_empty_phases_meaning_list_emptied() {
        // 빈 phases는 "목록 비워짐"이라는 수집된 사실 — 발행해야 한다.
        let snap = task_snap_session(vec![]);
        let diff = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let events = task_events(&diff);
        assert_eq!(events.len(), 1);
        assert!(events[0]
            .payload
            .task_snapshot
            .as_ref()
            .unwrap()
            .phases
            .is_empty());
    }

    #[test]
    fn diff_publishes_nothing_for_nodata() {
        let snap = parse(&[r#"{"type":"assistant","message":{"content":[]}}"#]);
        assert_eq!(snap.tasks, ExtractedTasks::NoData);
        let diff = diff_snapshots(
            SourceState::new("claude", "e"),
            std::slice::from_ref(&snap),
            "claude-",
            "e",
            "claude-code",
        );
        assert!(task_events(&diff).is_empty());
        assert!(diff.state.sessions["sess-1"].task_fingerprint.is_none());
    }

    #[test]
    fn task_event_occurred_at_ignores_canonical_entry_time_uses_scan_time() {
        let wire = vec![TaskPhaseWire {
            name: "P".into(),
            tasks: vec![],
        }];
        let canonical = DateTime::parse_from_rfc3339("2026-12-12T01:00:05.000Z")
            .unwrap()
            .with_timezone(&Utc);
        let snap = Snapshot {
            session_key: "sess-1".into(),
            path: Path::new("/tmp/s.jsonl").to_path_buf(),
            tasks: ExtractedTasks::snapshot(wire, Some(canonical)),
            ..Default::default()
        };
        let diff = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let events = task_events(&diff);
        assert_eq!(events.len(), 1);
        // 정본 엔트리 시각(2026-12-12T01:00:05Z)이 아니라 스캔 시각이어야 한다 —
        // undo 시 과거 시각이 서버 upsert를 영구 정체시키는 회귀 방지.
        assert_ne!(events[0].occurred_at, "2026-12-12T01:00:05.000Z");
        assert!(events[0].occurred_at.ends_with('Z'));
    }

    #[test]
    fn task_event_wire_is_truncated_but_fingerprint_is_pre_truncation() {
        // 600자 content — wire는 500자로 절단+truncated 플래그, fingerprint는
        // 절단 전 정규 구조 기준이어야 한다(계약서 fingerprint 규격).
        let long_content = "c".repeat(600);
        let wire = vec![TaskPhaseWire {
            name: "P".into(),
            tasks: vec![ac_core::TaskItemWire {
                content: long_content.clone(),
                status: "pending".into(),
            }],
        }];
        let pre_truncation_fp = crate::tasks::fingerprint_phases(&wire);
        let snap = Snapshot {
            session_key: "sess-1".into(),
            path: Path::new("/tmp/s.jsonl").to_path_buf(),
            tasks: ExtractedTasks::snapshot(wire, None),
            ..Default::default()
        };
        let diff = diff_snapshots(
            SourceState::new("omp", "e"),
            std::slice::from_ref(&snap),
            "omp-",
            "e",
            "omp",
        );
        let events = task_events(&diff);
        assert_eq!(events.len(), 1);
        let payload = events[0].payload.task_snapshot.as_ref().unwrap();
        assert!(payload.truncated);
        assert_eq!(payload.phases[0].tasks[0].content.chars().count(), 500);
        assert_eq!(payload.fingerprint, pre_truncation_fp);
    }

    #[test]
    fn diff_emits_usage_delta_and_ended() {
        let mut snap =
            parse(&[r#"{"type":"assistant","message":{"content":[],"usage":{"input_tokens":3}}}"#]);
        let first = diff_claude(
            SourceState::new("claude", "e"),
            std::slice::from_ref(&snap),
            "claude-",
            "e",
        );
        snap.tokens_in = Some(9);
        let second = diff_claude(first.state, std::slice::from_ref(&snap), "claude-", "e");
        assert!(second
            .events
            .iter()
            .any(|e| e.etype == EventType::UsageReported));
        let third = diff_claude(second.state, &[], "claude-", "e");
        assert!(third
            .events
            .iter()
            .any(|e| e.etype == EventType::SessionEnded));
    }
}
