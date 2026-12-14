//! 호스트 프로세스 스캔 — 실행 중인 AI 에이전트 CLI 감지(best-effort).
//!
//! Python `connector/local_agent_collector.py`의 프로세스 스캔 포팅:
//! comm(실행 파일명)만 읽고 argv는 어떤 경로에서도 수집하지 않는다
//! (에이전트 CLI 인자에 프롬프트·경로가 들어갈 수 있기 때문).
//!
//! Linux는 `/proc/<pid>/comm`(+stat/status/cwd), 그 외는
//! `ps -axo pid=,%cpu=,%mem=,rss=,etime=,comm=`.

#[cfg(not(windows))]
use std::process::Command;
#[cfg(not(windows))]
use std::time::Duration;

#[cfg(target_os = "linux")]
use std::path::{Path, PathBuf};

#[cfg(not(windows))]
const PS_TIMEOUT: Duration = Duration::from_secs(5);
const PROC_SUMMARY_MAX_NAMES: usize = 6;
const PROJECT_MAX_NAMES: usize = 4;
const PROJECT_NAME_MAX: usize = 24;
/// Python `_host_snapshot`의 infos[:20] 상한.
pub const MAX_INFOS: usize = 20;

const DISABLED_VALUES: [&str; 5] = ["off", "none", "0", "false", "-"];

/// comm basename → 비교용 소문자. Windows는 `claude.exe` 형태로 보이므로
/// `.exe` 접미사도 벗긴다(unix 바이너리명과 충돌할 일은 사실상 없음).
fn comm_basename(comm: &str) -> String {
    let base = comm.trim().rsplit(['/', '\\']).next().unwrap_or("");
    let lower = base.to_lowercase();
    lower.strip_suffix(".exe").unwrap_or(&lower).to_string()
}

fn env_disabled(name: &str) -> bool {
    std::env::var(name)
        .map(|v| DISABLED_VALUES.contains(&v.trim().to_lowercase().as_str()))
        .unwrap_or(false)
}

fn process_metrics_enabled() -> bool {
    !env_disabled("AGENTCENTER_LOCAL_PROCESS_METRICS")
}

fn collect_cwd_enabled() -> bool {
    !env_disabled("AGENTCENTER_LOCAL_COLLECT_CWD")
}

/// 감지 대상 프로세스 이름 집합 — env override 또는 기본값.
/// "none"/"off"/"-"이면 스캔을 완전히 끈다.
pub fn process_names() -> Vec<String> {
    const DEFAULT_NAMES: [&str; 13] = [
        "claude",
        "codex",
        "gemini",
        "devin",
        "opencode",
        "goose",
        "crush",
        "omp",
        "amp",
        "cursor-agent",
        "plandex",
        "aider",
        "cline",
    ];
    match std::env::var("AGENTCENTER_LOCAL_PROCESS_NAMES") {
        Ok(raw) if !raw.trim().is_empty() => {
            if DISABLED_VALUES.contains(&raw.trim().to_lowercase().as_str()) {
                return Vec::new();
            }
            raw.split(',')
                .map(|p| p.trim().to_lowercase())
                .filter(|p| !p.is_empty())
                .collect()
        }
        _ => DEFAULT_NAMES.iter().map(|s| s.to_string()).collect(),
    }
}

/// 감지된 에이전트 프로세스 1개의 관측치 — 지표는 best-effort.
/// `cwd_base`는 디렉터리 basename만(전체 경로는 프라이버시상 저장 금지).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AgentProcessInfo {
    pub name: String,
    pub pid: u32,
    pub cpu_pct: Option<f64>,
    pub mem_pct: Option<f64>,
    pub rss_mb: Option<f64>,
    pub etime_seconds: Option<f64>,
    pub cwd_base: String,
}

/// ps etime([[dd-]hh:]mm:ss) → 초.
#[cfg(not(windows))]
fn parse_ps_etime(text: &str) -> Option<f64> {
    let s = text.trim();
    let (days, s) = match s.split_once('-') {
        Some((d, rest)) => (d.parse::<f64>().ok()? * 86400.0, rest),
        None => (0.0, s),
    };
    let parts: Vec<&str> = s.split(':').collect();
    let (hours, minutes, seconds) = match parts.as_slice() {
        [m, s] => (0.0, m.parse::<f64>().ok()?, s.parse::<f64>().ok()?),
        [h, m, s] => (
            h.parse::<f64>().ok()?,
            m.parse::<f64>().ok()?,
            s.parse::<f64>().ok()?,
        ),
        _ => return None,
    };
    Some(days + hours * 3600.0 + minutes * 60.0 + seconds)
}

