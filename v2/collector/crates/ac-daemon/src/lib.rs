//! Collector daemon: poll sources, diff, send batches, heartbeat, status, skills.

mod batch;
mod conversations;
mod health;
mod skills;
mod ticks;

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

use ac_config::{merge, EffectiveConfig, LocalConfig};
use ac_conversations::discover::ConversationRoots;
use ac_conversations::ConversationCollector;
use ac_core::{event_id, EventEnvelope, EventPayload, EventType};
use ac_net::{ApiClient, BatchResult};
use ac_skills::{inventory::default_roots, run_op, scan_source};
use ac_sources::{
    claude, codex, crush, devin, diff_snapshots, gemini, goose, health_seconds, hosthealth,
    longrun_threshold_seconds, omp, opencode, procscan, scan_claude_dir, scan_codex_dir,
    scan_crush, scan_devin, scan_gemini, scan_goose, scan_omp, scan_opencode_db, LocalRunTracker,
    Snapshot,
};
use ac_state::{InstanceLock, StateStore};
use chrono::Utc;
use tokio::time::interval;

pub struct Daemon {
    client: Arc<ApiClient>,
    store: StateStore,
    claude_root: PathBuf,
    codex_root: PathBuf,
    devin_root: PathBuf,
    gemini_dir: PathBuf,
    opencode_db: PathBuf,
    goose_root: PathBuf,
    crush_root: PathBuf,
    omp_root: PathBuf,
    epoch: String,
    local: LocalConfig,
    config: Arc<RwLock<EffectiveConfig>>,
    /// 소스별 마지막 스캔 에러 — status 리포트용. 키는 store source id.
    errors: RwLock<BTreeMap<&'static str, Option<String>>>,
    skill_pending: Arc<Mutex<usize>>,
    /// local_agent 소스 공용 장기 실행 트래커 — Python `_LocalRunTracker`.
    run_tracker: Mutex<LocalRunTracker>,
    /// host_metric emit 주기(초) — 0 이하면 해제. env 1회 판독(Python과 동일).
    health_seconds: f64,
    /// 대화 수집 설정 — env 1회 판독. 기본 ON, `AGENTCENTER_CONV_UPLOAD=off`로 해제.
    conv_settings: conversations::ConvSettings,
    conv_roots: ConversationRoots,
    /// 지연 생성 — 첫 대화 tick에서 state를 로드한다. None은 미생성 또는 로드 실패.
    conv: Mutex<Option<ConversationCollector>>,
}

