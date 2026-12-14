use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

pub const CONVERSATION_STATE_SCHEMA: u32 = 1;
pub const STATE_FILENAME: &str = "conversations.json";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Fingerprint {
    pub mtime_ns: u64,
    pub size: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct SessionSyncState {
    #[serde(default)]
    pub fp: Option<Fingerprint>,
    #[serde(default)]
    pub scan_valid: bool,
    #[serde(default)]
    pub offset: u64,
    #[serde(default)]
    pub cursor_ms: i64,
    #[serde(default)]
    pub sent: BTreeMap<String, String>,
    #[serde(default)]
    pub fail: u32,
    #[serde(default)]
    pub retry_after_ms: i64,
    #[serde(default)]
    pub settled: bool,
    #[serde(default)]
    pub pending: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConversationState {
    pub schema: u32,
    #[serde(default)]
    pub sessions: BTreeMap<String, SessionSyncState>,
}

impl Default for ConversationState {
    fn default() -> Self {
        Self {
            schema: CONVERSATION_STATE_SCHEMA,
            sessions: BTreeMap::new(),
        }
    }
}

#[derive(Debug)]
pub struct LoadedConversationState {
    pub state: ConversationState,
    pub recovered: bool,
}

#[derive(Debug, Clone)]
pub struct ConversationStateStore {
    path: PathBuf,
}

impl ConversationStateStore {
    pub fn new(state_dir: &Path) -> Self {
        Self {
            path: state_dir.join(STATE_FILENAME),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn load(&self) -> std::io::Result<LoadedConversationState> {
        let text = match std::fs::read_to_string(&self.path) {
            Ok(text) => text,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Ok(LoadedConversationState {
                    state: ConversationState::default(),
                    recovered: false,
                });
            }
            Err(err) => return Err(err),
        };
        match serde_json::from_str::<ConversationState>(&text) {
            Ok(state) if state.schema <= CONVERSATION_STATE_SCHEMA => Ok(LoadedConversationState {
                state,
                recovered: false,
            }),
            _ => {
                backup(&self.path);
                Ok(LoadedConversationState {
                    state: ConversationState::default(),
                    recovered: true,
                })
            }
        }
    }

    pub fn save(&self, state: &ConversationState) -> std::io::Result<()> {
        if let Some(parent) = self.path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let tmp = self.path.with_extension("json.tmp");
        {
            let mut file = std::fs::File::create(&tmp)?;
            use std::io::Write;
            serde_json::to_writer_pretty(&mut file, state)?;
            file.write_all(b"\n")?;
            file.sync_all()?;
        }
        replace(&tmp, &self.path)?;
        Ok(())
    }
}

fn backup(path: &Path) {
    let stamp = chrono::Utc::now().format("%Y%m%dT%H%M%SZ");
    let target = path.with_extension(format!("corrupt-{stamp}"));
    if let Err(err) = std::fs::rename(path, &target) {
        tracing::warn!(path = %path.display(), error = %err, "conversation state backup rename failed");
    }
}

#[cfg(not(windows))]
fn replace(from: &Path, to: &Path) -> std::io::Result<()> {
    std::fs::rename(from, to)
}

#[cfg(windows)]
fn replace(from: &Path, to: &Path) -> std::io::Result<()> {
    match std::fs::remove_file(to) {
        Ok(()) => {}
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => return Err(err),
    }
    std::fs::rename(from, to)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn state_roundtrips_without_conversation_content() {
        let dir = tempfile::tempdir().unwrap();
        let store = ConversationStateStore::new(dir.path());
        let mut state = ConversationState::default();
        let mut rec = SessionSyncState::default();
        rec.sent.insert("p1".into(), "hash".into());
        rec.offset = 42;
        rec.cursor_ms = 99;
        state.sessions.insert("claude:s".into(), rec);
        store.save(&state).unwrap();
        let loaded = store.load().unwrap();
        assert!(!loaded.recovered);
        assert_eq!(loaded.state.sessions["claude:s"].sent["p1"], "hash");
        let raw = std::fs::read_to_string(store.path()).unwrap();
        assert!(!raw.contains("user_text"));
    }

    #[test]
    fn corrupt_state_is_backed_up_and_reset() {
        let dir = tempfile::tempdir().unwrap();
        let store = ConversationStateStore::new(dir.path());
        std::fs::write(store.path(), "{broken").unwrap();
        let loaded = store.load().unwrap();
        assert!(loaded.recovered);
        assert!(loaded.state.sessions.is_empty());
        assert!(std::fs::read_dir(dir.path())
            .unwrap()
            .flatten()
            .any(|entry| entry.file_name().to_string_lossy().contains("corrupt")));
    }
}
