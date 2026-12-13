//! skill-integrity-v2 — 로컬 스킬의 git 상류 증거 수집(읽기 전용).
//!
//! connector/skill_git.py(Python)와 동일한 규칙이어야 한다 — 두 컬렉터가
//! 같은 머신을 스캔하면 같은 증거를 보고한다. 캡·파일 목록·실패 의미는
//! docs/skill-integrity-v2.json이 유일한 기준이다. 절대 원칙:
//!
//! - **아무것도 실행하지 않는다** — git 바이너리를 부르지 않고 config/HEAD/
//!   commondir/packed-refs 텍스트 파일만 읽는다. objects/·packs·hooks는
//!   절대 열지 않는다.
//! - 메타데이터 파일이 심볼릭 링크면 건너뛴다(fail-closed).
//! - 자격증명 유입 차단 — userinfo가 포함된 remote URL은 userinfo를 벗겨
//!   보고하고, 벗기지 못하는 형태면 증거 전체를 버린다.
//! - 실패는 조용히 None — 증거 부재는 에러가 아니다.

use std::fs;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

// docs/skill-integrity-v2.json evidence.collection의 캡 — Python 컬렉터와 동일.
const HEAD_MAX_BYTES: u64 = 1024;
const GITFILE_MAX_BYTES: u64 = 4 * 1024;
const COMMONDIR_MAX_BYTES: u64 = 1024;
const CONFIG_MAX_BYTES: u64 = 1024 * 1024;
const LOOSE_REF_MAX_BYTES: u64 = 1024;
const PACKED_REFS_SCAN_CAP: u64 = 16 * 1024 * 1024;
const WALK_UP_LIMIT: usize = 64;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct UpstreamEvidence {
    /// wire 형식 키 — 서버 normalize는 이 값이 "git-metadata-v1"일 때만 받는다.
    pub evidence: String,
    pub remote_url: String,
    pub commit: String,
    /// posix 상대 경로 — repo 루트가 스킬이면 "."(server select_files 계약과 동일).
    pub subpath: String,
}

/// 메타데이터 파일 읽기 — 심볼릭 링크면 None(fail-closed), cap 초과도 None.
fn read_capped(path: &Path, cap: u64) -> Option<String> {
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return None;
    }
    let mut bytes = Vec::new();
    fs::File::open(path)
        .ok()?
        .take(cap.saturating_add(1))
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() as u64 > cap {
        return None;
    }
    // 손상된 바이트는 증거를 죽이지 않는다 — Python decode(errors="replace")와 동일.
    Some(String::from_utf8_lossy(&bytes).into_owned())
}

