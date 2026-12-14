use super::*;

impl super::Daemon {
    pub(crate) async fn tick_claude(&self) -> anyhow::Result<()> {
        let snapshots = match scan_claude_dir(&self.claude_root) {
            Ok(snapshots) => {
                self.set_error("claude", None);
                snapshots
            }
            Err(err) => {
                self.set_error("claude", Some(err.to_string()));
                return Err(err.into()); // 스캔 실패를 세션 종료로 오판하지 않는다.
            }
        };
        let loaded = self.store.load(claude::SOURCE_ID, &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            claude::PREFIX,
            &self.epoch,
            claude::CLIENT_NAME,
        );
        self.flush(claude::SOURCE_ID, diff, loaded.recovered).await
    }

    pub(crate) async fn tick_codex(&self) -> anyhow::Result<()> {
        // 루트 부재는 미설치 — 빈 스캔으로 기존 세션을 종료 수렴시킨다(Python 패리티).
        let snapshots = if self.codex_root.is_dir() {
            scan_codex_dir(&self.codex_root)
        } else {
            Vec::new()
        };
        self.set_error("codex", None);
        let loaded = self.store.load("codex", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            codex::CODEX_PREFIX,
            &self.epoch,
            codex::CODEX_CLIENT,
        );
        self.flush("codex", diff, loaded.recovered).await
    }

    pub(crate) async fn tick_devin(&self) -> anyhow::Result<()> {
        let snapshots = if self.devin_root.is_dir() {
            let now =
                Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
            scan_devin(&self.devin_root, now)
        } else {
            Vec::new()
        };
        self.set_error("devin", None);
        let loaded = self.store.load("devin", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            devin::DEVIN_PREFIX,
            &self.epoch,
            devin::DEVIN_CLIENT,
        );
        self.flush("devin", diff, loaded.recovered).await
    }

    pub(crate) async fn tick_gemini(&self) -> anyhow::Result<()> {
        let snapshots = if self.gemini_dir.is_dir() {
            let now =
                Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
            scan_gemini(&self.gemini_dir, now)
        } else {
            Vec::new()
        };
        self.set_error("gemini", None);
        let loaded = self.store.load("gemini", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            gemini::GEMINI_PREFIX,
            &self.epoch,
            gemini::GEMINI_CLIENT,
        );
        self.flush("gemini", diff, loaded.recovered).await
    }

    pub(crate) async fn tick_opencode(&self) -> anyhow::Result<()> {
        // db 부재는 미설치 — 빈 스캔으로 세션 종료 수렴(Python 패리티).
        let mut snapshots = if self.opencode_db.is_file() {
            let now_ms = Utc::now().timestamp_millis();
            match scan_opencode_db(&self.opencode_db, now_ms) {
                Ok(snapshots) => {
                    self.set_error("opencode", None);
                    snapshots
                }
                Err(err) => {
                    self.set_error("opencode", Some(err.clone()));
                    return Err(anyhow::anyhow!(err));
                }
            }
        } else {
            self.set_error("opencode", None);
            Vec::new()
        };
        tracing::debug!(sessions = snapshots.len(), "opencode scanned");
        let now = Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
        self.run_tracker
            .lock()
            .expect("tracker lock")
            .apply("opencode", &mut snapshots, now);
        let loaded = self.store.load("opencode", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            opencode::OPENCODE_PREFIX,
            &self.epoch,
            opencode::OPENCODE_CLIENT,
        );
        self.flush("opencode", diff, loaded.recovered).await
    }

    /// goose/crush는 미설치가 정상 상태 — DB가 없으면 빈 스캔(에러 아님).
    pub(crate) async fn tick_goose(&self) -> anyhow::Result<()> {
        let now = Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
        let mut snapshots = scan_goose(&self.goose_root, now);
        self.run_tracker
            .lock()
            .expect("tracker lock")
            .apply("goose", &mut snapshots, now);
        let loaded = self.store.load("goose", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            goose::GOOSE_PREFIX,
            &self.epoch,
            goose::GOOSE_CLIENT,
        );
        self.flush("goose", diff, loaded.recovered).await
    }

    pub(crate) async fn tick_crush(&self) -> anyhow::Result<()> {
        let now = Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
        let mut snapshots = scan_crush(&self.crush_root, now);
        self.run_tracker
            .lock()
            .expect("tracker lock")
            .apply("crush", &mut snapshots, now);
        let loaded = self.store.load("crush", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            crush::CRUSH_PREFIX,
            &self.epoch,
            crush::CRUSH_CLIENT,
        );
        self.flush("crush", diff, loaded.recovered).await
    }

    /// omp는 미설치가 정상 상태 — sessions/가 없으면 빈 스캔(에러 아님).
    pub(crate) async fn tick_omp(&self) -> anyhow::Result<()> {
        let now = Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
        let mut snapshots = scan_omp(&self.omp_root, now);
        // 사용량 계량은 전용 커넥터 소유 — Python local_agent 수집기와 동일하게
        // 델타 입력을 비워 usage_reported를 발생시키지 않는다(이중 집계 방지).
        for snap in &mut snapshots {
            snap.tokens_in = None;
            snap.tokens_out = None;
            snap.requests = None;
            snap.tool_calls = None;
        }
        self.run_tracker
            .lock()
            .expect("tracker lock")
            .apply("omp", &mut snapshots, now);
        let loaded = self.store.load("omp", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            &snapshots,
            omp::OMP_PREFIX,
            &self.epoch,
            omp::OMP_CLIENT,
        );
        self.flush("omp", diff, loaded.recovered).await
    }

