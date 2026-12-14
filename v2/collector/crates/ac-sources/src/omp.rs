//! omp (oh my pi) 세션 소스 — `~/.omp/agent/sessions/<프로젝트>/<ts>_<uuid>.jsonl`.
//!
//! Python `connector/local_session_sources.py::scan_omp` 포팅.
//! root = omp 에이전트 데이터 디렉터리(`~/.omp/agent`, sessions/ 포함).
//! 세션 디렉터리 내부의 서브에이전트 jsonl은 재귀하지 않는다 — 프로젝트
//! 디렉터리 직계 `*.jsonl`만 세션으로 본다.

use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::claude::Snapshot;
use crate::localdb;

pub const OMP_PREFIX: &str = "omp-";
pub const OMP_CLIENT: &str = "omp";
pub const OMP_PROVIDER: &str = "omp";

/// 비정상적으로 큰 트랜스크립트는 건너뛴다 — Python _OMP_MAX_FILE_BYTES와 동일.
const MAX_FILE_BYTES: u64 = 64 * 1024 * 1024;
/// 스캔 1회 상한 — 파일 수에 비례한 폴링 지연·메모리를 막는다(Python과 동일).
const MAX_SCAN_FILES: usize = 500;
const MAX_SCAN_CANDIDATES: usize = 2000;
const MAX_SCAN_BYTES: u64 = 64 * 1024 * 1024;

/// Python `_text`와 동일 — 문자열뿐 아니라 숫자·불리언도 문자열화한다.
fn text(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(s)) => s.trim().to_string(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Bool(b)) => b.to_string(),
        _ => String::new(),
    }
}

/// 최대 max_bytes까지만 읽는다 — 검사 후 파일이 커지는 TOCTOU도 막는다.
/// 디코딩은 Python처럼 손실 허용(UTF-8 오류는 치환).
/// 최종 컴포넌트가 링크면 열지 않는다 — Unix는 open 시 O_NOFOLLOW로 원자적으로
/// 차단하고(검사-열기 TOCTOU 없음), 그 외 플랫폼은 열기 전 lstat로 검사한다.
#[cfg(unix)]
fn open_no_follow(path: &Path) -> std::io::Result<std::fs::File> {
    use std::os::unix::fs::OpenOptionsExt;
    std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)
}

#[cfg(not(unix))]
fn open_no_follow(path: &Path) -> std::io::Result<std::fs::File> {
    let meta = std::fs::symlink_metadata(path)?;
    if meta.file_type().is_symlink() || !meta.file_type().is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "not a regular file",
        ));
    }
    std::fs::File::open(path)
}

/// 정확히 max_bytes까지만 읽고 (데이터, 읽은 바이트)를 반환한다.
/// 읽기량이 상한을 1바이트도 넘지 않아 총 예산이 엄격히 지켜진다.
fn read_capped(path: &Path, max_bytes: u64) -> (String, u64) {
    use std::io::Read;
    let Ok(file) = open_no_follow(path) else {
        return (String::new(), 0);
    };
    // 실제 파일 크기만큼만 선할당 — 작은 파일에 max_bytes 버퍼를 잡지 않는다.
    // 파일이 그 사이 커져도 take(max_bytes)가 읽기를 상한한다.
    let size = file.metadata().ok().map(|m| m.len()).unwrap_or(0);
    let mut buf = Vec::with_capacity(size.min(max_bytes) as usize);
    if file.take(max_bytes).read_to_end(&mut buf).is_err() {
        // 부분 읽기 후 오류 — 실제 읽은 양을 알 수 없으므로 최악값으로 청구한다.
        return (String::new(), max_bytes);
    }
    let used = buf.len() as u64;
    (String::from_utf8_lossy(&buf).into_owned(), used)
}

/// 파일명 `<ISO>_<uuid>` → uuid. session 라인이 없을 때의 폴백.
fn session_id_from_stem(stem: &str) -> String {
    stem.split_once('_')
        .map(|(_, id)| id)
        .unwrap_or(stem)
        .to_string()
}

