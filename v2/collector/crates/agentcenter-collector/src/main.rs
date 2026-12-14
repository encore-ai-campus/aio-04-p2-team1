#![forbid(unsafe_code)]

use std::path::{Path, PathBuf};
use std::process::Command as ProcessCommand;
use std::process::Stdio;
use std::sync::Arc;
use std::time::{Duration, SystemTime};

use ac_config::{load_local, LocalConfig};
use ac_daemon::Daemon;
use ac_net::{ApiClient, DeviceTokenOutcome};
use ac_platform::paths;
use ac_platform::{Credential, CredentialStore};
use anyhow::{bail, Context, Result};
use clap::{Parser, Subcommand};

#[derive(Parser)]
#[command(
    name = "agentcenter-collector",
    version,
    about = "AgentCenter local collector"
)]
struct Cli {
    /// Path to collector.toml (default: platform config dir)
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    #[command(subcommand)]
    command: CliCommand,
}

#[derive(Subcommand)]
enum CliCommand {
    /// Register this machine with a one-time enrollment token or a device code
    Enroll {
        #[arg(long)]
        url: String,
        /// One-time enrollment token issued by the console
        #[arg(long, conflicts_with = "device")]
        token: Option<String>,
        /// Approve in the browser instead of using a token
        #[arg(long)]
        device: bool,
        #[arg(long)]
        name: Option<String>,
    },
    /// Run the collector in the foreground
    Run,
    /// Show local collector state
    Status,
    /// Check paths, credential, and git
    Doctor,
    /// Install as a login service (macOS launchd)
    InstallService,
    /// Remove the login service
    UninstallService,
}

fn config_path(cli: &Cli) -> PathBuf {
    cli.config
        .clone()
        .unwrap_or_else(|| paths::config_dir().join("collector.toml"))
}

fn hostname() -> String {
    ac_platform::hostname()
}

fn init_logging(config: &LocalConfig) {
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new(&config.log_level));
    let builder = tracing_subscriber::fmt().with_env_filter(filter);
    if config.log_json {
        builder.json().init();
    } else {
        builder.init();
    }
}

/// 자격증명을 저장하고 토큰 등록과 같은 형식으로 출력한다.
fn save_credential(
    connector_id: &str,
    machine_id: &str,
    organization_id: &str,
    token: String,
    recovery_epoch: String,
) -> Result<()> {
    let store = CredentialStore::new(paths::config_dir());
    store.save(&Credential {
        connector_id: connector_id.to_string(),
        machine_id: machine_id.to_string(),
        organization_id: organization_id.to_string(),
        token,
        recovery_epoch,
    })?;
    println!(
        "enrolled machine_id={} connector_id={} organization_id={}",
        machine_id, connector_id, organization_id
    );
    println!(
        "credential saved to {}",
        paths::config_dir().join("credential.json").display()
    );
    Ok(())
}

async fn enroll(url: &str, token: &str, name: &str, ca_file: &str) -> Result<()> {
    let response = ApiClient::enroll(
        url,
        token,
        name,
        ac_platform::machine_fingerprint(),
        Some(ca_file),
    )
    .await?;
    save_credential(
        &response.connector_id,
        &response.machine_id,
        &response.organization_id,
        response.credential,
        response.recovery_epoch,
    )
}

/// `expires_at`(RFC 3339)을 로컬 마감 시각으로 바꾼다. 파싱 실패 시 계약 TTL(600초)로 보정.
fn expiry_deadline(expires_at: &str) -> SystemTime {
    ac_net::parse_rfc3339_epoch(expires_at)
        .and_then(|secs| u64::try_from(secs).ok())
        .and_then(|secs| SystemTime::UNIX_EPOCH.checked_add(Duration::from_secs(secs)))
        .unwrap_or_else(|| SystemTime::now() + Duration::from_secs(600))
}

/// 서버가 자격증명을 돌려주면 그 값을, 생략하면(재전송/응답 유실 복구) 로컬 값을 쓴다.
fn pick_credential(from_server: Option<String>, local: &str) -> String {
    from_server.unwrap_or_else(|| local.to_string())
}

/// 승인 URL을 기본 브라우저로 연다. 실패해도 CLI 출력의 URL로 진행할 수 있다.
fn system32(name: &str) -> PathBuf {
    let root = std::env::var_os("SystemRoot")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(r"C:\Windows"));
    root.join("System32").join(name)
}

