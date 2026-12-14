//! 수집기 설정 — 인자/환경변수에서 서버 URL·credential·배치·주기를 읽는다.
//!
//! 우선순위: **명시 인자 > 환경변수 > 기본값**. 토큰은 절대 로그·출력에
//! 원문으로 나가지 않는다(`Debug`/`redacted()` 모두 `***`).
//!
//! | 필드 | 인자 | 환경변수 | 기본값 |
//! |---|---|---|---|
//! | `server_url` | `--server` | `AGENTCENTER_BASE_URL` | (필수) |
//! | `token` | `--token` | `AGENTCENTER_CONNECTOR_TOKEN` | (필수) |
//! | `batch_size` | — | `AGENTCENTER_BATCH_SIZE` | 200 (서버 상한 200으로 클램프) |
//! | `poll_secs` | — | `AGENTCENTER_POLL_SECONDS` | 15 (10~3600 클램프) |
//! | `spool_dir` | — | — | `<data_dir>/spool` |

use std::any::type_name;
use std::collections::BTreeMap;
use std::fmt;
use std::path::PathBuf;
use std::str::FromStr;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use serde_json::Value;

/// 서버 base URL 환경변수.
pub const ENV_BASE_URL: &str = "AGENTCENTER_BASE_URL";
/// 커넥터 credential 환경변수.
pub const ENV_TOKEN: &str = "AGENTCENTER_CONNECTOR_TOKEN";
/// 배치당 이벤트 수 환경변수.
pub const ENV_BATCH_SIZE: &str = "AGENTCENTER_BATCH_SIZE";
/// 수집 주기(초) 환경변수.
pub const ENV_POLL_SECONDS: &str = "AGENTCENTER_POLL_SECONDS";

/// 배치 크기 기본값.
pub const DEFAULT_BATCH_SIZE: usize = 200;
/// 서버 `/api/v1/events/batch`의 단일 요청 상한. 넘기면 422(비재시도)이므로 클램프한다.
pub const MAX_BATCH_SIZE: usize = 200;
/// 수집 주기 기본값(초).
pub const DEFAULT_POLL_SECS: u64 = 15;
/// 수집 주기 하한(초).
pub const MIN_POLL_SECS: u64 = 10;
/// 수집 주기 상한(초).
pub const MAX_POLL_SECS: u64 = 3600;
/// 데이터 디렉터리 아래 스풀 하위 디렉터리명.
pub const SPOOL_DIR_NAME: &str = "spool";

/// 서버 config 채널 경로 — 조직 설정을 내려받는다.
pub const REMOTE_CONFIG_PATH: &str = "/api/v1/connectors/self/config";
/// 서버가 내려주는 주기 기본값(초) — 계약 `DEFAULT_POLL_SECONDS`.
pub const DEFAULT_REMOTE_POLL_SECONDS: u64 = 30;
/// 서버가 내려주는 하트비트 주기 기본값(초) — 계약 `DEFAULT_HEARTBEAT_SECONDS`.
pub const DEFAULT_HEARTBEAT_SECONDS: u64 = 60;
/// 서버 config 요청 타임아웃.
const REMOTE_CONFIG_TIMEOUT: Duration = Duration::from_secs(10);
/// 응답 본문 상한(1MiB). 조직 config 문서는 수 KB를 넘지 않는다.
const MAX_REMOTE_CONFIG_BYTES: u64 = 1024 * 1024;

/// 원격 config가 관리하는 소스 이름 — 서버 계약 `KNOWN_SOURCES`.
pub const KNOWN_SOURCES: [&str; 5] = ["claude", "codex", "gemini", "devin", "local_agent"];

