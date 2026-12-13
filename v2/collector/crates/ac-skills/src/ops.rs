//! Skill op execution — Python skill_ops.py 포팅(경로 jail·git allowlist 적용).

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::Value;

use crate::inventory::package_digest;
use crate::pathjail::{resolve_skill_path, validate_name};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OpStatus {
    Done,
    Failed,
}

#[derive(Debug, Clone)]
pub struct OpOutcome {
    pub status: OpStatus,
    pub result: Option<Value>,
    pub error: Option<String>,
}

impl OpOutcome {
    fn done(result: Value) -> Self {
        Self {
            status: OpStatus::Done,
            result: Some(result),
            error: None,
        }
    }
    fn failed(msg: impl Into<String>) -> Self {
        Self {
            status: OpStatus::Failed,
            result: None,
            error: Some(msg.into()),
        }
    }
}

const GIT_HOSTS: &[&str] = &["github.com", "gitlab.com", "bitbucket.org"];
const MAX_UPLOAD_FILES: usize = 20;
const MAX_UPLOAD_BYTES: usize = 5 * 1024 * 1024;
const MAX_FILE_BYTES: usize = 512 * 1024;
// Python connector/skill_actions.py와 동일한 트리 상한.
const MAX_TREE_FILES: usize = 20_000;
const MAX_TREE_BYTES: u64 = 256 * 1024 * 1024;
/// 디렉터리 중첩 깊이 상한 — 비정상적으로 깊은 트리에서 스택/메모리 고갈 방지.
const MAX_TREE_DEPTH: u32 = 64;
/// Python connector/skill_ops.py SKILL_DOC_MAX_BYTES와 동일 상한.
const SKILL_DOC_MAX_BYTES: u64 = 64 * 1024;

/// 클론된 스킬 트리를 검사한다. 심볼릭 링크(따라가지 않음)와 파일 수·총 바이트
/// 상한 초과를 거부한다. `.git` 메타데이터 디렉터리는 제외한다.
/// 깊이 상한을 넘는 디렉터리는 검사 없이 설치되므로 거부한다.
fn check_tree(root: &Path, max_files: usize, max_bytes: u64) -> Result<(), String> {
    let mut stack = vec![(root.to_path_buf(), 0u32)];
    let mut files = 0usize;
    let mut bytes = 0u64;
    while let Some((dir, depth)) = stack.pop() {
        let entries = fs::read_dir(&dir).map_err(|e| format!("read dir failed: {e}"))?;
        for entry in entries {
            let entry = entry.map_err(|e| format!("read dir failed: {e}"))?;
            let path = entry.path();
            let meta = fs::symlink_metadata(&path).map_err(|e| format!("stat failed: {e}"))?;
            let file_type = meta.file_type();
            if file_type.is_symlink() {
                return Err(format!("tree contains a symlink: {}", path.display()));
            }
            if file_type.is_dir() {
                if entry.file_name() == ".git" {
                    continue;
                }
                if depth >= MAX_TREE_DEPTH {
                    return Err(format!(
                        "tree exceeds max depth {MAX_TREE_DEPTH}: {}",
                        path.display()
                    ));
                }
                stack.push((path, depth + 1));
                continue;
            }
            files += 1;
            bytes = bytes.saturating_add(meta.len());
            if files > max_files {
                return Err(format!("tree exceeds {max_files} files"));
            }
            if bytes > max_bytes {
                return Err(format!("tree exceeds {max_bytes} bytes"));
            }
        }
    }
    Ok(())
}

fn clean_str(v: Option<&Value>, max: usize) -> String {
    v.and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .chars()
        .take(max)
        .collect()
}

fn str_field(p: &Value, key: &str) -> String {
    clean_str(p.get(key), 256)
}

fn jail(root: &Path, name: &str, rel: Option<&str>) -> Result<PathBuf, String> {
    validate_name(name).map_err(|e| e.to_string())?;
    resolve_skill_path(root, name, rel).map_err(|e| e.to_string())
}