fn open_approval_page(url: &str) {
    if !(url.starts_with("http://") || url.starts_with("https://")) {
        return;
    }
    // rundll32는 셸을 거치지 않아 URL의 &가 명령으로 해석되지 않는다.
    let (program, args): (PathBuf, Vec<&str>) = if cfg!(target_os = "macos") {
        (PathBuf::from("open"), vec![url])
    } else if cfg!(target_os = "windows") {
        (
            system32("rundll32.exe"),
            vec!["url.dll,FileProtocolHandler", url],
        )
    } else {
        (PathBuf::from("xdg-open"), vec![url])
    };
    let _ = ProcessCommand::new(program)
        .args(args)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

/// device-code 승인을 기다린 뒤 자격증명을 저장한다.
async fn enroll_device(url: &str, name: &str, ca_file: &str) -> Result<()> {
    // 서버가 해시를 저장하므로 응답이 유실돼도 같은 값으로 재시도할 수 있다.
    let credential = ac_net::device_credential();
    let install_nonce = std::env::var("AGENTCENTER_INSTALL_NONCE")
        .ok()
        .filter(|v| !v.trim().is_empty());
    let start = ApiClient::device_start(
        url,
        name,
        std::env::consts::OS,
        ac_platform::machine_fingerprint(),
        Some(ca_file),
        install_nonce.as_deref(),
    )
    .await?;
    println!("to approve this device, open: {}", start.verification_uri);
    println!("user code: {}", start.user_code);
    open_approval_page(&start.verification_uri);
    let interval = ac_net::poll_interval(start.interval);
    let deadline = expiry_deadline(&start.expires_at);
    let mut failures = 0u32;
    loop {
        if SystemTime::now() >= deadline {
            bail!("device authorization expired — run `enroll --device` again");
        }
        tokio::time::sleep(interval).await;
        if SystemTime::now() >= deadline {
            bail!("device authorization expired — run `enroll --device` again");
        }
        match ApiClient::device_token(url, &start.device_code, &credential, Some(ca_file)).await {
            Ok(DeviceTokenOutcome::Pending) => failures = 0,
            Ok(DeviceTokenOutcome::Approved(approved)) => {
                return save_credential(
                    &approved.connector_id,
                    &approved.machine_id,
                    &approved.organization_id,
                    pick_credential(approved.credential, &credential),
                    approved.recovery_epoch,
                );
            }
            // 네트워크/5xx는 만료 시각까지 백오프로 재시도한다.
            Err(err) if err.is_transient() => {
                tokio::time::sleep(ac_net::backoff(failures)).await;
                failures = failures.saturating_add(1);
            }
            Err(err) => return Err(err.into()),
        }
    }
}

async fn run(config: LocalConfig) -> Result<()> {
    let base_url =
        std::env::var("AGENTCENTER_BASE_URL").unwrap_or_else(|_| config.base_url.clone());
    if base_url.is_empty() {
        bail!("base_url is empty — set base_url in collector.toml or AGENTCENTER_BASE_URL");
    }
    let store = CredentialStore::new(paths::config_dir());
    let credential = store.load()?.context("not enrolled — run `enroll` first")?;
    let client = Arc::new(ApiClient::new(
        &base_url,
        &credential.token,
        Some(config.ca_file.as_str()),
    )?);
    let local = config;
    let state_dir = if local.state_dir.is_empty() {
        paths::state_dir()
    } else {
        PathBuf::from(&local.state_dir)
    };
    let claude_root = if local.claude_root.is_empty() {
        paths::default_claude_projects()
    } else {
        PathBuf::from(&local.claude_root)
    };
    let codex_root = if local.codex_root.is_empty() {
        paths::default_codex_root()
    } else {
        PathBuf::from(&local.codex_root)
    };
    let opencode_db = if local.opencode_db.is_empty() {
        paths::default_opencode_db()
    } else {
        PathBuf::from(&local.opencode_db)
    };
    let devin_root = if local.devin_root.is_empty() {
        paths::default_devin_root()
    } else {
        PathBuf::from(&local.devin_root)
    };
    let gemini_dir = if local.gemini_root.is_empty() {
        paths::default_gemini_dir()
    } else {
        PathBuf::from(&local.gemini_root)
    };
    let goose_root = if local.goose_root.is_empty() {
        paths::default_goose_root()
    } else {
        PathBuf::from(&local.goose_root)
    };
    let crush_root = if local.crush_root.is_empty() {
        paths::default_crush_root()
    } else {
        PathBuf::from(&local.crush_root)
    };
    let omp_root = if local.omp_root.is_empty() {
        paths::default_omp_root()
    } else {
        PathBuf::from(&local.omp_root)
    };
    let daemon = Daemon::new(
        client,
        &state_dir,
        claude_root,
        codex_root,
        devin_root,
        gemini_dir,
        opencode_db,
        goose_root,
        crush_root,
        omp_root,
        local,
    );
    daemon.run().await
}

/// URL userinfo(자격증명)가 터미널 출력에 남지 않게 마스킹한다.
fn display_url(url: &str) -> String {
    let Some(scheme_end) = url.find("://") else {
        return url.to_string();
    };
    let auth_start = scheme_end + 3;
    let auth_end = url[auth_start..]
        .find('/')
        .map(|i| auth_start + i)
        .unwrap_or(url.len());
    let authority = &url[auth_start..auth_end];
    match authority.rfind('@') {
        Some(at) => format!(
            "{}://***@{}{}",
            &url[..auth_start],
            &authority[at + 1..],
            &url[auth_end..]
        ),
        None => url.to_string(),
    }
}

fn status(config: &LocalConfig) -> Result<()> {
    let config_dir = paths::config_dir();
    let store = CredentialStore::new(&config_dir);
    let state_dir = if config.state_dir.is_empty() {
        paths::state_dir()
    } else {
        PathBuf::from(&config.state_dir)
    };
    println!("config_dir: {}", config_dir.display());
    println!("state_dir:  {}", state_dir.display());
    println!(
        "base_url:   {}",
        if config.base_url.is_empty() {
            "(unset)".to_string()
        } else {
            display_url(&config.base_url)
        }
    );
    println!(
        "credential: {}",
        if store.exists() { "present" } else { "missing" }
    );
    // 실제 state 파일명 — 소스명과 1:1 (local_agent는 opencode/goose/crush/host로 분리).
    for source in [
        "claude", "codex", "devin", "gemini", "opencode", "goose", "crush", "host",
    ] {
        let path = state_dir.join(format!("{source}.json"));
        let size = std::fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
        println!(
            "state {source}: {}",
            if size > 0 {
                format!("{size} bytes")
            } else {
                "missing".into()
            }
        );
    }
    Ok(())
}

fn doctor(config: &LocalConfig) -> Result<()> {
    let mut ok = true;
    let credential = CredentialStore::new(paths::config_dir());
    println!(
        "config:     {}",
        paths::config_dir().join("collector.toml").display()
    );
    println!(
        "base_url:   {}",
        if config.base_url.is_empty() {
            "MISSING".to_string()
        } else {
            display_url(&config.base_url)
        }
    );
    println!(
        "credential: {}",
        if credential.exists() {
            "ok"
        } else {
            ok = false;
            "MISSING"
        }
    );
    let claude = paths::default_claude_projects();
    println!(
        "claude dir: {} ({})",
        claude.display(),
        if claude.is_dir() {
            "ok"
        } else {
            ok = false;
            "missing"
        }
    );
    let git = ProcessCommand::new("git").arg("--version").output();
    println!(
        "git:        {}",
        if git.map(|o| o.status.success()).unwrap_or(false) {
            "ok"
        } else {
            "missing (install_git disabled)"
        }
    );
    if !ok {
        bail!("doctor found problems");
    }
    Ok(())
}

#[cfg(any(target_os = "macos", test))]
fn xml_escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&apos;")
}

