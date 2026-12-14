//! 대화 턴 수집 tick — `ac-conversations` 스캔 결과를 서버 `POST /api/v1/conversations/turns`에 연결한다.
//!
//! env는 프로세스 수명 동안 고정으로 1회 판독한다(Python `conversation_sync` 패리티).
//! 로그에는 도구 이름과 건수만 남기고 대화 본문·원본 경로는 남기지 않는다.

use std::collections::{BTreeMap, BTreeSet};

use ac_conversations::{ConversationCollector, PendingBatch, TurnOutcome};
use serde_json::Value;

use super::*;

pub(crate) const CONV_UPLOAD_ENV: &str = "AGENTCENTER_CONV_UPLOAD";
pub(crate) const CONV_SECONDS_ENV: &str = "AGENTCENTER_CONV_SECONDS";
pub(crate) const CONV_SETTLE_ENV: &str = "AGENTCENTER_CONV_SETTLE_SECONDS";
pub(crate) const CONV_EXCLUDE_TOOLS_ENV: &str = "AGENTCENTER_CONV_EXCLUDE_TOOLS";
pub(crate) const CONV_EXCLUDE_PATHS_ENV: &str = "AGENTCENTER_CONV_EXCLUDE_PATHS";
pub(crate) const CONV_MAX_TURNS_ENV: &str = "AGENTCENTER_CONV_MAX_TURNS";
pub(crate) const CONV_MAX_BYTES_ENV: &str = "AGENTCENTER_CONV_MAX_BYTES";

pub(crate) const DEFAULT_CONV_SECONDS: u64 = 60;
const MIN_CONV_SECONDS: u64 = 5;

/// 대화 업로드 설정 — env 1회 판독 결과.
pub(crate) struct ConvSettings {
    pub enabled: bool,
    pub seconds: u64,
    pub sync: ac_conversations::SyncConfig,
}

/// Rust는 기본 ON — 끄려면 `0|false|no|off` (spec FR-8. Python opt-in과 반대 방향).
pub(crate) fn upload_enabled(raw: &str) -> bool {
    !matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "0" | "false" | "no" | "off"
    )
}

fn csv(raw: &str) -> Vec<String> {
    raw.split(',')
        .map(|part| part.trim())
        .filter(|part| !part.is_empty())
        .map(str::to_string)
        .collect()
}

fn u64_or(raw: Option<String>, default: u64) -> u64 {
    raw.and_then(|text| text.trim().parse::<u64>().ok())
        .unwrap_or(default)
}

impl ConvSettings {
    pub(crate) fn from_env() -> Self {
        Self::from_lookup(|key| std::env::var(key).ok())
    }

    /// 테스트 가능한 순수 판독 — env 접근은 `from_env` 경계에만 둔다.
    pub(crate) fn from_lookup(get: impl Fn(&str) -> Option<String>) -> Self {
        let enabled = upload_enabled(&get(CONV_UPLOAD_ENV).unwrap_or_default());
        let seconds = u64_or(get(CONV_SECONDS_ENV), DEFAULT_CONV_SECONDS).max(MIN_CONV_SECONDS);
        let mut sync = ac_conversations::SyncConfig::default();
        sync.settle_seconds = u64_or(
            get(CONV_SETTLE_ENV),
            ac_conversations::sync::DEFAULT_SETTLE_SECONDS,
        );
        sync.max_turns = u64_or(
            get(CONV_MAX_TURNS_ENV),
            ac_conversations::sync::DEFAULT_MAX_TURNS as u64,
        ) as usize;
        sync.max_bytes = u64_or(
            get(CONV_MAX_BYTES_ENV),
            ac_conversations::sync::DEFAULT_MAX_BYTES as u64,
        ) as usize;
        sync.excluded_tools = csv(&get(CONV_EXCLUDE_TOOLS_ENV).unwrap_or_default())
            .iter()
            .map(|tool| tool.to_ascii_lowercase())
            .collect();
        sync.excluded_paths = csv(&get(CONV_EXCLUDE_PATHS_ENV).unwrap_or_default());
        Self {
            enabled,
            seconds,
            sync,
        }
    }
}

/// FR-9 소스 게이트 — observability 소스가 꺼진 도구의 대화는 수집하지 않는다.
/// antigravity 대화는 gemini 소스(antigravity CLI) 게이트를, opencode/omp는
/// local_agent 게이트를 따른다.
pub(crate) fn enabled_tools(sources: &BTreeMap<String, bool>) -> BTreeSet<String> {
    let on = |name: &str| sources.get(name).copied().unwrap_or(false);
    let mut tools = BTreeSet::new();
    for (tool, gate) in [
        ("claude", "claude"),
        ("codex", "codex"),
        ("devin", "devin"),
        ("antigravity", "gemini"),
    ] {
        if on(gate) {
            tools.insert(tool.to_string());
        }
    }
    if on("local_agent") {
        tools.insert("opencode".to_string());
        tools.insert("omp".to_string());
    }
    tools
}

