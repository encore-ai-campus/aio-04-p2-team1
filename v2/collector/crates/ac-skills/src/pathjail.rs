//! Resolve skill paths so they can never escape a source root.

use std::path::{Component, Path, PathBuf};

use thiserror::Error;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum PathJailError {
    #[error("invalid skill name")]
    InvalidName,
    #[error("path escapes the skill root")]
    Escape,
    #[error("path is not allowed: {0}")]
    InvalidPath(String),
    #[error("symlinks are not allowed")]
    Symlink,
    #[error("skill root is not a directory")]
    RootMissing,
}

pub fn validate_name(name: &str) -> Result<(), PathJailError> {
    if name.is_empty() || name.len() > 128 || name.starts_with('.') {
        return Err(PathJailError::InvalidName);
    }
    if !name
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
    {
        return Err(PathJailError::InvalidName);
    }
    if is_reserved_name(name) {
        return Err(PathJailError::InvalidName);
    }
    Ok(())
}

// Windows 예약 이름은 어떤 OS에서 만든 스킬도 동기화 가능해야 하므로
// 항상 거부한다(이식성).
fn is_reserved_name(name: &str) -> bool {
    let stem = name
        .split('.')
        .next()
        .unwrap_or(name)
        .trim_end_matches(['.', ' ']);
    let upper = stem.to_ascii_uppercase();
    matches!(upper.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || (upper.len() == 4
            && (upper.starts_with("COM") || upper.starts_with("LPT"))
            && upper.as_bytes()[3].is_ascii_digit())
}

fn validate_relative(rel: &str) -> Result<PathBuf, PathJailError> {
    if rel.is_empty() || rel.contains('\0') {
        return Err(PathJailError::InvalidPath("empty relative path".into()));
    }
    if rel.contains('\\') {
        return Err(PathJailError::InvalidPath(rel.into()));
    }
    let bytes = rel.as_bytes();
    if bytes.len() >= 2 && bytes[1] == b':' && bytes[0].is_ascii_alphabetic() {
        return Err(PathJailError::InvalidPath(rel.into()));
    }
    let path = Path::new(rel);
    if path.is_absolute() {
        return Err(PathJailError::Escape);
    }
    for component in path.components() {
        match component {
            Component::Normal(part) => {
                let part = part.to_string_lossy();
                if part.is_empty() || is_reserved_name(&part) {
                    return Err(PathJailError::InvalidPath(part.into_owned()));
                }
            }
            _ => return Err(PathJailError::Escape),
        }
    }
    Ok(path.to_path_buf())
}

/// root 내부의 `<name>[/rel]` 경로만 허용한다. 존재하는 경로는 canonicalize 후
/// 다시 prefix를 검사하고 심볼릭 링크를 거부한다.
pub fn resolve_skill_path(
    root: &Path,
    name: &str,
    rel: Option<&str>,
) -> Result<PathBuf, PathJailError> {
    validate_name(name)?;
    let root = root
        .canonicalize()
        .map_err(|_| PathJailError::RootMissing)?;
    if !root.is_dir() {
        return Err(PathJailError::RootMissing);
    }
    let mut candidate = root.join(name);
    if let Some(rel) = rel {
        candidate.push(validate_relative(rel)?);
    }

    // 아직 없는 경로(설치 대상)도 root 내부인지 확인한다.
    if !candidate.starts_with(&root) {
        return Err(PathJailError::Escape);
    }
    // 존재 여부와 무관하게 root→leaf 순으로 모든 컴포넌트를 lstat한다.
    // 최종 경로가 존재하면 기존 분기가 먼저 반환하므로, 중간 컴포넌트
    // 심링크 검사가 누락되던 구멍을 막는다(링크가 root 내부를 가리켜도
    // 다른 스킬 디렉터리를 조작할 수 있으므로 항상 거부). 존재하는
    // 컴포넌트는 canonicalize prefix도 확인한다.
    let rel = candidate
        .strip_prefix(&root)
        .map_err(|_| PathJailError::Escape)?;
    let mut probe = root.clone();
    for component in rel.components() {
        probe.push(component);
        let Ok(meta) = std::fs::symlink_metadata(&probe) else {
            break;
        };
        if meta.file_type().is_symlink() {
            return Err(PathJailError::Symlink);
        }
        let canonical = probe.canonicalize().map_err(|_| PathJailError::Escape)?;
        if !canonical.starts_with(&root) {
            return Err(PathJailError::Escape);
        }
    }
    // 존재하는 최종 경로는 기존 계약대로 canonicalize 결과를 반환한다.
    // 반환 직전에 다시 prefix를 확인한다 — 검사와 반환 사이에 컴포넌트가
    // 심링크로 교체되는 TOCTOU 창에서도 root 밖 경로를 돌려주지 않는다.
    if std::fs::symlink_metadata(&candidate).is_ok() {
        let canonical = candidate
            .canonicalize()
            .map_err(|_| PathJailError::Escape)?;
        if !canonical.starts_with(&root) {
            return Err(PathJailError::Escape);
        }
        return Ok(canonical);
    }
    Ok(candidate)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_bad_names() {
        for name in ["", ".hidden", "a/b", "a\\b", "..", "a b", "x\0"] {
            assert!(validate_name(name).is_err(), "{name:?}");
        }
        assert!(validate_name("my-skill_1.0").is_ok());
    }

    #[test]
    fn rejects_traversal_and_absolute_relative_paths() {
        let dir = tempfile::tempdir().unwrap();
        for rel in ["../x", "a/../../x", "/etc/passwd", "C:foo", "a\0b"] {
            assert!(
                resolve_skill_path(dir.path(), "skill", Some(rel)).is_err(),
                "{rel:?}"
            );
        }
    }

    #[test]
    fn allows_nested_inside_root() {
        let dir = tempfile::tempdir().unwrap();
        let skill = dir.path().join("skill");
        std::fs::create_dir_all(skill.join("scripts")).unwrap();
        let path = resolve_skill_path(dir.path(), "skill", Some("scripts/run.sh")).unwrap();
        assert!(path.starts_with(dir.path().canonicalize().unwrap()));
    }

    #[cfg(unix)]
    #[test]
    fn rejects_symlink() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink(outside.path(), dir.path().join("link")).unwrap();
        assert_eq!(
            resolve_skill_path(dir.path(), "link", None),
            Err(PathJailError::Symlink)
        );
    }

    /// 링크가 root 내부를 가리키고 대상 파일이 이미 존재해도 거부해야 한다
    /// (최종 경로가 존재하면 중간 심링크 검사를 건너뛰던 구멍).
    #[cfg(unix)]
    #[test]
    fn rejects_existing_path_through_in_root_symlink() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("skill")).unwrap();
        std::fs::create_dir_all(dir.path().join("other")).unwrap();
        std::fs::write(dir.path().join("other/f.txt"), "x").unwrap();
        std::os::unix::fs::symlink(dir.path().join("other"), dir.path().join("skill/link"))
            .unwrap();
        assert_eq!(
            resolve_skill_path(dir.path(), "skill", Some("link/f.txt")),
            Err(PathJailError::Symlink)
        );
    }

    /// 중간 컴포넌트가 심볼릭 링크면 최종 경로가 아직 없어도 거부해야 한다.
    #[cfg(unix)]
    #[test]
    fn rejects_symlink_in_unresolved_intermediate_component() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("skill")).unwrap();
        std::os::unix::fs::symlink(outside.path(), dir.path().join("skill/link")).unwrap();
        assert_eq!(
            resolve_skill_path(dir.path(), "skill", Some("link/new/nested.txt")),
            Err(PathJailError::Symlink)
        );
    }
}