fn op_upload(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    if let Err(e) = validate_name(&name) {
        return OpOutcome::failed(e.to_string());
    }
    let files = match payload.get("files") {
        Some(Value::Array(arr)) if !arr.is_empty() && arr.len() <= MAX_UPLOAD_FILES => arr,
        _ => return OpOutcome::failed("files must be a non-empty list (max 20)"),
    };
    let target = match jail(root, &name, None) {
        Ok(p) => p,
        Err(e) => return OpOutcome::failed(e),
    };
    let mut total = 0usize;
    let mut clean: Vec<(String, Vec<u8>)> = Vec::new();
    for f in files {
        let path = f.get("path").and_then(Value::as_str).unwrap_or("");
        let content = f.get("content").and_then(Value::as_str).unwrap_or("");
        if path.is_empty() || path.starts_with('/') || path.contains("..") {
            return OpOutcome::failed("invalid file path");
        }
        let bytes = content.as_bytes();
        total += bytes.len();
        if total > MAX_UPLOAD_BYTES {
            return OpOutcome::failed("content exceeds 5MB");
        }
        clean.push((path.to_string(), bytes.to_vec()));
    }
    if target.exists() {
        let _ = fs::remove_dir_all(&target);
    }
    if let Err(e) = fs::create_dir_all(&target) {
        return OpOutcome::failed(format!("mkdir failed: {e}"));
    }
    for (path, bytes) in &clean {
        let full = match jail(root, &name, Some(path)) {
            Ok(p) => p,
            Err(e) => return OpOutcome::failed(e),
        };
        if let Some(parent) = full.parent() {
            if let Err(e) = fs::create_dir_all(parent) {
                return OpOutcome::failed(format!("mkdir failed: {e}"));
            }
        }
        if let Err(e) = fs::write(&full, bytes) {
            return OpOutcome::failed(format!("write failed: {e}"));
        }
    }
    OpOutcome::done(
        serde_json::json!({"written": target.display().to_string(), "files": clean.len()}),
    )
}

fn op_uninstall(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    if let Err(e) = validate_name(&name) {
        return OpOutcome::failed(e.to_string());
    }
    let target = root.join(&name);
    if target.exists() {
        if let Err(e) = fs::remove_dir_all(&target) {
            return OpOutcome::failed(format!("remove failed: {e}"));
        }
    }
    // .disabled/<name>도 정리
    let disabled = root.join(".disabled").join(&name);
    if disabled.exists() {
        let _ = fs::remove_dir_all(&disabled);
    }
    OpOutcome::done(serde_json::json!({"removed": name}))
}

fn op_set_enabled(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let enabled = payload
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    if let Err(e) = validate_name(&name) {
        return OpOutcome::failed(e.to_string());
    }
    let active = root.join(&name);
    let disabled = root.join(".disabled").join(&name);
    if enabled {
        if disabled.exists() && !active.exists() {
            if let Err(e) = fs::rename(&disabled, &active) {
                return OpOutcome::failed(format!("enable failed: {e}"));
            }
        }
    } else if active.exists() && !disabled.exists() {
        if let Some(parent) = disabled.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Err(e) = fs::rename(&active, &disabled) {
            return OpOutcome::failed(format!("disable failed: {e}"));
        }
    }
    OpOutcome::done(serde_json::json!({"name": name, "enabled": enabled}))
}

fn op_read_file(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let path = str_field(payload, "path");
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    let full = match jail(root, &name, Some(&path)) {
        Ok(p) => p,
        Err(e) => return OpOutcome::failed(e),
    };
    match fs::read_to_string(&full) {
        Ok(content) => {
            let clipped: String = content.chars().take(MAX_FILE_BYTES).collect();
            OpOutcome::done(serde_json::json!({"path": path, "content": clipped}))
        }
        Err(e) => OpOutcome::failed(format!("read failed: {e}")),
    }
}