/// `ps -axo pid=,%cpu=,%mem=,rss=,etime=,comm=` 1행 파싱.
/// comm은 마지막 컬럼 — 공백 포함 가능, 앞 5개 필드만 분리한다.
#[cfg(not(windows))]
type PsRow = (u32, f64, f64, Option<i64>, Option<f64>, String);

#[cfg(not(windows))]
fn parse_ps_detail_line(line: &str) -> Option<PsRow> {
    // Python line.split(None, 5) 대응 — 공백 런을 무시하고 앞 5필드+나머지 comm.
    let mut rest = line.trim_start();
    let mut fields: Vec<&str> = Vec::with_capacity(5);
    for _ in 0..5 {
        let end = rest.find(char::is_whitespace)?;
        fields.push(&rest[..end]);
        rest = rest[end..].trim_start();
    }
    if rest.is_empty() {
        return None;
    }
    let pid = fields[0].parse::<u32>().ok()?;
    let cpu = fields[1].parse::<f64>().ok()?;
    let mem = fields[2].parse::<f64>().ok()?;
    let rss_kb = fields[3].parse::<i64>().ok();
    let etime = parse_ps_etime(fields[4]);
    Some((pid, cpu, mem, rss_kb, etime, rest.to_string()))
}

/// 캡처 출력 상한 — ps 출력은 보통 수십~수백KB.
/// 상한에 걸리면 자식을 종료하고 지금까지의 출력만 돌려준다.
#[cfg(not(windows))]
const CAPTURE_MAX_BYTES: u64 = 1024 * 1024;

/// 외부 명령 실행 — Python `timeout=5` 대응. 타임아웃 시 kill하고 None.
/// stdout은 별도 스레드가 `CAPTURE_MAX_BYTES`까지 drain한다 — 상한 도달 시
/// 즉시 반환하고, 그 외에는 자식 종료(EOF)까지 기다린다. 메인 스레드는
/// `PS_TIMEOUT` 데드라인으로 자식을 감시해 stdout을 닫지 않는 자식이
/// 호출을 무기한 블록하지 못하게 한다.
#[cfg(not(windows))]
pub(crate) fn run_capture(program: &str, args: &[&str]) -> Option<String> {
    use std::io::Read;
    use std::sync::mpsc;
    let mut command = Command::new(program);
    command.args(args).stdout(std::process::Stdio::piped());
    let mut child = command.spawn().ok()?;
    let pipe = child.stdout.take()?;
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = pipe.take(CAPTURE_MAX_BYTES).read_to_end(&mut buf);
        let _ = tx.send(buf);
    });
    let deadline = std::time::Instant::now() + PS_TIMEOUT;
    let exited = loop {
        match child.try_wait() {
            Ok(Some(_)) => break true,
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(50));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break false;
            }
        }
    };
    // 자식 종료/kill 후 파이프는 EOF가 되지만, 손자가 fd를 물려받은 경우를
    // 대비해 짧은 상한을 둔다.
    // shortcut: 손자가 파이프를 계속 잡으면 읽기 스레드가 잔류한다 — 호출당
    // 최대 1MiB 버퍼 1개라 누수는 작고, ps는 손자를 남기지 않는다.
    let buf = rx.recv_timeout(Duration::from_secs(2)).unwrap_or_default();
    if buf.len() as u64 >= CAPTURE_MAX_BYTES {
        // 상한 도달 — 지금까지의 출력만 돌려준다(종료 여부 무관).
        return Some(String::from_utf8_lossy(&buf).into_owned());
    }
    if !exited || buf.is_empty() {
        return None;
    }
    Some(String::from_utf8_lossy(&buf).into_owned())
}

#[cfg(not(windows))]
fn run_ps(args: &[&str]) -> Option<String> {
    run_capture("ps", args)
}

