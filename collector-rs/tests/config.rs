//! 설정 병합·검증 테스트 — 인자 > 환경변수 우선순위, 필수값 누락 오류, 토큰 비노출.
//!
//! `from_env_and_args`는 프로세스 전역 환경변수를 읽으므로 이 바이너리의
//! 테스트는 `ENV_LOCK`으로 직렬화한다(테스트 스레드 병렬 실행 대비).

use std::path::PathBuf;
use std::sync::Mutex;

use agentcenter_collector::config::{
    Config, ENV_BASE_URL, ENV_BATCH_SIZE, ENV_POLL_SECONDS, ENV_TOKEN,
};

static ENV_LOCK: Mutex<()> = Mutex::new(());

fn lock_env() -> std::sync::MutexGuard<'static, ()> {
    ENV_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn clear_env() {
    for key in [ENV_BASE_URL, ENV_TOKEN, ENV_BATCH_SIZE, ENV_POLL_SECONDS] {
        std::env::remove_var(key);
    }
}

fn sample() -> Config {
    Config {
        server_url: "https://agentcenter.example.com".to_string(),
        token: "super-secret-token".to_string(),
        batch_size: 200,
        spool_dir: PathBuf::from("/data/spool"),
        poll_secs: 15,
    }
}

#[test]
fn args_override_env() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BASE_URL, "https://env.example.com");
    std::env::set_var(ENV_TOKEN, "env-token");

    let cfg = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect("explicit args should be used");

    assert_eq!(cfg.server_url, "https://arg.example.com");
    assert_eq!(cfg.token, "arg-token");
    clear_env();
}

#[test]
fn env_used_when_args_absent() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BASE_URL, "https://env.example.com");
    std::env::set_var(ENV_TOKEN, "env-token");

    let cfg =
        Config::from_env_and_args(None, None, Some(PathBuf::from("/data"))).expect("env fallback");

    assert_eq!(cfg.server_url, "https://env.example.com");
    assert_eq!(cfg.token, "env-token");
    clear_env();
}

#[test]
fn missing_server_is_an_error() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_TOKEN, "env-token");

    let err = Config::from_env_and_args(None, None, Some(PathBuf::from("/data")))
        .expect_err("missing server URL must fail");
    assert!(
        err.to_string().contains("--server"),
        "unexpected error: {err}"
    );
    clear_env();
}

#[test]
fn missing_token_is_an_error() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BASE_URL, "https://env.example.com");

    let err = Config::from_env_and_args(None, None, Some(PathBuf::from("/data")))
        .expect_err("missing token must fail");
    assert!(
        err.to_string().contains("--token"),
        "unexpected error: {err}"
    );
    clear_env();
}

#[test]
fn blank_args_are_rejected_instead_of_falling_back() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BASE_URL, "https://env.example.com");
    std::env::set_var(ENV_TOKEN, "env-token");

    let err = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("   ".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("blank token arg must not silently fall back to env");
    assert!(
        err.to_string().contains("--token"),
        "unexpected error: {err}"
    );
    clear_env();
}

#[test]
fn rejects_non_http_scheme() {
    let _guard = lock_env();
    clear_env();

    let err = Config::from_env_and_args(
        Some("ftp://example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("non-http scheme must fail");
    assert!(err.to_string().contains("http"), "unexpected error: {err}");
}

#[test]
fn rejects_token_with_control_chars() {
    let _guard = lock_env();
    clear_env();

    let err = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("bad\r\nX-Injected: 1".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("CRLF in token must fail");
    assert!(err.to_string().contains("토큰"), "unexpected error: {err}");
}

#[test]
fn spool_dir_lives_under_data_dir() {
    let _guard = lock_env();
    clear_env();

    let cfg = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/var/lib/agentcenter")),
    )
    .unwrap();

    assert_eq!(cfg.spool_dir, PathBuf::from("/var/lib/agentcenter/spool"));
}

#[test]
fn defaults_for_batch_size_and_poll() {
    let _guard = lock_env();
    clear_env();

    let cfg = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .unwrap();

    assert_eq!(cfg.batch_size, 200);
    assert_eq!(cfg.poll_secs, 15);
}

#[test]
fn env_parses_and_clamps_numeric_settings() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BATCH_SIZE, "1000"); // 서버 상한 200으로 클램프
    std::env::set_var(ENV_POLL_SECONDS, "1"); // 범위 하한 10으로 클램프

    let cfg = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .unwrap();

    assert_eq!(cfg.batch_size, 200);
    assert_eq!(cfg.poll_secs, 10);
    clear_env();
}

