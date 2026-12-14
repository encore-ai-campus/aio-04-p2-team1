use std::path::PathBuf;

/// Config dir: macOS `~/Library/Application Support/agentcenter`,
/// Linux `$XDG_CONFIG_HOME/agentcenter`, Windows `%APPDATA%\agentcenter`.
pub fn config_dir() -> PathBuf {
    // launchd/systemd 서비스는 HOME 없이 뜰 수 있다 — 그 경우 홈으로 폴백한다.
    dirs::config_dir()
        .or_else(|| {
            dirs::home_dir().map(|home| {
                #[cfg(target_os = "macos")]
                {
                    home.join("Library/Application Support")
                }
                #[cfg(not(target_os = "macos"))]
                {
                    home.join(".config")
                }
            })
        })
        .unwrap_or_else(|| PathBuf::from("."))
        .join("agentcenter")
}

/// Collector state dir. macOS는 `~/.agentcenter/collector`로 Python 수집기와 맞춘다.
pub fn state_dir() -> PathBuf {
    #[cfg(target_os = "macos")]
    {
        if let Some(home) = dirs::home_dir() {
            return home.join(".agentcenter/collector");
        }
    }
    dirs::state_dir()
        .map(|p| p.join("agentcenter/collector"))
        .unwrap_or_else(|| PathBuf::from(".agentcenter/collector"))
}

pub fn default_claude_projects() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".claude/projects")
}

pub fn default_codex_root() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".codex/sessions")
}

/// Devin CLI 데이터 디렉터리 — transcripts/session_locks/sessions.db.
pub fn default_devin_root() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".local/share/devin/cli")
}

/// Antigravity CLI conversations 디렉터리 (*.db + ../presence).
pub fn default_gemini_dir() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".gemini/antigravity-cli/conversations")
}

/// goose 데이터 디렉터리 — `sessions/sessions.db`.
pub fn default_goose_root() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".local/share/goose")
}

/// crush 데이터 디렉터리 — `projects.json` 레지스트리.
pub fn default_crush_root() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".local/share/crush")
}

/// omp (oh my pi) 데이터 디렉터리 — `sessions/<프로젝트>/*.jsonl`.
pub fn default_omp_root() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".omp/agent")
}

/// opencode 기본 DB 경로 — macOS/Linux는 XDG data, Windows는 LOCALAPPDATA.
pub fn default_opencode_db() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(dir) = dirs::data_local_dir() {
            return dir.join("opencode/opencode.db");
        }
    }
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".local/share/opencode/opencode.db")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_end_with_expected_suffixes() {
        assert!(config_dir().ends_with("agentcenter"));
        assert!(!state_dir().as_os_str().is_empty());
        assert!(default_codex_root().ends_with(".codex/sessions"));
        assert!(default_claude_projects().ends_with(".claude/projects"));
        assert!(default_opencode_db().ends_with("opencode/opencode.db"));
    }
}
