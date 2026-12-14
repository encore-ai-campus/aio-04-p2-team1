//! CLI 진입점 — 버전/설정/실행 표면.
//!
//! `--version`은 `agentcenter-collector 0.2.0 (protocol 1)` 형식을 유지한다
//! (설치 스크립트·하트비트 파서가 이 문자열을 신뢰).

use anyhow::Result;
use clap::Parser;

use agentcenter_collector::config::Config;
use agentcenter_collector::daemon::{Daemon, ScanSource};
use agentcenter_collector::events::Event;
use agentcenter_collector::sources::{self, ScanCtx, SessionSource};

#[derive(Debug, Parser)]
#[command(name = "agentcenter-collector", disable_version_flag = true)]
struct Cli {
    /// 이 수집기 버전과 프로토콜을 출력하고 종료한다.
    #[arg(long)]
    version: bool,

    /// 상태·스풀 데이터 디렉터리 (기본: 플랫폼 표준 경로).
    #[arg(long)]
    data_dir: Option<std::path::PathBuf>,

    /// 서버 base URL (환경변수 AGENTCENTER_URL보다 우선).
    #[arg(long)]
    server: Option<String>,

    /// 커넥터 credential (환경변수 AGENTCENTER_CONNECTOR_TOKEN보다 우선).
    #[arg(long)]
    token: Option<String>,

    /// 설정을 토큰 마스킹해 출력하고 종료한다.
    #[arg(long)]
    print_config: bool,

    /// 소스 스캔·전송을 1회만 수행한다.
    #[arg(long)]
    once: bool,

    /// 데몬 상태(JSON)를 출력하고 종료한다.
    #[arg(long)]
    status: bool,

    /// 데몬을 주기 실행한다(인자 없이 실행해도 동일).
    #[arg(long)]
    run: bool,
}

fn version_line() -> String {
    format!(
        "{} {} (protocol {})",
        env!("CARGO_PKG_NAME"),
        agentcenter_collector::VERSION,
        agentcenter_collector::PROTOCOL
    )
}

/// `SessionSource`(스캔 1회, `&self`)를 데몬의 `ScanSource`(`&mut self`, now)에 맞춘다.
struct Adapter {
    inner: Box<dyn SessionSource>,
    version: String,
}

impl ScanSource for Adapter {
    fn key(&self) -> &'static str {
        self.inner.key()
    }

    fn scan(&mut self, now: f64) -> Result<Vec<Event>> {
        let ctx = ScanCtx {
            now,
            // 조직은 서버가 credential로 도출한다 — 수집기는 주장하지 않는다.
            org_id: String::new(),
            collector_version: &self.version,
        };
        self.inner.scan(&ctx)
    }
}

fn build_sources() -> Vec<Box<dyn ScanSource>> {
    let version = agentcenter_collector::VERSION.to_string();
    let adapters: Vec<Box<dyn SessionSource>> = vec![
        Box::new(sources::claude::ClaudeSource::from_env()),
        Box::new(sources::codex::CodexSource::from_env()),
        Box::new(sources::gemini::GeminiSource::from_env()),
        Box::new(sources::sqlite_sources::SqliteSource::from_env()),
    ];
    adapters
        .into_iter()
        .map(|inner| {
            Box::new(Adapter {
                inner,
                version: version.clone(),
            }) as Box<dyn ScanSource>
        })
        .collect()
}

fn load_config(cli: &Cli) -> Result<Config> {
    Config::from_env_and_args(cli.server.clone(), cli.token.clone(), cli.data_dir.clone())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    if cli.version {
        println!("{}", version_line());
        return Ok(());
    }
    if cli.print_config {
        let cfg = load_config(&cli)?;
        println!("{}", cfg.redacted());
        return Ok(());
    }

    let cfg = load_config(&cli)?;
    let mut daemon = Daemon::new(cfg, build_sources())?;

    if cli.status {
        println!("{}", serde_json::to_string_pretty(&daemon.status())?);
        return Ok(());
    }
    if cli.once {
        let sent = daemon.run_once()?;
        println!("sent={sent}");
        return Ok(());
    }
    // --run 또는 인자 없음: 데몬 주기 실행.
    daemon.run_forever(None)
}

#[cfg(test)]
mod tests {
    #[test]
    fn version_line_has_protocol() {
        let line = super::version_line();
        assert!(line.contains(agentcenter_collector::VERSION));
        assert!(line.contains("protocol 1"));
    }
}
