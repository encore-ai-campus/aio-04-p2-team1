//! inspection 오케스트레이션의 fail-closed 경로 테스트 — Python
//! `skill_inspection.py`의 대응 동작과 같은 결과여야 한다.

use std::fs;

use ac_skills::{inspect_skill_dir, package_digest};
use serde_json::json;

fn tmp_skill(name: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("ac-skills-test-{name}-{}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).expect("create temp skill dir");
    fs::write(
        dir.join("SKILL.md"),
        "---\nname: test\ndescription: test skill\n---\n\n# Test\n\nNormal content.\n",
    )
    .expect("write SKILL.md");
    dir
}

#[test]
fn unreadable_directory_content_is_reported_unavailable() {
    // digest는 성공하지만 inspection 읽기 단계에서 파일이 사라지면 read_failed.
    let dir = tmp_skill("read-failed");
    let digest = package_digest(&dir).expect("digest");
    // 캐시 키를 격리하기 위해 유일한 경로를 쓴다 — 위 temp dir는 pid 기반.
    fs::remove_file(dir.join("SKILL.md")).expect("remove SKILL.md");
    let result = inspect_skill_dir(&dir, &digest);
    assert_eq!(result["security"]["status"], "unavailable");
    assert_eq!(result["security"]["unavailable_reason"], "read_failed");
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn oversized_file_is_uninspected_not_a_failure() {
    let dir = tmp_skill("oversized");
    // MAX_FILE_BYTES(4MiB)보다 큰 파일 → oversized_file 사유로 partial.
    fs::write(dir.join("large.bin"), vec![b'a'; 4 * 1024 * 1024 + 1]).expect("write large file");
    let digest = package_digest(&dir).expect("digest");
    let result = inspect_skill_dir(&dir, &digest);
    assert_eq!(result["security"]["status"], "inspected");
    assert_eq!(result["security"]["completeness"], "partial");
    assert_eq!(
        result["security"]["uninspected_reasons"],
        json!(["oversized_file"])
    );
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn binary_file_is_uninspected() {
    let dir = tmp_skill("binary");
    fs::write(dir.join("blob.bin"), [0u8, 1, 2, 3, 0, 5]).expect("write binary");
    let digest = package_digest(&dir).expect("digest");
    let result = inspect_skill_dir(&dir, &digest);
    assert_eq!(
        result["security"]["uninspected_reasons"],
        json!(["unreadable_file"])
    );
    fs::remove_dir_all(&dir).ok();
}

#[cfg(unix)]
#[test]
fn symlink_is_read_failed() {
    use std::os::unix::fs::symlink;

    let dir = tmp_skill("symlink");
    symlink("../outside", dir.join("linked")).expect("symlink");
    let result = inspect_skill_dir(&dir, &"0".repeat(64));
    assert_eq!(result["security"]["unavailable_reason"], "read_failed");
    fs::remove_dir_all(&dir).ok();
}