#[test]
fn invalid_numeric_env_is_an_error() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BATCH_SIZE, "many");

    let err = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("non-numeric batch size must fail");
    assert!(
        err.to_string().contains(ENV_BATCH_SIZE),
        "unexpected error: {err}"
    );
    clear_env();
}

#[test]
fn zero_batch_size_is_an_error() {
    let _guard = lock_env();
    clear_env();
    std::env::set_var(ENV_BATCH_SIZE, "0");

    let err = Config::from_env_and_args(
        Some("https://arg.example.com".to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("zero batch size must fail");
    assert!(
        err.to_string().contains(ENV_BATCH_SIZE),
        "unexpected error: {err}"
    );
    clear_env();
}

#[test]
fn token_is_never_printed() {
    let cfg = sample();
    let debug = format!("{cfg:?}");
    assert!(
        !debug.contains("super-secret-token"),
        "Debug leaked token: {debug}"
    );
    assert!(debug.contains("***"), "Debug should show a mask: {debug}");

    let redacted = cfg.redacted();
    assert!(
        !redacted.contains("super-secret-token"),
        "redacted leaked token: {redacted}"
    );
    assert!(
        redacted.contains("token=***"),
        "redacted should mask token: {redacted}"
    );
    assert!(redacted.contains("server_url=https://agentcenter.example.com"));
    assert!(redacted.contains("spool_dir=/data/spool"));
}

fn url_error(url: &str) -> String {
    Config::from_env_and_args(
        Some(url.to_string()),
        Some("arg-token".to_string()),
        Some(PathBuf::from("/data")),
    )
    .expect_err("URL must be rejected")
    .to_string()
}

#[test]
fn accepts_https_for_any_host() {
    let _guard = lock_env();
    clear_env();

    for url in [
        "https://example.com",
        "https://example.com:8443/api",
        "https://userless.example.com/",
    ] {
        let cfg = Config::from_env_and_args(
            Some(url.to_string()),
            Some("arg-token".to_string()),
            Some(PathBuf::from("/data")),
        )
        .unwrap_or_else(|err| panic!("{url} should be accepted: {err}"));
        assert_eq!(cfg.server_url, url);
    }
}

#[test]
fn accepts_http_only_for_loopback() {
    let _guard = lock_env();
    clear_env();

    for url in [
        "http://127.0.0.1:8000",
        "http://localhost",
        "http://localhost:8000/base",
        "http://[::1]:8000",
        "http://collector.localhost",
    ] {
        Config::from_env_and_args(
            Some(url.to_string()),
            Some("arg-token".to_string()),
            Some(PathBuf::from("/data")),
        )
        .unwrap_or_else(|err| panic!("{url} should be accepted: {err}"));
    }
}

#[test]
fn rejects_plain_http_for_non_loopback() {
    let _guard = lock_env();
    clear_env();

    for url in [
        "http://evil.example",
        "http://192.168.0.10:8000",
        "http://127.0.0.1.evil.example",
    ] {
        let err = url_error(url);
        assert!(
            err.contains("https://"),
            "{url}: error should demand https, got {err}"
        );
    }
}

#[test]
fn rejects_userinfo_in_server_url() {
    let _guard = lock_env();
    clear_env();

    for url in [
        "https://user:pass@example.com",
        "http://user@127.0.0.1:8000",
    ] {
        let err = url_error(url);
        assert!(
            err.contains("userinfo"),
            "{url}: userinfo must be rejected, got {err}"
        );
    }
}