fn mtime_epoch(path: &Path) -> f64 {
    let Ok(meta) = std::fs::metadata(path) else {
        return 0.0;
    };
    let Ok(mtime) = meta.modified() else {
        return 0.0;
    };
    let Ok(dur) = mtime.duration_since(std::time::UNIX_EPOCH) else {
        return 0.0;
    };
    dur.as_secs_f64()
}

/// 살아있는 omp 세션 jsonl 1개 → 스냅샷. 파싱 실패/죽은 세션은 None.
fn scan_omp_file(path: &Path, now: f64, max_bytes: u64) -> (Option<Snapshot>, u64) {
    let recency = mtime_epoch(path);
    if recency <= 0.0 || now - recency > localdb::ENDED_SECONDS {
        return (None, 0);
    }
    let cap = MAX_FILE_BYTES.min(max_bytes);
    if cap == 0 {
        return (None, 0);
    }
    // 크기는 lstat로 먼저 본다 — 상한 초과 파일은 읽지 않고 건너뛰어 뒤의
    // 작은 파일이 예산을 이어 쓰게 한다(링크는 따라가지 않음).
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.len() <= cap => {}
        _ => return (None, 0),
    }
    let (text_body, consumed) = read_capped(path, cap);
    if text_body.is_empty() {
        return (None, consumed);
    }

    let mut session_id = String::new();
    let mut cwd = String::new();
    let mut title = String::new();
    let mut model = String::new();
    let mut doing = String::new();
    let mut tokens_in = 0i64;
    let mut tokens_out = 0i64;
    let mut requests = 0i64;
    let mut tool_calls = 0i64;
    // 작업 목록 추출은 이 전방향 단일 패스에 편승한다 — 재읽기·재파싱 금지
    // (plan.md 수집기 구현 제약 1). 파싱 실패 라인(찢어진 꼬리)은 위에서
    // 건너뛰므로 다음 tick에 자기치유된다(제약 2).
    let mut task_scan = crate::tasks::omp::OmpTaskScan::new();

    for line in text_body.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let Ok(obj) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        task_scan.observe(&obj);
        match obj.get("type").and_then(Value::as_str) {
            Some("session") => {
                // Python과 동일: 비어 있지 않은 마지막 값이 이긴다.
                let id = text(obj.get("id"));
                if !id.is_empty() {
                    session_id = id;
                }
                let dir = text(obj.get("cwd"));
                if !dir.is_empty() {
                    cwd = dir;
                }
                let t = text(obj.get("title"));
                if !t.is_empty() {
                    title = t;
                }
            }
            Some("title") => {
                let t = text(obj.get("title"));
                if !t.is_empty() {
                    title = t;
                }
            }
            Some("model_change") => {
                let m = text(obj.get("model"));
                if !m.is_empty() {
                    model = m;
                }
            }
            Some("model_usage") => {
                requests += 1;
                let m = text(obj.get("model"));
                if !m.is_empty() {
                    model = m;
                }
                if let Some(usage) = obj.get("usage") {
                    for (key, acc) in [("input", &mut tokens_in), ("output", &mut tokens_out)] {
                        if let Some(v) = usage.get(key).and_then(Value::as_i64) {
                            if v >= 0 {
                                *acc += v;
                            }
                        }
                    }
                }
            }
            Some("custom") => {
                if obj.get("customType").and_then(Value::as_str) == Some("tool_execution_start") {
                    tool_calls += 1;
                    let name = text(obj.get("data").and_then(|d| d.get("toolName")));
                    if !name.is_empty() {
                        doing = name;
                    }
                }
            }
            Some("message") => {
                let Some(msg) = obj.get("message") else {
                    continue;
                };
                if msg.get("role").and_then(Value::as_str) != Some("assistant") {
                    continue;
                }
                let Some(content) = msg.get("content").and_then(Value::as_array) else {
                    continue;
                };
                for part in content {
                    if part.get("type").and_then(Value::as_str) == Some("text") {
                        let t = text(part.get("text"));
                        if !t.is_empty() {
                            doing = localdb::clip(&t, 80);
                            break;
                        }
                    }
                }
            }
            _ => {}
        }
    }

    if session_id.is_empty() {
        session_id = path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(session_id_from_stem)
            .unwrap_or_default();
    }
    if session_id.is_empty() {
        return (None, consumed);
    }
    // 프로젝트는 session 라인의 cwd basename — 없으면 디렉터리 슬러그.
    let project = if cwd.is_empty() {
        path.parent()
            .and_then(|p| p.file_name())
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string()
    } else {
        Path::new(&cwd)
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string()
    };
    let mut snap = match localdb::alive_snapshot(
        &session_id,
        recency,
        now,
        &title,
        &project,
        &doing,
        &model,
        OMP_PROVIDER,
        Some(tokens_in),
        Some(tokens_out),
        path,
    ) {
        Some(snap) => snap,
        None => return (None, consumed),
    };
    snap.requests = Some(requests);
    snap.tool_calls = Some(tool_calls);
    snap.tasks = task_scan.extract();
    (Some(snap), consumed)
}

