//! 스킬 인벤토리 스캔·동기화·액션 실행 — `connectors/self/skills*` 계약.
//!
//! Python 원본(`connector/skill_inventory.py`, `skill_actions.py`,
//! `skill_ops.py`)의 스캔·경로 안전·claim/result 흐름을 옮겼다.
//!
//! 절대 원칙:
//! - 스킬 디렉터리 밖으로 나가는 경로는 파일 작업 **전에** 거부한다
//!   (단일 세그먼트 이름 + 정규화된 루트 부모 검사).
//! - `AGENTCENTER_ALLOW_SKILL_MUTATIONS=false`면 install/delete는 로컬
//!   변이를 하지 않고 `Failed { error: "mutations disabled" }`로 끝난다.
//! - 심볼릭 링크는 따라가지도, 설치/해시 대상으로 삼지도 않는다.
//! - 레포 코드는 실행하지 않는다 — install은 `source_ref` 로컬 트리를
//!   복사만 한다(네트워크 fetch는 이 모듈 범위 밖).

use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{bail, Result};
use regex::Regex;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::config::Config;
use crate::events::now_iso;
use crate::http::PostOutcome;
use crate::sources::home_dir;

/// 스킬 스캔 루트 목록 env — `os.pathsep` 구분, `id=/path` 또는 bare 경로.
pub const SKILL_DIRS_ENV: &str = "AGENTCENTER_SKILL_DIRS";
/// 설치 기본 루트 env.
pub const SKILLS_DIR_ENV: &str = "AGENTCENTER_SKILLS_DIR";
/// 로컬 변이 허용 스위치 env — `false`일 때 install/delete를 거부한다.
pub const ALLOW_MUTATIONS_ENV: &str = "AGENTCENTER_ALLOW_SKILL_MUTATIONS";

const SYNC_PATH: &str = "/api/v1/connectors/self/skills/sync";
const ACTIONS_PATH: &str = "/api/v1/connectors/self/skill-actions";

const TIMEOUT: Duration = Duration::from_secs(30);
const MAX_BODY_BYTES: u64 = 4 * 1024 * 1024;
const SKILL_MD_MAX_BYTES: u64 = 200 * 1024;
const TREE_MAX_FILES: usize = 20_000;
const TREE_MAX_BYTES: u64 = 256 * 1024 * 1024;
const SCAN_MAX_FILES: usize = 500;
const SCAN_FILE_MAX_BYTES: u64 = 256 * 1024;
const FINDINGS_MAX: usize = 200;

/// 인벤토리 1행 — 서버 `skills/sync` payload와 같은 필드명.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SkillEntry {
    pub name: String,
    /// 루트 기준 상대 경로 (`<name>` 또는 `.disabled/<name>`).
    pub path: String,
    pub version: Option<String>,
    pub description: Option<String>,
    /// SKILL.md + 동봉 파일 집합의 sha256 hex.
    pub content_hash: String,
    /// 스캔 루트(소스) 식별자 — 루트 경로 문자열.
    pub source: String,
}

/// 로컬 스킬 인벤토리.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Inventory {
    pub entries: Vec<SkillEntry>,
    pub scanned_at: String,
}

impl Inventory {
    /// 각 루트의 직계 자식 디렉터리를 스킬로 스캔한다.
    ///
    /// 존재하지 않거나 읽을 수 없는 루트는 건너뛴다(Python
    /// `scan_source`의 `reachable=false`와 같은 fail-safe). `.disabled`
    /// 자식은 `path=".disabled/<name>"`으로 포함한다.
    pub fn scan(roots: &[PathBuf]) -> Result<Inventory> {
        let mut entries = Vec::new();
        for root in roots {
            scan_root(root, &mut entries);
        }
        Ok(Inventory {
            entries,
            scanned_at: now_iso(),
        })
    }

    /// 서버 payload — `{scanned_at, entries:[...]}`.
    pub fn to_json(&self) -> Value {
        let entries: Vec<Value> = self.entries.iter().map(SkillEntry::to_json).collect();
        json!({ "scanned_at": self.scanned_at, "entries": entries })
    }
}

