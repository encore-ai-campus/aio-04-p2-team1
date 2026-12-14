//! Local bootstrap config + server config merge.
//!
//! 우선순위: CLI/env > 로컬 파일 > 서버 config. 로컬에서 끈 소스는 서버가 켜도 꺼진다.

use std::path::Path;
use std::time::Duration;

use chrono::{DateTime, Utc};
use serde::Deserialize;

pub const KNOWN_SOURCES: [&str; 5] = ["claude", "codex", "gemini", "devin", "local_agent"];
pub const DEFAULT_POLL_SECONDS: u64 = 15;
pub const DEFAULT_HEARTBEAT_SECONDS: u64 = 60;
pub const MIN_INTERVAL_SECONDS: u64 = 10;
pub const MAX_INTERVAL_SECONDS: u64 = 3600;

fn yes() -> bool {
    true
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct LocalConfig {
    pub base_url: String,
    pub state_dir: String,
    pub log_level: String,
    pub log_json: bool,
    pub ca_file: String,
    pub claude_root: String,
    pub codex_root: String,
    pub devin_root: String,
    pub gemini_root: String,
    pub opencode_db: String,
    pub goose_root: String,
    pub crush_root: String,
    pub omp_root: String,
    pub sources: LocalSources,
    pub skills: LocalSkills,
}

impl Default for LocalConfig {
    fn default() -> Self {
        Self {
            base_url: String::new(),
            state_dir: String::new(),
            log_level: "info".into(),
            log_json: false,
            ca_file: String::new(),
            claude_root: String::new(),
            codex_root: String::new(),
            devin_root: String::new(),
            gemini_root: String::new(),
            opencode_db: String::new(),
            goose_root: String::new(),
            crush_root: String::new(),
            omp_root: String::new(),
            sources: LocalSources::default(),
            skills: LocalSkills::default(),
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct LocalSources {
    #[serde(default = "yes")]
    pub claude: bool,
    #[serde(default = "yes")]
    pub codex: bool,
    #[serde(default = "yes")]
    pub gemini: bool,
    #[serde(default = "yes")]
    pub devin: bool,
    #[serde(default = "yes")]
    pub local_agent: bool,
}

impl Default for LocalSources {
    fn default() -> Self {
        Self {
            claude: true,
            codex: true,
            gemini: true,
            devin: true,
            local_agent: true,
        }
    }
}

impl LocalSources {
    pub fn enabled(&self, name: &str) -> bool {
        match name {
            "claude" => self.claude,
            "codex" => self.codex,
            "gemini" => self.gemini,
            "devin" => self.devin,
            "local_agent" => self.local_agent,
            _ => false,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct LocalSkills {
    #[serde(default = "yes")]
    pub enabled: bool,
    pub sync_seconds: u64,
    pub roots: std::collections::BTreeMap<String, String>,
}

impl Default for LocalSkills {
    fn default() -> Self {
        Self {
            enabled: true,
            sync_seconds: 300,
            roots: std::collections::BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct ServerConfigDoc {
    #[serde(default)]
    pub version: i64,
    #[serde(default)]
    pub updated_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub config: ServerConfig,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default)]
pub struct ServerConfig {
    pub min_agent_version: String,
    pub sources: std::collections::BTreeMap<String, bool>,
    pub poll_seconds: u64,
    pub heartbeat_seconds: u64,
    pub skill_actions: Toggle,
    pub usage_hud: Toggle,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct Toggle {
    pub enabled: bool,
}

impl Default for Toggle {
    fn default() -> Self {
        Self { enabled: true }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EffectiveConfig {
    pub poll: Duration,
    pub heartbeat: Duration,
    pub sources: std::collections::BTreeMap<String, bool>,
    pub skills_enabled: bool,
    pub min_agent_version: String,
}

fn clamp_interval(value: u64, fallback: u64) -> u64 {
    if value == 0 {
        return fallback;
    }
    value.clamp(MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS)
}

pub fn merge(local: &LocalConfig, server: Option<&ServerConfigDoc>) -> EffectiveConfig {
    let server_cfg = server.map(|doc| &doc.config);
    let mut sources = std::collections::BTreeMap::new();
    for name in KNOWN_SOURCES {
        let server_on = server_cfg
            .and_then(|cfg| cfg.sources.get(name).copied())
            .unwrap_or(true);
        sources.insert(name.to_string(), local.sources.enabled(name) && server_on);
    }
    EffectiveConfig {
        poll: Duration::from_secs(clamp_interval(
            server_cfg.map(|c| c.poll_seconds).unwrap_or(0),
            DEFAULT_POLL_SECONDS,
        )),
        heartbeat: Duration::from_secs(clamp_interval(
            server_cfg.map(|c| c.heartbeat_seconds).unwrap_or(0),
            DEFAULT_HEARTBEAT_SECONDS,
        )),
        sources,
        skills_enabled: local.skills.enabled
            && server_cfg.map(|c| c.skill_actions.enabled).unwrap_or(true),
        min_agent_version: server_cfg
            .map(|c| c.min_agent_version.clone())
            .unwrap_or_default(),
    }
}

#[derive(Debug, thiserror::Error)]
pub enum ConfigError {
    #[error("read {path}: {source}")]
    Io {
        path: String,
        #[source]
        source: std::io::Error,
    },
    #[error("parse {path}: {source}")]
    Parse {
        path: String,
        #[source]
        source: toml::de::Error,
    },
}

/// 로컬 설정을 읽는다 — 파일이 없을 때만 기본값, 읽기 실패는 에러로 올린다.
/// 권한 오류를 기본값으로 대체하면 사용자가 꺼둔 소스·스킬이 다시 켜진다.
pub fn load_local(path: &Path) -> Result<LocalConfig, ConfigError> {
    match std::fs::read_to_string(path) {
        Ok(text) => toml::from_str(&text).map_err(|source| ConfigError::Parse {
            path: path.display().to_string(),
            source,
        }),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(LocalConfig::default()),
        Err(source) => Err(ConfigError::Io {
            path: path.display().to_string(),
            source,
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_false_wins_over_server_true() {
        let mut local = LocalConfig::default();
        local.sources.codex = false;
        let mut server = ServerConfigDoc::default();
        server.config.sources.insert("codex".into(), true);
        let effective = merge(&local, Some(&server));
        assert_eq!(effective.sources.get("codex"), Some(&false));
        assert_eq!(effective.sources.get("claude"), Some(&true));
    }

    #[test]
    fn clamps_intervals_and_uses_defaults() {
        let local = LocalConfig::default();
        let mut server = ServerConfigDoc::default();
        server.config.poll_seconds = 1;
        server.config.heartbeat_seconds = 99_999;
        let effective = merge(&local, Some(&server));
        assert_eq!(effective.poll, Duration::from_secs(MIN_INTERVAL_SECONDS));
        assert_eq!(
            effective.heartbeat,
            Duration::from_secs(MAX_INTERVAL_SECONDS)
        );
        let defaults = merge(&local, None);
        assert_eq!(defaults.poll, Duration::from_secs(DEFAULT_POLL_SECONDS));
        assert_eq!(
            defaults.heartbeat,
            Duration::from_secs(DEFAULT_HEARTBEAT_SECONDS)
        );
    }

    #[test]
    fn missing_file_uses_defaults() {
        let path = std::env::temp_dir().join("agentcenter-config-missing.toml");
        let _ = std::fs::remove_file(&path);
        assert!(load_local(&path).is_ok());
    }

    #[test]
    fn unreadable_path_is_an_error_not_defaults() {
        // 디렉터리는 read_to_string이 실패한다(권한 오류와 같은 Io 경로).
        let dir = std::env::temp_dir();
        let err = load_local(&dir).expect_err("directory must not fall back");
        assert!(matches!(err, ConfigError::Io { .. }));
    }

    #[test]
    fn invalid_toml_is_an_error() {
        let path = std::env::temp_dir().join("agentcenter-config-bad.toml");
        std::fs::write(&path, "not = [valid").expect("write");
        let err = load_local(&path).expect_err("invalid toml must not fall back");
        let _ = std::fs::remove_file(&path);
        assert!(matches!(err, ConfigError::Parse { .. }));
    }

    #[test]
    fn unknown_sources_ignored_and_skills_respected() {
        let mut local = LocalConfig::default();
        local.skills.enabled = false;
        let mut server = ServerConfigDoc::default();
        server.config.sources.insert("unknown".into(), true);
        let effective = merge(&local, Some(&server));
        assert!(!effective.sources.contains_key("unknown"));
        assert!(!effective.skills_enabled);
    }
}