/// 비Linux ps 경로 — metrics=False면 comm 전용 스캔.
#[cfg(not(windows))]
fn ps_process_details(allowed: &[String], metrics: bool) -> Vec<AgentProcessInfo> {
    if !metrics {
        let Some(stdout) = run_ps(&["-axo", "comm="]) else {
            return Vec::new();
        };
        let mut names: Vec<String> = stdout
            .lines()
            .map(comm_basename)
            .filter(|n| allowed.iter().any(|a| a == n))
            .collect();
        names.sort();
        names.dedup();
        return names
            .into_iter()
            .map(|name| AgentProcessInfo {
                name,
                ..Default::default()
            })
            .collect();
    }
    let Some(stdout) = run_ps(&["-axo", "pid=,%cpu=,%mem=,rss=,etime=,comm="]) else {
        return Vec::new();
    };
    let mut infos = Vec::new();
    for line in stdout.lines() {
        let Some((pid, cpu, mem, rss_kb, etime, comm)) = parse_ps_detail_line(line) else {
            continue;
        };
        let name = comm_basename(&comm);
        if !allowed.iter().any(|a| a == &name) {
            continue;
        }
        infos.push(AgentProcessInfo {
            name,
            pid,
            cpu_pct: Some(cpu),
            mem_pct: Some(mem),
            rss_mb: rss_kb.map(|kb| kb as f64 / 1024.0),
            etime_seconds: etime,
            cwd_base: String::new(),
        });
    }
    infos
}

/// Windows — sysinfo(Win32 API) 스캔. PowerShell 자식 프로세스를 띄우지
/// 않으므로 콘솔 없는 수집기에서 창 깜빡임이 원천적으로 생기지 않는다.
/// cpu_pct는 두 스냅샷 사이의 구간 사용률(200ms) — ps의 생애 평균과는
/// 다른 근사치지만 지표는 best-effort다. mem_pct는 생략(rss_mb만).
#[cfg(windows)]
fn windows_process_details(allowed: &[String], metrics: bool) -> Vec<AgentProcessInfo> {
    use sysinfo::{ProcessesToUpdate, System};
    let mut sys = System::new();
    sys.refresh_processes(ProcessesToUpdate::All, true);
    if metrics {
        // cpu_usage는 직전 refresh와의 구간 사용률이라 두 번 읽어야 채워진다.
        // 200ms 대기는 이전 PowerShell spawn(수백ms~)보다 여전히 빠르다.
        std::thread::sleep(std::time::Duration::from_millis(200));
        sys.refresh_processes(ProcessesToUpdate::All, true);
    }
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let mut infos = Vec::new();
    for (pid, proc) in sys.processes() {
        // sysinfo는 "node.exe" 형태 — comm_basename이 확장자를 벗긴다.
        let name = comm_basename(&proc.name().to_string_lossy());
        if name.is_empty() || !allowed.iter().any(|a| a == &name) {
            continue;
        }
        let start = proc.start_time() as f64;
        let etime = if metrics && start > 0.0 && now > start + 1.0 {
            Some(now - start)
        } else {
            None
        };
        infos.push(AgentProcessInfo {
            name,
            pid: pid.as_u32(),
            cpu_pct: if metrics {
                Some(((proc.cpu_usage() as f64) * 10.0).round() / 10.0)
            } else {
                None
            },
            rss_mb: if metrics {
                Some(proc.memory() as f64 / (1024.0 * 1024.0))
            } else {
                None
            },
            etime_seconds: etime,
            ..Default::default()
        });
    }
    if !metrics {
        // 지표 해제 시 이름만 남긴다 — ps 경로의 dedup과 동일하게 프로세스
        // 수·pid·시작시각을 노출하지 않는다.
        let mut seen = std::collections::BTreeSet::new();
        infos.retain(|i| seen.insert(i.name.clone()));
        for info in &mut infos {
            info.pid = 0;
            info.cpu_pct = None;
            info.mem_pct = None;
            info.rss_mb = None;
            info.etime_seconds = None;
        }
    }
    infos
}