impl SkillEntry {
    fn to_json(&self) -> Value {
        json!({
            "name": self.name,
            "path": self.path,
            "version": self.version,
            "description": self.description,
            "content_hash": self.content_hash,
            "source": self.source,
        })
    }
}

/// 스킬 액션 종류.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SkillActionKind {
    Install,
    Delete,
    Scan,
}

impl SkillActionKind {
    fn parse(raw: &str) -> Option<Self> {
        match raw {
            "install" => Some(Self::Install),
            "delete" => Some(Self::Delete),
            "scan" => Some(Self::Scan),
            _ => None,
        }
    }
}

/// 서버가 큐잉한 액션 1건.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SkillAction {
    pub action_id: String,
    pub kind: SkillActionKind,
    pub skill: String,
    /// install 원본(로컬 디렉터리 경로) — delete/scan에서는 무시.
    pub source_ref: Option<String>,
}

/// 액션 실행 결과.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OpOutcome {
    Done { detail: String },
    Failed { error: String },
}

impl OpOutcome {
    fn failed(error: impl Into<String>) -> Self {
        Self::Failed {
            error: error.into(),
        }
    }
}

/// 기본 스캔 루트 — Python `_default_skill_dirs`와 같은 순서/경로.
pub fn default_roots() -> Vec<PathBuf> {
    if let Ok(raw) = std::env::var(SKILL_DIRS_ENV) {
        if !raw.trim().is_empty() {
            return parse_roots(&raw);
        }
    }
    let project = std::env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join(".devin/skills");
    vec![
        home_root(".agents/skills"),
        home_root(".claude/skills"),
        home_root(".codex/skills"),
        home_root(".config/devin/skills"),
        project,
    ]
}

/// 기본 설치 루트 — `AGENTCENTER_SKILLS_DIR` 또는 `~/.agents/skills`.
pub fn default_skills_dir() -> PathBuf {
    env_root(SKILLS_DIR_ENV, ".agents/skills")
}

/// `AGENTCENTER_SKILL_DIRS` 문자열을 경로 목록으로 파싱한다.
fn parse_roots(raw: &str) -> Vec<PathBuf> {
    let sep = if cfg!(windows) { ';' } else { ':' };
    raw.split(sep)
        .map(str::trim)
        .filter(|entry| !entry.is_empty())
        .map(|entry| match entry.split_once('=') {
            Some((_, path)) => expand_tilde(path.trim()),
            None => expand_tilde(entry),
        })
        .collect()
}

fn env_root(var: &str, default_rel: &str) -> PathBuf {
    if let Some(raw) = std::env::var_os(var) {
        if !raw.is_empty() {
            return PathBuf::from(raw);
        }
    }
    home_root(default_rel)
}

fn home_root(default_rel: &str) -> PathBuf {
    match home_dir() {
        Ok(home) => home.join(default_rel),
        Err(_) => PathBuf::from(default_rel),
    }
}

fn expand_tilde(raw: &str) -> PathBuf {
    if let Some(rest) = raw.strip_prefix("~/") {
        if let Ok(home) = home_dir() {
            return home.join(rest);
        }
    }
    PathBuf::from(raw)
}

// ---------------------------------------------------------------------------
// 스캔
// ---------------------------------------------------------------------------

fn scan_root(root: &Path, out: &mut Vec<SkillEntry>) {
    let Ok(read) = fs::read_dir(root) else {
        return;
    };
    let mut children: Vec<PathBuf> = read
        .filter_map(|entry| entry.ok())
        .map(|e| e.path())
        .collect();
    children.sort();

    for child in &children {
        let Some(name) = file_name(child) else {
            continue;
        };
        if name.starts_with('.') || !is_real_dir(child) {
            continue;
        }
        let entry = scan_skill_dir(child, &name, &name, root);
        out.push(entry);
    }

    let disabled = root.join(".disabled");
    if !is_real_dir(&disabled) {
        return;
    }
    let Ok(read) = fs::read_dir(&disabled) else {
        return;
    };
    let mut children: Vec<PathBuf> = read
        .filter_map(|entry| entry.ok())
        .map(|e| e.path())
        .collect();
    children.sort();
    for child in &children {
        let Some(name) = file_name(child) else {
            continue;
        };
        if !is_real_dir(child) {
            continue;
        }
        let rel = format!(".disabled/{name}");
        out.push(scan_skill_dir(child, &name, &rel, root));
    }
}