#[cfg(any(target_os = "linux", test))]
fn systemd_quote(value: &str) -> String {
    let escaped = value
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('%', "%%");
    format!("\"{escaped}\"")
}

#[cfg(target_os = "macos")]
fn service_plist(config: &LocalConfig, config_file: &Path) -> Result<PathBuf> {
    let home = dirs::home_dir().context("no home dir")?;
    let dir = home.join("Library/LaunchAgents");
    std::fs::create_dir_all(&dir)?;
    let exe = std::env::current_exe()?;
    let state_dir = if config.state_dir.is_empty() {
        paths::state_dir()
    } else {
        PathBuf::from(&config.state_dir)
    };
    std::fs::create_dir_all(&state_dir)?;
    let log = state_dir.join("collector.log");
    let exe_xml = xml_escape(&exe.display().to_string());
    let config_xml = xml_escape(&config_file.display().to_string());
    let home_xml = xml_escape(&home.display().to_string());
    let log_xml = xml_escape(&log.display().to_string());
    let plist = format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.agentcenter.collector</string>
  <key>ProgramArguments</key><array><string>{}</string><string>--config</string><string>{}</string><string>run</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>EnvironmentVariables</key><dict>
    <key>HOME</key><string>{}</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key><string>{}</string>
  <key>StandardErrorPath</key><string>{}</string>
</dict></plist>
"#,
        exe_xml, config_xml, home_xml, log_xml, log_xml
    );
    let path = dir.join("com.agentcenter.collector.plist");
    std::fs::write(&path, plist)?;
    Ok(path)
}

#[cfg(target_os = "macos")]
fn launchd_domain() -> Result<String> {
    let out = ProcessCommand::new("id")
        .arg("-u")
        .output()
        .context("failed to run id -u")?;
    let uid = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if uid.is_empty() {
        bail!("could not determine uid");
    }
    Ok(format!("gui/{uid}"))
}

