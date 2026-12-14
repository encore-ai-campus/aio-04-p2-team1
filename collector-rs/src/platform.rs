//! 플랫폼별 데이터 디렉터리 — Windows `%LOCALAPPDATA%`, macOS
//! `~/Library/Application Support`.

use std::path::PathBuf;

use anyhow::{anyhow, Result};

/// 수집기 데이터 디렉터리 기본값.
pub fn default_data_dir() -> Result<PathBuf> {
    #[cfg(target_os = "macos")]
    {
        let home = std::env::var_os("HOME").ok_or_else(|| anyhow!("HOME is not set"))?;
        Ok(PathBuf::from(home)
            .join("Library")
            .join("Application Support")
            .join("AgentCenter"))
    }
    #[cfg(target_os = "windows")]
    {
        let base =
            std::env::var_os("LOCALAPPDATA").ok_or_else(|| anyhow!("LOCALAPPDATA is not set"))?;
        Ok(PathBuf::from(base).join("AgentCenter"))
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        let base =
            std::env::var_os("XDG_DATA_HOME").ok_or_else(|| anyhow!("XDG_DATA_HOME is not set"))?;
        Ok(PathBuf::from(base).join("agentcenter"))
    }
}
