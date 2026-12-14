//! Skill directory inventory — mirrors the Python collector's sync payload.

use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use ac_core::{sha256_bytes, sha256_hex};
use caseless::default_case_fold_str;
use chrono::{TimeZone, Utc};
use serde::{Deserialize, Serialize};
use unicode_normalization::UnicodeNormalization;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SkillItem {
    pub name: String,
    pub relpath: String,
    pub enabled: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    /// SPDX 식별자 등 단일 라인 값 — 64자(유니코드 코드포인트) 상한.
    /// SKILL.md frontmatter에 없으면 None(직렬화 시 필드 생략).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub license: Option<String>,
    #[serde(default)]
    pub allowed_tools: Vec<String>,
    pub file_count: u64,
    pub size_bytes: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mtime: Option<String>,
    pub has_skill_md: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub parse_error: Option<String>,
    /// skill-package-content-v1 exact identity. None = 계산 불가(서버는 매칭하지 않음).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub package_sha256: Option<String>,
    /// 정적 inspection 메타데이터(skill-inspection-v1) — kill switch가 켜져 있으면 생략.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub inspection: Option<serde_json::Value>,
    /// skill-integrity-v2 — git clone 안의 스킬이면 상류 증거를 싣는다.
    /// 증거 부재(git 밖, unborn branch, origin 없음 등)는 필드 생략 —
    /// 서버는 missing을 "unknown"으로 취급하며 에러가 아니다.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub upstream: Option<crate::git_evidence::UpstreamEvidence>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SkillSource {
    pub id: String,
    pub path: String,
    pub reachable: bool,
    pub skills: Vec<SkillItem>,
}

fn rfc3339(time: SystemTime) -> Option<String> {
    time.duration_since(SystemTime::UNIX_EPOCH)
        .ok()
        .and_then(|d| {
            Utc.timestamp_opt(d.as_secs() as i64, d.subsec_nanos())
                .single()
        })
        .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
}

fn frontmatter(text: &str) -> (Option<String>, Option<String>, Option<String>, Vec<String>) {
    let mut name = None;
    let mut description = None;
    let mut license = None;
    let mut tools = Vec::new();
    let mut lines = text.lines();
    if lines.next().map(str::trim) != Some("---") {
        return (name, description, license, tools);
    }
    for line in lines {
        let line = line.trim();
        if line == "---" {
            break;
        }
        if let Some(v) = line.strip_prefix("name:") {
            name = Some(v.trim().trim_matches('"').to_string());
        } else if let Some(v) = line.strip_prefix("description:") {
            description = Some(v.trim().trim_matches('"').to_string());
        } else if let Some(v) = line.strip_prefix("license:") {
            license = Some(v.trim().trim_matches('"').to_string());
        } else if let Some(v) = line.strip_prefix("allowed-tools:") {
            tools = v
                .trim()
                .trim_start_matches('[')
                .trim_end_matches(']')
                .split(',')
                .map(|s| s.trim().trim_matches('"').to_string())
                .filter(|s| !s.is_empty())
                .collect();
        }
    }
    (name, description, license, tools)
}

/// 디렉터리 중첩 깊이 상한 — 비정상적으로 깊은 트리의 스택 고갈 방지.
/// 상한을 넘는 디렉터리는 크기 집계에서 제외한다.
const MAX_DIR_DEPTH: usize = 64;

fn dir_stats(root: &Path) -> (u64, u64) {
    let (mut count, mut size) = (0u64, 0u64);
    // 재귀 대신 명시 스택 — 깊이 상한으로 순회 범위를 제한한다.
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(meta) = entry.metadata() else { continue };
            if meta.file_type().is_symlink() {
                continue;
            }
            if meta.is_dir() {
                if depth < MAX_DIR_DEPTH {
                    stack.push((entry.path(), depth + 1));
                }
            } else {
                count += 1;
                size += meta.len();
            }
        }
    }
    (count, size)
}

// connector/skill_inventory.py package_digest와 byte-compatible해야 한다.
const PACKAGE_POLICY: &str = "skill-package-content-v1";
const PACKAGE_MAX_FILES: usize = 2000;
const PACKAGE_MAX_BYTES: u64 = 64 * 1024 * 1024;
const PACKAGE_MAX_FILE_BYTES: u64 = 200 * 1024 * 1024;