fn is_commit_hex(text: &str) -> bool {
    (text.len() == 40 || text.len() == 64)
        && text
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn resolve_gitdir(dotgit: &Path) -> Option<PathBuf> {
    let meta = fs::symlink_metadata(dotgit).ok()?;
    if meta.file_type().is_symlink() {
        return None; // `.git` 자체가 링크면 fail-closed — 계약의 메타데이터 링크 규칙.
    }
    if meta.is_dir() {
        return Some(dotgit.to_path_buf());
    }
    if !meta.is_file() {
        return None;
    }
    let text = read_capped(dotgit, GITFILE_MAX_BYTES)?;
    let first = text.lines().next()?.trim();
    let target = first
        .get(..7)
        .filter(|prefix| prefix.eq_ignore_ascii_case("gitdir:"))
        .and_then(|_| first.get(7..))?
        .trim();
    if target.is_empty() {
        return None;
    }
    let gitdir = PathBuf::from(target);
    let gitdir = if gitdir.is_absolute() {
        gitdir
    } else {
        // gitfile의 상대 경로는 `.git` 파일이 있는 worktree 루트 기준이다.
        dotgit.parent()?.join(gitdir).canonicalize().ok()?
    };
    if gitdir.is_dir() {
        Some(gitdir)
    } else {
        None
    }
}

/// worktree의 `commondir` 파일이 있으면 공통 gitdir를 돌려준다.
/// 연결된 worktree는 config/packed-refs/refs가 공통 gitdir에 있고 worktree
/// gitdir에는 HEAD 등 worktree 전용 파일만 있다.
fn common_gitdir(gitdir: &Path) -> PathBuf {
    let Some(text) = read_capped(&gitdir.join("commondir"), COMMONDIR_MAX_BYTES) else {
        return gitdir.to_path_buf();
    };
    let target = text.lines().next().unwrap_or("").trim();
    if target.is_empty() {
        return gitdir.to_path_buf();
    }
    let candidate = PathBuf::from(target);
    let candidate = if candidate.is_absolute() {
        candidate
    } else {
        match gitdir.join(candidate).canonicalize() {
            Ok(path) => path,
            Err(_) => return gitdir.to_path_buf(),
        }
    };
    // commondir의 내용은 어디를 가리키든 읽기 캡·파싱 검증이 그대로 적용되고
    // 사용자 권한 경계를 넘지 않는다 — 잘못된 대상은 증거 부재로 수렴한다.
    if candidate.is_dir() {
        candidate
    } else {
        gitdir.to_path_buf()
    }
}

/// `config`에서 `[remote "origin"]`의 url만 읽는다 — 관대 파싱.
/// git config는 INI 상위집합이라 범용 파서 대신 필요한 것만 직접 훑는다.
/// Python(configparser strict=False)과 마찬가지로 중복 섹션은 마지막이 이긴다.
fn origin_url(common: &Path) -> Option<String> {
    let text = read_capped(&common.join("config"), CONFIG_MAX_BYTES)?;
    let mut in_origin = false;
    let mut found: Option<String> = None;
    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') {
            // `[remote "origin"]` — 섹션명 비교는 Python 구현과 같이 case-insensitive.
            let section = line.trim_end_matches(']').trim_start_matches('[').trim();
            in_origin = section.eq_ignore_ascii_case("remote \"origin\"")
                || section.eq_ignore_ascii_case("remote 'origin'");
            continue;
        }
        if !in_origin {
            continue;
        }
        let (key, value) = match line.split_once('=') {
            Some((k, v)) => (k.trim(), v.trim()),
            None => continue,
        };
        if key.eq_ignore_ascii_case("url") && !value.is_empty() {
            // 주석·따옴표 등 나머지 INI 문법은 관대하게 무시 — url은 공백을 포함하지 않는다.
            found = Some(value.trim_matches('"').to_string());
        }
    }
    found
}

fn valid_ref_name(reference: &str) -> bool {
    reference.starts_with("refs/")
        && !reference.split('/').any(|part| part == "..")
        && reference
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '/' | '_' | '.' | '-'))
}

/// loose ref 파일을 commondir → gitdir 순으로 찾는다.
fn resolve_ref_loose(gitdir: &Path, common: &Path, reference: &str) -> Option<String> {
    for base in [common, gitdir] {
        let Some(text) = read_capped(&base.join(reference), LOOSE_REF_MAX_BYTES) else {
            continue;
        };
        let candidate = text.lines().next().unwrap_or("").trim();
        if is_commit_hex(candidate) {
            return Some(candidate.to_string());
        }
    }
    None
}

/// packed-refs를 스트리밍으로 훑는다 — 16MB 스캔 상한, 객체는 절대 안 연다.
fn resolve_ref_packed(common: &Path, reference: &str) -> Option<String> {
    let path = common.join("packed-refs");
    let meta = fs::symlink_metadata(&path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return None;
    }
    let file = fs::File::open(&path).ok()?;
    let mut reader = BufReader::new(file);
    let mut total = 0u64;
    let mut line = Vec::new();
    loop {
        line.clear();
        let n = reader.read_until(b'\n', &mut line).ok()?;
        if n == 0 {
            return None; // EOF — ref를 찾지 못했다.
        }
        total += n as u64;
        if total > PACKED_REFS_SCAN_CAP {
            return None;
        }
        let text = String::from_utf8_lossy(&line);
        let text = text.trim();
        if text.is_empty() || text.starts_with('#') || text.starts_with('^') {
            continue;
        }
        if let Some((sha, name)) = text.split_once(' ') {
            if name.trim() == reference && is_commit_hex(sha.trim()) {
                return Some(sha.trim().to_string());
            }
        }
    }
}

