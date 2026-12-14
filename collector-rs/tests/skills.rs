//! `skills` 계약 테스트 — tempdir 픽스처 + 로컬 TCP 목 서버만 사용한다.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread::JoinHandle;

use agentcenter_collector::config::Config;
use agentcenter_collector::http::PostOutcome;
use agentcenter_collector::skills::{
    apply_action, claim_action, poll_actions, post_result, sync, Inventory, OpOutcome, SkillAction,
    SkillActionKind,
};
use serde_json::{json, Value};

struct Captured {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body: String,
}

fn config_for(base_url: &str) -> Config {
    Config {
        server_url: base_url.to_string(),
        token: "test-token".to_string(),
        batch_size: 200,
        spool_dir: PathBuf::from("/tmp/agentcenter-test-spool"),
        poll_secs: 15,
    }
}

/// 순서대로 고정 응답을 돌려주는 목 서버. 연결은 매 요청마다 닫는다.
fn serve_sequence(
    responses: Vec<(u16, String)>,
) -> (String, mpsc::Receiver<Captured>, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind mock server");
    let addr = listener.local_addr().expect("mock addr");
    let (tx, rx) = mpsc::channel();

    let handle = std::thread::spawn(move || {
        for (status, body) in responses {
            let (stream, _) = listener.accept().expect("accept request");
            let mut reader = BufReader::new(stream.try_clone().expect("clone stream"));

            let mut request_line = String::new();
            reader.read_line(&mut request_line).expect("request line");
            let mut parts = request_line.split_whitespace();
            let method = parts.next().unwrap_or_default().to_string();
            let path = parts.next().unwrap_or_default().to_string();

            let mut headers = HashMap::new();
            loop {
                let mut line = String::new();
                reader.read_line(&mut line).expect("header line");
                let line = line.trim_end_matches(['\r', '\n']);
                if line.is_empty() {
                    break;
                }
                if let Some((key, value)) = line.split_once(':') {
                    headers.insert(key.trim().to_ascii_lowercase(), value.trim().to_string());
                }
            }

            let len: usize = headers
                .get("content-length")
                .and_then(|v| v.parse().ok())
                .unwrap_or(0);
            let mut buf = vec![0u8; len];
            reader.read_exact(&mut buf).expect("request body");
            tx.send(Captured {
                method,
                path,
                headers,
                body: String::from_utf8(buf).expect("utf-8 body"),
            })
            .expect("capture request");

            let reason = match status {
                200 => "OK",
                409 => "Conflict",
                429 => "Too Many Requests",
                500 => "Internal Server Error",
                _ => "Status",
            };
            let response = format!(
                "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let mut stream = stream;
            stream
                .write_all(response.as_bytes())
                .expect("write response");
            stream.flush().expect("flush response");
        }
    });

    (format!("http://{addr}"), rx, handle)
}

fn write_skill(root: &Path, name: &str, skill_md: &str, extra: Option<(&str, &str)>) {
    let dir = root.join(name);
    std::fs::create_dir_all(&dir).expect("create skill dir");
    std::fs::write(dir.join("SKILL.md"), skill_md).expect("write SKILL.md");
    if let Some((file, content)) = extra {
        std::fs::write(dir.join(file), content).expect("write extra file");
    }
}

struct EnvGuard(&'static str);

impl Drop for EnvGuard {
    fn drop(&mut self) {
        std::env::remove_var(self.0);
    }
}

#[test]
fn scan_inventory_is_deterministic_and_parses_frontmatter() {
    let temp = tempfile::tempdir().expect("tempdir");
    let root = temp.path().join("skills");
    write_skill(
        &root,
        "beta",
        "---\nname: beta\ndescription: Second skill\n---\nbeta body\n",
        None,
    );
    write_skill(
        &root,
        "alpha",
        "---\nname: alpha\nversion: 1.2.3\ndescription: \"First skill\"\n---\nalpha body\n",
        Some(("helper.txt", "hello")),
    );

    let first = Inventory::scan(std::slice::from_ref(&root)).expect("scan");
    assert_eq!(first.entries.len(), 2);
    let names: Vec<&str> = first.entries.iter().map(|e| e.name.as_str()).collect();
    assert_eq!(names, ["alpha", "beta"]);

    let alpha = &first.entries[0];
    assert_eq!(alpha.path, "alpha");
    assert_eq!(alpha.version.as_deref(), Some("1.2.3"));
    assert_eq!(alpha.description.as_deref(), Some("First skill"));
    assert_eq!(alpha.content_hash.len(), 64);
    assert_eq!(alpha.source, root.to_string_lossy());

    let beta = &first.entries[1];
    assert_eq!(beta.version, None);
    assert_eq!(beta.description.as_deref(), Some("Second skill"));

    let second = Inventory::scan(&[root]).expect("rescan");
    let hashes_first: Vec<&str> = first
        .entries
        .iter()
        .map(|e| e.content_hash.as_str())
        .collect();
    let hashes_second: Vec<&str> = second
        .entries
        .iter()
        .map(|e| e.content_hash.as_str())
        .collect();
    assert_eq!(hashes_first, hashes_second);
}

#[test]
fn scan_empty_or_missing_roots_yields_empty_inventory() {
    let temp = tempfile::tempdir().expect("tempdir");
    let empty = temp.path().join("empty");
    std::fs::create_dir(&empty).expect("create empty");
    let missing = temp.path().join("does-not-exist");

    let inv = Inventory::scan(&[empty, missing]).expect("scan");
    assert!(inv.entries.is_empty());
    let payload = inv.to_json();
    assert_eq!(payload["entries"], json!([]));
    assert!(payload["scanned_at"]
        .as_str()
        .is_some_and(|s| !s.is_empty()));
}

#[test]
fn delete_rejects_path_escape_before_touching_files() {
    let temp = tempfile::tempdir().expect("tempdir");
    let root = temp.path().join("skills");
    std::fs::create_dir_all(&root).expect("create root");
    let outside = temp.path().join("outside");
    std::fs::create_dir(&outside).expect("create outside");
    std::fs::write(outside.join("marker.txt"), "keep").expect("marker");

    let cfg = config_for("http://127.0.0.1:9");
    let action = SkillAction {
        action_id: "a1".to_string(),
        kind: SkillActionKind::Delete,
        skill: "../outside".to_string(),
        source_ref: None,
    };
    match apply_action(&cfg, &action, std::slice::from_ref(&root)) {
        OpOutcome::Failed { error } => assert!(error.contains("invalid skill name"), "{error}"),
        other => panic!("expected Failed, got {other:?}"),
    }

    let absolute = SkillAction {
        skill: "/tmp".to_string(),
        ..action
    };
    assert!(matches!(
        apply_action(&cfg, &absolute, &[root]),
        OpOutcome::Failed { .. }
    ));
    assert!(outside.join("marker.txt").exists());
}

#[test]
fn mutations_disabled_refuses_local_changes() {
    let _guard = EnvGuard("AGENTCENTER_ALLOW_SKILL_MUTATIONS");
    std::env::set_var("AGENTCENTER_ALLOW_SKILL_MUTATIONS", "false");

    let temp = tempfile::tempdir().expect("tempdir");
    let root = temp.path().join("skills");
    write_skill(&root, "keepme", "---\nname: keepme\n---\n", None);

    let cfg = config_for("http://127.0.0.1:9");
    let action = SkillAction {
        action_id: "a2".to_string(),
        kind: SkillActionKind::Delete,
        skill: "keepme".to_string(),
        source_ref: None,
    };
    match apply_action(&cfg, &action, std::slice::from_ref(&root)) {
        OpOutcome::Failed { error } => assert_eq!(error, "mutations disabled"),
        other => panic!("expected Failed, got {other:?}"),
    }
    assert!(root.join("keepme").join("SKILL.md").exists());
}

#[test]
fn sync_posts_inventory_with_auth_and_version_headers() {
    let temp = tempfile::tempdir().expect("tempdir");
    let root = temp.path().join("skills");
    write_skill(&root, "alpha", "---\nversion: 2.0.0\n---\n", None);
    write_skill(&root, "beta", "---\n---\n", None);
    let inv = Inventory::scan(&[root]).expect("scan");

    let (base, rx, handle) = serve_sequence(vec![(200, r#"{"skills":2}"#.to_string())]);
    let cfg = config_for(&base);

    let outcome = sync(&cfg, &inv);
    assert_eq!(
        outcome,
        PostOutcome::Accepted {
            accepted: 1,
            rejected: 0
        }
    );

    let captured = rx.recv().expect("captured sync");
    handle.join().expect("mock server");

    assert_eq!(captured.method, "POST");
    assert_eq!(captured.path, "/api/v1/connectors/self/skills/sync");
    assert_eq!(
        captured.headers.get("authorization").map(String::as_str),
        Some("Bearer test-token")
    );
    assert_eq!(
        captured
            .headers
            .get("x-collector-version")
            .map(String::as_str),
        Some(agentcenter_collector::VERSION)
    );
    assert!(captured
        .headers
        .get("content-type")
        .is_some_and(|v| v.starts_with("application/json")));

    let body: Value = serde_json::from_str(&captured.body).expect("json body");
    let entries = body["entries"].as_array().expect("entries array");
    assert_eq!(entries.len(), 2);
    assert_eq!(entries[0]["name"], "alpha");
    assert_eq!(entries[0]["version"], "2.0.0");
    assert!(entries[0]["content_hash"].as_str().is_some());
}

#[test]
fn poll_claim_and_result_flow_uses_connector_paths() {
    let (base, rx, handle) = serve_sequence(vec![
        (
            200,
            r#"{"items":[{"id":"a1","action":"delete","skill":"old","repo_full_name":"owner/old"}]}"#
                .to_string(),
        ),
        (200, r#"{"claim_token":"tok"}"#.to_string()),
        (200, "{}".to_string()),
    ]);
    let cfg = config_for(&base);

    let actions = poll_actions(&cfg).expect("poll");
    assert_eq!(actions.len(), 1);
    assert_eq!(actions[0].action_id, "a1");
    assert_eq!(actions[0].kind, SkillActionKind::Delete);
    assert_eq!(actions[0].skill, "old");
    assert_eq!(actions[0].source_ref.as_deref(), Some("owner/old"));

    assert!(claim_action(&cfg, "a1").expect("claim"));
    let outcome = post_result(
        &cfg,
        "/api/v1/connectors/self/skill-actions",
        "a1",
        &OpOutcome::Failed {
            error: "boom".to_string(),
        },
    );
    assert_eq!(
        outcome,
        PostOutcome::Accepted {
            accepted: 1,
            rejected: 0
        }
    );

    let poll = rx.recv().expect("poll request");
    let claim = rx.recv().expect("claim request");
    let result = rx.recv().expect("result request");
    handle.join().expect("mock server");

    assert_eq!(poll.method, "GET");
    assert_eq!(poll.path, "/api/v1/connectors/self/skill-actions");

    assert_eq!(claim.method, "POST");
    assert_eq!(claim.path, "/api/v1/connectors/self/skill-actions/a1/claim");

    assert_eq!(result.method, "POST");
    assert_eq!(
        result.path,
        "/api/v1/connectors/self/skill-actions/a1/result"
    );
    let body: Value = serde_json::from_str(&result.body).expect("json body");
    assert_eq!(body["status"], "failed");
    assert_eq!(body["error"], "boom");
}