#[cfg(target_os = "macos")]
fn launchctl_quiet(args: &[&str]) -> bool {
    ProcessCommand::new("launchctl")
        .args(args)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

#[cfg(target_os = "macos")]
fn wait_until_unloaded(target: &str) {
    // bootout 직후에는 서비스가 아직 내려가는 중이라 bootstrap이 EIO(5)로
    // 실패할 수 있다 — 라벨이 사라질 때까지 기다린다.
    for _ in 0..30 {
        if !launchctl_quiet(&["print", target]) {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
}

#[cfg(target_os = "macos")]
fn install_service(config: &LocalConfig, config_file: &Path) -> Result<()> {
    let domain = launchd_domain()?;
    let target = format!("{domain}/com.agentcenter.collector");
    let home = dirs::home_dir().context("no home dir")?;
    let plist_path = home.join("Library/LaunchAgents/com.agentcenter.collector.plist");
    // 읽기 실패를 "파일 없음"으로 뭉개면 원본을 잃는다 — NotFound만 None.
    let previous = match std::fs::read(&plist_path) {
        Ok(bytes) => Some(bytes),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => None,
        Err(err) => return Err(err).context("failed to read existing launchd plist"),
    };
    let was_loaded = launchctl_quiet(&["print", &target]);
    let was_disabled = ProcessCommand::new("launchctl")
        .args(["print-disabled", &domain])
        .output()
        .ok()
        .filter(|out| out.status.success())
        .map(|out| {
            String::from_utf8_lossy(&out.stdout)
                .contains("\"com.agentcenter.collector\" => disabled")
        });

    let result = (|| -> Result<()> {
        service_plist(config, config_file)?;
        // 예전 uninstall이 `unload -w`로 남긴 disabled 오버라이드를 해제한다.
        let _ = launchctl_quiet(&["enable", &target]);
        // 같은 라벨이 이미 로드돼 있으면 bootstrap이 EIO(5)로 실패한다 —
        // 이전 설치(다른 바이너리 경로)를 먼저 내린다.
        let _ = launchctl_quiet(&["bootout", &target]);
        wait_until_unloaded(&target);
        let plist = plist_path.to_string_lossy().to_string();
        let mut bootstrapped = false;
        for attempt in 0..3 {
            if launchctl_quiet(&["bootstrap", &domain, &plist]) {
                bootstrapped = true;
                break;
            }
            if attempt < 2 {
                std::thread::sleep(std::time::Duration::from_millis(500));
            }
        }
        if !bootstrapped {
            bail!("launchctl bootstrap failed ({target})");
        }
        // print 성공은 등록만 의미한다 — 실제 running 상태를 확인한다.
        for _ in 0..30 {
            if let Ok(out) = ProcessCommand::new("launchctl")
                .args(["print", &target])
                .output()
            {
                if out.status.success()
                    && String::from_utf8_lossy(&out.stdout).contains("state = running")
                {
                    return Ok(());
                }
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        bail!("service registered but not running ({target})")
    })();

    if let Err(err) = result {
        // 어떤 실패든 기존 설치를 복구하고, 복구 실패는 사용자에게 알린다.
        let mut notes: Vec<String> = Vec::new();
        let _ = launchctl_quiet(&["bootout", &target]);
        wait_until_unloaded(&target);
        if launchctl_quiet(&["print", &target]) {
            notes.push("new service still loaded after bootout".into());
        }
        match previous.as_ref() {
            Some(prev) => {
                if let Err(write_err) = std::fs::write(&plist_path, prev) {
                    notes.push(format!("restore previous plist failed: {write_err}"));
                }
                // 설치 전에 로드돼 있던 경우에만 되살린다 — 아니면 상태를 바꾸지 않는다.
                if was_loaded {
                    let plist = plist_path.to_string_lossy().to_string();
                    let _ = launchctl_quiet(&["bootstrap", &domain, &plist]);
                    if !launchctl_quiet(&["print", &target]) {
                        notes.push("previous service re-bootstrap failed".into());
                    }
                }
            }
            None => {
                if let Err(remove_err) = std::fs::remove_file(&plist_path) {
                    if remove_err.kind() != std::io::ErrorKind::NotFound {
                        notes.push(format!("remove new plist failed: {remove_err}"));
                    }
                }
            }
        }
        match was_disabled {
            Some(true) => {
                if !launchctl_quiet(&["disable", &target]) {
                    notes.push("restore disabled override failed".into());
                }
            }
            Some(false) => {}
            None => notes.push("previous disabled state unknown (print-disabled failed)".into()),
        }
        if notes.is_empty() {
            return Err(err);
        }
        bail!("{err}; rollback incomplete: {}", notes.join("; "));
    }
    println!("installed {} ({target})", plist_path.display());
    Ok(())
}

#[cfg(target_os = "macos")]
fn uninstall_service() -> Result<()> {
    let home = dirs::home_dir().context("no home dir")?;
    let path = home.join("Library/LaunchAgents/com.agentcenter.collector.plist");
    let target = format!("{}/com.agentcenter.collector", launchd_domain()?);
    let _ = launchctl_quiet(&["bootout", &target]);
    wait_until_unloaded(&target);
    // bootout 실패를 숨기면 실행 중인 서비스만 남는다 — 남아 있으면 중단.
    if launchctl_quiet(&["print", &target]) {
        bail!("service still loaded ({target}) — bootout failed; plist kept");
    }
    if path.exists() {
        std::fs::remove_file(&path)?;
    }
    println!("removed {} ({target})", path.display());
    Ok(())
}

#[cfg(target_os = "linux")]
fn install_service(_config: &LocalConfig, config_file: &Path) -> Result<()> {
    let home = dirs::home_dir().context("no home dir")?;
    let dir = home.join(".config/systemd/user");
    std::fs::create_dir_all(&dir)?;
    let exe = std::env::current_exe()?;
    let unit = format!(
        "[Unit]\nDescription=AgentCenter collector\nAfter=network-online.target\n\n\
         [Service]\nType=simple\nExecStart={} --config {} run\nRestart=always\nRestartSec=5\n\n\
         [Install]\nWantedBy=default.target\n",
        systemd_quote(&exe.display().to_string()),
        systemd_quote(&config_file.display().to_string())
    );
    let path = dir.join("agentcenter-collector.service");
    std::fs::write(&path, unit)?;
    let reload = ProcessCommand::new("systemctl")
        .args(["--user", "daemon-reload"])
        .status()?;
    let enable = ProcessCommand::new("systemctl")
        .args(["--user", "enable", "--now", "agentcenter-collector"])
        .status()?;
    if !reload.success() || !enable.success() {
        bail!("systemctl failed");
    }
    println!("installed {}", path.display());
    Ok(())
}

#[cfg(target_os = "linux")]
fn uninstall_service() -> Result<()> {
    let _ = ProcessCommand::new("systemctl")
        .args(["--user", "disable", "--now", "agentcenter-collector"])
        .status();
    let home = dirs::home_dir().context("no home dir")?;
    let path = home.join(".config/systemd/user/agentcenter-collector.service");
    if path.exists() {
        std::fs::remove_file(&path)?;
    }
    let _ = ProcessCommand::new("systemctl")
        .args(["--user", "daemon-reload"])
        .status();
    println!("removed {}", path.display());
    Ok(())
}

#[cfg(any(windows, test))]
const LEGACY_TASK_QUERY_PS: &str = r#"$ErrorActionPreference = 'Stop'
try {
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $folder = $service.GetFolder([string][char]92)
    $found = $false
    foreach ($task in @($folder.GetTasks(1))) {
        if ($task.Name -eq 'AgentCenter Collector') { $found = $true }
    }
    if ($found) { exit 0 }
    exit 2
} catch {
    Write-Error $_
    exit 1
}"#;

#[cfg(any(windows, test))]
fn startup_path_text(path: &Path) -> Result<String> {
    let text = path.to_string_lossy();
    if text.contains('"') || text.contains('\r') || text.contains('\n') {
        bail!("invalid path for startup entry");
    }
    Ok(text.into_owned())
}

#[cfg(any(windows, test))]
fn startup_launcher_vbs(exe_arg: &str, cfg_arg: &str) -> String {
    format!(
        "Const HIDDEN_WINDOW = 0\r\n\
         On Error Resume Next\r\n\
         Set objWMIService = GetObject(\"winmgmts:{{impersonationLevel=impersonate}}!\\\\.\\root\\cimv2\")\r\n\
         Set objStartup = objWMIService.Get(\"Win32_ProcessStartup\")\r\n\
         Set objConfig = objStartup.SpawnInstance_\r\n\
         objConfig.ShowWindow = HIDDEN_WINDOW\r\n\
         Set objProcess = objWMIService.Get(\"Win32_Process\")\r\n\
         errReturn = objProcess.Create(\"\"\"{exe_arg}\"\" --config \"\"{cfg_arg}\"\" run\", Null, objConfig, intProcessID)\r\n\
         If Err.Number <> 0 Then\r\n\
         \x20   WScript.Quit Err.Number\r\n\
         End If\r\n\
         If errReturn <> 0 Then\r\n\
         \x20   WScript.Quit errReturn\r\n\
         End If\r\n"
    )
}

#[cfg(any(windows, test))]
fn utf16le_bom_bytes(text: &str) -> Vec<u8> {
    let mut bytes = vec![0xff, 0xfe];
    for unit in text.encode_utf16() {
        bytes.extend_from_slice(&unit.to_le_bytes());
    }
    bytes
}

#[cfg(any(windows, test))]
fn write_startup_temp(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;

    let mut file = std::fs::File::create(path)?;
    file.write_all(bytes)?;
    file.sync_all()
}

#[cfg(any(windows, test))]
fn install_startup_vbs(startup_dir: &Path, bytes: &[u8]) -> Result<()> {
    let target = startup_dir.join("AgentCenter Collector.vbs");
    let target_backup = startup_dir.join("AgentCenter Collector.vbs.installer-backup");
    let temp = startup_dir.join("AgentCenter Collector.vbs.tmp");

    if temp.exists() {
        std::fs::remove_file(&temp).context("could not remove stale startup temp file")?;
    }
    if target.exists() {
        // copy는 기존 target을 그대로 둔다. rename 전까지 rollback용일 뿐이다.
        std::fs::copy(&target, &target_backup)
            .context("could not back up existing startup launcher")?;
    } else if target_backup.exists() {
        std::fs::remove_file(&target_backup).context("could not remove stale startup backup")?;
    }
    write_startup_temp(&temp, bytes).context("could not write startup launcher temp file")?;
    // Rust의 Windows rename은 MoveFileExW 기반이라 같은 디렉터리의 기존 파일을
    // 원자적으로 교체한다. temp를 완성한 뒤 옮기므로 부분 파일이 실행되지 않는다.
    std::fs::rename(&temp, &target).context("could not install hidden startup launcher")?;
    Ok(())
}

#[cfg(any(windows, test))]
fn rollback_startup_vbs(startup_dir: &Path) -> Result<()> {
    let target = startup_dir.join("AgentCenter Collector.vbs");
    let target_backup = startup_dir.join("AgentCenter Collector.vbs.installer-backup");
    if target_backup.exists() {
        std::fs::rename(&target_backup, &target)
            .context("could not restore previous startup launcher")?;
    } else if target.exists() {
        std::fs::remove_file(&target).context("could not remove new startup launcher")?;
    }
    Ok(())
}

#[cfg(windows)]
fn install_service(_config: &LocalConfig, config_file: &Path) -> Result<()> {
    use std::os::windows::process::CommandExt;

    let exe = std::env::current_exe()?;
    let startup_dir = dirs::config_dir()
        .context("no config dir")?
        .join("Microsoft/Windows/Start Menu/Programs/Startup");
    std::fs::create_dir_all(&startup_dir)?;
    let exe_arg = startup_path_text(&exe)?;
    let cfg_arg = startup_path_text(config_file)?;
    install_startup_vbs(
        &startup_dir,
        &utf16le_bom_bytes(&startup_launcher_vbs(&exe_arg, &cfg_arg)),
    )?;

    // 이전 schtasks 기반 설치가 남아 있으면 새 Startup 항목과 중복 실행된다.
    // 새 시작 항목을 먼저 설치한 뒤 삭제하므로 삭제 실패나 중단이 자동 시작
    // 부재로 이어지지는 않는다. 실패하면 기존 .vbs 상태로 되돌린다.
    let task_result = (|| -> Result<()> {
        let task_query = ProcessCommand::new(system32("WindowsPowerShell\\v1.0\\powershell.exe"))
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                LEGACY_TASK_QUERY_PS,
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .status()
            .context("could not query legacy scheduled task")?;
        match task_query.code() {
            Some(0) => {}
            Some(2) => return Ok(()),
            _ => bail!("could not query legacy scheduled task"),
        }
        let deleted = ProcessCommand::new(system32("schtasks.exe"))
            .args(["/Delete", "/TN", "AgentCenter Collector", "/F"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .context("could not delete legacy scheduled task")?;
        if !deleted.success() {
            bail!("could not delete legacy scheduled task");
        }
        Ok(())
    })();
    if let Err(err) = task_result {
        let _ = rollback_startup_vbs(&startup_dir);
        return Err(err);
    }

    let legacy_cmd = startup_dir.join("AgentCenter Collector.cmd");
    if legacy_cmd.exists() {
        if let Err(err) = std::fs::remove_file(&legacy_cmd) {
            let _ = rollback_startup_vbs(&startup_dir);
            return Err(err).context("could not disable legacy startup launcher");
        }
    }
    let _ = std::fs::remove_file(startup_dir.join("AgentCenter Collector.vbs.installer-backup"));
    // 관리자 권한 없이 동작하도록 시작프로그램을 쓰고, 설치 직후에도 한 번 띄운다.
    let cfg = config_file.display().to_string();
    let started = ProcessCommand::new(&exe)
        .args(["--config", cfg.as_str(), "run"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(0x0000_0008 | 0x0000_0200) // DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        .spawn();
    if started.is_err() {
        eprintln!("warning: could not start AgentCenter Collector; it will start at next logon");
    }
    println!(
        "installed startup entry {}",
        startup_dir.join("AgentCenter Collector.vbs").display()
    );
    Ok(())
}

#[cfg(windows)]
fn uninstall_service() -> Result<()> {
    if let Some(dir) = dirs::config_dir() {
        let startup_dir = dir.join("Microsoft/Windows/Start Menu/Programs/Startup");
        for name in [
            "AgentCenter Collector.vbs",
            "AgentCenter Collector.cmd",
            "AgentCenter Collector.vbs.tmp",
            "AgentCenter Collector.vbs.installer-backup",
        ] {
            let path = startup_dir.join(name);
            if path.exists() {
                std::fs::remove_file(&path)?;
            }
        }
    }
    let _ = ProcessCommand::new(system32("schtasks.exe"))
        .args(["/Delete", "/TN", "AgentCenter Collector", "/F"])
        .status();
    println!("removed startup entry AgentCenter Collector");
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let path = config_path(&cli);
    // 파싱·읽기 실패를 기본값으로 대체하면 사용자가 끈 소스가 다시 켜진다 — 즉시 실패.
    let config = match load_local(&path) {
        Ok(config) => config,
        Err(err) => {
            eprintln!("failed to load config: {err}");
            std::process::exit(2);
        }
    };
    init_logging(&config);

    match cli.command {
        CliCommand::Enroll {
            url,
            token,
            device,
            name,
        } => {
            let name = name.unwrap_or_else(hostname);
            match (token, device) {
                (Some(token), false) => enroll(&url, &token, &name, config.ca_file.as_str()).await,
                (None, true) => enroll_device(&url, &name, config.ca_file.as_str()).await,
                (None, false) => bail!("either --token or --device is required"),
                (Some(_), true) => bail!("--token and --device are mutually exclusive"),
            }
        }
        CliCommand::Run => run(config).await,
        CliCommand::Status => status(&config),
        CliCommand::Doctor => doctor(&config),
        CliCommand::InstallService => install_service(&config, &path),
        CliCommand::UninstallService => uninstall_service(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_status_and_run_commands() {
        assert!(matches!(
            Cli::try_parse_from(["agentcenter-collector", "status"]).map(|c| c.command),
            Ok(CliCommand::Status)
        ));
        assert!(matches!(
            Cli::try_parse_from(["agentcenter-collector", "run"]).map(|c| c.command),
            Ok(CliCommand::Run)
        ));
        assert!(Cli::try_parse_from(["agentcenter-collector", "bogus"]).is_err());
    }

    #[test]
    fn xml_escape_handles_special_characters() {
        assert_eq!(
            xml_escape("/Users/a&b/<x>\"q\"/it's"),
            "/Users/a&amp;b/&lt;x&gt;&quot;q&quot;/it&apos;s"
        );
    }

    #[test]
    fn systemd_quote_escapes_spaces_and_quotes() {
        assert_eq!(systemd_quote("/a b/c\"d"), "\"/a b/c\\\"d\"");
        assert_eq!(systemd_quote("/tmp/ac%h.toml"), "\"/tmp/ac%%h.toml\"");
    }

    #[test]
    fn windows_startup_launcher_uses_hidden_wmi_process_create() {
        let vbs = startup_launcher_vbs(
            r"C:\Users\Playdata\AppData\Local\agentcenter\bin\agentcenter-collector.exe",
            r"C:\Users\Playdata\AppData\Roaming\agentcenter\collector.toml",
        );
        assert!(vbs.contains("Win32_ProcessStartup"));
        assert!(vbs.contains("{impersonationLevel=impersonate}!"));
        assert!(vbs.contains("objWMIService.Get(\"Win32_Process\")"));
        assert!(vbs.contains("objConfig.ShowWindow = HIDDEN_WINDOW"));
        assert!(vbs.contains(
            "objProcess.Create(\"\"\"C:\\Users\\Playdata\\AppData\\Local\\agentcenter\\bin\\agentcenter-collector.exe\"\" --config \"\"C:\\Users\\Playdata\\AppData\\Roaming\\agentcenter\\collector.toml\"\" run\", Null, objConfig, intProcessID)"
        ));
        assert!(!vbs.contains("WScript.Shell"));
        assert!(!vbs.contains("shell.Run"));
        assert!(!vbs.contains("@echo off"));
    }

    #[test]
    fn windows_startup_launcher_is_written_as_utf16le_with_bom() {
        let bytes = utf16le_bom_bytes("Set x = \"C:\\Users\\홍길동\\collector.toml\"\r\n");
        assert_eq!(&bytes[..2], &[0xff, 0xfe]);
        let units: Vec<u16> = bytes[2..]
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        assert_eq!(
            String::from_utf16(&units).unwrap(),
            "Set x = \"C:\\Users\\홍길동\\collector.toml\"\r\n"
        );
    }

    #[test]
    fn windows_startup_install_replaces_launcher_and_rollback_restores_it() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("AgentCenter Collector.vbs"), b"old").unwrap();

        install_startup_vbs(dir.path(), b"new").unwrap();

        assert_eq!(
            std::fs::read(dir.path().join("AgentCenter Collector.vbs")).unwrap(),
            b"new"
        );
        assert_eq!(
            std::fs::read(
                dir.path()
                    .join("AgentCenter Collector.vbs.installer-backup")
            )
            .unwrap(),
            b"old"
        );

        rollback_startup_vbs(dir.path()).unwrap();
        assert_eq!(
            std::fs::read(dir.path().join("AgentCenter Collector.vbs")).unwrap(),
            b"old"
        );
    }

    #[test]
    fn windows_startup_rollback_removes_first_install() {
        let dir = tempfile::tempdir().unwrap();

        install_startup_vbs(dir.path(), b"new").unwrap();
        rollback_startup_vbs(dir.path()).unwrap();

        assert!(!dir.path().join("AgentCenter Collector.vbs").exists());
    }

    #[test]
    fn windows_startup_install_replaces_stale_temp_file() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("AgentCenter Collector.vbs.tmp"), b"stale").unwrap();
        std::fs::write(dir.path().join("AgentCenter Collector.vbs"), b"old").unwrap();

        install_startup_vbs(dir.path(), b"new").unwrap();

        assert_eq!(
            std::fs::read(dir.path().join("AgentCenter Collector.vbs")).unwrap(),
            b"new"
        );
        assert!(!dir.path().join("AgentCenter Collector.vbs.tmp").exists());
    }

    #[test]
    fn windows_startup_launcher_uses_plain_path_text() {
        let vbs = startup_launcher_vbs(r"C:\agentcenter\a%b^c.exe", r"C:\cfg%a^b.toml");
        assert!(vbs.contains("a%b^c.exe"));
        assert!(vbs.contains("cfg%a^b.toml"));
        assert!(!vbs.contains("a%%b"));
    }

    #[test]
    fn windows_legacy_task_query_distinguishes_missing_task_from_errors() {
        assert!(LEGACY_TASK_QUERY_PS.contains("Schedule.Service"));
        assert!(LEGACY_TASK_QUERY_PS.contains("GetTasks(1)"));
        assert!(LEGACY_TASK_QUERY_PS.contains("AgentCenter Collector"));
        assert!(LEGACY_TASK_QUERY_PS.contains("exit 2"));
    }

    #[test]
    fn windows_startup_path_rejects_command_breaking_characters() {
        assert_eq!(
            startup_path_text(Path::new(r"C:\agentcenter\collector.exe")).unwrap(),
            r"C:\agentcenter\collector.exe"
        );
        assert!(startup_path_text(Path::new("C:\\bad\\\"collector.exe")).is_err());
        assert!(startup_path_text(Path::new("C:\\bad\\collector.exe\n")).is_err());
    }

    #[test]
    fn default_config_path_ends_with_collector_toml() {
        let cli = Cli::try_parse_from(["agentcenter-collector", "status"]).unwrap();
        assert!(config_path(&cli).ends_with("collector.toml"));
    }

    #[test]
    fn enroll_accepts_device_without_token() {
        let cli = Cli::try_parse_from([
            "agentcenter-collector",
            "enroll",
            "--url",
            "http://localhost:8000",
            "--device",
        ])
        .unwrap();
        match cli.command {
            CliCommand::Enroll { token, device, .. } => {
                assert!(device);
                assert!(token.is_none());
            }
            _ => panic!("expected enroll"),
        }
    }

    #[test]
    fn enroll_token_and_device_conflict() {
        assert!(Cli::try_parse_from([
            "agentcenter-collector",
            "enroll",
            "--url",
            "http://localhost:8000",
            "--token",
            "t",
            "--device",
        ])
        .is_err());
    }

    #[test]
    fn device_credential_prefers_server_value() {
        assert_eq!(
            pick_credential(Some("ac_server".into()), "ac_local"),
            "ac_server"
        );
    }

    #[test]
    fn device_credential_falls_back_to_local_on_replay() {
        assert_eq!(pick_credential(None, "ac_local"), "ac_local");
    }

    #[test]
    fn expiry_deadline_parses_and_falls_back() {
        assert_eq!(
            expiry_deadline("1970-01-01T00:00:00Z"),
            SystemTime::UNIX_EPOCH
        );
        let now = SystemTime::now();
        let deadline = expiry_deadline("not-a-timestamp");
        let delta = deadline
            .duration_since(now)
            .unwrap_or(Duration::from_secs(0))
            .as_secs();
        assert!((595..=605).contains(&delta));
    }
}