/// Linux /proc 경로 — comm으로 allowlist 필터 후 stat/status/cwd 수집.
#[cfg(target_os = "linux")]
fn proc_process_details(allowed: &[String], metrics: bool, cwd: bool) -> Vec<AgentProcessInfo> {
    use std::fs;
    let root = Path::new("/proc");
    let Ok(entries) = fs::read_dir(root) else {
        return Vec::new();
    };
    let mut candidates: Vec<(u32, String, PathBuf)> = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        if !name.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let Ok(comm) = fs::read_to_string(entry.path().join("comm")) else {
            continue;
        };
        let base = comm_basename(&comm);
        if allowed.iter().any(|a| a == &base) {
            if let Ok(pid) = name.parse::<u32>() {
                candidates.push((pid, base, entry.path()));
            }
        }
    }
    if candidates.is_empty() {
        return Vec::new();
    }
    // USER_HZ는 사실상 항상 100 — libc 의존 없이 Python 폴백값과 동일하게 둔다.
    let hz = 100.0f64;
    let uptime_s = if metrics {
        fs::read_to_string(root.join("uptime"))
            .ok()
            .and_then(|t| t.split_whitespace().next().map(str::to_string))
            .and_then(|v| v.parse::<f64>().ok())
    } else {
        None
    };
    let mem_total_kb = if metrics {
        fs::read_to_string(root.join("meminfo")).ok().and_then(|t| {
            t.lines()
                .find(|l| l.starts_with("MemTotal:"))
                .and_then(|l| l.split_whitespace().nth(1))
                .and_then(|v| v.parse::<f64>().ok())
        })
    } else {
        None
    };
    let mut infos = Vec::new();
    for (pid, name, p) in candidates {
        let mut info = AgentProcessInfo {
            name,
            pid,
            ..Default::default()
        };
        if metrics {
            // /proc/<pid>/stat — comm에 공백·괄호가 있을 수 있어 마지막 ')' 이후만 파싱.
            if let Ok(stat_text) = fs::read_to_string(p.join("stat")) {
                if let Some(rest) = stat_text.rsplit(')').next() {
                    let fields: Vec<&str> = rest.split_whitespace().collect();
                    // ')' 이후 인덱스는 필드번호-3: utime=14→11, stime=15→12, starttime=22→19.
                    if fields.len() > 19 {
                        let utime = fields[11].parse::<f64>().unwrap_or(0.0);
                        let stime = fields[12].parse::<f64>().unwrap_or(0.0);
                        let starttime = fields[19].parse::<f64>().unwrap_or(0.0);
                        if let Some(up) = uptime_s {
                            let elapsed = up - starttime / hz;
                            if elapsed > 1.0 {
                                info.cpu_pct = Some((utime + stime) / hz / elapsed * 100.0);
                                info.etime_seconds = Some(elapsed);
                            }
                        }
                    }
                }
            }
            if let Ok(status) = fs::read_to_string(p.join("status")) {
                for line in status.lines() {
                    if let Some(rest) = line.strip_prefix("VmRSS:") {
                        if let Some(kb) = rest
                            .split_whitespace()
                            .next()
                            .and_then(|v| v.parse::<f64>().ok())
                        {
                            info.rss_mb = Some(kb / 1024.0);
                            if let Some(total) = mem_total_kb {
                                info.mem_pct = Some(kb / total * 100.0);
                            }
                        }
                        break;
                    }
                }
            }
        }
        if cwd {
            // /proc/<pid>/cwd 심링크의 basename만 — 전체 경로는 읽어도 버린다.
            if let Ok(target) = std::fs::read_link(p.join("cwd")) {
                let base = target.file_name().and_then(|n| n.to_str()).unwrap_or("");
                info.cwd_base = base
                    .chars()
                    .map(|c| {
                        if c.is_alphanumeric() || matches!(c, '.' | '_' | '-') {
                            c
                        } else {
                            '-'
                        }
                    })
                    .collect::<String>()
                    .chars()
                    .take(64)
                    .collect();
            }
        }
        infos.push(info);
    }
    infos
}

/// 실행 중인 에이전트 CLI 이름+지표 목록(best-effort, argv 미수집).
pub fn scan_agent_process_details() -> Vec<AgentProcessInfo> {
    let allowed = process_names();
    if allowed.is_empty() {
        return Vec::new();
    }
    let metrics = process_metrics_enabled();
    let cwd = collect_cwd_enabled();
    #[cfg(target_os = "linux")]
    if Path::new("/proc").is_dir() {
        return proc_process_details(&allowed, metrics, cwd);
    }
    #[cfg(windows)]
    {
        let _ = cwd; // Windows 경로도 cwd를 수집하지 않는다(Python과 동일).
        windows_process_details(&allowed, metrics)
    }
    #[cfg(not(windows))]
    {
        let _ = cwd; // ps 경로는 cwd를 수집하지 않는다(Python과 동일).
        ps_process_details(&allowed, metrics)
    }
}