/// HEAD → 40/64hex commit. loose ref → packed-refs 순. unborn이면 None.
/// HEAD는 worktree gitdir에서 읽고(worktree마다 다르다) refs와
/// packed-refs는 공통 gitdir에서 읽는다.
fn resolve_head(gitdir: &Path, common: &Path) -> Option<String> {
    let head = read_capped(&gitdir.join("HEAD"), HEAD_MAX_BYTES)?;
    let line = head.lines().next()?.trim();
    if line.is_empty() {
        return None;
    }
    if let Some(rest) = line
        .get(..4)
        .filter(|prefix| prefix.eq_ignore_ascii_case("ref:"))
        .and_then(|_| line.get(4..))
    {
        let reference = rest.trim();
        // 경로 이탈 차단 — refs/ 접두와 안전 문자만 허용해 loose ref 파일을 읽는다.
        if !valid_ref_name(reference) {
            return None;
        }
        return resolve_ref_loose(gitdir, common, reference)
            .or_else(|| resolve_ref_packed(common, reference));
    }
    if is_commit_hex(line) {
        return Some(line.to_string()); // detached HEAD
    }
    None
}

/// scheme://user[:pw]@host/... 형태에서 userinfo를 벗긴다.
/// scp-like(`git@host:owner/repo`)는 비밀번호가 없으므로 그대로 둔다.
/// 벗기지 못하는 형태면 None — 자격증명이 섞인 채로 보고하는 것보다 낫다.
fn strip_userinfo(url: &str) -> Option<String> {
    let Some(scheme_end) = url.find("://") else {
        return Some(url.to_string()); // scp-like — userinfo 개념이 없다
    };
    let after_scheme = scheme_end + 3;
    let rest = &url[after_scheme..];
    let authority_end = rest.find('/').unwrap_or(rest.len());
    let authority = &rest[..authority_end];
    let Some(at) = authority.rfind('@') else {
        return Some(url.to_string()); // userinfo가 없으면 그대로 — 버리는 게 아니다
    };
    let host_port = &authority[at + 1..];
    // 마지막 @로 자르므로 나머지에 userinfo는 남지 않는다(WHATWG와 같은
    // last-@ 의미 — 서버의 urlsplit 검증과도 일치). 비어 있으면 malformed.
    if host_port.is_empty() {
        return None;
    }
    Some(format!(
        "{}://{}{}",
        &url[..scheme_end],
        host_port,
        &rest[authority_end..]
    ))
}