/// root = omp 데이터 디렉터리(`~/.omp/agent`). sessions/가 없으면 빈 vec.
///
/// 심볼릭 링크는 따라가지 않고(`DirEntry::file_type` — 링크 자체를 건너뜀),
/// 최근 mtime 순으로 파일 수/총 바이트 상한까지 스캔한다 — 링크로 루트 밖
/// 세션을 읽거나 파일 수에 비례해 폴링이 느려지는 것을 막는다.
pub fn scan_omp(root: &Path, now: f64) -> Vec<Snapshot> {
    let sessions_dir = root.join("sessions");
    // sessions 자체가 링크면 루트 밖 디렉터리를 수집하게 된다 — 따라가지 않는다.
    let Ok(dir_meta) = std::fs::symlink_metadata(&sessions_dir) else {
        return Vec::new();
    };
    if dir_meta.file_type().is_symlink() || !dir_meta.file_type().is_dir() {
        return Vec::new();
    }
    let Ok(project_dirs) = std::fs::read_dir(&sessions_dir) else {
        return Vec::new();
    };
    let mut candidates: Vec<(f64, PathBuf)> = Vec::new();
    'outer: for proj_entry in project_dirs.flatten() {
        if candidates.len() >= MAX_SCAN_CANDIDATES {
            break;
        }
        if !proj_entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        let Ok(files) = std::fs::read_dir(proj_entry.path()) else {
            continue;
        };
        for file in files.flatten() {
            if !file.file_type().map(|t| t.is_file()).unwrap_or(false) {
                continue;
            }
            let path = file.path();
            let is_jsonl = path.extension().and_then(|e| e.to_str()) == Some("jsonl");
            let hidden = path
                .file_name()
                .and_then(|n| n.to_str())
                .map(|n| n.starts_with('.'))
                .unwrap_or(true);
            if !is_jsonl || hidden {
                continue;
            }
            let mtime = mtime_epoch(&path);
            if mtime <= 0.0 {
                continue;
            }
            candidates.push((mtime, path));
            if candidates.len() >= MAX_SCAN_CANDIDATES {
                break 'outer;
            }
        }
    }
    // 최근 파일 우선 — 상한에 걸려도 최신 세션이 남는다. 후보 수집은 위
    // 루프에서 이미 상한을 건다(파일 수에 비례한 메모리·정렬 비용 차단).
    candidates.sort_by(|a, b| b.0.total_cmp(&a.0));
    let mut states = Vec::new();
    let mut budget = MAX_SCAN_BYTES;
    let mut scanned = 0usize;
    for (_, path) in candidates {
        if budget == 0 || scanned >= MAX_SCAN_FILES {
            break;
        }
        // 상한 초과 파일은 파일 수 한도에 포함하지 않고 건너뛴다 — 뒤의
        // 작은 활성 세션이 슬롯·예산을 이어 쓰게 한다.
        let too_big = match std::fs::symlink_metadata(&path) {
            Ok(meta) => meta.len() > MAX_FILE_BYTES.min(budget),
            Err(_) => true,
        };
        if too_big {
            continue;
        }
        scanned += 1;
        let (snap, consumed) = scan_omp_file(&path, now, budget);
        budget = budget.saturating_sub(consumed);
        if let Some(snap) = snap {
            states.push(snap);
        }
    }
    localdb::trim_by_recency(&mut states);
    states
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn now() -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64()
    }

    fn write_session(dir: &Path, name: &str, lines: &[&str]) {
        let mut f = std::fs::File::create(dir.join(name)).unwrap();
        for line in lines {
            writeln!(f, "{line}").unwrap();
        }
    }

    fn fixture() -> (tempfile::TempDir, PathBuf) {
        let dir = tempfile::tempdir().unwrap();
        let proj = dir.path().join("agent").join("sessions").join("-proj-foo");
        std::fs::create_dir_all(&proj).unwrap();
        (dir, proj)
    }

    #[test]
    fn scans_alive_session_with_usage() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_01a246f5-4396-7764-9bbd-88aed1ebeb7f.jsonl",
            &[
                r#"{"type":"session","id":"sess-1","cwd":"/Users/x/myproj","title":"Fix bug"}"#,
                r#"{"type":"model_change","model":"opencode-go/deepseek-v4.1-flash"}"#,
                r#"{"type":"model_usage","model":"deepseek-v4.1-flash","provider":"opencode-go","usage":{"input":100,"output":40}}"#,
                r#"{"type":"custom","customType":"tool_execution_start","data":{"toolName":"bash"}}"#,
                r#"{"type":"message","message":{"role":"assistant","content":[{"type":"text","text":"done fixing"}]}}"#,
                "not-json",
            ],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        let s = &snaps[0];
        assert_eq!(s.session_key, "sess-1");
        assert_eq!(s.title, "Fix bug");
        assert_eq!(s.project, "myproj");
        // model_usage.model이 마지막에 덮어쓴다 — Python scan_omp와 동일 의미론.
        assert_eq!(s.model, "deepseek-v4.1-flash");
        assert_eq!(s.doing, "done fixing");
        assert_eq!(s.tokens_in, Some(100));
        assert_eq!(s.tokens_out, Some(40));
        assert_eq!(s.requests, Some(1));
        assert_eq!(s.tool_calls, Some(1));
        assert_eq!(s.provider.as_deref(), Some("omp"));
    }

    #[test]
    fn scan_fills_tasks_from_todo_tool_result() {
        // scan 편승 연결(T015) — 세션 파일의 todo 정본이 Snapshot.tasks로 나온다.
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_sess-tasks.jsonl",
            &[
                r#"{"type":"session","id":"sess-tasks","cwd":"/x/proj"}"#,
                r#"{"type":"message","id":"t01","parentId":null,"timestamp":"2026-12-05T16:00:01.000Z","message":{"role":"user","content":[{"type":"text","text":"go"}]}}"#,
                r#"{"type":"message","id":"t02","parentId":"t01","timestamp":"2026-12-05T16:00:02.000Z","message":{"role":"toolResult","toolName":"todo","content":[{"type":"text","text":"ok"}],"details":{"op":"init","phases":[{"name":"P","tasks":[{"content":"alpha","status":"in_progress"}]}]}}}"#,
            ],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        match &snaps[0].tasks {
            crate::tasks::ExtractedTasks::Snapshot { phases, .. } => {
                assert_eq!(phases.len(), 1);
                assert_eq!(phases[0].name, "P");
                assert_eq!(phases[0].tasks[0].content, "alpha");
            }
            crate::tasks::ExtractedTasks::NoData => panic!("expected task snapshot"),
        }
    }

    #[test]
    fn scan_without_todo_entries_is_nodata() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_sess-notasks.jsonl",
            &[
                r#"{"type":"session","id":"sess-notasks"}"#,
                r#"{"type":"message","id":"u01","parentId":null,"timestamp":"2026-12-05T16:00:01.000Z","message":{"role":"user","content":[{"type":"text","text":"go"}]}}"#,
            ],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].tasks, crate::tasks::ExtractedTasks::NoData);
    }

    #[test]
    fn stale_session_and_non_jsonl_skipped() {
        let (tmp, proj) = fixture();
        write_session(&proj, "old.jsonl", &[r#"{"type":"session","id":"old-1"}"#]);
        // mtime을 과거로 — alive 윈도우(600s) 밖.
        let old = proj.join("old.jsonl");
        let f = std::fs::OpenOptions::new().write(true).open(&old).unwrap();
        f.set_modified(UNIX_EPOCH + std::time::Duration::from_secs(now() as u64 - 3600))
            .unwrap();
        drop(f);
        write_session(&proj, "notes.txt", &[r#"{"type":"session","id":"txt"}"#]);
        write_session(
            &proj,
            ".hidden.jsonl",
            &[r#"{"type":"session","id":"hid"}"#],
        );
        // 세션 디렉터리 내부의 서브에이전트 jsonl은 스캔하지 않는다.
        let sub = proj.join("2026-01-01T00-00-00-000Z_abc");
        std::fs::create_dir_all(&sub).unwrap();
        write_session(
            &sub,
            "subagent.jsonl",
            &[r#"{"type":"session","id":"sub-1"}"#],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert!(snaps.is_empty());
    }

    #[test]
    fn session_id_falls_back_to_filename_and_cwd_to_dir_slug() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_deadbeef-1234.jsonl",
            &[r#"{"type":"title","title":"No session line"}"#],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "deadbeef-1234");
        assert_eq!(snaps[0].project, "-proj-foo");
        assert_eq!(snaps[0].title, "No session line");
    }

    #[test]
    fn read_capped_reads_small_file_and_truncates_large() {
        let dir = tempfile::tempdir().unwrap();
        let small = dir.path().join("small.txt");
        std::fs::write(&small, "hello").unwrap();
        let (text, used) = read_capped(&small, 1024);
        assert_eq!(text, "hello");
        assert_eq!(used, 5);
        let (text, used) = read_capped(&small, 3);
        assert_eq!(text, "hel");
        assert_eq!(used, 3);
        assert_eq!(read_capped(&dir.path().join("missing"), 10).1, 0);
    }

    #[test]
    fn missing_sessions_dir_is_empty() {
        let dir = tempfile::tempdir().unwrap();
        assert!(scan_omp(dir.path(), now()).is_empty());
    }
    #[test]
    fn last_session_line_wins() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_sess-last.jsonl",
            &[
                r#"{"type":"session","id":"first","cwd":"/a/one","title":"one"}"#,
                r#"{"type":"session","id":"second","cwd":"/a/two","title":"two"}"#,
            ],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "second");
        assert_eq!(snaps[0].project, "two");
        assert_eq!(snaps[0].title, "two");
    }

    #[test]
    fn tolerates_non_dict_tool_data() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_sess-nondict.jsonl",
            &[
                r#"{"type":"session","id":"sess-ok"}"#,
                r#"{"type":"custom","customType":"tool_execution_start","data":"oops"}"#,
                r#"{"type":"model_usage","usage":{"input":5,"output":3}}"#,
            ],
        );
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert_eq!(snaps.len(), 1);
        assert_eq!(snaps[0].session_key, "sess-ok");
        assert_eq!(snaps[0].tool_calls, Some(1));
    }

    #[test]
    fn skips_oversize_file() {
        let (tmp, proj) = fixture();
        let path = proj.join("2026-12-05T16-00-00-000Z_big.jsonl");
        let mut f = std::fs::File::create(&path).unwrap();
        writeln!(f, r#"{{"type":"session","id":"big"}}"#).unwrap();
        f.set_len(MAX_FILE_BYTES + 1).unwrap();
        drop(f);
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert!(snaps.is_empty());
    }

    #[cfg(unix)]
    #[test]
    fn skips_symlinked_files_and_project_dirs() {
        let (tmp, proj) = fixture();
        let outside = tmp.path().join("outside");
        std::fs::create_dir_all(&outside).unwrap();
        let target = outside.join("secret.jsonl");
        std::fs::write(&target, "{\"type\":\"session\",\"id\":\"leak\"}\n").unwrap();
        std::os::unix::fs::symlink(&target, proj.join("linked.jsonl")).unwrap();
        // 디렉터리 심볼릭 링크도 프로젝트로 인식하지 않는다.
        std::os::unix::fs::symlink(&outside, tmp.path().join("agent/sessions/-linked")).unwrap();
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        assert!(snaps.is_empty());
    }
    #[cfg(unix)]
    #[test]
    fn sessions_symlink_not_followed() {
        // ~/.omp/agent/sessions 자체가 링크면 루트 밖이므로 수집하지 않는다.
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("real");
        let proj = real.join("sessions").join("-proj");
        std::fs::create_dir_all(&proj).unwrap();
        write_session(
            &proj,
            "2026-12-05T16-00-00-000Z_sess-1.jsonl",
            &[r#"{"type":"session","id":"s1"}"#],
        );
        let root = tmp.path().join("agent");
        std::fs::create_dir_all(&root).unwrap();
        std::os::unix::fs::symlink(real.join("sessions"), root.join("sessions")).unwrap();
        assert!(scan_omp(&root, now()).is_empty());
    }

    #[test]
    fn oversize_file_does_not_starve_later_files() {
        let (tmp, proj) = fixture();
        write_session(
            &proj,
            "2026-12-05T15-00-00-000Z_small.jsonl",
            &[r#"{"type":"session","id":"small"}"#],
        );
        // 더 최근 파일이 상한을 넘어도 다음 파일은 계속 스캔한다.
        let big = proj.join("2026-12-05T16-00-00-000Z_big.jsonl");
        let mut f = std::fs::File::create(&big).unwrap();
        writeln!(f, r#"{{"type":"session","id":"big"}}"#).unwrap();
        f.set_len(MAX_FILE_BYTES + 1).unwrap();
        drop(f);
        let snaps = scan_omp(tmp.path().join("agent").as_path(), now());
        let keys: Vec<&str> = snaps.iter().map(|s| s.session_key.as_str()).collect();
        assert_eq!(keys, vec!["small"]);
    }

    /// T030 perf — 실측 최대 59.5MB급(plan.md 제약 1) 합성 세션을 만든다.
    /// 모든 엔트리는 id/parentId 체인을 유지하고 꼬리에 todo 정본을 둬
    /// 작업 추출 비용도 측정에 포함한다.
    fn write_big_session(proj: &Path, name: &str, target_bytes: usize) -> PathBuf {
        let path = proj.join(name);
        let mut body =
            String::from("{\"type\":\"session\",\"id\":\"perf-sess\",\"cwd\":\"/x/proj\"}\n");
        let mut seq = 0u64;
        let mut prev = Value::Null;
        while body.len() < target_bytes {
            // 한 주기: model_usage ×3 + tool_execution_start + assistant text —
            // 실제 세션의 엔트리 분포를 흉내 낸다.
            for kind in 0..5 {
                seq += 1;
                let id = format!("p{seq:07}");
                let line = match kind {
                    0..=2 => serde_json::json!({
                        "type": "model_usage",
                        "id": id,
                        "parentId": prev,
                        "timestamp": "2026-12-05T16:00:01.000Z",
                        "model": "deepseek-v4.1-flash",
                        "provider": "opencode-go",
                        "usage": {"input": 1200, "output": 310},
                    }),
                    3 => serde_json::json!({
                        "type": "custom",
                        "id": id,
                        "parentId": prev,
                        "timestamp": "2026-12-05T16:00:02.000Z",
                        "customType": "tool_execution_start",
                        "data": {"toolName": "bash", "args": {"command": "cargo test"}},
                    }),
                    _ => serde_json::json!({
                        "type": "message",
                        "id": id,
                        "parentId": prev,
                        "timestamp": "2026-12-05T16:00:03.000Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": "working on the implementation step by step"}
                        ]},
                    }),
                };
                body.push_str(&line.to_string());
                body.push('\n');
                prev = Value::String(id);
            }
        }
        // 꼬리 todo 정본 — 체인의 마지막 엔트리로 연결한다.
        seq += 1;
        let tail = serde_json::json!({
            "type": "message",
            "id": format!("p{seq:07}"),
            "parentId": prev,
            "timestamp": "2026-12-05T16:59:00.000Z",
            "message": {
                "role": "toolResult",
                "toolName": "todo",
                "content": [{"type": "text", "text": "ok"}],
                "details": {"op": "init", "phases": [
                    {"name": "P", "tasks": [
                        {"content": "alpha", "status": "in_progress"},
                        {"content": "beta", "status": "completed"},
                    ]},
                ]},
            },
        });
        body.push_str(&tail.to_string());
        body.push('\n');
        std::fs::write(&path, body).unwrap();
        path
    }

    /// T030 — 대용량 세션 스캔 비용 측정. 기본 테스트 런을 느리게 하지 않기
    /// 위해 #[ignore] — `cargo test -p ac-sources -- --ignored`로만 실행한다.
    ///
    /// 단일 패스 계측: scan_omp_file의 바이트 청구(consumed)는 read_capped
    /// 1회분이다. 파일을 두 번 읽는 퇴행이 생기면 청구가 파일 크기를 넘거나
    /// 재파싱 비용으로 시간이 초선형이 된다 — consumed == size와 선형 시간을
    /// 함께 검증한다.
    #[test]
    #[ignore = "perf measurement — run with: cargo test -p ac-sources -- --ignored"]
    fn perf_scan_cost_is_linear_and_single_pass() {
        use std::time::Instant;
        let (_tmp, proj) = fixture();
        let now = now();
        // 실측 최대 59.5MB급과 그 1/4 — 두 크기로 선형성을 본다.
        let sizes = [("quarter", 15 * 1024 * 1024), ("full59", 59 * 1024 * 1024)];
        let mut measurements = Vec::new();
        for (label, target) in sizes {
            let path = write_big_session(
                &proj,
                &format!("2026-12-05T16-00-00-000Z_perf-{label}.jsonl"),
                target,
            );
            let size = std::fs::metadata(&path).unwrap().len();
            let start = Instant::now();
            let (snap, consumed) = scan_omp_file(&path, now, MAX_SCAN_BYTES);
            let elapsed = start.elapsed();
            // 단일 패스 — 청구된 바이트가 정확히 파일 크기 1회분이다.
            assert_eq!(
                consumed, size,
                "{label}: file bytes must be consumed exactly once"
            );
            let snap = snap.expect("synthetic session must scan");
            // todo 정본 추출이 대용량에서도 동작한다(측정에 추출 비용 포함).
            match &snap.tasks {
                crate::tasks::ExtractedTasks::Snapshot { phases, .. } => {
                    assert_eq!(phases[0].tasks.len(), 2);
                }
                crate::tasks::ExtractedTasks::NoData => panic!("{label}: todo tail not extracted"),
            }
            measurements.push((label, size, elapsed));
        }
        let (small_size, small_time) = (measurements[0].1, measurements[0].2);
        let (big_size, big_time) = (measurements[1].1, measurements[1].2);
        let size_ratio = big_size as f64 / small_size as f64;
        let time_ratio = big_time.as_secs_f64() / small_time.as_secs_f64().max(1e-9);
        eprintln!(
            "perf omp scan: small={}B {:?} ({:.1}MB/s) big={}B {:?} ({:.1}MB/s) size_ratio={size_ratio:.2} time_ratio={time_ratio:.2}",
            small_size,
            small_time,
            small_size as f64 / 1e6 / small_time.as_secs_f64().max(1e-9),
            big_size,
            big_time,
            big_size as f64 / 1e6 / big_time.as_secs_f64().max(1e-9),
        );
        // 선형이면 time_ratio ≈ size_ratio. 2배 여유 안이면 선형으로 본다 —
        // 초선형(재읽기·재파싱 퇴행)은 이 배율을 크게 넘는다.
        assert!(
            time_ratio < size_ratio * 2.0,
            "scan time must scale linearly: time_ratio={time_ratio:.2} size_ratio={size_ratio:.2}"
        );
        // 초대형 퇴행의 절대 상한 — 디버그 빌드 여유 포함.
        assert!(
            big_time.as_secs() < 60,
            "59MB scan took {big_time:?} — far beyond any tick budget"
        );
    }
}
