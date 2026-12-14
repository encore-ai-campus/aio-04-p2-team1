//! uninspected 탐지 — 규칙 수준 "검사 불가 범위" (static.py `_detect_uninspected` 포트).

use serde_json::Value;

use crate::classify::{is_dep_manifest, is_script};
use crate::patterns::{DYNAMIC_FETCH, NON_REGISTRY_DEP};
use crate::{ScanOutcome, ScannedText, UninspectedItem};

pub fn detect_uninspected(outcome: &mut ScanOutcome, scanned: &ScannedText) {
    let path = scanned.path.as_str();
    let text = scanned.text.as_str();
    // 동적 다운로드 — 실행 시점에 원격 콘텐츠를 가져오므로 정적 검사가 커버 못 한다.
    if is_script(path, text) && DYNAMIC_FETCH.find(text).ok().flatten().is_some() {
        outcome.uninspected.push(UninspectedItem::new(
            "dynamic_download",
            path,
            "runtime remote fetch — downloaded content is not statically inspected",
        ));
    }
    // 공급망 — 비레지스트리(git/URL) 의존성은 내용 미수집.
    if is_dep_manifest(path) && NON_REGISTRY_DEP.find(text).ok().flatten().is_some() {
        outcome.uninspected.push(UninspectedItem::new(
            "remote_dependency",
            path,
            "non-registry dependency content is not fetched/inspected",
        ));
    }
    // 원격 MCP — manifest류 JSON의 원격 서버 정의는 내부 코드를 검사할 수 없다.
    if has_remote_mcp(text) {
        outcome.uninspected.push(UninspectedItem::new(
            "remote_mcp_internal",
            path,
            "remote MCP server internals cannot be inspected",
        ));
    }
}

const MCP_CONTAINER_KEYS: &[&str] = &["mcpservers", "mcp_servers", "servers", "mcp", "plugins"];
const MCP_REMOTE_KEYS: &[&str] = &["url", "endpoint", "server_url", "remote_url", "host"];

fn walk_json(node: &Value, in_mcp: bool) -> bool {
    match node {
        Value::Object(map) => {
            for (key, value) in map {
                let k = key.to_lowercase();
                let child_in_mcp = in_mcp || MCP_CONTAINER_KEYS.contains(&k.as_str());
                if child_in_mcp && MCP_REMOTE_KEYS.contains(&k.as_str()) {
                    if let Value::String(s) = value {
                        if s.starts_with("http://")
                            || s.starts_with("https://")
                            || s.starts_with("ws://")
                            || s.starts_with("wss://")
                        {
                            return true;
                        }
                    }
                }
                if walk_json(value, child_in_mcp) {
                    return true;
                }
            }
            false
        }
        Value::Array(items) => items.iter().any(|item| walk_json(item, in_mcp)),
        _ => false,
    }
}

/// 문자열 인지 중첩 깊이 — Python json.loads는 인터프리터 재귀 한도(≈1000)를 넘는
/// 입력에서 RecursionError로 파싱에 실패한다. 동일하게 그 초과 입력은 미파싱(false) 처리한다.
/// 문자열/이스케이프 안의 괄호는 깊이에 세지 않는다.
fn json_nesting_depth(text: &str) -> usize {
    let mut depth = 0usize;
    let mut max_depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for b in text.bytes() {
        if in_string {
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_string = false;
            }
            continue;
        }
        match b {
            b'"' => in_string = true,
            b'{' | b'[' => {
                depth += 1;
                max_depth = max_depth.max(depth);
            }
            b'}' | b']' => depth = depth.saturating_sub(1),
            _ => {}
        }
    }
    max_depth
}

/// JSON 문서 안의 원격 MCP/서버 정의 탐지 — heuristic.
///
/// Python json.loads와 serde_json의 차이: NaN/Infinity 같은 비표준 리터럴은
/// Python만 받는다 — 정상 JSON manifest 범위에서는 동일하게 동작한다.
fn has_remote_mcp(text: &str) -> bool {
    let stripped = text.trim_start();
    if !stripped.starts_with('{') && !stripped.starts_with('[') {
        return false;
    }
    // Python과 같은 사유로 실패하는 영역을 맞춘다 — 1000중첩 초과는 양쪽 다 미파싱.
    if json_nesting_depth(text) > 1000 {
        return false;
    }
    // serde_json::from_str은 재귀 한도 128을 해제할 수 없다 — 수동 Deserializer로
    // 해제한다(feature unbounded_depth). 깊이는 위 사전 검사(1000)로 제한돼 스택은 안전하다.
    let mut de = serde_json::Deserializer::from_str(text);
    de.disable_recursion_limit();
    let Ok(doc) = serde::de::Deserialize::deserialize(&mut de) else {
        return false;
    };
    walk_json(&doc, false)
}