fn scan_skill_dir(dir: &Path, name: &str, path: &str, root: &Path) -> SkillEntry {
    let (version, description) = read_frontmatter_fields(dir);
    SkillEntry {
        name: name.to_string(),
        path: path.to_string(),
        version,
        description,
        content_hash: hash_dir(dir),
        source: root.to_string_lossy().into_owned(),
    }
}

/// SKILL.md 선두 frontmatter에서 version/description을 꺼낸다.
fn read_frontmatter_fields(dir: &Path) -> (Option<String>, Option<String>) {
    let md = dir.join("SKILL.md");
    if !is_real_file(&md) {
        return (None, None);
    }
    let Ok(file) = fs::File::open(&md) else {
        return (None, None);
    };
    let mut buf = Vec::new();
    if file
        .take(SKILL_MD_MAX_BYTES + 1)
        .read_to_end(&mut buf)
        .is_err()
    {
        return (None, None);
    }
    let text = String::from_utf8_lossy(&buf);
    parse_frontmatter(&text)
}

/// 관대한 프론트매터 파서 — `---` 블록의 `key: value` 라인만 본다.
fn parse_frontmatter(text: &str) -> (Option<String>, Option<String>) {
    let mut lines = text.lines();
    if lines.next().map(str::trim_end) != Some("---") {
        return (None, None);
    }
    let mut pairs: Vec<(String, String)> = Vec::new();
    for line in lines {
        let line = line.trim_end();
        if line.trim_end() == "---" {
            break;
        }
        let Some((key, value)) = line.split_once(':') else {
            continue;
        };
        let key = key.trim();
        if key.is_empty()
            || key.starts_with('-')
            || !key
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-'))
        {
            continue;
        }
        let value = value.trim().trim_matches(|c| c == '"' || c == '\'');
        if !value.is_empty() {
            pairs.push((key.to_string(), value.to_string()));
        }
    }
    let get = |keys: &[&str]| {
        keys.iter()
            .find_map(|key| pairs.iter().find(|(k, _)| k == key).map(|(_, v)| v.clone()))
    };
    (get(&["version"]), get(&["description", "summary", "desc"]))
}

/// 디렉터리 트리 파일 집합 해시 — 상대 경로 + 내용, 경로 정렬.
fn hash_dir(root: &Path) -> String {
    let mut files: Vec<(String, PathBuf)> = Vec::new();
    collect_hash_files(root, root, 0, &mut files);
    files.sort_by(|a, b| a.0.cmp(&b.0));

    let mut hasher = Sha256::new();
    for (rel, path) in files {
        let Ok(data) = fs::read(&path) else {
            continue;
        };
        hasher.update((rel.len() as u64).to_le_bytes());
        hasher.update(rel.as_bytes());
        hasher.update((data.len() as u64).to_le_bytes());
        hasher.update(&data);
    }
    hex::encode(hasher.finalize())
}

