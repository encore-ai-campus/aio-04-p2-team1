//! 수집 커서·마크 영속 상태 — 재시작 후 중복 전송 없이 이어가기.
//!
//! Python `connector/collector_common.py`의 `CollectorState`/`load_state`/
//! `save_state`/`_signature`를 단순화한 계약:
//! - `marks`: 소스별 "마지막으로 본 내용" 마크(결정적 dedupe용)
//! - `cursors`: 소스별 바이트/행 커서
//!
//! 저장은 항상 `.tmp` 쓰기 후 rename — 중간 실패가 기존 상태를 깨지 않는다.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// 상태 파일 버전. 포맷이 바뀌면 올린다.
const STATE_VERSION: u32 = 1;

/// 마크/커서 영속 상태.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CollectorState {
    pub marks: BTreeMap<String, String>,
    pub cursors: BTreeMap<String, u64>,
}

#[derive(Serialize, Deserialize)]
struct Persisted {
    version: u32,
    #[serde(default)]
    marks: BTreeMap<String, String>,
    #[serde(default)]
    cursors: BTreeMap<String, u64>,
}

#[derive(Serialize)]
struct PersistedRef<'a> {
    version: u32,
    marks: &'a BTreeMap<String, String>,
    cursors: &'a BTreeMap<String, u64>,
}

impl CollectorState {
    pub fn new() -> Self {
        Self::default()
    }

    /// 파일 없음/읽기 실패/JSON 손상/타입 불일치 → 빈 상태(예외 전파 금지).
    pub fn load(path: &Path) -> Self {
        let Ok(text) = std::fs::read_to_string(path) else {
            return Self::new();
        };
        match serde_json::from_str::<Persisted>(&text) {
            Ok(p) => Self {
                marks: p.marks,
                cursors: p.cursors,
            },
            Err(_) => Self::new(),
        }
    }

    /// `.tmp` 쓰기 + rename 원자적 저장.
    pub fn save_atomic(&self, path: &Path) -> anyhow::Result<()> {
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let data = serde_json::to_vec(&PersistedRef {
            version: STATE_VERSION,
            marks: &self.marks,
            cursors: &self.cursors,
        })?;
        let mut tmp_name = path.as_os_str().to_os_string();
        tmp_name.push(".tmp");
        let tmp = PathBuf::from(tmp_name);
        std::fs::write(&tmp, &data)?;
        std::fs::rename(&tmp, path)?;
        Ok(())
    }

    /// 변경 감지용 시그니처 — 내용이 같으면 같고, 하나라도 바뀌면 다르다.
    /// 토큰/시각 같은 비결정 값은 포함하지 않는다.
    pub fn signature(&self) -> String {
        let mut hasher = Sha256::new();
        for (k, v) in &self.marks {
            hasher.update(b"m\0");
            hasher.update(k.as_bytes());
            hasher.update(b"\0");
            hasher.update(v.as_bytes());
            hasher.update(b"\0");
        }
        for (k, v) in &self.cursors {
            hasher.update(b"c\0");
            hasher.update(k.as_bytes());
            hasher.update(b"\0");
            hasher.update(v.to_string().as_bytes());
            hasher.update(b"\0");
        }
        hex::encode(hasher.finalize())[..32].to_string()
    }
}

// `Default`가 이미 있으므로 `new()`는 그 별칭이다.