fn op_write_file(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let path = str_field(payload, "path");
    let content = payload.get("content").and_then(Value::as_str).unwrap_or("");
    if content.len() > MAX_FILE_BYTES {
        return OpOutcome::failed("content exceeds 512KB");
    }
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    let full = match jail(root, &name, Some(&path)) {
        Ok(p) => p,
        Err(e) => return OpOutcome::failed(e),
    };
    if let Some(parent) = full.parent() {
        if let Err(e) = fs::create_dir_all(parent) {
            return OpOutcome::failed(format!("mkdir failed: {e}"));
        }
    }
    // 백업
    let backup = if full.exists() {
        let bak = full.with_extension("bak");
        let _ = fs::copy(&full, &bak);
        true
    } else {
        false
    };
    if let Err(e) = fs::write(&full, content) {
        return OpOutcome::failed(format!("write failed: {e}"));
    }
    OpOutcome::done(serde_json::json!({"path": path, "backup": backup}))
}

fn op_install_git(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let url = str_field(payload, "url");
    let name = str_field(payload, "name");
    let ref_ = str_field(payload, "ref");
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    // URL 검증 (Python validator와 동일).
    if !url.starts_with("https://") {
        return OpOutcome::failed("url must be https");
    }
    let rest = match url.strip_prefix("https://") {
        Some(r) => r,
        None => return OpOutcome::failed("url must be https"),
    };
    let authority = rest.split('/').next().unwrap_or("");
    let host = authority.split(':').next().unwrap_or("").to_lowercase();
    if host.is_empty() {
        return OpOutcome::failed("invalid host");
    }
    let allowed = GIT_HOSTS
        .iter()
        .any(|h| host == *h || host.ends_with(&format!(".{h}")));
    if !allowed {
        return OpOutcome::failed("git host not allowed");
    }
    if let Some(port_str) = authority.strip_prefix(&format!("{host}:")) {
        if port_str != "443" {
            return OpOutcome::failed("git port not allowed");
        }
    }
    if !name.is_empty() {
        if let Err(e) = validate_name(&name) {
            return OpOutcome::failed(e.to_string());
        }
    }
    if !ref_.is_empty()
        && !ref_
            .chars()
            .all(|c| c.is_alphanumeric() || "_./-".contains(c))
    {
        return OpOutcome::failed("invalid ref");
    }
    // clone into temp dir first.
    let target_name = if name.is_empty() { "skill" } else { &name };
    if let Err(e) = validate_name(target_name) {
        return OpOutcome::failed(e.to_string());
    }
    let target = root.join(target_name);
    let tmp = std::env::temp_dir().join(format!("agentcenter-skill-{}", uuid::Uuid::new_v4()));
    // git clone
    let mut cmd = Command::new("git");
    cmd.arg("clone").arg("--depth").arg("1");
    if !ref_.is_empty() {
        cmd.arg("--branch").arg(&ref_);
    }
    cmd.arg("--").arg(&url).arg(&tmp);
    cmd.env("GIT_TERMINAL_PROMPT", "0");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let out = match cmd.output() {
        Ok(o) => o,
        Err(e) => return OpOutcome::failed(format!("git not available: {e}")),
    };
    if !out.status.success() {
        let _ = fs::remove_dir_all(&tmp);
        return OpOutcome::failed(format!(
            "git clone failed: {}",
            String::from_utf8_lossy(&out.stderr)
                .chars()
                .take(200)
                .collect::<String>()
        ));
    }
    // SKILL.md 확인 전에 트리 자체를 검사한다(심링크·크기 상한).
    if let Err(e) = check_tree(&tmp, MAX_TREE_FILES, MAX_TREE_BYTES) {
        let _ = fs::remove_dir_all(&tmp);
        return OpOutcome::failed(format!("tree check failed: {e}"));
    }
    // SKILL.md 확인
    if !tmp.join("SKILL.md").is_file() {
        let _ = fs::remove_dir_all(&tmp);
        return OpOutcome::failed("SKILL.md missing");
    }
    if target.exists() {
        let _ = fs::remove_dir_all(&target);
    }
    if let Err(e) = fs::rename(&tmp, &target) {
        let _ = fs::remove_dir_all(&tmp);
        return OpOutcome::failed(format!("move failed: {e}"));
    }
    OpOutcome::done(serde_json::json!({"installed": target_name, "url": url}))
}