impl Daemon {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        client: Arc<ApiClient>,
        state_dir: &Path,
        claude_root: PathBuf,
        codex_root: PathBuf,
        devin_root: PathBuf,
        gemini_dir: PathBuf,
        opencode_db: PathBuf,
        goose_root: PathBuf,
        crush_root: PathBuf,
        omp_root: PathBuf,
        local: LocalConfig,
    ) -> Self {
        // epoch는 프로세스 수명 동안 고정 — 틱마다 바꾸면 서버 워터마크가 흔들린다.
        let epoch = format!(
            "{}-{}",
            Utc::now().format("%Y-%m-%dT%H:%M:%SZ"),
            std::process::id()
        );
        let config = Arc::new(RwLock::new(merge(&local, None)));
        // 대화 수집 루트는 observability와 같은 디렉터리를 본다 — gemini_dir가
        // antigravity-cli/conversations라 부모의 brain/ discovery가 그대로 성립한다.
        let conv_roots = ConversationRoots {
            claude: claude_root.clone(),
            codex: codex_root.clone(),
            devin: devin_root.clone(),
            gemini_conversations: gemini_dir.clone(),
            opencode_db: opencode_db.clone(),
            omp_root: omp_root.clone(),
        };
        Self {
            client,
            store: StateStore::new(state_dir),
            claude_root,
            codex_root,
            devin_root,
            gemini_dir,
            opencode_db,
            goose_root,
            crush_root,
            omp_root,
            epoch,
            local,
            config,
            errors: RwLock::new(BTreeMap::new()),
            skill_pending: Arc::new(Mutex::new(0)),
            run_tracker: Mutex::new(LocalRunTracker::new(
                state_dir.join("local_runs.json"),
                longrun_threshold_seconds(),
            )),
            health_seconds: health_seconds(),
            conv_settings: conversations::ConvSettings::from_env(),
            conv_roots,
            conv: Mutex::new(None),
        }
    }

    pub async fn run(&self) -> anyhow::Result<()> {
        let _lock = InstanceLock::acquire(self.store.dir())?
            .ok_or_else(|| anyhow::anyhow!("another collector instance is running"))?;
        // v2 우선 — 구형 v1 Python 수집기가 살아 있으면 종료한다.
        // v1은 자체 v2 감지로 대기 모드에 들어가 중복 수집하지 않는다.
        for pid in procscan::terminate_legacy_v1_collectors() {
            tracing::warn!(pid, "terminated legacy v1 collector");
        }
        tracing::info!(state_dir = %self.store.dir().display(), epoch = %self.epoch, "collector started");

        // 시작 시 서버 config를 1회 시도 — 실패하면 로컬 설정으로 계속한다.
        if let Ok(doc) = self.client.config().await {
            *self.config.write().expect("config lock") = merge(&self.local, Some(&doc));
            tracing::info!(version = doc.version, "server config applied");
        }

        let (poll_secs, heartbeat_secs) = {
            let cfg = self.config.read().expect("config lock");
            (cfg.poll, cfg.heartbeat)
        };
        let mut poll = interval(poll_secs.max(Duration::from_secs(1)));
        let mut heartbeat = interval(heartbeat_secs.max(Duration::from_secs(1)));
        let mut status = interval(Duration::from_secs(60));
        let mut skills = interval(Duration::from_secs(300));
        let mut skill_ops = interval(Duration::from_secs(60));
        let mut config = interval(Duration::from_secs(300));
        // host_metric — env 고정값이라 재구성 불필요. 해제 시 사실상 발화 안 함.
        let health_period = if self.health_seconds.is_finite() && self.health_seconds > 0.0 {
            // 극단적으로 작은 값은 0 길이 interval 패닉을 유발한다 — 최소 1초.
            Duration::from_secs_f64(self.health_seconds.clamp(1.0, 86_400.0))
        } else {
            Duration::from_secs(86_400)
        };
        let mut health = interval(health_period);
        // 대화 수집 — env 고정값이라 재구성 불필요. 해제 시 사실상 발화 안 함.
        let conv_period = if self.conv_settings.enabled {
            Duration::from_secs(self.conv_settings.seconds)
        } else {
            Duration::from_secs(86_400)
        };
        let mut conv = interval(conv_period);
        let mut reconfigure = false;

        loop {
            tokio::select! {
                _ = tokio::signal::ctrl_c() => break,
                _ = poll.tick() => {
                    let sources = self.config.read().expect("config lock").sources.clone();
                    tracing::debug!(?sources, "poll tick");
                    if sources.get("claude").copied().unwrap_or(false) {
                        if let Err(err) = self.tick_claude().await {
                            tracing::warn!(error = %err, "claude tick failed");
                        }
                    }
                    if sources.get("codex").copied().unwrap_or(false) {
                        if let Err(err) = self.tick_codex().await {
                            tracing::warn!(error = %err, "codex tick failed");
                        }
                    }
                    if sources.get("devin").copied().unwrap_or(false) {
                        if let Err(err) = self.tick_devin().await {
                            tracing::warn!(error = %err, "devin tick failed");
                        }
                    }
                    if sources.get("gemini").copied().unwrap_or(false) {
                        if let Err(err) = self.tick_gemini().await {
                            tracing::warn!(error = %err, "gemini tick failed");
                        }
                    }
                    if sources.get("local_agent").copied().unwrap_or(false) {
                        // Python local_agent_collector처럼 소스별 실패를 격리한다.
                        if let Err(err) = self.tick_opencode().await {
                            tracing::warn!(error = %err, "opencode tick failed");
                        }
                        if let Err(err) = self.tick_goose().await {
                            tracing::warn!(error = %err, "goose tick failed");
                        }
                        if let Err(err) = self.tick_crush().await {
                            tracing::warn!(error = %err, "crush tick failed");
                        }
                        if let Err(err) = self.tick_omp().await {
                            tracing::warn!(error = %err, "omp tick failed");
                        }
                        if let Err(err) = self.tick_host().await {
                            tracing::warn!(error = %err, "host tick failed");
                        }
                    } else if let Err(err) = self.tick_local_agent_end().await {
                        // local_agent 해제 — 세션들을 종료 수렴시킨다.
                        tracing::warn!(error = %err, "local_agent end tick failed");
                    }
                }
                _ = heartbeat.tick() => {
                    if let Err(err) = self.client.heartbeat().await {
                        tracing::warn!(error = %err, "heartbeat failed");
                    }
                }
                _ = status.tick() => {
                    // v1 부활 감시 — 60초마다 재탐지해 launchd/systemd가
                    // 재기동한 v1 수집기도 종료한다(시작 시 1회만이면
                    // 이후 재기동분과 공존하게 된다).
                    for pid in procscan::terminate_legacy_v1_collectors() {
                        tracing::warn!(pid, "terminated legacy v1 collector");
                    }
                    if let Err(err) = self.report_status().await {
                        tracing::warn!(error = %err, "status report failed");
                    }
                }
                _ = skills.tick() => {
                    if self.config.read().expect("config lock").skills_enabled {
                        if let Err(err) = self.sync_skills().await {
                            tracing::warn!(error = %err, "skill sync failed");
                        }
                    }
                }
                _ = skill_ops.tick() => {
                    if self.config.read().expect("config lock").skills_enabled {
                        if let Err(err) = self.tick_skill_ops().await {
                            tracing::warn!(error = %err, "skill op loop failed");
                        }
                    }
                }
                _ = config.tick() => {
                    match self.client.config().await {
                        Ok(doc) => {
                            *self.config.write().expect("config lock") = merge(&self.local, Some(&doc));
                            reconfigure = true;
                            tracing::info!(version = doc.version, "server config refreshed");
                        }
                        Err(err) => tracing::warn!(error = %err, "config refresh failed — keeping last"),
                    }
                }
                _ = health.tick() => {
                    // host_metric은 local_agent 소유 — 해제 시 emit 중단.
                    let local_on = self
                        .config
                        .read()
                        .expect("config lock")
                        .sources
                        .get("local_agent")
                        .copied()
                        .unwrap_or(false);
                    if local_on {
                        if let Err(err) = self.tick_health().await {
                            tracing::warn!(error = %err, "host_metric emit failed");
                        }
                    }
                }
                _ = conv.tick() => {
                    if let Err(err) = self.tick_conversations().await {
                        tracing::warn!(error = %err, "conversation sync tick failed");
                    }
                }
            }
            if reconfigure {
                let cfg = self.config.read().expect("config lock");
                poll = interval(cfg.poll.max(Duration::from_secs(1)));
                heartbeat = interval(cfg.heartbeat.max(Duration::from_secs(1)));
                reconfigure = false;
            }
        }
        tracing::info!("collector stopped");
        Ok(())
    }

    fn set_error(&self, source: &'static str, error: Option<String>) {
        self.errors
            .write()
            .expect("errors lock")
            .insert(source, error);
    }
}