fn collect_hash_files(root: &Path, dir: &Path, depth: usize, out: &mut Vec<(String, PathBuf)>) {
    if depth > 16 || out.len() >= TREE_MAX_FILES {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.filter_map(|e| e.ok()) {
        let path = entry.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        if meta.is_dir() {
            collect_hash_files(root, &path, depth + 1, out);
        } else if meta.is_file() {
            if let Ok(rel) = path.strip_prefix(root) {
                out.push((rel.to_string_lossy().replace('\\', "/"), path.clone()));
            }
        }
    }
}

// ---------------------------------------------------------------------------
// 액션 폴링 / claim / 결과 보고 / sync
// ---------------------------------------------------------------------------

/// pending 액션 목록 — `GET /skill-actions`의 `items` 배열.
pub fn poll_actions(cfg: &Config) -> Result<Vec<SkillAction>> {
    let resp = send(cfg, HttpMethod::Get, ACTIONS_PATH, None)?;
    if !(200..300).contains(&resp.status) {
        bail!("skill actions: HTTP {}", resp.status);
    }
    let value: Value = serde_json::from_str(&resp.body)
        .map_err(|err| anyhow::anyhow!("skill actions: invalid json: {err}"))?;
    let items = value
        .get("items")
        .or_else(|| value.get("actions"))
        .and_then(Value::as_array);
    let Some(items) = items else {
        return Ok(Vec::new());
    };
    let mut actions = Vec::new();
    for item in items {
        let Some(action_id) = str_field(item, &["id", "action_id"]) else {
            continue;
        };
        let Some(kind) = str_field(item, &["action", "kind"]).and_then(SkillActionKind::parse)
        else {
            continue;
        };
        let skill = str_field(item, &["skill", "repo_full_name", "name"]).unwrap_or_default();
        let source_ref = str_field(item, &["source_ref"])
            .or_else(|| str_field(item, &["repo_full_name"]))
            .filter(|raw| *raw != skill);
        actions.push(SkillAction {
            action_id: action_id.to_string(),
            kind,
            skill: skill.to_string(),
            source_ref: source_ref.map(str::to_string),
        });
    }
    Ok(actions)
}

/// CAS claim — 2xx면 true. 이미 다른 실행자가 잡았으면 false.
pub fn claim_action(cfg: &Config, action_id: &str) -> Result<bool> {
    if !safe_id(action_id) {
        bail!("invalid action id");
    }
    let path = format!("{ACTIONS_PATH}/{action_id}/claim");
    let resp = send(cfg, HttpMethod::Post, &path, Some(json!({})))?;
    Ok((200..300).contains(&resp.status))
}

/// 실행 결과를 `{path}/{id}/result`로 보고한다.
///
/// `path`는 엔드포인트 base(`.../skill-actions` 또는 `.../skill-ops`).
/// status 값은 Python 계약을 따른다: action이면 `succeeded`/`failed`,
/// op이면 `done`/`failed`.
pub fn post_result(cfg: &Config, path: &str, id: &str, outcome: &OpOutcome) -> PostOutcome {
    if !safe_id(id) {
        return PostOutcome::Rejected {
            status: 0,
            body: "invalid action id".to_string(),
        };
    }
    let base = path.trim_end_matches('/');
    let url_path = format!("{base}/{id}/result");
    let done_status = if base.ends_with("skill-ops") {
        "done"
    } else {
        "succeeded"
    };
    let payload = match outcome {
        OpOutcome::Done { detail } => json!({
            "status": done_status,
            "result": { "detail": detail },
        }),
        OpOutcome::Failed { error } => json!({
            "status": "failed",
            "error": error,
        }),
    };
    match send(cfg, HttpMethod::Post, &url_path, Some(payload)) {
        Ok(resp) => classify(resp.status, resp.body),
        Err(err) => PostOutcome::Retryable {
            status: None,
            error: err.to_string(),
        },
    }
}

/// 인벤토리를 `POST /skills/sync`로 push한다.
pub fn sync(cfg: &Config, inv: &Inventory) -> PostOutcome {
    match send(cfg, HttpMethod::Post, SYNC_PATH, Some(inv.to_json())) {
        Ok(resp) => classify(resp.status, resp.body),
        Err(err) => PostOutcome::Retryable {
            status: None,
            error: err.to_string(),
        },
    }
}

// ---------------------------------------------------------------------------
// 액션 실행
// ---------------------------------------------------------------------------

/// 액션 1건 실행. 경로 검증 → 변이 스위치 → 파일 작업 순서.
pub fn apply_action(cfg: &Config, a: &SkillAction, roots: &[PathBuf]) -> OpOutcome {
    let _ = cfg; // 현재 실행은 로컬 FS만 사용한다(네트워크 fetch 없음).
    if !valid_skill_name(&a.skill) {
        return OpOutcome::failed(format!("invalid skill name: {}", a.skill));
    }
    match a.kind {
        SkillActionKind::Scan => scan_action(a, roots),
        SkillActionKind::Install | SkillActionKind::Delete => {
            if roots.is_empty() {
                return OpOutcome::failed("no skill roots");
            }
            if mutations_disabled() {
                return OpOutcome::failed("mutations disabled");
            }
            match a.kind {
                SkillActionKind::Install => install_action(a, roots),
                _ => delete_action(a, roots),
            }
        }
    }
}

fn mutations_disabled() -> bool {
    std::env::var(ALLOW_MUTATIONS_ENV)
        .map(|value| value.eq_ignore_ascii_case("false"))
        .unwrap_or(false)
}

fn delete_action(a: &SkillAction, roots: &[PathBuf]) -> OpOutcome {
    for root in roots {
        let Ok(base) = fs::canonicalize(root) else {
            continue;
        };
        let disabled = base.join(".disabled");
        for (dir, rel_prefix) in [(&base, ""), (&disabled, ".disabled")] {
            // `.disabled` 자체가 심볼릭 링크면 canonicalize 결과가 base 밖이다.
            let Ok(resolved_dir) = fs::canonicalize(dir) else {
                continue;
            };
            if resolved_dir != base && resolved_dir != base.join(".disabled") {
                continue;
            }
            let target = dir.join(&a.skill);
            let Ok(meta) = fs::symlink_metadata(&target) else {
                continue;
            };
            let rel = if rel_prefix.is_empty() {
                a.skill.clone()
            } else {
                format!("{rel_prefix}/{}", a.skill)
            };
            let removed = if meta.file_type().is_symlink() || meta.is_file() {
                fs::remove_file(&target)
            } else if meta.is_dir() {
                fs::remove_dir_all(&target)
            } else {
                continue;
            };
            return match removed {
                Ok(()) => OpOutcome::Done {
                    detail: format!("deleted {rel}"),
                },
                Err(err) => OpOutcome::failed(format!("delete failed: {err}")),
            };
        }
    }
    OpOutcome::Done {
        detail: format!("deleted=false skill={}", a.skill),
    }
}

fn install_action(a: &SkillAction, roots: &[PathBuf]) -> OpOutcome {
    let Some(source) = a.source_ref.as_deref() else {
        return OpOutcome::failed("install requires source_ref");
    };
    let skill_root = match find_skill_root(Path::new(source)) {
        Ok(path) => path,
        Err(err) => return OpOutcome::failed(err),
    };
    let mut last_error = String::new();
    for root in roots {
        if let Err(err) = fs::create_dir_all(root) {
            last_error = format!("create root failed: {err}");
            continue;
        }
        let Ok(base) = fs::canonicalize(root) else {
            last_error = "root is not a directory".to_string();
            continue;
        };
        let target = base.join(&a.skill);
        if target.parent() != Some(base.as_path()) {
            last_error = "target escapes skill root".to_string();
            continue;
        }
        let staging = base.join(format!(".skill-install-{}-{}", std::process::id(), nanos()));
        if let Err(err) = fs::create_dir(&staging) {
            last_error = format!("staging failed: {err}");
            continue;
        }
        match copy_tree(&skill_root, &staging) {
            Ok(0) => {
                let _ = fs::remove_dir_all(&staging);
                return OpOutcome::failed("skill source contains no files");
            }
            Ok(files) => {
                // rename을 먼저 시도한다 — 실패 시에만 기존 대상을 지우고 재시도.
                // (Windows rename은 기존 대상을 덮어쓰지 못한다.) 지우기 전에
                // rename을 시도해야 rename 실패가 기존 설치를 파괴하지 않는다.
                let renamed = fs::rename(&staging, &target).or_else(|_| {
                    remove_if_exists(&target)?;
                    fs::rename(&staging, &target)
                });
                match renamed {
                    Ok(()) => {
                        return OpOutcome::Done {
                            detail: format!("installed {} files={files}", a.skill),
                        }
                    }
                    Err(err) => {
                        let _ = fs::remove_dir_all(&staging);
                        last_error = format!("install failed: {err}");
                    }
                }
            }
            Err(err) => {
                let _ = fs::remove_dir_all(&staging);
                return OpOutcome::failed(err);
            }
        }
    }
    if last_error.is_empty() {
        last_error = "no usable skill root".to_string();
    }
    OpOutcome::failed(last_error)
}

fn scan_action(a: &SkillAction, roots: &[PathBuf]) -> OpOutcome {
    let Some(dir) = find_installed(roots, &a.skill) else {
        return OpOutcome::failed(format!("skill not found: {}", a.skill));
    };
    let (files_scanned, findings) = scan_text_files(&dir);
    let detail = json!({
        "skill": a.skill,
        "path": dir.to_string_lossy(),
        "files_scanned": files_scanned,
        "findings": findings,
    });
    OpOutcome::Done {
        detail: detail.to_string(),
    }
}

/// 설치본 탐색 — `<root>/<name>` 우선, 없으면 `<root>/.disabled/<name>`.
fn find_installed(roots: &[PathBuf], name: &str) -> Option<PathBuf> {
    for root in roots {
        let Ok(base) = fs::canonicalize(root) else {
            continue;
        };
        for dir in [base.clone(), base.join(".disabled")] {
            let Ok(resolved_dir) = fs::canonicalize(&dir) else {
                continue;
            };
            if resolved_dir != base && resolved_dir != base.join(".disabled") {
                continue;
            }
            let target = dir.join(name);
            if is_real_dir(&target) {
                return Some(target);
            }
        }
    }
    None
}

/// SKILL.md를 포함하는 가장 얕은 디렉터리 — 심볼릭 링크는 따라가지 않는다.
fn find_skill_root(source: &Path) -> std::result::Result<PathBuf, String> {
    let meta =
        fs::symlink_metadata(source).map_err(|err| format!("skill source not found: {err}"))?;
    if meta.file_type().is_symlink() {
        return Err("skill source must not be a symlink".to_string());
    }
    if !meta.is_dir() {
        return Err("skill source must be a directory".to_string());
    }
    let source_abs =
        fs::canonicalize(source).map_err(|err| format!("skill source resolve failed: {err}"))?;
    let mut candidates: Vec<(usize, PathBuf)> = Vec::new();
    collect_skill_roots(&source_abs, 0, &mut candidates);
    candidates.sort_by_key(|(depth, _)| *depth);
    let Some((_, root)) = candidates.into_iter().next() else {
        return Err("skill source does not contain SKILL.md".to_string());
    };
    let resolved =
        fs::canonicalize(&root).map_err(|err| format!("skill root resolve failed: {err}"))?;
    if !resolved.starts_with(&source_abs) {
        return Err("skill root escapes source".to_string());
    }
    Ok(root)
}

fn collect_skill_roots(dir: &Path, depth: usize, out: &mut Vec<(usize, PathBuf)>) {
    if depth > 3 {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut items: Vec<PathBuf> = entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
    items.sort();
    let has_skill_md = items
        .iter()
        .any(|path| path.file_name() == Some(OsStr::new("SKILL.md")) && is_real_file(path));
    if has_skill_md {
        out.push((depth, dir.to_path_buf()));
        return;
    }
    for path in items {
        if path.file_name() == Some(OsStr::new(".git"))
            || path.file_name() == Some(OsStr::new("node_modules"))
        {
            continue;
        }
        if is_real_dir(&path) {
            collect_skill_roots(&path, depth + 1, out);
        }
    }
}

/// 트리 복사 — 심볼릭 링크·`.git` 제외, 파일 수/바이트 상한.
fn copy_tree(src: &Path, dst: &Path) -> std::result::Result<usize, String> {
    let mut stack = vec![(src.to_path_buf(), dst.to_path_buf())];
    let mut files = 0usize;
    let mut total = 0u64;
    while let Some((dir, outdir)) = stack.pop() {
        let entries =
            fs::read_dir(&dir).map_err(|err| format!("read {} failed: {err}", dir.display()))?;
        let mut items: Vec<PathBuf> = entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
        items.sort();
        for path in items {
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.file_type().is_symlink() {
                continue;
            }
            let Some(name) = path.file_name() else {
                continue;
            };
            if name == OsStr::new(".git") {
                continue;
            }
            let target = outdir.join(name);
            if meta.is_dir() {
                fs::create_dir(&target).map_err(|err| format!("copy dir failed: {err}"))?;
                stack.push((path, target));
            } else if meta.is_file() {
                files += 1;
                if files > TREE_MAX_FILES {
                    return Err("skill tree exceeds file count limit".to_string());
                }
                total += meta.len();
                if total > TREE_MAX_BYTES {
                    return Err("skill tree exceeds size limit".to_string());
                }
                fs::copy(&path, &target).map_err(|err| format!("copy file failed: {err}"))?;
            }
        }
    }
    Ok(files)
}

fn remove_if_exists(target: &Path) -> std::io::Result<()> {
    let Ok(meta) = fs::symlink_metadata(target) else {
        return Ok(());
    };
    if meta.file_type().is_symlink() || meta.is_file() {
        fs::remove_file(target)
    } else if meta.is_dir() {
        fs::remove_dir_all(target)
    } else {
        Ok(())
    }
}

fn nanos() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|delta| delta.as_nanos())
        .unwrap_or(0)
}