struct PackageFile {
    path: String,
    size: u64,
    sha256: [u8; 32],
}

#[cfg(unix)]
fn number_of_links(_path: &Path, meta: &fs::Metadata) -> u64 {
    use std::os::unix::fs::MetadataExt;
    meta.nlink()
}

#[cfg(windows)]
fn number_of_links(path: &Path, _meta: &fs::Metadata) -> u64 {
    use std::os::windows::ffi::OsStrExt;

    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION,
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
        OPEN_EXISTING,
    };

    let mut wide: Vec<u16> = path.as_os_str().encode_wide().collect();
    wide.push(0);
    // SAFETY: wide is NUL-terminated and outlives the call. A zero-access handle is
    // sufficient for metadata queries; OPEN_REPARSE_POINT keeps the lookup on the
    // same entry already inspected with symlink_metadata. The handle is always closed.
    let handle = unsafe {
        CreateFileW(
            wide.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return u64::MAX;
    }
    let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
    // SAFETY: handle is valid here and info is a writable BY_HANDLE_FILE_INFORMATION.
    let ok = unsafe { GetFileInformationByHandle(handle, &mut info) };
    // SAFETY: handle is valid and is closed exactly once.
    unsafe {
        CloseHandle(handle);
    }
    if ok == 0 {
        u64::MAX
    } else {
        u64::from(info.nNumberOfLinks)
    }
}

#[cfg(not(any(unix, windows)))]
fn number_of_links(_path: &Path, _meta: &fs::Metadata) -> u64 {
    // 링크 수를 알 수 없는 플랫폼에서는 fail-closed.
    u64::MAX
}

#[cfg(unix)]
fn mtime_ns(meta: &fs::Metadata) -> i128 {
    use std::os::unix::fs::MetadataExt;
    i128::from(meta.mtime()) * 1_000_000_000 + i128::from(meta.mtime_nsec())
}

#[cfg(not(unix))]
fn mtime_ns(meta: &fs::Metadata) -> i128 {
    meta.modified()
        .ok()
        .and_then(|time| time.duration_since(SystemTime::UNIX_EPOCH).ok())
        .map(|duration| duration.as_nanos() as i128)
        .unwrap_or(0)
}

fn file_sha256(path: &Path, before: &fs::Metadata) -> Option<[u8; 32]> {
    // Python 구현처럼 읽는 도중 size/mtime이 바뀌면 identity를 신뢰하지 않는다.
    // 캐시는 출력에 영향이 없는 성능 최적화라서 여기서는 생략한다.
    // 검사 당시 크기 + 1바이트까지만 읽는다. 다른 프로세스가 파일을 크게 늘려도
    // 사후 변경 검사에서 거부되기 전까지 메모리가 무한히 늘지 않는다.
    let read_cap = before.len().saturating_add(1);
    let mut bytes = Vec::new();
    fs::File::open(path)
        .ok()?
        .take(read_cap)
        .read_to_end(&mut bytes)
        .ok()?;
    let after = fs::metadata(path).ok()?;
    if after.len() != before.len() || mtime_ns(&after) != mtime_ns(before) {
        return None;
    }
    Some(sha256_bytes(&bytes))
}

fn safe_package_path(rel: &str) -> bool {
    if !rel.nfc().eq(rel.chars()) {
        return false;
    }
    let parts: Vec<&str> = rel.split('/').collect();
    if parts.len() > 32 {
        return false;
    }
    parts.iter().all(|part| {
        !part.is_empty()
            && *part != "."
            && *part != ".."
            && !part.contains(':')
            && !part.ends_with('.')
            && !part.ends_with(' ')
            && !part.chars().any(|c| (c as u32) < 32)
    })
}

fn has_file_directory_collision(seen: &HashSet<String>) -> bool {
    seen.iter().any(|key| {
        let parts: Vec<&str> = key.split('/').collect();
        let slash_count = key.bytes().filter(|b| *b == b'/').count();
        (1..slash_count + 1).any(|i| seen.contains(&parts[..i].join("/")))
    })
}

