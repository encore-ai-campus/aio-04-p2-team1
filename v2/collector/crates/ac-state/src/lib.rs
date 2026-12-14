//! Per-source collector state with atomic writes and a single-instance lock.

use std::collections::{BTreeMap, VecDeque};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

pub const STATE_SCHEMA: u32 = 1;
pub const MAX_DEDUPE: usize = 2_000;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct SessionTrack {
    pub seq: i64,
    pub signature: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub project: String,
    #[serde(default)]
    pub model: String,
    #[serde(default)]
    pub requested_model: String,
    pub tokens_in: Option<i64>,
    pub tokens_out: Option<i64>,
    pub requests: Option<i64>,
    pub tool_calls: Option<i64>,
    pub ended: bool,
    pub last_emit_at: Option<DateTime<Utc>>,
    /// task_snapshot dedupe 지문 — specs/014-agent-task-list.
    /// 가산적 선택 필드라 STATE_SCHEMA bump 없이 구버전 state JSON과 호환된다
    /// (plan.md 수집기 구현 제약 4). None은 한 번도 발행한 적 없음.
    #[serde(default)]
    pub task_fingerprint: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SourceState {
    pub schema: u32,
    pub source: String,
    pub epoch: String,
    pub updated_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub sessions: BTreeMap<String, SessionTrack>,
    #[serde(default)]
    pub dedupe: VecDeque<String>,
    #[serde(default)]
    pub skill_sync_hash: Option<String>,
    #[serde(default)]
    pub emitted_steps: VecDeque<String>,
}

impl SourceState {
    pub fn new(source: &str, epoch: impl Into<String>) -> Self {
        Self {
            schema: STATE_SCHEMA,
            source: source.into(),
            epoch: epoch.into(),
            updated_at: None,
            sessions: BTreeMap::new(),
            dedupe: VecDeque::new(),
            skill_sync_hash: None,
            emitted_steps: VecDeque::new(),
        }
    }

    pub fn remember(&mut self, event_id: String) {
        self.dedupe.push_back(event_id);
        while self.dedupe.len() > MAX_DEDUPE {
            self.dedupe.pop_front();
        }
    }

    pub fn seen(&self, event_id: &str) -> bool {
        self.dedupe.iter().any(|id| id == event_id)
    }

    /// run_step은 seq가 매번 달라지므로 (step_key,status)로 별도 중복 제거한다.
    pub fn seen_step(&self, key: &str) -> bool {
        self.emitted_steps.iter().any(|id| id == key)
    }

    pub fn remember_step(&mut self, key: String) {
        self.emitted_steps.push_back(key);
        while self.emitted_steps.len() > MAX_DEDUPE {
            self.emitted_steps.pop_front();
        }
    }
}

#[derive(Debug)]
pub struct LoadedState {
    pub state: SourceState,
    /// 손상/미래 스키마로 백업 후 새로 시작했는지.
    pub recovered: bool,
}

#[derive(Debug, Clone)]
pub struct StateStore {
    dir: PathBuf,
}

impl StateStore {
    pub fn new(dir: impl Into<PathBuf>) -> Self {
        Self { dir: dir.into() }
    }

    pub fn dir(&self) -> &Path {
        &self.dir
    }

    fn path(&self, source: &str) -> PathBuf {
        self.dir.join(format!("{source}.json"))
    }

    pub fn load(&self, source: &str, epoch: &str) -> std::io::Result<LoadedState> {
        let path = self.path(source);
        let text = match fs::read_to_string(&path) {
            Ok(text) => text,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Ok(LoadedState {
                    state: SourceState::new(source, epoch),
                    recovered: false,
                });
            }
            Err(err) => return Err(err),
        };
        match serde_json::from_str::<SourceState>(&text) {
            Ok(state) if state.schema <= STATE_SCHEMA => Ok(LoadedState {
                state,
                recovered: false,
            }),
            _ => {
                backup(&path);
                Ok(LoadedState {
                    state: SourceState::new(source, epoch),
                    recovered: true,
                })
            }
        }
    }

    /// temp + fsync + rename. 실패 시 기존 파일은 그대로 남는다.
    pub fn save(&self, state: &mut SourceState) -> std::io::Result<()> {
        state.updated_at = Some(Utc::now());
        fs::create_dir_all(&self.dir)?;
        let path = self.path(&state.source);
        let tmp = path.with_extension("json.tmp");
        {
            let mut file = File::create(&tmp)?;
            serde_json::to_writer_pretty(&mut file, state)?;
            file.write_all(b"\n")?;
            file.sync_all()?;
        }
        replace(&tmp, &path)?;
        Ok(())
    }
}