/// `GET /api/v1/connectors/self/config`로 받은 조직 설정.
///
/// 서버 응답 전체를 `raw`로 보존하고, 데몬이 쓰는 값만 정규화해 노출한다.
/// 깨진 필드는 기본값으로 대체한다(필드 단위 fail-safe).
#[derive(Debug, Clone, PartialEq)]
pub struct RemoteConfig {
    /// `config.sources` 정규화본 — 알려진 소스만, 비bool은 `true`.
    pub sources: Value,
    /// 정규화된 주기(초) — `poll_secs`/`heartbeat_secs`.
    pub intervals: BTreeMap<String, u64>,
    /// 서버 응답 원문(토큰 없음).
    pub raw: Value,
}

impl RemoteConfig {
    /// `intervals`에서 주기를 읽는다. 없으면 기본값.
    pub fn interval(&self, key: &str, default: u64) -> u64 {
        self.intervals.get(key).copied().unwrap_or(default)
    }

    /// 소스가 활성인지 — 알 수 없는 소스는 기본 활성.
    pub fn source_enabled(&self, name: &str) -> bool {
        self.sources
            .get(name)
            .and_then(Value::as_bool)
            .unwrap_or(true)
    }
}

/// 유효 설정.
#[derive(Clone)]
pub struct Config {
    /// 서버 base URL (`http://` 또는 `https://`).
    pub server_url: String,
    /// 커넥터 credential. 출력 시 항상 마스킹한다.
    pub token: String,
    /// 배치당 이벤트 수.
    pub batch_size: usize,
    /// 미전송 배치 스풀 디렉터리.
    pub spool_dir: PathBuf,
    /// 수집 주기(초).
    pub poll_secs: u64,
}

impl Config {
    /// 명시 인자 > 환경변수 순으로 병합하고 검증한다.
    ///
    /// `data_dir`가 없으면 플랫폼 표준 경로를 쓴다. 필수값(`server_url`,
    /// `token`)이 없으면 오류를 돌려준다 — 빈 값으로 기동하지 않는다.
    pub fn from_env_and_args(
        server: Option<String>,
        token: Option<String>,
        data_dir: Option<PathBuf>,
    ) -> Result<Self> {
        let server_url = resolve_arg_or_env(server, ENV_BASE_URL, "--server")?
            .ok_or_else(|| anyhow!("서버 URL이 필요합니다: --server 또는 {ENV_BASE_URL}"))?;
        validate_server_url(&server_url)?;

        let token = resolve_arg_or_env(token, ENV_TOKEN, "--token")?
            .ok_or_else(|| anyhow!("토큰이 필요합니다: --token 또는 {ENV_TOKEN}"))?;
        validate_token(&token)?;

        let data_dir = match data_dir {
            Some(path) => path,
            None => crate::platform::default_data_dir()?,
        };

        let batch_size = env_number::<usize>(ENV_BATCH_SIZE)?.unwrap_or(DEFAULT_BATCH_SIZE);
        if batch_size == 0 {
            bail!("{ENV_BATCH_SIZE}는 1 이상이어야 합니다");
        }
        let batch_size = batch_size.min(MAX_BATCH_SIZE);

        let poll_secs = env_number::<u64>(ENV_POLL_SECONDS)?.unwrap_or(DEFAULT_POLL_SECS);
        let poll_secs = poll_secs.clamp(MIN_POLL_SECS, MAX_POLL_SECS);

        Ok(Self {
            server_url,
            token,
            batch_size,
            spool_dir: data_dir.join(SPOOL_DIR_NAME),
            poll_secs,
        })
    }

    /// 토큰을 `***`로 가린 설정 요약(`key=value` 줄). `--print-config`가 쓴다.
    pub fn redacted(&self) -> String {
        format!(
            "server_url={}\ntoken=***\nbatch_size={}\nspool_dir={}\npoll_secs={}\n",
            self.server_url,
            self.batch_size,
            self.spool_dir.display(),
            self.poll_secs
        )
    }