fn python_casefold(text: &str) -> String {
    // caseless 0.2.2의 folding table은 Unicode 16이다. Python 3.15의 Unicode 17
    // casefold와 전체 scalar range를 비교하면 아래 28개만 다르므로 그 delta를 보정한다.
    let unicode17_delta: String = text
        .chars()
        .map(|c| match c {
            '\u{a7ce}' => '\u{a7cf}',
            '\u{a7d2}' => '\u{a7d3}',
            '\u{a7d4}' => '\u{a7d5}',
            '\u{16ea0}'..='\u{16eb8}' => char::from_u32(c as u32 + 0x1b).unwrap_or(c),
            _ => c,
        })
        .collect();
    default_case_fold_str(&unicode17_delta)
}

/// Python connector의 `package_digest()`와 같은 skill-package-content-v1 identity.
///
/// 파일 바이트만 해시하고 실행/파싱하지 않는다. 링크, 특수 파일, 불안전하거나
/// 모호한 경로, 루트 SKILL.md 부재, 크기/개수 상한 초과면 None이다.
pub fn package_digest(skill_dir: &Path) -> Option<String> {
    let mut inventory: Vec<PackageFile> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut total = 0u64;
    // os.walk(followlinks=False)처럼 symlink directory를 따라가지 않는다.
    // 순서는 최종 정렬에서 제거되므로 명시 스택 순서는 digest에 영향이 없다.
    let mut stack = vec![(skill_dir.to_path_buf(), String::new())];
    while let Some((dir, prefix)) = stack.pop() {
        // os.walk는 onerror 미지정 시 디렉터리 읽기 오류를 무시한다.
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        // os.walk는 scandir iteration 도중 오류가 나면 그 디렉터리 yield를 통째로 건너뛴다.
        let Ok(entries) = entries.collect::<Result<Vec<_>, _>>() else {
            continue;
        };
        for entry in entries {
            let path = entry.path();
            let file_name = entry.file_name();
            let name = file_name.to_str()?;
            // skill-integrity-v2 — `.git` 경로(디렉터리·gitfile 모두)는 패키지
            // 내용이 아니다. git은 `.git`을 tree에 넣지 못해 상류 아카이브에 절대
            // 없고, 객체 저장소(종종 하드링크)를 해시하면 digest가 무의미해진다.
            // 심볼릭 링크·하드링크 거부보다 먼저 제외해야 한다 —
            // connector/skill_inventory.py·server skill_package와 byte parity.
            if name == ".git" {
                continue;
            }
            // Python lstat과 같은 non-following metadata.
            let Ok(meta) = fs::symlink_metadata(&path) else {
                return None;
            };
            if meta.file_type().is_symlink() {
                return None;
            }
            let rel = if prefix.is_empty() {
                name.to_string()
            } else {
                format!("{prefix}/{name}")
            };
            if meta.is_dir() {
                stack.push((path, rel));
                continue;
            }
            if !meta.is_file() || number_of_links(&path, &meta) > 1 {
                return None;
            }
            if !safe_package_path(&rel) {
                return None;
            }
            // Python str.casefold()에 대응하는 full Unicode case folding.
            if !seen.insert(python_casefold(&rel)) {
                return None;
            }
            total = total.checked_add(meta.len())?;
            if inventory.len() >= PACKAGE_MAX_FILES
                || meta.len() > PACKAGE_MAX_FILE_BYTES
                || total > PACKAGE_MAX_BYTES
            {
                return None;
            }
            let sha256 = file_sha256(&path, &meta)?;
            inventory.push(PackageFile {
                path: rel,
                size: meta.len(),
                sha256,
            });
        }
    }

    if !inventory.iter().any(|item| item.path == "SKILL.md") || has_file_directory_collision(&seen)
    {
        return None;
    }
    inventory.sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));

    // 정규 직렬화: policy + NUL 후 각 파일마다
    // len(path_utf8) u64be | path_utf8 | size u64be | file sha256 raw bytes.
    let mut canonical = Vec::new();
    canonical.extend_from_slice(PACKAGE_POLICY.as_bytes());
    canonical.push(0);
    for item in &inventory {
        let name = item.path.as_bytes();
        canonical.extend_from_slice(&(name.len() as u64).to_be_bytes());
        canonical.extend_from_slice(name);
        canonical.extend_from_slice(&item.size.to_be_bytes());
        canonical.extend_from_slice(&item.sha256);
    }
    Some(sha256_hex(&canonical))
}