fn backup(path: &Path) {
    let stamp = Utc::now().format("%Y%m%dT%H%M%SZ");
    let target = path.with_extension(format!("corrupt-{stamp}"));
    if let Err(err) = fs::rename(path, &target) {
        tracing::warn!(path = %path.display(), error = %err, "state backup rename failed");
    }
}

#[cfg(not(windows))]
fn replace(from: &Path, to: &Path) -> std::io::Result<()> {
    fs::rename(from, to)
}

#[cfg(windows)]
fn replace(from: &Path, to: &Path) -> std::io::Result<()> {
    // Windows rename은 대상이 있으면 실패한다 — 원자성은 포기하고 교체한다.
    // 삭제 실패(NotFound 제외)는 전파 — credential.rs의 replace와 동일 규칙.
    match fs::remove_file(to) {
        Ok(()) => {}
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => return Err(err),
    }
    fs::rename(from, to)
}

/// 프로세스 수명 동안 유지해야 하는 단일 인스턴스 락.
pub struct InstanceLock {
    _file: File,
}

impl InstanceLock {
    pub fn acquire(dir: &Path) -> std::io::Result<Option<Self>> {
        fs::create_dir_all(dir)?;
        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(dir.join(".lock"))?;
        match fs2::FileExt::try_lock_exclusive(&file) {
            Ok(()) => Ok(Some(Self { _file: file })),
            Err(_) => Ok(None),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn save_and_load_roundtrip() {
        let dir = tempfile::tempdir().unwrap();
        let store = StateStore::new(dir.path());
        let mut state = SourceState::new("claude", "epoch-1");
        state.sessions.insert(
            "sess".into(),
            SessionTrack {
                seq: 3,
                signature: "running".into(),
                ..Default::default()
            },
        );
        store.save(&mut state).unwrap();

        let loaded = store.load("claude", "epoch-2").unwrap();
        assert!(!loaded.recovered);
        assert_eq!(loaded.state.sessions["sess"].seq, 3);
        assert_eq!(loaded.state.epoch, "epoch-1");
    }

    #[test]
    fn corrupt_file_is_backed_up_and_reset() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("claude.json"), "{not json").unwrap();
        let store = StateStore::new(dir.path());
        let loaded = store.load("claude", "epoch").unwrap();
        assert!(loaded.recovered);
        assert_eq!(loaded.state.sessions.len(), 0);
        let backups: Vec<_> = fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains("corrupt"))
            .collect();
        assert_eq!(backups.len(), 1);
    }

    #[test]
    fn session_track_without_task_fingerprint_deserializes() {
        // 구버전 state JSON(필드 부재)과 호환 — 가산적 선택 필드라 schema bump 없음.
        let json = r#"{"seq":1,"signature":"s","tokens_in":null,"tokens_out":null,"requests":null,"tool_calls":null,"ended":false,"last_emit_at":null}"#;
        let track: SessionTrack = serde_json::from_str(json).unwrap();
        assert_eq!(track.task_fingerprint, None);
        let roundtrip = serde_json::to_string(&track).unwrap();
        let back: SessionTrack = serde_json::from_str(&roundtrip).unwrap();
        assert_eq!(back.task_fingerprint, None);
    }

    #[test]
    fn dedupe_is_bounded() {
        let mut state = SourceState::new("claude", "epoch");
        for i in 0..(MAX_DEDUPE + 10) {
            state.remember(format!("id-{i}"));
        }
        assert_eq!(state.dedupe.len(), MAX_DEDUPE);
        assert!(state.seen(&format!("id-{}", MAX_DEDUPE + 9)));
        assert!(!state.seen("id-0"));
    }

    #[test]
    fn second_instance_lock_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let first = InstanceLock::acquire(dir.path()).unwrap();
        assert!(first.is_some());
        let second = InstanceLock::acquire(dir.path()).unwrap();
        assert!(second.is_none());
        drop(first);
        assert!(InstanceLock::acquire(dir.path()).unwrap().is_some());
    }
}