    /// `GET /api/v1/connectors/self/config` — 조직 설정 1회 조회.
    ///
    /// 네트워크 오류·비200·비JSON은 오류로 돌려준다(호출부가 마지막 정상본을
    /// 유지한다). 토큰은 `Authorization` 헤더로만 나가고 로그에 남기지 않는다.
    pub fn fetch_remote(&self) -> Result<RemoteConfig> {
        let url = format!(
            "{}{REMOTE_CONFIG_PATH}",
            self.server_url.trim_end_matches('/')
        );
        let agent = ureq::AgentBuilder::new()
            .timeout(REMOTE_CONFIG_TIMEOUT)
            .redirects(0)
            .build();
        let response = agent
            .get(&url)
            .set("Authorization", &format!("Bearer {}", self.token))
            .set("X-Collector-Version", crate::VERSION)
            .set("Accept", "application/json")
            .call();

        let response = match response {
            Ok(response) => response,
            Err(ureq::Error::Status(status, _)) => {
                bail!("config 조회 실패: HTTP {status}");
            }
            Err(ureq::Error::Transport(err)) => {
                return Err(anyhow!("config 조회 실패: {err}"));
            }
        };
        if response.status() != 200 {
            bail!("config 조회 실패: HTTP {}", response.status());
        }

        let raw = read_limited(response, MAX_REMOTE_CONFIG_BYTES)?;
        let document: Value =
            serde_json::from_slice(&raw).context("config 응답이 JSON이 아닙니다")?;
        parse_remote_config(document)
    }
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("server_url", &self.server_url)
            .field("token", &"***")
            .field("batch_size", &self.batch_size)
            .field("spool_dir", &self.spool_dir)
            .field("poll_secs", &self.poll_secs)
            .finish()
    }
}

/// 명시 인자가 있으면 그 값(공백 제거 후 비어 있으면 오류), 없으면 환경변수.
///
/// 인자를 명시했는데 비어 있으면 env로 조용히 되돌아가지 않는다 — 사용자가
/// 의도한 값과 다른 설정으로 기동하는 사고를 막는다.
fn resolve_arg_or_env(
    arg: Option<String>,
    env_key: &str,
    arg_name: &str,
) -> Result<Option<String>> {
    if let Some(value) = arg {
        let value = value.trim();
        if value.is_empty() {
            bail!("{arg_name} 값이 비어 있습니다");
        }
        return Ok(Some(value.to_string()));
    }
    Ok(std::env::var(env_key)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty()))
}

/// 환경변수를 숫자로 파싱한다. 미설정/공백은 `None`, 형식 오류는 오류.
fn env_number<T>(key: &str) -> Result<Option<T>>
where
    T: FromStr,
    T::Err: fmt::Display,
{
    match std::env::var(key) {
        Ok(raw) => {
            let raw = raw.trim();
            if raw.is_empty() {
                return Ok(None);
            }
            raw.parse::<T>().map(Some).map_err(|err| {
                anyhow!(
                    "{key} 값이 올바르지 않습니다({raw}, {}): {err}",
                    type_name::<T>()
                )
            })
        }
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(err) => Err(anyhow!("{key} 값을 읽을 수 없습니다: {err}")),
    }
}

/// 서버 config 응답을 정규화한다.
///
/// `config`가 객체가 아니면 응답 전체가 깨진 것으로 보고 오류를 돌려준다
/// (호출부가 마지막 정상본을 유지한다). 필드 단위로는 깨진 값만 기본값으로
/// 대체한다 — 서버 측 `collector_config.normalize_config`와 같은 규칙.
fn parse_remote_config(document: Value) -> Result<RemoteConfig> {
    let object = document
        .as_object()
        .ok_or_else(|| anyhow!("config 응답이 객체가 아닙니다"))?;
    let config = object
        .get("config")
        .and_then(Value::as_object)
        .ok_or_else(|| anyhow!("config 응답에 config 객체가 없습니다"))?;

    let mut sources = serde_json::Map::new();
    let raw_sources = config.get("sources").and_then(Value::as_object);
    for name in KNOWN_SOURCES {
        let enabled = raw_sources
            .and_then(|map| map.get(name))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        sources.insert(name.to_string(), Value::Bool(enabled));
    }

    let mut intervals = BTreeMap::new();
    intervals.insert(
        "poll_secs".to_string(),
        clamp_seconds(config.get("poll_seconds"), DEFAULT_REMOTE_POLL_SECONDS),
    );
    intervals.insert(
        "heartbeat_secs".to_string(),
        clamp_seconds(config.get("heartbeat_seconds"), DEFAULT_HEARTBEAT_SECONDS),
    );

    Ok(RemoteConfig {
        sources: Value::Object(sources),
        intervals,
        raw: document,
    })
}