/// 이름별 그룹 요약 — "claude×2(cpu 12% mem 340MB) codex×1" 형태.
/// 지표가 하나도 없는 이름은 괄호 없이 이름×개수만 남긴다.
pub fn format_process_summary(infos: &[AgentProcessInfo]) -> String {
    let mut groups: std::collections::BTreeMap<&str, Vec<&AgentProcessInfo>> =
        std::collections::BTreeMap::new();
    for info in infos {
        groups.entry(info.name.as_str()).or_default().push(info);
    }
    let mut parts = Vec::new();
    for (name, members) in groups {
        let mut seg = format!("{name}×{}", members.len());
        let cpus: Vec<f64> = members.iter().filter_map(|i| i.cpu_pct).collect();
        let mem_mbs: Vec<f64> = members.iter().filter_map(|i| i.rss_mb).collect();
        let mem_pcts: Vec<f64> = members.iter().filter_map(|i| i.mem_pct).collect();
        let mut bits = Vec::new();
        if !cpus.is_empty() {
            bits.push(format!("cpu {:.0}%", cpus.iter().sum::<f64>()));
        }
        if !mem_mbs.is_empty() {
            bits.push(format!("mem {:.0}MB", mem_mbs.iter().sum::<f64>()));
        } else if !mem_pcts.is_empty() {
            bits.push(format!("mem {:.0}%", mem_pcts.iter().sum::<f64>()));
        }
        if !bits.is_empty() {
            seg.push_str(&format!("({})", bits.join(" ")));
        }
        parts.push(seg);
        if parts.len() >= PROC_SUMMARY_MAX_NAMES {
            break;
        }
    }
    parts.join(" ")
}

/// 감지 프로세스의 cwd basename 집합 — 중복 제거·순서 유지·상한.
/// basename 외의 경로 정보는 절대 포함하지 않는다.
pub fn project_basenames(infos: &[AgentProcessInfo]) -> Vec<String> {
    let mut seen: Vec<String> = Vec::new();
    for info in infos {
        let base = &info.cwd_base;
        if !base.is_empty() && !seen.iter().any(|s| s == base) {
            seen.push(base.chars().take(PROJECT_NAME_MAX).collect());
        }
        if seen.len() >= PROJECT_MAX_NAMES {
            break;
        }
    }
    seen
}

/// 짧은 호스트명 — 세션키에 안전한 문자만, 최대 128자.
pub fn hostname() -> String {
    ac_platform::hostname_short()
}

/// AGENTCENTER_LOCAL_HOST_LABEL — 호스트 세션 제목용 사람용 라벨.
pub fn host_label() -> String {
    let raw = std::env::var("AGENTCENTER_LOCAL_HOST_LABEL").unwrap_or_default();
    let raw = raw.trim();
    if raw.is_empty() {
        return String::new();
    }
    let cleaned: String = raw
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '-'
            }
        })
        .collect();
    let collapsed = cleaned
        .split('-')
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("-");
    collapsed.chars().take(64).collect()
}

/// 호스트 세션 doing 조립 — Python `_host_snapshot`의 parts 순서와 동일.
/// `per_tool`은 (도구명, 세션수) 정렬 맵, `active`도 동일.
pub fn host_doing(
    per_tool: &[(String, usize)],
    per_tool_active: &[(String, usize)],
    infos: &[AgentProcessInfo],
    long_run: usize,
) -> String {
    let sess_txt = if per_tool.is_empty() {
        "none".to_string()
    } else {
        per_tool
            .iter()
            .map(|(k, v)| format!("{k}×{v}"))
            .collect::<Vec<_>>()
            .join(" ")
    };
    let proc_txt = {
        let s = format_process_summary(infos);
        if s.is_empty() {
            "-".to_string()
        } else {
            s
        }
    };
    let projects = project_basenames(infos);
    let mut parts = vec![format!("sessions {sess_txt}")];
    if !per_tool_active.is_empty() {
        parts.push(format!(
            "active {}",
            per_tool_active
                .iter()
                .map(|(k, v)| format!("{k}×{v}"))
                .collect::<Vec<_>>()
                .join(" ")
        ));
    }
    parts.push(format!("procs {proc_txt}"));
    if !projects.is_empty() {
        parts.push(format!("projects {}", projects.join(",")));
    }
    if long_run > 0 {
        parts.push(format!("⚠{long_run} long-run"));
    }
    // Python _clip(" · ".join(parts), 80)과 동일 규칙.
    crate::localdb::clip(&parts.join(" · "), 80)
}