fn rejections(result: &BatchResult, events: &[EventEnvelope]) -> Vec<String> {
    let mut seen = std::collections::HashSet::new();
    let mut rejected: Vec<String> = result
        .results
        .iter()
        .filter_map(|entry| {
            // 서버는 event_id 키로 돌려준다 — id는 구형/테스트 응답 호환용.
            let id = entry
                .get("event_id")
                .or_else(|| entry.get("id"))
                .and_then(|v| v.as_str())
                .unwrap_or("?")
                .to_string();
            seen.insert(id.clone());
            // status 누락/비수락 값은 거부로 간주 — 성공 처리하면 이벤트가 유실된다.
            let status = entry.get("status").and_then(|v| v.as_str()).unwrap_or("");
            if matches!(status, "accepted" | "duplicate") {
                return None;
            }
            Some(id)
        })
        .collect();
    // 결과에 없는 이벤트는 미확인 — 성공으로 저장해 유실시키지 않는다.
    for event in events {
        if !seen.contains(&event.id) {
            rejected.push(event.id.clone());
        }
    }
    rejected
}

#[cfg(test)]
mod tests {
    use super::*;

    // 서버 계약과 동일하게 event_id 키 사용.
    fn result(status: &str, id: &str) -> serde_json::Value {
        serde_json::json!({"event_id": id, "status": status})
    }

    #[test]
    fn status_entry_covers_all_states() {
        assert_eq!(
            super::Daemon::status_entry(false, true, None, 0)["state"],
            "disabled"
        );
        assert_eq!(
            super::Daemon::status_entry(true, false, None, 0)["state"],
            "unknown"
        );
        let error = super::Daemon::status_entry(true, true, Some("boom"), 2);
        assert_eq!(error["state"], "error");
        assert_eq!(error["last_error"], "boom");
        assert_eq!(error["sessions"], 2);
        assert_eq!(
            super::Daemon::status_entry(true, true, None, 1)["state"],
            "active"
        );
    }

    fn env(id: &str) -> EventEnvelope {
        EventEnvelope {
            id: id.to_string(),
            etype: EventType::Custom("custom:test".into()),
            occurred_at: String::new(),
            session_id: String::new(),
            run_id: String::new(),
            source_epoch: String::new(),
            source_sequence: 0,
            project_id: String::new(),
            payload: EventPayload::default(),
        }
    }

    #[test]
    fn accepted_and_duplicate_are_not_rejections() {
        let batch = BatchResult {
            results: vec![result("accepted", "a"), result("duplicate", "b")],
        };
        assert!(rejections(&batch, &[env("a"), env("b")]).is_empty());
    }

    #[test]
    fn rejected_and_conflict_are_reported_with_id() {
        let batch = BatchResult {
            results: vec![
                result("accepted", "a"),
                result("rejected", "b"),
                result("conflict", "c"),
            ],
        };
        assert_eq!(
            rejections(&batch, &[env("a"), env("b"), env("c")]),
            vec!["b".to_string(), "c".to_string()]
        );
    }

    #[test]
    fn missing_result_entry_is_rejection() {
        let batch = BatchResult {
            results: vec![result("accepted", "a")],
        };
        // "b"가 results에 없음 — 미확인 이벤트로 거부 처리.
        assert_eq!(
            rejections(&batch, &[env("a"), env("b")]),
            vec!["b".to_string()]
        );
        // 빈 results는 전송 이벤트 전부 거부.
        let empty = BatchResult { results: vec![] };
        assert_eq!(
            rejections(&empty, &[env("a"), env("b")]),
            vec!["a".to_string(), "b".to_string()]
        );
    }
}
