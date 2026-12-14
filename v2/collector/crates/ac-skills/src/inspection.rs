//! Local Skill 정적 inspection — connector/skill_inspection.py의 Rust 포트.
//!
//! 스킬 디렉터리의 파일을 비신뢰 데이터로 읽어 ac-rules 엔진을 돌리고,
//! sync payload에 붙는 inspection JSON을 만든다. fail closed: 완전한 읽기를
//! 방해하는 모든 조건(링크·읽기 실패·스캔 중 변경·타임아웃)은 "unavailable"이다.

use std::collections::HashMap;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

use ac_rules::{
    completeness_from_uninspected, risk_from_findings, run_static_rules, severity_rank, Finding,
    ScannedText, UninspectedItem, RULE_SET_VERSION,
};
use serde_json::{json, Value};

use crate::inventory::package_digest;

pub const INSPECTION_ENV: &str = "AGENTCENTER_SKILL_INSPECTION";
pub const MAX_FINDINGS: usize = 50;
pub const MAX_FILE_BYTES: u64 = 4 * 1024 * 1024;
pub const MAX_TEXT_BYTES: u64 = 4 * 1024 * 1024;
pub const MAX_SECONDS: f64 = 20.0;
pub const RETRY_SECONDS: u64 = 3600;
const CACHE_MAX: usize = 5000;

/// transient 실패는 RETRY_SECONDS 후 재시도 — 나머지는 새 키(digest 변경)를 기다린다.
const RETRY_REASONS: &[&str] = &["timeout", "read_failed", "internal_error"];

type CacheKey = (String, String, String);
/// (folder, package_sha256, rule_set_version) -> (저장 시각, 결과)
static CACHE: LazyLock<Mutex<HashMap<CacheKey, (Instant, Value)>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// Kill switch: AGENTCENTER_SKILL_INSPECTION=off면 inspection 필드를 생략한다.
pub fn inspection_enabled() -> bool {
    match std::env::var(INSPECTION_ENV) {
        Ok(v) => !matches!(
            v.trim().to_lowercase().as_str(),
            "off" | "0" | "false" | "no"
        ),
        Err(_) => true,
    }
}

fn unavailable(reason: &str, package_sha256: &str) -> Value {
    json!({
        "rule_set_version": RULE_SET_VERSION,
        "package_sha256": package_sha256,
        "security": {"status": "unavailable", "unavailable_reason": reason},
    })
}

enum ReadFailure {
    Failed,
    TimedOut,
}

/// os.walk(followlinks=False) 대응 — 디렉터리별로 파일(이름순)을 먼저 처리하고
/// 하위 디렉터리(이름순)로 재귀한다. 링크·비정규 파일·비UTF8 이름은 ReadFailed.
///
/// Python은 비UTF8 파일명을 surrogateescape로 끝까지 읽지만 JSON 출력 단계에서
/// 깨지는 입력이라, 여기서는 read_failed로 fail closed한다(의도된 차이).
fn walk_read(
    dir: &Path,
    prefix: &str,
    deadline: Instant,
    inputs: &mut Vec<ScannedText>,
    uninspected: &mut Vec<UninspectedItem>,
    text_bytes: &mut u64,
    gap_marked: &mut bool,
) -> Result<(), ReadFailure> {
    if Instant::now() >= deadline {
        return Err(ReadFailure::TimedOut);
    }
    // os.walk는 디렉터리 읽기 오류를 무시한다(onerror 미지정).
    let Ok(entries) = fs::read_dir(dir) else {
        return Ok(());
    };
    let Ok(entries) = entries.collect::<Result<Vec<_>, _>>() else {
        return Ok(());
    };
    let mut dirs: Vec<(String, PathBuf)> = Vec::new();
    let mut files: Vec<(String, PathBuf)> = Vec::new();
    for entry in entries {
        let path = entry.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            return Err(ReadFailure::Failed);
        };
        if meta.file_type().is_symlink() {
            // 링크 디렉터리든 파일이든 Python도 결국 ReadFailed다.
            return Err(ReadFailure::Failed);
        }
        let Some(name) = entry.file_name().to_str().map(str::to_string) else {
            return Err(ReadFailure::Failed);
        };
        if meta.is_dir() {
            dirs.push((name, path));
        } else if meta.is_file() {
            files.push((name, path));
        } else {
            return Err(ReadFailure::Failed); // not a regular file
        }
    }
    dirs.sort_by(|a, b| a.0.cmp(&b.0));
    files.sort_by(|a, b| a.0.cmp(&b.0));

    for (name, path) in &files {
        let rel = if prefix.is_empty() {
            name.clone()
        } else {
            format!("{prefix}/{name}")
        };
        let Ok(meta) = fs::symlink_metadata(path) else {
            return Err(ReadFailure::Failed);
        };
        if meta.len() > MAX_FILE_BYTES {
            uninspected.push(UninspectedItem::new("oversized_file", &rel, ""));
            continue;
        }
        let mut data = Vec::new();
        let read_result = (|| -> std::io::Result<()> {
            let fh = fs::File::open(path)?;
            fh.take(MAX_FILE_BYTES + 1).read_to_end(&mut data)?;
            Ok(())
        })();
        if read_result.is_err() {
            return Err(ReadFailure::Failed);
        }
        if data.len() as u64 > MAX_FILE_BYTES {
            uninspected.push(UninspectedItem::new("oversized_file", &rel, ""));
            continue;
        }
        // 서버 스캐너와 같은 정책: 첫 8KiB의 NUL → binary.
        if data[..data.len().min(8192)].contains(&0) {
            uninspected.push(UninspectedItem::new("unreadable_file", &rel, ""));
            continue;
        }
        // Python 3.15 decode(errors="replace")는 maximal-subpart 치환 —
        // Rust String::from_utf8_lossy와 같은 알고리즘이다.
        let text = match String::from_utf8(data) {
            Ok(t) => t,
            Err(e) => String::from_utf8_lossy(e.as_bytes()).into_owned(),
        };
        if text.trim().is_empty() {
            continue;
        }
        let size = text.len() as u64;
        if *text_bytes + size > MAX_TEXT_BYTES {
            if !*gap_marked {
                uninspected.push(UninspectedItem::new("analysis_gap", "", ""));
                *gap_marked = true;
            }
            continue;
        }
        *text_bytes += size;
        inputs.push(ScannedText::new(rel, text));
    }
    for (name, path) in &dirs {
        let rel = if prefix.is_empty() {
            name.clone()
        } else {
            format!("{prefix}/{name}")
        };
        walk_read(
            path,
            &rel,
            deadline,
            inputs,
            uninspected,
            text_bytes,
            gap_marked,
        )?;
    }
    Ok(())
}