/// v1 Python 수집기 cmdline 판별 — python 인터프리터 경유 실행 +
/// `connector/` 아래 알려진 `*_collector.py` 스크립트 또는
/// `connector.<name>_collector` 모듈 형태만 매칭한다.
/// `vim x_collector.py` 같은 비실행 cmdline과 `--once`/`--status`
/// 진단 프로세스는 제외해 무관한 프로세스에 SIGTERM을 보내지 않는다.
#[cfg(not(windows))]
fn is_legacy_v1_cmdline(cmdline: &str) -> bool {
    const SCRIPTS: &[&str] = &[
        "pc_collector.py",
        "local_agent_collector.py",
        "claude_code_collector.py",
        "codex_collector.py",
        "devin_collector.py",
        "gemini_collector.py",
    ];
    const MODULES: &[&str] = &[
        "connector.pc_collector",
        "connector.local_agent_collector",
        "connector.claude_code_collector",
        "connector.codex_collector",
        "connector.devin_collector",
        "connector.gemini_collector",
    ];
    if !cmdline.contains("python") || cmdline.contains("--once") || cmdline.contains("--status") {
        return false;
    }
    if MODULES.iter().any(|m| cmdline.contains(m)) {
        return true;
    }
    cmdline.contains("connector/")
        && SCRIPTS
            .iter()
            .any(|s| cmdline.contains(&format!("/{s}")) || cmdline.contains(&format!(" {s}")))
}

/// 실행 중인 v1(Python) 수집기를 찾아 SIGTERM — v2가 우선한다.
/// v1은 자체 v2 감지 로직으로 대기 모드에 들어가므로 launchd/systemd
/// 재기동돼도 수집을 재개하지 않는다. 반환값은 신호를 보낸 pid 목록.
#[cfg(windows)]
pub fn terminate_legacy_v1_collectors() -> Vec<u32> {
    Vec::new() // v1 Python 수집기는 Windows 미지원 — 대상 없음.
}

