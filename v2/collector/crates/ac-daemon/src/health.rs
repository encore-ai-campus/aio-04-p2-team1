use super::*;

impl super::Daemon {
    /// 주기적 호스트 헬스 이벤트 — Python `_maybe_emit_health` 포팅.
    /// `custom:host_metric` 타입은 서버가 미지 type으로 이벤트 이력에만
    /// 저장한다(투영 없음). 호스트 세션 seq==0(session_started 미emit)이면
    /// 미룬다 — seq만 증가하면 다음 사이클의 is_new 판정이 어긋난다.
    pub(crate) async fn tick_health(&self) -> anyhow::Result<()> {
        if !(self.health_seconds.is_finite() && self.health_seconds > 0.0) {
            return Ok(());
        }
        let host = procscan::hostname();
        let key = format!("host:{host}");
        let mut loaded = self.store.load("host", &self.epoch)?;
        let Some(track) = loaded.state.sessions.get(&key) else {
            return Ok(());
        };
        if track.ended || track.seq == 0 {
            return Ok(());
        }
        let metrics = hosthealth::collect_host_health();
        if metrics.is_empty() {
            return Ok(());
        }
        let seq = track.seq + 1;
        let event = EventEnvelope {
            id: event_id("local-", &key, "custom:host_metric", "", seq, "host_metric"),
            etype: EventType::Custom("custom:host_metric".into()),
            occurred_at: Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            session_id: key.clone(),
            run_id: key.clone(),
            source_epoch: self.epoch.clone(),
            source_sequence: seq,
            project_id: String::new(),
            payload: EventPayload {
                client_name: "local-agent".into(),
                provider_family: Some("local".into()),
                surface: Some("local-agent".into()),
                evidence: Some("local-host".into()),
                metrics: Some(serde_json::Value::Object(metrics)),
                ..Default::default()
            },
        };
        let result = self.client.batch(std::slice::from_ref(&event)).await?;
        // Python 패리티: 거부돼도 seq 증가분은 유지 — 되돌리면 다음
        // 간격에 동일 event_id+다른 metrics로 conflict가 영구 반복된다.
        if !rejections(&result, std::slice::from_ref(&event)).is_empty() {
            tracing::warn!("host_metric event rejected by server");
        }
        // 사이클 diff 밖 emit — seq 증가분과 seen id를 즉시 영속화해야
        // 재시작 후 동일 event_id 재사용(서로 다른 metrics → conflict)을 막는다.
        if let Some(track) = loaded.state.sessions.get_mut(&key) {
            track.seq = seq;
        }
        loaded.state.remember(event.id.clone());
        self.store.save(&mut loaded.state)?;
        tracing::info!(
            keys = event
                .payload
                .metrics
                .as_ref()
                .map(|m| m.as_object().map(|o| o.len()).unwrap_or(0))
                .unwrap_or(0),
            "host_metric emitted"
        );
        Ok(())
    }

    pub(crate) fn status_entry(
        enabled: bool,
        implemented: bool,
        error: Option<&str>,
        sessions: usize,
    ) -> serde_json::Value {
        let state = if !enabled {
            "disabled"
        } else if !implemented {
            "unknown"
        } else if error.is_some() {
            "error"
        } else {
            "active"
        };
        serde_json::json!({"state": state, "sessions": sessions, "last_error": error})
    }

    pub(crate) async fn report_status(&self) -> anyhow::Result<()> {
        let cfg = self.config.read().expect("config lock").clone();
        let sessions = |source: &str| {
            self.store
                .load(source, &self.epoch)
                .map(|loaded| loaded.state.sessions.len())
                .unwrap_or(0)
        };
        let errors = self.errors.read().expect("errors lock").clone();
        let mut sources = serde_json::Map::new();
        for (id, enabled) in &cfg.sources {
            // local_agent의 에러 슬롯은 opencode 스캔 실패를 공유한다(기존 동작).
            let error_key = if id.as_str() == "local_agent" {
                "opencode"
            } else {
                id.as_str()
            };
            let error = errors.get(error_key).and_then(|e| e.as_deref());
            let (implemented, error, count) = match id.as_str() {
                "claude" => (true, error, sessions("claude")),
                "codex" => (true, error, sessions("codex")),
                "devin" => (true, error, sessions("devin")),
                "gemini" => (true, error, sessions("gemini")),
                "local_agent" => (
                    true,
                    error,
                    sessions("opencode") + sessions("goose") + sessions("crush") + sessions("omp"),
                ),
                _ => (false, None, 0),
            };
            sources.insert(
                id.clone(),
                Self::status_entry(*enabled, implemented, error, count),
            );
        }
        let report = serde_json::json!({
            "agent": "agentcenter-collector",
            "agent_version": env!("CARGO_PKG_VERSION"),
            "host_label": std::env::var("HOSTNAME")
                .or_else(|_| std::env::var("COMPUTERNAME"))
                .unwrap_or_else(|_| "unknown".into()),
            "sources": sources,
            "skill_actions": { "pending": *self.skill_pending.lock().expect("pending lock") },
            // credential이 machine_id를 증명하므로 서버가 fingerprint=''인
            // 기존 머신 행을 백필할 수 있다(재등록 dedup 연결).
            "fingerprint": ac_platform::machine_fingerprint(),
        });
        self.client.status(&report).await?;
        Ok(())
    }
}