// ---------------------------------------------------------------------------
// 정적 스캔
// ---------------------------------------------------------------------------

type ScanRule = (&'static str, &'static str, Regex);

static SCAN_RULES: LazyLock<Vec<ScanRule>> = LazyLock::new(|| {
    vec![
        (
            "secret-private-key",
            "high",
            Regex::new(r"-----BEGIN [A-Z ]*PRIVATE KEY-----").expect("pem regex"),
        ),
        (
            "secret-token",
            "high",
            Regex::new(r"(?:ghp_|github_pat_|sk-)[A-Za-z0-9_]{20,}").expect("token regex"),
        ),
        (
            "danger-download-exec",
            "high",
            Regex::new(r"(?i)\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b")
                .expect("curl pipe regex"),
        ),
        (
            "danger-eval",
            "high",
            Regex::new(r#"\beval\s+[`'"]?\$\("#).expect("eval regex"),
        ),
        (
            "danger-reverse-shell",
            "high",
            Regex::new(r"(?i)(?:nc|ncat|netcat)\b[^\n]*-[a-zA-Z]*e\b|/dev/tcp/|bash\s+-i\b")
                .expect("reverse shell regex"),
        ),
    ]
});

fn scan_text_files(root: &Path) -> (usize, Vec<Value>) {
    let mut findings = Vec::new();
    let mut scanned = 0usize;
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        if scanned >= SCAN_MAX_FILES || findings.len() >= FINDINGS_MAX {
            break;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        let mut items: Vec<PathBuf> = entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
        items.sort();
        for path in items {
            if scanned >= SCAN_MAX_FILES || findings.len() >= FINDINGS_MAX {
                break;
            }
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.file_type().is_symlink() {
                continue;
            }
            if meta.is_dir() {
                if path.file_name() != Some(OsStr::new(".git"))
                    && path.file_name() != Some(OsStr::new("node_modules"))
                {
                    stack.push(path);
                }
                continue;
            }
            if !meta.is_file() || meta.len() > SCAN_FILE_MAX_BYTES {
                continue;
            }
            let Ok(data) = fs::read(&path) else {
                continue;
            };
            if data[..data.len().min(8192)].contains(&0) {
                continue;
            }
            scanned += 1;
            let text = String::from_utf8_lossy(&data);
            let rel = path
                .strip_prefix(root)
                .map(|p| p.to_string_lossy().replace('\\', "/"))
                .unwrap_or_else(|_| path.to_string_lossy().into_owned());
            let mut seen: Vec<&'static str> = Vec::new();
            for (rule, severity, pattern) in SCAN_RULES.iter() {
                let hit = text.lines().any(|line| pattern.is_match(line));
                if hit && !seen.contains(rule) {
                    seen.push(rule);
                    findings.push(json!({
                        "severity": severity,
                        "rule": rule,
                        "file": rel,
                        "line_hint": line_hint(&text, pattern),
                    }));
                    if findings.len() >= FINDINGS_MAX {
                        break;
                    }
                }
            }
        }
    }
    (scanned, findings)
}

fn line_hint(text: &str, pattern: &Regex) -> usize {
    text.lines()
        .position(|line| pattern.is_match(line))
        .map(|index| index + 1)
        .unwrap_or(1)
}

// ---------------------------------------------------------------------------
// HTTP
// ---------------------------------------------------------------------------

enum HttpMethod {
    Get,
    Post,
}

struct RawResponse {
    status: u16,
    body: String,
}

fn send(cfg: &Config, method: HttpMethod, path: &str, body: Option<Value>) -> Result<RawResponse> {
    let url = format!("{}{}", cfg.server_url.trim_end_matches('/'), path);
    let agent = ureq::AgentBuilder::new()
        .timeout(TIMEOUT)
        .redirects(0)
        .build();
    let auth = format!("Bearer {}", cfg.token);
    let result = match method {
        HttpMethod::Get => agent
            .get(&url)
            .set("Authorization", &auth)
            .set("X-Collector-Version", crate::VERSION)
            .set("Accept", "application/json")
            .call(),
        HttpMethod::Post => agent
            .post(&url)
            .set("Authorization", &auth)
            .set("X-Collector-Version", crate::VERSION)
            .set("Content-Type", "application/json")
            .send_json(body.unwrap_or_else(|| json!({}))),
    };
    match result {
        Ok(resp) => Ok(RawResponse {
            status: resp.status(),
            body: read_body(resp),
        }),
        Err(ureq::Error::Status(status, resp)) => Ok(RawResponse {
            status,
            body: read_body(resp),
        }),
        Err(ureq::Error::Transport(err)) => Err(anyhow::anyhow!("skill request failed: {err}")),
    }
}

fn read_body(resp: ureq::Response) -> String {
    let mut body = String::new();
    let _ = resp
        .into_reader()
        .take(MAX_BODY_BYTES)
        .read_to_string(&mut body);
    body
}

fn classify(status: u16, body: String) -> PostOutcome {
    if (200..300).contains(&status) {
        return PostOutcome::Accepted {
            accepted: 1,
            rejected: 0,
        };
    }
    if status == 429 || status >= 500 {
        PostOutcome::Retryable {
            status: Some(status),
            error: body,
        }
    } else {
        PostOutcome::Rejected { status, body }
    }
}

// ---------------------------------------------------------------------------
// 검증 유틸
// ---------------------------------------------------------------------------

/// 단일 경로 세그먼트 스킬명 — 구분자/`..`/절대경로/제어문자 거부.
fn valid_skill_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 100
        && !name.starts_with('.')
        && name != "."
        && name != ".."
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// 액션/op id — URL 경로 세그먼트로 안전한 문자만.
fn safe_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 200
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        && id != "."
        && id != ".."
}

fn str_field<'a>(value: &'a Value, keys: &[&str]) -> Option<&'a str> {
    keys.iter()
        .find_map(|key| value.get(*key).and_then(Value::as_str))
        .map(str::trim)
        .filter(|raw| !raw.is_empty())
}

fn file_name(path: &Path) -> Option<String> {
    path.file_name().and_then(OsStr::to_str).map(str::to_string)
}

fn is_real_dir(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|meta| meta.file_type().is_dir() && !meta.file_type().is_symlink())
        .unwrap_or(false)
}

fn is_real_file(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|meta| meta.file_type().is_file() && !meta.file_type().is_symlink())
        .unwrap_or(false)
}