/// 서버 per-turn 결과를 receipts 순서의 `TurnOutcome`으로 매핑한다.
/// inserted/unchanged/updated는 확정, internal_error 외 사유의 rejected는 영구 거부
/// (같은 내용 재전송 금지 — FR-4), 결과 누락·internal_error는 재시도.
pub(crate) fn turn_outcomes(value: &Value, batch: &PendingBatch) -> Vec<TurnOutcome> {
    let empty: Vec<Value> = Vec::new();
    let results = value
        .get("results")
        .and_then(Value::as_array)
        .unwrap_or(&empty);
    batch
        .receipts
        .iter()
        .map(|receipt| {
            let entry = results.iter().find(|entry| {
                entry.get("turn_key").and_then(Value::as_str) == Some(receipt.turn_key.as_str())
            });
            let Some(entry) = entry else {
                return TurnOutcome::Retry;
            };
            match entry.get("status").and_then(Value::as_str).unwrap_or("") {
                "inserted" | "unchanged" | "updated" => TurnOutcome::Accepted,
                "rejected" => {
                    let reason = entry.get("reason").and_then(Value::as_str).unwrap_or("");
                    if reason == "internal_error" {
                        TurnOutcome::Retry
                    } else {
                        TurnOutcome::PermanentRejected
                    }
                }
                _ => TurnOutcome::Retry,
            }
        })
        .collect()
}

impl super::Daemon {
    /// collector를 지연 생성해 한 번만 쓰고 반환한다. state 로드 실패는 다음 틱에 재시도.
    pub(crate) fn with_conv<R>(
        &self,
        f: impl FnOnce(&mut ConversationCollector) -> R,
    ) -> anyhow::Result<R> {
        let mut guard = self.conv.lock().expect("conv lock");
        if guard.is_none() {
            *guard = Some(ConversationCollector::new(
                self.conv_roots.clone(),
                self.conv_settings.sync.clone(),
                self.store.dir(),
            )?);
        }
        Ok(f(guard.as_mut().expect("conv collector created")))
    }

    /// 한 주기: 변경분 스캔 → 배치별 업로드 → 결과 확정 → state 저장.
    pub(crate) async fn tick_conversations(&self) -> anyhow::Result<()> {
        if !self.conv_settings.enabled {
            return Ok(());
        }
        let tools = {
            let cfg = self.config.read().expect("config lock");
            enabled_tools(&cfg.sources)
        };
        if tools.is_empty() {
            return Ok(());
        }
        let now_ms = Utc::now().timestamp_millis();
        let scan = self.with_conv(|collector| collector.scan(&tools, now_ms))?;
        let mut transport_down = false;
        for batch in &scan.batches {
            if transport_down {
                // 서버 불통 — 남은 배치는 시도 없이 백오프해 heartbeat 루프를 붙잡지 않는다.
                self.with_conv(|collector| collector.fail_batch(batch, now_ms))?;
                continue;
            }
            match self
                .client
                .conversation_turns(&batch.body, &batch.idempotency_key)
                .await
            {
                Ok(value) => {
                    let outcomes = turn_outcomes(&value, batch);
                    let rejected = outcomes
                        .iter()
                        .filter(|o| **o == TurnOutcome::PermanentRejected)
                        .count();
                    if rejected > 0 {
                        tracing::warn!(tool = %batch.tool, rejected, "conversation turns rejected by server");
                    }
                    self.with_conv(|collector| collector.complete_batch(batch, &outcomes, now_ms))?;
                }
                Err(err) => {
                    // 전송/HTTP 실패 — 어느 턴도 확정하지 않고 세션 백오프(파이썬 패리티).
                    tracing::warn!(tool = %batch.tool, error = %err, "conversation upload failed");
                    self.with_conv(|collector| collector.fail_batch(batch, now_ms))?;
                    transport_down = true;
                }
            }
        }
        self.with_conv(|collector| collector.save())??;
        let stats = &scan.stats;
        if stats.sessions > 0 || stats.failed > 0 {
            tracing::info!(
                sessions = stats.sessions,
                batches = stats.batches,
                unchanged = stats.unchanged,
                deferred = stats.deferred,
                failed = stats.failed,
                "conversation sync cycle"
            );
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ac_conversations::sync::TurnReceipt;

    fn lookup<'a>(pairs: &'a [(&str, &str)]) -> impl Fn(&str) -> Option<String> + 'a {
        move |key| {
            pairs
                .iter()
                .find(|(name, _)| *name == key)
                .map(|(_, value)| value.to_string())
        }
    }