/// `_child_dir` 패리티: parent/name을 canonicalize해 parent 직속이고
/// 디렉터리일 때만 반환 — 심볼릭 링크 이탈 차단. enabled 루트를 먼저,
/// 이어 `.disabled`를 탐색한다(Python `_find_skill_dir`와 동일 순서).
fn find_skill_dir(root: &Path, name: &str) -> Option<PathBuf> {
    let canon_root = root.canonicalize().ok()?;
    for sub in [canon_root.clone(), canon_root.join(".disabled")] {
        let Some(base) = sub.canonicalize().ok() else {
            continue;
        };
        // .disabled가 심볼릭 링크로 root 밖을 가리키면 탐색하지 않는다.
        if !base.starts_with(&canon_root) {
            continue;
        }
        let Ok(cand) = sub.join(name).canonicalize() else {
            continue;
        };
        if cand.parent() == Some(base.as_path()) && cand.is_dir() {
            return Some(cand);
        }
    }
    None
}

/// Python `_op_read_skill_doc` 포팅 — SKILL.md 텍스트만 읽고 읽기 전후의
/// package digest를 함께 보고한다. 서버는 어느 한쪽이라도 사용자가 동의한
/// digest와 다르면 텍스트를 거부하므로, 읽는 도중 폴더가 바뀌어도 옛
/// identity로 번역되지 않는다.
///
/// 상한 초과 문서는 SKILL_DOC_MAX_BYTES까지 읽어 절단해 보낸다(truncated 플래그).
/// 바이너리·비UTF-8(절단면 제외)은 거부 — Python `_op_read_skill_doc`과 동일.
fn op_read_skill_doc(dirs: &BTreeMap<String, PathBuf>, payload: &Value) -> OpOutcome {
    let source_id = str_field(payload, "source_id");
    let name = str_field(payload, "name");
    let Some(root) = dirs.get(&source_id) else {
        return OpOutcome::failed("unknown source_id");
    };
    if let Err(e) = validate_name(&name) {
        return OpOutcome::failed(e.to_string());
    }
    let Some(skill) = find_skill_dir(root, &name) else {
        return OpOutcome::failed("skill not found");
    };
    let before = package_digest(&skill).unwrap_or_default();
    let target = skill.join("SKILL.md");
    // jail 재확인 — canonical skill dir 아래의 고정 파일명이므로 root 밖
    // 이탈은 없지만, 심링크 SKILL.md는 여기서 거부한다.
    let meta = match fs::symlink_metadata(&target) {
        Ok(m) => m,
        Err(_) => return OpOutcome::failed("SKILL.md missing or not a regular file"),
    };
    if meta.file_type().is_symlink() || !meta.is_file() {
        return OpOutcome::failed("SKILL.md missing or not a regular file");
    }
    // 상한을 넘는 문서는 끝을 잘라 보낸다 — frontmatter·개요는 선두에 있어
    // 설명·사용법 생성에 충분하고, 잘린 꼬리 때문에 문서 전체를 번역 불가로
    // 버리는 것보다 낫다(Python `_op_read_skill_doc`과 동일 의미).
    let truncated = meta.len() > SKILL_DOC_MAX_BYTES;
    let data = match (|| {
        use std::io::Read;
        let f = fs::File::open(&target)?;
        let mut buf = Vec::new();
        f.take(SKILL_DOC_MAX_BYTES).read_to_end(&mut buf)?;
        std::io::Result::Ok(buf)
    })() {
        Ok(d) => d,
        Err(e) => return OpOutcome::failed(format!("read failed: {e}")),
    };
    if looks_binary(&data) {
        return OpOutcome::failed("SKILL.md is not a bounded text file");
    }
    let byte_len = data.len();
    let text = match std::str::from_utf8(&data) {
        Ok(t) => t.to_string(),
        Err(e) => {
            // 절단면의 멀티바이트 문자 절삭(끝에서 4바이트 이내)만 허용한다 —
            // 문서 중간의 decode 실패는 비UTF-8 파일이라 기존대로 거부.
            // 절단 artifact는 cap에 도달해 잘렸을 때만 있을 수 있다.
            let valid = e.valid_up_to();
            if truncated && valid + 4 >= data.len() {
                // valid_up_to는 첫 무효 바이트 위치 — 그 앞까지는 유효 UTF-8로 보장된다.
                match std::str::from_utf8(&data[..valid]) {
                    Ok(t) => t.to_string(),
                    Err(_) => return OpOutcome::failed("SKILL.md is not utf-8 text"),
                }
            } else {
                return OpOutcome::failed("SKILL.md is not utf-8 text");
            }
        }
    };
    let after = package_digest(&skill).unwrap_or_default();
    OpOutcome::done(serde_json::json!({
        "source_id": source_id,
        "name": name,
        "bytes": byte_len,
        "truncated": truncated,
        "text": text,
        "package_sha256_before": before,
        "package_sha256_after": after,
    }))
}

