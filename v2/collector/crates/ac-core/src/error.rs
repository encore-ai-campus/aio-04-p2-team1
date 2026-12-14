use thiserror::Error;

/// 수집기 전역 오류. 소스/스킬 실패는 상위 루프에서 격리해 상태로 보고한다.
#[derive(Debug, Error)]
pub enum CollectorError {
    #[error("config: {0}")]
    Config(String),
    #[error("auth: {0}")]
    Auth(String),
    #[error("network: {0}")]
    Network(String),
    #[error("state: {0}")]
    State(String),
    #[error("source {source_name}: {message}")]
    Source {
        source_name: String,
        message: String,
    },
    #[error("skill op {op}: {message}")]
    SkillOp { op: String, message: String },
    #[error("platform: {0}")]
    Platform(String),
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
    #[error("json: {0}")]
    Json(#[from] serde_json::Error),
}

pub type Result<T> = std::result::Result<T, CollectorError>;