/// 스킬 디렉터리의 git 상류 증거 — 계약 형태로 반환하거나 None.
///
/// skill_dir가 심볼릭 링크면 실제 경로로 풀고, 거기서 위로 올라가며 가장
/// 가까운 `.git`을 찾는다(중첩 clone이면 가장 안쪽이 스킬의 repo다).
pub fn upstream_evidence(skill_dir: &Path) -> Option<UpstreamEvidence> {
    let resolved = skill_dir.canonicalize().ok()?;
    if !resolved.is_dir() {
        return None;
    }
    let mut worktree_root: Option<PathBuf> = None;
    let mut current = resolved.as_path();
    for _ in 0..WALK_UP_LIMIT {
        if current.join(".git").exists() {
            worktree_root = Some(current.to_path_buf());
            break;
        }
        current = current.parent()?;
    }
    let worktree_root = worktree_root?;
    let gitdir = resolve_gitdir(&worktree_root.join(".git"))?;
    let common = common_gitdir(&gitdir);
    let remote = origin_url(&common)?;
    let commit = resolve_head(&gitdir, &common)?;
    let remote = strip_userinfo(&remote)?;
    let subpath = resolved
        .strip_prefix(&worktree_root)
        .ok()?
        .iter()
        .map(|part| part.to_str())
        .collect::<Option<Vec<_>>>()?
        .join("/");
    // repo 루트가 스킬이면 상대 경로가 비어 있다 — 계약의 canonical 형태는 "."다
    // (server skill_selection.select_files의 루트 선택자와 같다).
    let subpath = if subpath.is_empty() {
        ".".to_string()
    } else {
        subpath
    };
    Some(UpstreamEvidence {
        evidence: "git-metadata-v1".to_string(),
        remote_url: remote,
        commit,
        subpath,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const COMMIT: &str = "6e83444ffacecd38b93d1be8381967de84a427f6";

    fn make_repo(root: &Path, remote: &str) {
        let gitdir = root.join(".git");
        fs::create_dir_all(gitdir.join("refs/heads")).unwrap();
        fs::write(
            gitdir.join("config"),
            format!(
                "[core]\n\tbare = false\n[remote \"origin\"]\n\turl = {remote}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
            ),
        )
        .unwrap();
        fs::write(gitdir.join("HEAD"), "ref: refs/heads/main\n").unwrap();
        fs::write(gitdir.join("refs/heads/main"), format!("{COMMIT}\n")).unwrap();
    }

    #[test]
    fn evidence_for_skill_in_repo_subdir() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        let skill = repo.join("skills/demo");
        fs::create_dir_all(&skill).unwrap();
        let ev = upstream_evidence(&skill).unwrap();
        assert_eq!(ev.evidence, "git-metadata-v1");
        assert_eq!(ev.remote_url, "https://github.com/owner/demo.git");
        assert_eq!(ev.commit, COMMIT);
        assert_eq!(ev.subpath, "skills/demo");
    }

    #[test]
    fn evidence_at_repo_root_has_dot_subpath() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        let ev = upstream_evidence(&repo).unwrap();
        assert_eq!(ev.subpath, ".");
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_skill_dir_resolves_into_clone() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("anthropics-skills");
        make_repo(&repo, "https://github.com/anthropics/skills.git");
        let real = repo.join("skills/claude-api");
        fs::create_dir_all(&real).unwrap();
        let alias = dir.path().join("claude-api");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let ev = upstream_evidence(&alias).unwrap();
        assert_eq!(ev.subpath, "skills/claude-api");
        assert_eq!(ev.commit, COMMIT);
    }

    #[test]
    fn packed_refs_fallback() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::remove_file(repo.join(".git/refs/heads/main")).unwrap();
        fs::write(
            repo.join(".git/packed-refs"),
            format!("# pack-refs with: peeled fully-peeled sorted\n{COMMIT} refs/heads/main\n"),
        )
        .unwrap();
        let ev = upstream_evidence(&repo).unwrap();
        assert_eq!(ev.commit, COMMIT);
    }

    #[test]
    fn detached_head() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::write(repo.join(".git/HEAD"), format!("{COMMIT}\n")).unwrap();
        let ev = upstream_evidence(&repo).unwrap();
        assert_eq!(ev.commit, COMMIT);
    }

    #[test]
    fn gitfile_worktree() {
        let dir = tempfile::tempdir().unwrap();
        let real_gitdir = dir.path().join("gitdirs/wt");
        fs::create_dir_all(&real_gitdir).unwrap();
        fs::write(
            real_gitdir.join("config"),
            "[remote \"origin\"]\n\turl = https://github.com/owner/demo.git\n",
        )
        .unwrap();
        fs::write(real_gitdir.join("HEAD"), format!("{COMMIT}\n")).unwrap();
        let wt = dir.path().join("wt");
        fs::create_dir_all(&wt).unwrap();
        fs::write(
            wt.join(".git"),
            format!("gitdir: {}\n", real_gitdir.display()),
        )
        .unwrap();
        let ev = upstream_evidence(&wt).unwrap();
        assert_eq!(ev.commit, COMMIT);
        assert_eq!(ev.subpath, ".");
    }

    #[test]
    fn linked_worktree_reads_commondir_config_and_refs() {
        // 연결된 worktree: config/refs는 공통 gitdir에, HEAD는 worktree gitdir에.
        let dir = tempfile::tempdir().unwrap();
        let main_gitdir = dir.path().join("main/.git");
        fs::create_dir_all(main_gitdir.join("refs/heads")).unwrap();
        fs::write(
            main_gitdir.join("config"),
            "[remote \"origin\"]\n\turl = https://github.com/owner/demo.git\n",
        )
        .unwrap();
        fs::write(main_gitdir.join("refs/heads/main"), format!("{COMMIT}\n")).unwrap();
        let wt_gitdir = main_gitdir.join("worktrees/wt");
        fs::create_dir_all(&wt_gitdir).unwrap();
        fs::write(wt_gitdir.join("commondir"), "../..\n").unwrap();
        fs::write(wt_gitdir.join("HEAD"), "ref: refs/heads/main\n").unwrap();
        let wt = dir.path().join("wt");
        fs::create_dir_all(&wt).unwrap();
        fs::write(
            wt.join(".git"),
            format!("gitdir: {}\n", wt_gitdir.display()),
        )
        .unwrap();
        let ev = upstream_evidence(&wt).unwrap();
        assert_eq!(ev.commit, COMMIT);
        assert_eq!(ev.remote_url, "https://github.com/owner/demo.git");
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_metadata_files_are_skipped_fail_closed() {
        // config가 유효한 파일을 가리키는 링크여도 따라가지 않는다 —
        // 링크를 읽으면 증거가 '성공적으로' 만들어지므로 None이 fail-closed의 증거다.
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        let elsewhere = dir.path().join("elsewhere-config");
        fs::write(
            &elsewhere,
            "[remote \"origin\"]\n\turl = https://github.com/o/d.git\n",
        )
        .unwrap();
        fs::remove_file(repo.join(".git/config")).unwrap();
        std::os::unix::fs::symlink(&elsewhere, repo.join(".git/config")).unwrap();
        assert_eq!(upstream_evidence(&repo), None);
    }

    #[test]
    fn packed_refs_over_scan_cap_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::remove_file(repo.join(".git/refs/heads/main")).unwrap();
        // 주석 라인으로 16MB를 채우고 끝에 목표 ref를 둔다 — 상한 초과로 읽히지 않아야 한다.
        let filler = format!("#{}\n", "x".repeat(98));
        let mut content = String::new();
        while content.len() < 17 * 1024 * 1024 {
            content.push_str(&filler);
        }
        content.push_str(&format!("{COMMIT} refs/heads/main\n"));
        fs::write(repo.join(".git/packed-refs"), content).unwrap();
        assert_eq!(upstream_evidence(&repo), None);
    }

    #[test]
    fn no_git_anywhere_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let plain = dir.path().join("plain");
        fs::create_dir_all(&plain).unwrap();
        assert_eq!(upstream_evidence(&plain), None);
    }

    #[test]
    fn unborn_branch_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::remove_file(repo.join(".git/refs/heads/main")).unwrap();
        assert_eq!(upstream_evidence(&repo), None);
    }

    #[test]
    fn missing_origin_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::write(
            repo.join(".git/config"),
            "[remote \"upstream\"]\n\turl = https://github.com/o/d.git\n",
        )
        .unwrap();
        assert_eq!(upstream_evidence(&repo), None);
    }

    #[test]
    fn userinfo_is_stripped_before_reporting() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://token@github.com/owner/demo.git");
        let ev = upstream_evidence(&repo).unwrap();
        assert_eq!(ev.remote_url, "https://github.com/owner/demo.git");
        make_repo(&repo, "https://user:pw@github.com/owner/demo.git");
        let ev = upstream_evidence(&repo).unwrap();
        assert!(!ev.remote_url.contains("pw"));
        // scp-like는 비밀번호가 없는 문법 — 그대로 둔다(Python과 동일).
        make_repo(&repo, "git@github.com:owner/demo.git");
        let ev = upstream_evidence(&repo).unwrap();
        assert_eq!(ev.remote_url, "git@github.com:owner/demo.git");
    }

    #[test]
    fn head_ref_path_traversal_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        make_repo(&repo, "https://github.com/owner/demo.git");
        fs::write(repo.join(".git/HEAD"), "ref: ../../etc/passwd\n").unwrap();
        assert_eq!(upstream_evidence(&repo), None);
    }

    #[test]
    fn evidence_serializes_with_exact_wire_keys() {
        let ev = UpstreamEvidence {
            evidence: "git-metadata-v1".into(),
            remote_url: "https://github.com/o/d.git".into(),
            commit: COMMIT.into(),
            subpath: "skills/demo".into(),
        };
        let json = serde_json::to_value(&ev).unwrap();
        assert_eq!(json["evidence"].as_str(), Some("git-metadata-v1"));
        assert!(json.get("remote_url").is_some());
        assert!(json.get("commit").is_some());
        assert!(json.get("subpath").is_some());
    }
}