/// Python `_looks_binary` — 선두 8192바이트 안의 NUL이면 바이너리로 본다.
fn looks_binary(data: &[u8]) -> bool {
    data[..data.len().min(8192)].contains(&0)
}

pub fn run_op(op: &str, payload: &Value, dirs: &BTreeMap<String, PathBuf>) -> OpOutcome {
    match op {
        "install_git" => op_install_git(dirs, payload),
        "upload" => op_upload(dirs, payload),
        "uninstall" => op_uninstall(dirs, payload),
        "set_enabled" => op_set_enabled(dirs, payload),
        "read_file" => op_read_file(dirs, payload),
        "read_skill_doc" => op_read_skill_doc(dirs, payload),
        "write_file" => op_write_file(dirs, payload),
        _ => OpOutcome::failed(format!("unknown op: {op}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn dirs(root: &Path) -> BTreeMap<String, PathBuf> {
        let mut d = BTreeMap::new();
        d.insert("test".into(), root.to_path_buf());
        d
    }

    #[test]
    fn upload_and_uninstall_roundtrip() {
        let dir = TempDir::new().unwrap();
        let payload = serde_json::json!({
            "source_id": "test",
            "name": "my-skill",
            "files": [{"path": "SKILL.md", "content": "---\nname: my-skill\n---\nbody"}]
        });
        let out = run_op("upload", &payload, &dirs(dir.path()));
        assert_eq!(out.status, OpStatus::Done);
        assert!(dir.path().join("my-skill/SKILL.md").is_file());
        let out2 = run_op(
            "uninstall",
            &serde_json::json!({"source_id":"test","name":"my-skill"}),
            &dirs(dir.path()),
        );
        assert_eq!(out2.status, OpStatus::Done);
        assert!(!dir.path().join("my-skill").exists());
    }

    #[test]
    fn path_traversal_rejected() {
        let dir = TempDir::new().unwrap();
        for name in ["../escape", "a/b", "CON", ".hidden"] {
            let out = run_op(
                "upload",
                &serde_json::json!({
                    "source_id": "test", "name": name,
                    "files": [{"path":"SKILL.md","content":"x"}]
                }),
                &dirs(dir.path()),
            );
            assert_eq!(out.status, OpStatus::Failed, "{name}");
        }
    }

    #[test]
    fn read_file_clips_to_512k() {
        let dir = TempDir::new().unwrap();
        let big = "x".repeat(600_000);
        let payload = serde_json::json!({"source_id":"test","name":"s","files":[{"path":"SKILL.md","content":big}]});
        run_op("upload", &payload, &dirs(dir.path()));
        let out = run_op(
            "read_file",
            &serde_json::json!({"source_id":"test","name":"s","path":"SKILL.md"}),
            &dirs(dir.path()),
        );
        assert_eq!(out.status, OpStatus::Done);
        assert!(out.result.unwrap()["content"].as_str().unwrap().len() <= 512 * 1024);
    }

    #[test]
    fn install_git_rejects_http_and_bad_ref() {
        let dir = TempDir::new().unwrap();
        let out = run_op(
            "install_git",
            &serde_json::json!({"source_id":"test","url":"http://github.com/o/r","name":"x"}),
            &dirs(dir.path()),
        );
        assert_eq!(out.status, OpStatus::Failed);
        let out2 = run_op(
            "install_git",
            &serde_json::json!({"source_id":"test","url":"https://github.com/o/r","ref":"--upload-pack=x","name":"x"}),
            &dirs(dir.path()),
        );
        assert_eq!(out2.status, OpStatus::Failed);
    }
}

#[cfg(test)]
mod more_tests {
    use super::*;
    use tempfile::TempDir;

    fn dirs(root: &Path) -> BTreeMap<String, PathBuf> {
        let mut d = BTreeMap::new();
        d.insert("test".into(), root.to_path_buf());
        d
    }

    fn seed(root: &Path, name: &str) {
        let p = root.join(name).join("SKILL.md");
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(p, "---\nname: x\n---\n").unwrap();
    }

    #[test]
    fn set_enabled_moves_between_active_and_disabled() {
        let dir = TempDir::new().unwrap();
        seed(dir.path(), "s");
        let d = dirs(dir.path());
        assert_eq!(
            run_op(
                "set_enabled",
                &serde_json::json!({"source_id":"test","name":"s","enabled":false}),
                &d
            )
            .status,
            OpStatus::Done
        );
        assert!(dir.path().join(".disabled/s").is_dir());
        assert!(!dir.path().join("s").exists());
        assert_eq!(
            run_op(
                "set_enabled",
                &serde_json::json!({"source_id":"test","name":"s","enabled":true}),
                &d
            )
            .status,
            OpStatus::Done
        );
        assert!(dir.path().join("s").is_dir());
    }

    #[test]
    fn write_file_creates_backup_and_read_clips() {
        let dir = TempDir::new().unwrap();
        seed(dir.path(), "s");
        let d = dirs(dir.path());
        let out = run_op(
            "write_file",
            &serde_json::json!({"source_id":"test","name":"s","path":"SKILL.md","content":"updated"}),
            &d,
        );
        assert_eq!(out.status, OpStatus::Done);
        assert_eq!(out.result.unwrap()["backup"], true);
        assert_eq!(
            std::fs::read_to_string(dir.path().join("s/SKILL.md")).unwrap(),
            "updated"
        );
        let read = run_op(
            "read_file",
            &serde_json::json!({"source_id":"test","name":"s","path":"SKILL.md"}),
            &d,
        );
        assert_eq!(read.result.unwrap()["content"], "updated");
    }

    #[test]
    fn uninstall_removes_active_and_disabled() {
        let dir = TempDir::new().unwrap();
        seed(dir.path(), "s");
        std::fs::create_dir_all(dir.path().join(".disabled/s")).unwrap();
        std::fs::write(dir.path().join(".disabled/s/SKILL.md"), "x").unwrap();
        run_op(
            "uninstall",
            &serde_json::json!({"source_id":"test","name":"s"}),
            &dirs(dir.path()),
        );
        assert!(!dir.path().join("s").exists());
        assert!(!dir.path().join(".disabled/s").exists());
    }

    #[test]
    fn read_missing_file_fails() {
        let dir = TempDir::new().unwrap();
        seed(dir.path(), "s");
        let out = run_op(
            "read_file",
            &serde_json::json!({"source_id":"test","name":"s","path":"nope.md"}),
            &dirs(dir.path()),
        );
        assert_eq!(out.status, OpStatus::Failed);
    }

    #[test]
    fn install_git_rejects_non_allowlisted_host() {
        let dir = TempDir::new().unwrap();
        let out = run_op(
            "install_git",
            &serde_json::json!({"source_id":"test","url":"https://evil.example.com/x","name":"x"}),
            &dirs(dir.path()),
        );
        assert_eq!(out.status, OpStatus::Failed);
    }

    #[cfg(unix)]
    #[test]
    fn check_tree_rejects_symlink() {
        let dir = TempDir::new().unwrap();
        let outside = TempDir::new().unwrap();
        std::fs::write(dir.path().join("SKILL.md"), "x").unwrap();
        std::os::unix::fs::symlink(outside.path(), dir.path().join("link")).unwrap();
        assert!(check_tree(dir.path(), 20_000, 256 * 1024 * 1024).is_err());
    }

    #[test]
    fn check_tree_enforces_file_limit() {
        let dir = TempDir::new().unwrap();
        std::fs::write(dir.path().join("a.md"), "x").unwrap();
        std::fs::write(dir.path().join("b.md"), "x").unwrap();
        assert!(check_tree(dir.path(), 1, 256 * 1024 * 1024).is_err());
    }

    #[test]
    fn check_tree_accepts_normal_tree() {
        let dir = TempDir::new().unwrap();
        std::fs::create_dir_all(dir.path().join("scripts")).unwrap();
        std::fs::write(dir.path().join("SKILL.md"), "x").unwrap();
        std::fs::write(dir.path().join("scripts/run.sh"), "x").unwrap();
        // .git 디렉터리는 검사 대상에서 제외된다(파일 상한 초과여도 통과).
        std::fs::create_dir_all(dir.path().join(".git/objects")).unwrap();
        std::fs::write(dir.path().join(".git/objects/a"), "x").unwrap();
        std::fs::write(dir.path().join(".git/objects/b"), "x").unwrap();
        assert!(check_tree(dir.path(), 2, 256 * 1024 * 1024).is_ok());
    }

    #[test]
    fn check_tree_rejects_beyond_depth_limit() {
        let dir = TempDir::new().unwrap();
        // 깊이 상한을 넘는 트리는 검사 없이 설치될 수 있으므로 거부한다.
        let mut deep = dir.path().to_path_buf();
        for _ in 0..(MAX_TREE_DEPTH as usize + 2) {
            deep = deep.join("d");
        }
        std::fs::create_dir_all(&deep).unwrap();
        std::fs::write(deep.join("hidden.md"), "x").unwrap();
        std::fs::write(dir.path().join("top.md"), "x").unwrap();
        assert!(check_tree(dir.path(), 10, 256 * 1024 * 1024).is_err());
    }
}

#[cfg(test)]
mod read_skill_doc_tests {
    use super::*;
    use tempfile::TempDir;

    fn dirs(root: &Path) -> BTreeMap<String, PathBuf> {
        let mut d = BTreeMap::new();
        d.insert("test".into(), root.to_path_buf());
        d
    }

    fn seed_doc(root: &Path, name: &str, content: &[u8]) {
        let dir = root.join(name);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("SKILL.md"), content).unwrap();
    }

    fn read_doc(root: &Path, name: &str) -> OpOutcome {
        run_op(
            "read_skill_doc",
            &serde_json::json!({"source_id":"test","name":name}),
            &dirs(root),
        )
    }

    #[test]
    fn reads_doc_and_reports_matching_digests() {
        let dir = TempDir::new().unwrap();
        seed_doc(dir.path(), "s", b"---\nname: s\n---\nbody");
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Done, "{:?}", out.error);
        let r = out.result.unwrap();
        assert_eq!(r["source_id"], "test");
        assert_eq!(r["name"], "s");
        assert_eq!(r["text"], "---\nname: s\n---\nbody");
        assert_eq!(r["bytes"], 20);
        let before = r["package_sha256_before"].as_str().unwrap();
        let after = r["package_sha256_after"].as_str().unwrap();
        assert_eq!(before.len(), 64);
        assert!(before.chars().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(before, after);
    }

    #[test]
    fn digest_changes_when_package_changes() {
        let dir = TempDir::new().unwrap();
        seed_doc(dir.path(), "s", b"v1");
        let first = read_doc(dir.path(), "s").result.unwrap();
        std::fs::write(dir.path().join("s/extra.md"), "new file").unwrap();
        let second = read_doc(dir.path(), "s").result.unwrap();
        assert_ne!(
            first["package_sha256_before"].as_str().unwrap(),
            second["package_sha256_before"].as_str().unwrap()
        );
    }

    #[test]
    fn truncates_oversized_doc_instead_of_failing() {
        let dir = TempDir::new().unwrap();
        let big = vec![b'x'; 64 * 1024 + 1];
        seed_doc(dir.path(), "s", &big);
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Done, "{:?}", out.error);
        let result = out.result.unwrap();
        assert_eq!(result["bytes"], 64 * 1024);
        assert_eq!(result["truncated"], true);
        assert_eq!(result["text"].as_str().unwrap().len(), 64 * 1024);
    }

    #[test]
    fn truncation_tolerates_multibyte_cut_at_tail_only() {
        let dir = TempDir::new().unwrap();
        // cap-1개의 ascii + 2바이트 문자의 첫 바이트가 절단면에 걸리는 경우
        let mut big = vec![b'x'; 64 * 1024 - 1];
        big.extend_from_slice("é".as_bytes()); // 0xC3 0xA9 — 첫 바이트만 cap 안에
        seed_doc(dir.path(), "s", &big);
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Done, "{:?}", out.error);
        let result = out.result.unwrap();
        // 절단면의 반쪽 멀티바이트는 버리고 유효 접두만 보낸다.
        assert_eq!(result["text"].as_str().unwrap().len(), 64 * 1024 - 1);
    }

    #[test]
    fn accepts_exactly_64k_doc() {
        let dir = TempDir::new().unwrap();
        let big = vec![b'x'; 64 * 1024];
        seed_doc(dir.path(), "s", &big);
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Done, "{:?}", out.error);
        assert_eq!(out.result.unwrap()["bytes"], 64 * 1024);
    }

    #[test]
    fn rejects_binary_doc() {
        let dir = TempDir::new().unwrap();
        let mut data = b"abc".to_vec();
        data.push(0u8);
        data.extend_from_slice(b"def");
        seed_doc(dir.path(), "s", &data);
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Failed);
        assert!(out.error.unwrap().contains("bounded text"));
    }

    #[test]
    fn rejects_non_utf8_doc() {
        let dir = TempDir::new().unwrap();
        seed_doc(dir.path(), "s", &[0xff, 0xfe, 0xfd, 0x41]);
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Failed);
        assert!(out.error.unwrap().contains("utf-8"));
    }

    #[test]
    fn fails_when_skill_doc_missing() {
        let dir = TempDir::new().unwrap();
        std::fs::create_dir_all(dir.path().join("s")).unwrap();
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Failed);
        assert!(out.error.unwrap().contains("SKILL.md"));
    }

    #[test]
    fn fails_when_skill_missing() {
        let dir = TempDir::new().unwrap();
        let out = read_doc(dir.path(), "nope");
        assert_eq!(out.status, OpStatus::Failed);
    }

    #[test]
    fn rejects_path_escape_names() {
        let dir = TempDir::new().unwrap();
        for name in ["../escape", "a/b", "..", ".hidden"] {
            let out = read_doc(dir.path(), name);
            assert_eq!(out.status, OpStatus::Failed, "{name}");
        }
    }

    #[test]
    fn reads_disabled_skill_doc() {
        let dir = TempDir::new().unwrap();
        let skill = dir.path().join(".disabled/s");
        std::fs::create_dir_all(&skill).unwrap();
        std::fs::write(skill.join("SKILL.md"), "disabled body").unwrap();
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Done, "{:?}", out.error);
        assert_eq!(out.result.unwrap()["text"], "disabled body");
    }

    #[cfg(unix)]
    #[test]
    fn rejects_symlink_doc() {
        let dir = TempDir::new().unwrap();
        seed_doc(dir.path(), "s", b"real");
        std::fs::remove_file(dir.path().join("s/SKILL.md")).unwrap();
        std::os::unix::fs::symlink("/etc/passwd", dir.path().join("s/SKILL.md")).unwrap();
        let out = read_doc(dir.path(), "s");
        assert_eq!(out.status, OpStatus::Failed);
    }

    #[test]
    fn unknown_source_fails() {
        let dir = TempDir::new().unwrap();
        let out = run_op(
            "read_skill_doc",
            &serde_json::json!({"source_id":"other","name":"s"}),
            &dirs(dir.path()),
        );
        assert_eq!(out.status, OpStatus::Failed);
    }
}