    #[test]
    fn upload_defaults_on_and_honors_opt_out() {
        assert!(upload_enabled(""));
        assert!(upload_enabled("1"));
        assert!(upload_enabled("yes"));
        for off in ["0", "false", "FALSE", "no", "Off", " off "] {
            assert!(!upload_enabled(off), "{off}");
        }
    }

    #[test]
    fn settings_use_defaults_without_env() {
        let settings = ConvSettings::from_lookup(|_| None);
        assert!(settings.enabled);
        assert_eq!(settings.seconds, DEFAULT_CONV_SECONDS);
        assert_eq!(settings.sync.settle_seconds, 90);
        assert_eq!(settings.sync.max_turns, 50);
        assert_eq!(settings.sync.max_bytes, 900_000);
        assert!(settings.sync.excluded_tools.is_empty());
    }

    #[test]
    fn settings_parse_env_and_floor_seconds() {
        let settings = ConvSettings::from_lookup(lookup(&[
            (CONV_UPLOAD_ENV, "off"),
            (CONV_SECONDS_ENV, "1"),
            (CONV_SETTLE_ENV, "30"),
            (CONV_MAX_TURNS_ENV, "10"),
            (CONV_MAX_BYTES_ENV, "1024"),
            (CONV_EXCLUDE_TOOLS_ENV, "Claude, codex ,,,"),
            (CONV_EXCLUDE_PATHS_ENV, "/secret,/private"),
        ]));
        assert!(!settings.enabled);
        assert_eq!(settings.seconds, MIN_CONV_SECONDS);
        assert_eq!(settings.sync.settle_seconds, 30);
        assert_eq!(settings.sync.max_turns, 10);
        assert_eq!(settings.sync.max_bytes, 1024);
        assert!(settings.sync.excluded_tools.contains("claude"));
        assert!(settings.sync.excluded_tools.contains("codex"));
        assert_eq!(settings.sync.excluded_paths, vec!["/secret", "/private"]);
    }

    #[test]
    fn garbage_numbers_fall_back_to_defaults() {
        let settings = ConvSettings::from_lookup(lookup(&[
            (CONV_SECONDS_ENV, "abc"),
            (CONV_SETTLE_ENV, "-3"),
        ]));
        assert_eq!(settings.seconds, DEFAULT_CONV_SECONDS);
        assert_eq!(settings.sync.settle_seconds, 90);
    }

    #[test]
    fn source_gates_map_tools() {
        let mut sources = BTreeMap::new();
        for name in ["claude", "codex", "devin", "gemini", "local_agent"] {
            sources.insert(name.to_string(), true);
        }
        let tools = enabled_tools(&sources);
        for expected in ["claude", "codex", "devin", "antigravity", "opencode", "omp"] {
            assert!(tools.contains(expected), "{expected}");
        }

        sources.insert("gemini".into(), false);
        sources.insert("local_agent".into(), false);
        let tools = enabled_tools(&sources);
        assert!(!tools.contains("antigravity"));
        assert!(!tools.contains("opencode"));
        assert!(!tools.contains("omp"));
        assert!(tools.contains("claude"));

        assert!(enabled_tools(&BTreeMap::new()).is_empty());
    }

    fn batch_with(keys: &[&str]) -> PendingBatch {
        PendingBatch {
            state_key: "claude:s".into(),
            tool: "claude".into(),
            session_id: "s".into(),
            body: Value::Null,
            idempotency_key: "conv-x".into(),
            receipts: keys
                .iter()
                .map(|key| TurnReceipt {
                    turn_key: key.to_string(),
                    hash: "h".into(),
                })
                .collect(),
        }
    }

    #[test]
    fn outcomes_map_server_statuses() {
        let batch = batch_with(&["p1", "p2", "p3", "p4", "p5"]);
        let value = serde_json::json!({"results": [
            {"turn_key": "p1", "status": "inserted"},
            {"turn_key": "p2", "status": "unchanged"},
            {"turn_key": "p3", "status": "updated"},
            {"turn_key": "p4", "status": "rejected", "reason": "too_large"},
            {"turn_key": "p5", "status": "rejected", "reason": "internal_error"},
        ]});
        assert_eq!(
            turn_outcomes(&value, &batch),
            vec![
                TurnOutcome::Accepted,
                TurnOutcome::Accepted,
                TurnOutcome::Accepted,
                TurnOutcome::PermanentRejected,
                TurnOutcome::Retry,
            ]
        );
    }

    #[test]
    fn missing_results_retry() {
        let batch = batch_with(&["p1", "p2"]);
        let value = serde_json::json!({"results": []});
        assert_eq!(
            turn_outcomes(&value, &batch),
            vec![TurnOutcome::Retry, TurnOutcome::Retry]
        );
        let empty = serde_json::json!({});
        assert_eq!(
            turn_outcomes(&empty, &batch),
            vec![TurnOutcome::Retry, TurnOutcome::Retry]
        );
    }
}
