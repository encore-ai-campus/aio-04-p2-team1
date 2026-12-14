//! AgentCenter 로컬 수집기 (Rust) — Windows/macOS 공통 코어.
//!
//! 버전은 Cargo.toml이 단일 진실이다. `VERSION`은 바이너리 `--version`과
//! 하트비트/배치 헤더 `X-Collector-Version`에 그대로 쓰인다.
//! `PROTOCOL`은 서버 `/api/v1/events/batch` 계약 버전 — 올릴 때 서버와 함께 올린다.

pub mod config;
pub mod daemon;
pub mod events;
pub mod heartbeat;
pub mod http;
pub mod mask;
pub mod platform;
pub mod skills;
pub mod sources;
pub mod spool;
pub mod state;
pub mod usage;

/// 수집기 버전 (Cargo.toml).
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// 수집기 ↔ 서버 이벤트 프로토콜 버전.
pub const PROTOCOL: u32 = 1;