pub fn scan_skill_dir(dir: &Path, enabled: bool, relpath: &str) -> SkillItem {
    let name = dir
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(relpath)
        .to_string();
    let skill_md = dir.join("SKILL.md");
    let (mut description, version, mut license, mut allowed_tools) = (None, None, None, Vec::new());
    let mut parse_error = None;
    let mut has_skill_md = false;
    if let Ok(text) = fs::read_to_string(&skill_md) {
        has_skill_md = true;
        let (fm_name, fm_desc, fm_license, tools) = frontmatter(&text);
        description = fm_desc.or(fm_name);
        license = fm_license
            .filter(|s| !s.trim().is_empty())
            .map(|s| s.chars().take(64).collect());
        allowed_tools = tools;
    } else if skill_md.exists() {
        parse_error = Some("SKILL.md could not be read".into());
    }
    let (file_count, size_bytes) = dir_stats(dir);
    // 정적 inspection은 digest가 있어야 의미가 있다 — 없으면 unavailable/digest_unavailable.
    // kill switch가 off면 inspection 필드 자체를 생략한다.
    let digest = package_digest(dir);
    let inspection = if crate::inspection::inspection_enabled() {
        Some(crate::inspection::inspect_skill_dir(
            dir,
            digest.as_deref().unwrap_or(""),
        ))
    } else {
        None
    };
    let mtime = fs::metadata(dir)
        .and_then(|m| m.modified())
        .ok()
        .and_then(rfc3339);
    // skill-integrity-v2 — 증거 수집은 순수 파일 읽기이며 어떤 실패도
    // 스캔을 죽이지 않는다(내부적으로 Option으로만 실패를 표현한다).
    let upstream = crate::git_evidence::upstream_evidence(dir);
    SkillItem {
        name,
        relpath: relpath.to_string(),
        enabled,
        description,
        version,
        license,
        allowed_tools,
        file_count,
        size_bytes,
        mtime,
        has_skill_md,
        parse_error,
        package_sha256: digest,
        inspection,
        upstream,
    }
}

fn scan_children(root: &Path, enabled: bool, prefix: &str) -> Vec<SkillItem> {
    let mut out = Vec::new();
    let Ok(entries) = fs::read_dir(root) else {
        return out;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        // skill-integrity-v2 parity fix — Python은 `child.is_dir()`로 심볼릭
        // 링크를 따라가 스캔한다(실제 `~/.claude/skills`는 거의 전부 링크다).
        // 링크 자체를 거부하는 digest 규칙은 스킬 *내부* 항목에만 적용되고
        // 최상위 진입점에는 적용되지 않으므로, 여기서도 메타데이터를 따라가야
        // 두 컬렉터의 인벤토리가 같아진다. 끊어진 링크·파일 링크는 건너뛴다.
        let Ok(meta) = fs::metadata(&path) else {
            continue;
        };
        if !meta.is_dir() {
            continue;
        }
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if name.starts_with('.') {
            continue;
        }
        let relpath = if prefix.is_empty() {
            name.to_string()
        } else {
            format!("{prefix}/{name}")
        };
        out.push(scan_skill_dir(&path, enabled, &relpath));
    }
    out
}

pub fn scan_source(id: &str, root: &Path) -> SkillSource {
    if !root.is_dir() {
        return SkillSource {
            id: id.to_string(),
            path: root.display().to_string(),
            reachable: false,
            skills: Vec::new(),
        };
    }
    let mut skills = scan_children(root, true, "");
    skills.extend(scan_children(&root.join(".disabled"), false, ".disabled"));
    skills.sort_by(|a, b| a.relpath.cmp(&b.relpath));
    SkillSource {
        id: id.to_string(),
        path: root.display().to_string(),
        reachable: true,
        skills,
    }
}