    /// 호스트 생존 세션 — Python `local:host:<hostname>` pseudo-source 포팅.
    /// doing에 소스별 세션 수·감지 프로세스 요약을 싣는다.
    pub(crate) async fn tick_host(&self) -> anyhow::Result<()> {
        let host = procscan::hostname();
        let now = Utc::now();
        // 꺼진 소스의 stale track이 세션 수에 남지 않게 enabled 여부를 본다.
        // opencode/goose/crush/omp는 local_agent 게이트를 공유한다.
        // config 전체를 클론하지 않고 켜진 소스 이름만 추린다.
        let enabled: HashSet<String> = {
            let cfg = self.config.read().expect("config lock");
            cfg.sources
                .iter()
                .filter(|(_, on)| **on)
                .map(|(k, _)| k.clone())
                .collect()
        };
        let is_on = |name: &str| {
            let key = if matches!(name, "opencode" | "goose" | "crush" | "omp") {
                "local_agent"
            } else {
                name
            };
            enabled.contains(key)
        };
        // 소스별 live 세션 수 + 최악 상태 (Python per_tool 집계와 동일 소스 집합).
        let mut per_tool: Vec<(String, usize)> = Vec::new();
        let mut any_waiting = false;
        let mut any_running = false;
        // 트래커 prune/long-run 집계용 "<source>:<session_key>" 활성 키 집합.
        let mut live_keys: HashSet<String> = HashSet::new();
        for source in [
            "claude", "codex", "devin", "gemini", "opencode", "goose", "crush", "omp",
        ] {
            if !is_on(source) {
                continue;
            }
            let loaded = self.store.load(source, &self.epoch)?;
            let mut live = 0usize;
            for (session_key, track) in &loaded.state.sessions {
                if track.ended {
                    continue;
                }
                live += 1;
                live_keys.insert(format!("{source}:{session_key}"));
                match track.status.as_str() {
                    "waiting_input" | "waiting_approval" => any_waiting = true,
                    "running" | "queued" => any_running = true,
                    _ => {}
                }
            }
            if live > 0 {
                per_tool.push((source.to_string(), live));
            }
        }
        per_tool.sort();
        // 사라진 세션의 stale 마크 제거 + 임계 초과 세션 수 — Python
        // _mark_long_running/_host_snapshot의 prune·count에 대응.
        let now_f =
            Utc::now().timestamp() as f64 + Utc::now().timestamp_subsec_nanos() as f64 / 1e9;
        let long_run = {
            let mut tracker = self.run_tracker.lock().expect("tracker lock");
            tracker.prune(&live_keys);
            tracker.long_run_count(&live_keys, now_f)
        };
        let mut infos = procscan::scan_agent_process_details();
        infos.truncate(procscan::MAX_INFOS);
        let doing = procscan::host_doing(&per_tool, &[], &infos, long_run);
        let status = if any_waiting {
            ac_core::RunStatus::WaitingInput
        } else if any_running {
            ac_core::RunStatus::Running
        } else {
            ac_core::RunStatus::Idle
        };
        let label = procscan::host_label();
        let title = if label.is_empty() {
            host.clone()
        } else {
            format!("{host} ({label})")
        };
        let snap = Snapshot {
            session_key: format!("host:{host}"),
            title,
            // Python platform.system()과 동일 표기 (Darwin/Linux/Windows).
            project: if cfg!(target_os = "macos") {
                "Darwin".into()
            } else if cfg!(windows) {
                "Windows".into()
            } else {
                "Linux".into()
            },
            doing,
            status,
            provider: Some("local".into()),
            event_at: Some(now),
            ..Default::default()
        };
        let loaded = self.store.load("host", &self.epoch)?;
        let diff = diff_snapshots(
            loaded.state,
            std::slice::from_ref(&snap),
            "local-",
            &self.epoch,
            "local-agent",
        );
        self.flush("host", diff, loaded.recovered).await
    }

    /// local_agent 비활성 시 소속 세션(opencode/goose/crush/omp) + 호스트
    /// pseudo-session 종료 — 빈 스냅샷 diff가 SessionEnded를 emit한다.
    pub(crate) async fn tick_local_agent_end(&self) -> anyhow::Result<()> {
        for (source, prefix, client) in [
            (
                "opencode",
                opencode::OPENCODE_PREFIX,
                opencode::OPENCODE_CLIENT,
            ),
            ("goose", goose::GOOSE_PREFIX, goose::GOOSE_CLIENT),
            ("crush", crush::CRUSH_PREFIX, crush::CRUSH_CLIENT),
            ("omp", omp::OMP_PREFIX, omp::OMP_CLIENT),
        ] {
            let loaded = self.store.load(source, &self.epoch)?;
            if loaded.state.sessions.values().all(|t| t.ended) {
                continue;
            }
            let diff = diff_snapshots(loaded.state, &[], prefix, &self.epoch, client);
            self.flush(source, diff, loaded.recovered).await?;
        }
        self.tick_host_end().await
    }

    /// local_agent 비활성 시 호스트 pseudo-session 종료 — 빈 스냅샷 diff가
    /// SessionEnded를 한 번 emit하고 이후 틱은 no-op이다.
    pub(crate) async fn tick_host_end(&self) -> anyhow::Result<()> {
        let loaded = self.store.load("host", &self.epoch)?;
        if loaded.state.sessions.values().all(|t| t.ended) {
            return Ok(());
        }
        let diff = diff_snapshots(loaded.state, &[], "local-", &self.epoch, "local-agent");
        self.flush("host", diff, loaded.recovered).await
    }
}
