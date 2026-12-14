//! Local session sources. Phase 1 ships the Claude Code JSONL source.
//!
//! 파서는 순수 함수, 파일 IO는 `scan_claude_dir`에만 둔다.

pub mod claude;
pub mod codex;
pub mod crush;
pub mod devin;
pub mod gemini;
pub mod goose;
pub mod hosthealth;
pub mod localdb;
pub mod longrun;
pub mod omp;
pub mod opencode;
pub mod procscan;
pub mod tasks;

pub use claude::{
    diff_claude, diff_snapshots, redact_secrets, scan_claude_dir, ClaudeDiff, Snapshot, ToolStep,
};
pub use codex::{scan_codex_dir, CODEX_CLIENT, CODEX_PREFIX};
pub use crush::{scan_crush, CRUSH_CLIENT, CRUSH_PREFIX, CRUSH_PROVIDER};
pub use devin::{scan_devin, DEVIN_CLIENT, DEVIN_PREFIX, DEVIN_PROVIDER};
pub use gemini::{scan_gemini, GEMINI_CLIENT, GEMINI_PREFIX, GEMINI_PROVIDER};
pub use goose::{scan_goose, GOOSE_CLIENT, GOOSE_PREFIX, GOOSE_PROVIDER};
pub use hosthealth::{collect_host_health, health_seconds, HEALTH_SECONDS_ENV};
pub use longrun::{longrun_threshold_seconds, LocalRunTracker, LONGRUN_HOURS_ENV};
pub use omp::{scan_omp, OMP_CLIENT, OMP_PREFIX, OMP_PROVIDER};
pub use opencode::{scan_opencode_db, OPENCODE_CLIENT, OPENCODE_PREFIX};
pub use procscan::{
    format_process_summary, host_doing, host_label, hostname, process_names, project_basenames,
    scan_agent_process_details, AgentProcessInfo,
};