#[cfg(not(windows))]
pub fn terminate_legacy_v1_collectors() -> Vec<u32> {
    let Some(stdout) = run_ps(&["-axo", "pid=,command="]) else {
        return Vec::new();
    };
    let mut terminated = Vec::new();
    for line in stdout.lines() {
        let line = line.trim_start();
        let mut parts = line.splitn(2, char::is_whitespace);
        let (Some(pid_s), Some(cmd)) = (parts.next(), parts.next()) else {
            continue;
        };
        let Ok(pid) = pid_s.parse::<u32>() else {
            continue;
        };
        if pid == std::process::id() || !is_legacy_v1_cmdline(cmd) {
            continue;
        }
        let sent = Command::new("kill")
            .arg(pid.to_string())
            .status()
            .is_ok_and(|s| s.success());
        if sent {
            terminated.push(pid);
        }
    }
    terminated
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn comm_basename_strips_path_and_lowercases() {
        assert_eq!(comm_basename("/usr/local/bin/Claude"), "claude");
        assert_eq!(comm_basename("  codex\n"), "codex");
        assert_eq!(comm_basename(""), "");
    }

    #[cfg(not(windows))]
    #[test]
    fn parse_ps_etime_variants() {
        assert_eq!(parse_ps_etime("01:23"), Some(83.0));
        assert_eq!(parse_ps_etime("01:02:03"), Some(3723.0));
        assert_eq!(parse_ps_etime("2-01:00:00"), Some(176400.0));
        assert_eq!(parse_ps_etime("bogus"), None);
    }

    #[cfg(not(windows))]
    #[test]
    fn parse_ps_detail_line_splits_first_five_fields() {
        let line = "  123  4.5  0.2  51200  01:02:03 /opt/homebrew/bin/claude";
        let (pid, cpu, _mem, rss, etime, comm) = parse_ps_detail_line(line).unwrap();
        assert_eq!(pid, 123);
        assert_eq!(cpu, 4.5);
        assert_eq!(rss, Some(51200));
        assert_eq!(etime, Some(3723.0));
        assert_eq!(comm, "/opt/homebrew/bin/claude");
        assert!(parse_ps_detail_line("short line").is_none());
    }

    #[test]
    fn format_process_summary_groups_and_sums() {
        let infos = vec![
            AgentProcessInfo {
                name: "claude".into(),
                cpu_pct: Some(10.0),
                rss_mb: Some(300.0),
                ..Default::default()
            },
            AgentProcessInfo {
                name: "claude".into(),
                cpu_pct: Some(2.0),
                mem_pct: Some(5.0),
                ..Default::default()
            },
            AgentProcessInfo {
                name: "codex".into(),
                ..Default::default()
            },
        ];
        let s = format_process_summary(&infos);
        assert_eq!(s, "claude×2(cpu 12% mem 300MB) codex×1");
        assert_eq!(format_process_summary(&[]), "");
    }

    #[test]
    fn project_basenames_dedupes_and_truncates() {
        let infos = vec![
            AgentProcessInfo {
                cwd_base: "agentcenter".into(),
                ..Default::default()
            },
            AgentProcessInfo {
                cwd_base: "agentcenter".into(),
                ..Default::default()
            },
            AgentProcessInfo {
                cwd_base: "other".into(),
                ..Default::default()
            },
        ];
        assert_eq!(project_basenames(&infos), vec!["agentcenter", "other"]);
    }

    #[test]
    fn host_doing_matches_python_part_order() {
        let infos = vec![AgentProcessInfo {
            name: "devin".into(),
            cpu_pct: Some(3.0),
            rss_mb: Some(500.0),
            ..Default::default()
        }];
        let doing = host_doing(
            &[("claude".into(), 2), ("codex".into(), 1)],
            &[("devin".into(), 1)],
            &infos,
            0,
        );
        assert!(doing.contains("sessions claude×2 codex×1"));
        assert!(doing.contains("active devin×1"));
        assert!(doing.contains("procs devin×1(cpu 3% mem 500MB)"));
        // Python len()은 문자 기준 — 바이트 길이가 아니라 chars count로 검증.
        assert!(doing.chars().count() <= 80);
    }

    #[test]
    fn hostname_is_safe_and_nonempty() {
        let h = hostname();
        assert!(!h.is_empty());
        assert!(h
            .chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '.' | '_' | '-')));
    }

    #[cfg(not(windows))]
    #[test]
    fn legacy_v1_cmdline_matching() {
        assert!(is_legacy_v1_cmdline(
            "uv run python connector/pc_collector.py"
        ));
        assert!(is_legacy_v1_cmdline(
            "/usr/bin/python3 /repo/connector/local_agent_collector.py"
        ));
        assert!(is_legacy_v1_cmdline("python -m connector.pc_collector"));
        assert!(is_legacy_v1_cmdline(
            "python connector/claude_code_collector.py"
        ));
        assert!(is_legacy_v1_cmdline(
            "python -m connector.local_agent_collector"
        ));
        // 인터프리터 없는 cmdline·진단 모드·경로 경계 없는 오탐은 제외.
        assert!(!is_legacy_v1_cmdline("python /other/my_pc_collector.py"));
        assert!(!is_legacy_v1_cmdline("vim connector/notes.txt"));
        assert!(!is_legacy_v1_cmdline("vim /tmp/pc_collector.py"));
        assert!(!is_legacy_v1_cmdline(
            "python connector/pc_collector.py --once"
        ));
        assert!(!is_legacy_v1_cmdline(
            "agentcenter-collector --config /c run"
        ));
    }

    #[cfg(unix)]
    #[test]
    fn run_capture_reads_output_and_handles_missing_binary() {
        assert_eq!(run_capture("printf", &["hello"]).as_deref(), Some("hello"));
        assert!(run_capture("definitely-not-a-real-binary-xyz", &[]).is_none());
    }

    /// 실제 호스트에서 ps/proc 스캔이 이름을 잡는지 확인 — `cargo test -p ac-sources live_procscan -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn live_procscan_finds_agent_processes() {
        let infos = scan_agent_process_details();
        eprintln!("infos: {}", infos.len());
        for i in &infos {
            eprintln!(
                "  {} pid={:?} cpu={:?} mem={:?} rss={:?}MB etime={:?} cwd={:?}",
                i.name, i.pid, i.cpu_pct, i.mem_pct, i.rss_mb, i.etime_seconds, i.cwd_base
            );
        }
        eprintln!("summary: {}", format_process_summary(&infos));
        assert!(
            !infos.is_empty(),
            "no agent processes detected on this host"
        );
    }
}