/// 기본 스킬 루트(플랫폼 공통 홈 기준).
pub fn default_roots(home: &Path) -> Vec<(&'static str, PathBuf)> {
    vec![
        ("agents", home.join(".agents/skills")),
        ("claude", home.join(".claude/skills")),
        ("codex", home.join(".codex/skills")),
        ("devin", home.join(".config/devin/skills")),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scans_skill_md_disabled_and_missing() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        fs::create_dir_all(root.join("ok")).unwrap();
        fs::write(
            root.join("ok/SKILL.md"),
            "---\nname: my-skill\ndescription: does things\nallowed-tools: [Read, Bash]\n---\nbody\n",
        )
        .unwrap();
        fs::create_dir_all(root.join(".disabled/off")).unwrap();
        fs::write(root.join(".disabled/off/SKILL.md"), "---\nname: off\n---\n").unwrap();
        fs::create_dir_all(root.join("empty")).unwrap();

        let source = scan_source("agents", root);
        assert!(source.reachable);
        assert_eq!(source.skills.len(), 3);
        let ok = source.skills.iter().find(|s| s.name == "ok").unwrap();
        assert!(ok.enabled && ok.has_skill_md);
        assert_eq!(ok.description.as_deref(), Some("does things"));
        assert_eq!(ok.license, None);
        assert_eq!(ok.allowed_tools, vec!["Read", "Bash"]);
        assert_eq!(ok.package_sha256.as_deref().map(str::len), Some(64));
        assert!(serde_json::to_value(ok).unwrap()["package_sha256"].is_string());
        assert_eq!(
            package_digest(&root.join("ok")).as_deref(),
            ok.package_sha256.as_deref()
        );
        let off = source.skills.iter().find(|s| s.name == "off").unwrap();
        assert!(!off.enabled);
        assert_eq!(off.relpath, ".disabled/off");
        let empty = source.skills.iter().find(|s| s.name == "empty").unwrap();
        assert!(!empty.has_skill_md);
        assert!(empty.package_sha256.is_none());
    }

    #[test]
    fn license_present_missing_and_truncated() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        fs::create_dir_all(root.join("mit")).unwrap();
        fs::write(
            root.join("mit/SKILL.md"),
            "---\nname: mit-skill\nlicense: MIT\n---\nbody\n",
        )
        .unwrap();
        fs::create_dir_all(root.join("long")).unwrap();
        let long_license = "A".repeat(80);
        fs::write(
            root.join("long/SKILL.md"),
            format!("---\nlicense: {long_license}\n---\nbody\n"),
        )
        .unwrap();
        fs::create_dir_all(root.join("empty-lic")).unwrap();
        fs::write(
            root.join("empty-lic/SKILL.md"),
            "---\nlicense:\n---\nbody\n",
        )
        .unwrap();
        fs::create_dir_all(root.join("plain")).unwrap();

        let source = scan_source("agents", root);
        let mit = source.skills.iter().find(|s| s.name == "mit").unwrap();
        assert_eq!(mit.license.as_deref(), Some("MIT"));
        assert!(serde_json::to_value(mit).unwrap()["license"].is_string());
        let long = source.skills.iter().find(|s| s.name == "long").unwrap();
        assert_eq!(long.license.as_deref(), Some("A".repeat(64).as_str()));
        assert_eq!(long.license.as_ref().unwrap().chars().count(), 64);
        let empty = source
            .skills
            .iter()
            .find(|s| s.name == "empty-lic")
            .unwrap();
        assert_eq!(empty.license, None);
        let plain = source.skills.iter().find(|s| s.name == "plain").unwrap();
        assert_eq!(plain.license, None);
        // None은 직렬화에서 필드 생략.
        assert!(serde_json::to_value(plain)
            .unwrap()
            .get("license")
            .is_none());
    }

    #[test]
    fn missing_root_is_unreachable() {
        let source = scan_source("agents", Path::new("/definitely/not/here"));
        assert!(!source.reachable);
        assert!(source.skills.is_empty());
    }

    #[test]
    fn dir_stats_stops_at_depth_limit() {
        let dir = tempfile::tempdir().unwrap();
        let mut deep = dir.path().to_path_buf();
        for _ in 0..(MAX_DIR_DEPTH + 2) {
            deep = deep.join("d");
        }
        fs::create_dir_all(&deep).unwrap();
        fs::write(deep.join("hidden.txt"), "x").unwrap();
        fs::write(dir.path().join("top.txt"), "x").unwrap();
        // hidden.txt는 깊이 상한 밖 — top.txt 1개만 집계된다.
        assert_eq!(dir_stats(dir.path()), (1, 1));
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_child_is_scanned_and_reports_upstream_evidence() {
        // skill-integrity-v2 parity fix — 실제 `~/.claude/skills` 레이아웃:
        // 소스 디렉터리의 자식은 git clone 안 디렉터리로의 심볼릭 링크다.
        // Python scan_source와 같이 링크를 따라가 스캔하고 증거를 실어야 한다.
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("clone");
        let gitdir = repo.join(".git");
        fs::create_dir_all(gitdir.join("refs/heads")).unwrap();
        fs::write(
            gitdir.join("config"),
            "[remote \"origin\"]\n\turl = https://github.com/owner/demo.git\n",
        )
        .unwrap();
        fs::write(gitdir.join("HEAD"), "ref: refs/heads/main\n").unwrap();
        fs::write(
            gitdir.join("refs/heads/main"),
            "6e83444ffacecd38b93d1be8381967de84a427f6\n",
        )
        .unwrap();
        let real = repo.join("skills/demo");
        fs::create_dir_all(&real).unwrap();
        fs::write(real.join("SKILL.md"), "---\nname: demo\n---\n").unwrap();

        let source = dir.path().join("source");
        fs::create_dir_all(&source).unwrap();
        std::os::unix::fs::symlink(&real, source.join("demo")).unwrap();

        let scanned = scan_source("claude", &source);
        assert_eq!(scanned.skills.len(), 1);
        let item = &scanned.skills[0];
        assert_eq!(item.name, "demo");
        let ev = item.upstream.as_ref().expect("upstream evidence");
        assert_eq!(ev.subpath, "skills/demo");
        assert_eq!(ev.remote_url, "https://github.com/owner/demo.git");
        // wire shape — upstream은 remote_url/commit/subpath 키로 직렬화된다.
        let json = serde_json::to_value(item).unwrap();
        assert!(json["upstream"]["commit"].is_string());
    }

    #[test]
    fn skill_outside_git_has_no_upstream_key() {
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(dir.path().join("plain")).unwrap();
        fs::write(dir.path().join("plain/SKILL.md"), "---\nname: plain\n---\n").unwrap();
        let scanned = scan_source("agents", dir.path());
        let item = scanned.skills.iter().find(|s| s.name == "plain").unwrap();
        assert!(item.upstream.is_none());
        // None이면 wire에서 필드 자체가 생략된다 — 서버는 missing을 unknown으로 읽는다.
        assert!(serde_json::to_value(item)
            .unwrap()
            .get("upstream")
            .is_none());
    }

    fn hex_bytes(hex: &str) -> Vec<u8> {
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    }

    fn write_fixture_file(root: &Path, rel: &str, data: &[u8]) -> std::io::Result<()> {
        let path = root.join(rel);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(path, data)
    }

    fn materialize_golden(root: &Path, ops: &[serde_json::Value]) -> Result<(), String> {
        for op in ops {
            let kind = op["op"].as_str().ok_or("missing op")?;
            let rel = op["path"]
                .as_str()
                .or_else(|| op["pattern"].as_str())
                .ok_or("missing path")?;
            let path = root.join(rel);
            let result = match kind {
                "file" => {
                    write_fixture_file(root, rel, &hex_bytes(op["hex"].as_str().unwrap_or("")))
                        .map_err(|e| e.to_string())
                }
                "sparse_file" => {
                    if let Some(parent) = path.parent() {
                        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                    }
                    fs::File::create(&path)
                        .and_then(|f| f.set_len(op["size"].as_u64().unwrap_or(0)))
                        .map_err(|e| e.to_string())
                }
                "repeat_file" => {
                    let data = hex_bytes(op["hex"].as_str().unwrap_or(""));
                    let count = op["count"].as_u64().unwrap_or(0);
                    let pattern = op["pattern"].as_str().unwrap_or("");
                    (0..count).try_for_each(|i| {
                        write_fixture_file(root, &pattern.replace("{i}", &i.to_string()), &data)
                            .map_err(|e| e.to_string())
                    })
                }
                "symlink" => {
                    if let Some(parent) = path.parent() {
                        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                    }
                    let target = op["target"].as_str().unwrap_or("");
                    #[cfg(unix)]
                    {
                        std::os::unix::fs::symlink(target, &path).map_err(|e| e.to_string())
                    }
                    #[cfg(windows)]
                    {
                        let target_path = root.join(target);
                        if target_path.is_dir() {
                            std::os::windows::fs::symlink_dir(target, &path)
                        } else {
                            std::os::windows::fs::symlink_file(target, &path)
                        }
                        .map_err(|e| e.to_string())
                    }
                    #[cfg(not(any(unix, windows)))]
                    {
                        Err("symlink unsupported on this platform".to_string())
                    }
                }
                "hardlink" => {
                    if let Some(parent) = path.parent() {
                        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                    }
                    fs::hard_link(root.join(op["target"].as_str().unwrap_or("")), &path)
                        .map_err(|e| e.to_string())
                }
                _ => Err(format!("unknown op: {kind}")),
            };
            result?;
        }
        Ok(())
    }

    fn filesystem_is_case_sensitive(root: &Path) -> bool {
        let probe = root.join("case-probe");
        if fs::create_dir(&probe).is_err() {
            return true;
        }
        let lower = probe.join("a");
        let upper = probe.join("A");
        if fs::write(&lower, b"one").is_err() || fs::write(&upper, b"two").is_err() {
            return true;
        }
        fs::read_dir(&probe)
            .map(|entries| entries.count() == 2)
            .unwrap_or(true)
    }

    #[test]
    fn file_directory_collision_matches_python_prefix_rule() {
        let collision: HashSet<String> = ["a".to_string(), "a/b".to_string()].into_iter().collect();
        assert!(has_file_directory_collision(&collision));
        let no_collision: HashSet<String> =
            ["a/b".to_string(), "a/c".to_string()].into_iter().collect();
        assert!(!has_file_directory_collision(&no_collision));
    }

    #[test]
    fn casefold_matches_python_full_folding_examples() {
        assert_eq!(python_casefold("straße.txt"), "strasse.txt");
        assert_eq!(python_casefold("ſ.txt"), "s.txt");
        assert_eq!(python_casefold("ﬃ.txt"), "ffi.txt");
        // Unicode 17 additions absent from caseless 0.2.2's Unicode 16 table.
        assert_eq!(python_casefold("\u{a7ce}\u{16ea0}"), "\u{a7cf}\u{16ebb}");
    }

    #[test]
    fn package_digest_matches_python_golden_vectors() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../tests/package_digest_golden.json")).unwrap();
        let cases = fixture["cases"].as_array().unwrap();
        let case_sensitive_root = tempfile::tempdir().unwrap();
        let case_sensitive = filesystem_is_case_sensitive(case_sensitive_root.path());
        let mut ran = 0usize;
        let mut skipped = Vec::new();
        for case in cases {
            let name = case["name"].as_str().unwrap();
            if case["requires_case_sensitive"].as_bool().unwrap_or(false) && !case_sensitive {
                skipped.push(name.to_string());
                continue;
            }
            let tmp = tempfile::tempdir().unwrap();
            let root = tmp.path().join("case");
            fs::create_dir(&root).unwrap();
            if let Err(err) = materialize_golden(&root, case["ops"].as_array().unwrap()) {
                skipped.push(format!("{name}: {err}"));
                continue;
            }
            let expected = case["expected"].as_str().map(str::to_string);
            assert_eq!(package_digest(&root), expected, "golden case {name}");
            ran += 1;
        }
        eprintln!(
            "package digest golden cases: {ran}/{} ran, skipped: {skipped:?}",
            cases.len()
        );
        assert!(
            ran >= 3,
            "no digest-positive golden cases ran; skipped: {skipped:?}"
        );
    }
}