fn finding_meta(f: &Finding) -> Value {
    // evidence·review note는 로컬에만 둔다 — 식별자와 위치만 보낸다.
    json!({
        "rule_id": f.rule_id,
        "category": f.category,
        "severity": f.severity,
        "file": f.path,
        "start_line": f.start_line,
        "end_line": f.end_line,
    })
}

fn inspect(skill_dir: &Path, package_sha256: &str, max_seconds: f64) -> Value {
    let deadline = Instant::now() + Duration::from_secs_f64(max_seconds.max(0.0));
    let mut inputs: Vec<ScannedText> = Vec::new();
    let mut uninspected: Vec<UninspectedItem> = Vec::new();
    let mut text_bytes = 0u64;
    let mut gap_marked = false;
    let read = walk_read(
        skill_dir,
        "",
        deadline,
        &mut inputs,
        &mut uninspected,
        &mut text_bytes,
        &mut gap_marked,
    );
    match read {
        Err(ReadFailure::TimedOut) => return unavailable("timeout", package_sha256),
        Err(ReadFailure::Failed) => return unavailable("read_failed", package_sha256),
        Ok(()) => {}
    }
    let mut findings: Vec<Finding> = Vec::new();
    for scanned in &inputs {
        let outcome = run_static_rules(std::slice::from_ref(scanned), Some(deadline));
        if outcome.timed_out {
            return unavailable("timeout", package_sha256);
        }
        findings.extend(outcome.findings);
        uninspected.extend(outcome.uninspected);
    }
    // 결과는 보고되는 digest와 정확히 같은 내용을 설명해야 한다 — 읽는 동안
    // 폴더가 바뀌었으면 unavailable/read_failed.
    if package_digest(skill_dir).as_deref() != Some(package_sha256) {
        return unavailable("read_failed", package_sha256);
    }
    findings.sort_by(|a, b| {
        (-severity_rank(&a.severity))
            .cmp(&(-severity_rank(&b.severity)))
            .then_with(|| a.path.cmp(&b.path))
            .then_with(|| a.start_line.cmp(&b.start_line))
            .then_with(|| a.rule_id.cmp(&b.rule_id))
    });
    let risk = risk_from_findings(&findings);
    let completeness = completeness_from_uninspected(&uninspected);
    let mut reasons: Vec<String> = uninspected
        .iter()
        .map(|u| u.reason.clone())
        .collect::<std::collections::HashSet<_>>()
        .into_iter()
        .collect();
    reasons.sort();
    let truncated = findings.len() > MAX_FINDINGS;
    let metas: Vec<Value> = findings
        .iter()
        .take(MAX_FINDINGS)
        .map(finding_meta)
        .collect();
    json!({
        "rule_set_version": RULE_SET_VERSION,
        "package_sha256": package_sha256,
        "security": {
            "status": "inspected",
            "risk": risk,
            "completeness": completeness,
            "finding_count": findings.len(),
            "findings": metas,
            "findings_truncated": truncated,
            "uninspected_reasons": reasons,
        },
    })
}

/// 스킬 폴더 1개의 inspection payload — (folder, digest, rule set) 기준 캐시.
pub fn inspect_skill_dir(skill_dir: &Path, package_sha256: &str) -> Value {
    if package_sha256.is_empty() {
        return unavailable("digest_unavailable", "");
    }
    let key = (
        skill_dir.to_string_lossy().into_owned(),
        package_sha256.to_string(),
        RULE_SET_VERSION.to_string(),
    );
    let now = Instant::now();
    {
        let cache = CACHE.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((stored_at, result)) = cache.get(&key) {
            let reason = result["security"]
                .get("unavailable_reason")
                .and_then(Value::as_str);
            let retryable = reason.is_some_and(|r| RETRY_REASONS.contains(&r));
            if !retryable || now.duration_since(*stored_at) < Duration::from_secs(RETRY_SECONDS) {
                return result.clone();
            }
        }
    }
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        inspect(skill_dir, package_sha256, MAX_SECONDS)
    }))
    .unwrap_or_else(|_| unavailable("internal_error", package_sha256));
    let mut cache = CACHE.lock().unwrap_or_else(|e| e.into_inner());
    if cache.len() >= CACHE_MAX {
        cache.clear();
    }
    cache.insert(key, (now, result.clone()));
    result
}