/// 계약 범위(10~3600초)로 클램프한다. bool/비숫자는 기본값.
fn clamp_seconds(value: Option<&Value>, default: u64) -> u64 {
    let Some(number) = value.and_then(Value::as_f64) else {
        return default;
    };
    if !number.is_finite() || number < 0.0 {
        return default;
    }
    (number as u64).clamp(MIN_POLL_SECS, MAX_POLL_SECS)
}

/// 응답 본문을 상한까지 읽는다 — 서버가 무한히 흘려도 메모리가 차지 않는다.
fn read_limited(response: ureq::Response, max: u64) -> Result<Vec<u8>> {
    use std::io::Read;

    let mut body = Vec::new();
    response
        .into_reader()
        .take(max)
        .read_to_end(&mut body)
        .context("config 응답 본문 읽기 실패")?;
    Ok(body)
}

/// 서버 URL은 `https://` 필수다. `http://`는 루프백 호스트만 허용한다
/// (Bearer 장기 토큰이 평문으로 흐르는 것을 막는다). userinfo는 거부한다.
fn validate_server_url(url: &str) -> Result<()> {
    if url.chars().any(|c| c.is_control() || c == ' ') {
        bail!("서버 URL에 공백/제어문자가 있습니다");
    }
    let (secure, rest) = if let Some(rest) = url.strip_prefix("https://") {
        (true, rest)
    } else if let Some(rest) = url.strip_prefix("http://") {
        (false, rest)
    } else {
        bail!("서버 URL은 http:// 또는 https:// 로 시작해야 합니다: {url}");
    };

    // authority = 스킴 다음부터 path/query/fragment 전까지.
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() {
        bail!("서버 URL에 호스트가 없습니다: {url}");
    }
    if authority.contains('@') {
        bail!("서버 URL에 userinfo(user:pass@)는 허용되지 않습니다: {url}");
    }
    let host = host_of(authority);
    if host.is_empty() {
        bail!("서버 URL에 호스트가 없습니다: {url}");
    }
    if !secure && !is_loopback_host(&host) {
        bail!("비루프백 호스트는 https:// 필수입니다(평문 토큰 전송 금지): {url}");
    }
    Ok(())
}

/// authority에서 호스트만 뽑아 소문자로 돌려준다(`host:port`, `[::1]:port` 지원).
fn host_of(authority: &str) -> String {
    let host = if let Some(rest) = authority.strip_prefix('[') {
        rest.split(']').next().unwrap_or("")
    } else {
        authority.split(':').next().unwrap_or("")
    };
    host.to_ascii_lowercase()
}

/// 루프백 호스트인지 — `127.0.0.1`, `::1`, `localhost`, `*.localhost`.
fn is_loopback_host(host: &str) -> bool {
    host == "127.0.0.1" || host == "::1" || host == "localhost" || host.ends_with(".localhost")
}

/// 토큰은 `Authorization` 헤더 값으로 그대로 들어간다 — 헤더 주입(CRLF)을
/// 막기 위해 공백·제어문자·비ASCII를 거부한다(서버 발급 토큰은 URL-safe).
fn validate_token(token: &str) -> Result<()> {
    if token
        .chars()
        .any(|c| c.is_control() || c == ' ' || !c.is_ascii())
    {
        bail!("토큰에 사용할 수 없는 문자(공백/제어문자/비ASCII)가 있습니다");
    }
    Ok(())
}
