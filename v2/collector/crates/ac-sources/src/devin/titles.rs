//! `subagent_heads` → 가상 세션 제목 조회 (message_nodes + tool_call_state 조인).

use std::collections::HashMap;

use rusqlite::Connection;
use serde_json::Value;

use super::clip;
use super::sqlite::table_exists;

/// subagent_heads → session_id → {agent_id: title} (message_nodes spawn 결과 +
/// tool_call_state.rawInput.title 조인). 테이블이 없는 구버전 DB는 빈 맵.
pub(super) fn subagent_titles(
    conn: &Connection,
    session_ids: &[String],
) -> HashMap<String, HashMap<String, String>> {
    let mut out: HashMap<String, HashMap<String, String>> = HashMap::new();
    if session_ids.is_empty() || !table_exists(conn, "message_nodes") {
        return out;
    }
    let sids: Vec<String> = {
        let mut seen = std::collections::HashSet::new();
        session_ids
            .iter()
            .filter(|s| seen.insert((*s).clone()))
            .take(500)
            .cloned()
            .collect()
    };
    if sids.is_empty() {
        return out;
    }
    let ph = sids.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let sql = format!(
        "SELECT session_id, chat_message FROM message_nodes \
         WHERE session_id IN ({ph}) \
         AND chat_message LIKE '%subagent started with agent_id=%' LIMIT 2000"
    );
    let mut stmt = match conn.prepare(&sql) {
        Ok(s) => s,
        Err(_) => return out,
    };
    let params: Vec<&dyn rusqlite::ToSql> =
        sids.iter().map(|s| s as &dyn rusqlite::ToSql).collect();
    let rows = stmt.query_map(params.as_slice(), |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    });
    let Ok(rows) = rows else { return out };

    // 스캔마다 재컴파일하지 않도록 프로세스당 1회만 만든다.
    fn agent_re() -> &'static regex::Regex {
        static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
        RE.get_or_init(|| {
            regex::Regex::new(r"subagent started with agent_id=([0-9a-f]{8})").expect("valid regex")
        })
    }
    fn call_re() -> &'static regex::Regex {
        static RE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
        RE.get_or_init(|| {
            regex::Regex::new(r#""tool_call_id"\s*:\s*"(call_[^"]+)""#).expect("valid regex")
        })
    }
    let agent_re = agent_re();
    let call_re = call_re();
    let mut pending: Vec<(String, String, String)> = Vec::new(); // (sid, agent_id, call_id)
    for row in rows.flatten() {
        let (sid, msg) = row;
        let (Some(a), Some(c)) = (agent_re.captures(&msg), call_re.captures(&msg)) else {
            continue;
        };
        pending.push((
            sid,
            a.get(1).unwrap().as_str().to_string(),
            c.get(1).unwrap().as_str().to_string(),
        ));
    }
    if pending.is_empty() || !table_exists(conn, "tool_call_state") {
        return out;
    }
    let pair_sids: Vec<String> = {
        let mut seen = std::collections::HashSet::new();
        pending
            .iter()
            .map(|(s, _, _)| s.clone())
            .filter(|s| seen.insert(s.clone()))
            .collect()
    };
    let call_ids: Vec<String> = {
        let mut seen = std::collections::HashSet::new();
        pending
            .iter()
            .map(|(_, _, c)| c.clone())
            .filter(|c| seen.insert(c.clone()))
            .collect()
    };
    let ph_s = pair_sids.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let ph_c = call_ids.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let sql = format!(
        "SELECT session_id, tool_call_id, tool_call_json FROM tool_call_state \
         WHERE session_id IN ({ph_s}) AND tool_call_id IN ({ph_c}) LIMIT 2000"
    );
    let mut params: Vec<&dyn rusqlite::ToSql> = Vec::new();
    params.extend(pair_sids.iter().map(|s| s as &dyn rusqlite::ToSql));
    params.extend(call_ids.iter().map(|c| c as &dyn rusqlite::ToSql));
    let mut lookup: HashMap<(String, String), String> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(rows) = stmt.query_map(params.as_slice(), |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
            ))
        }) {
            for row in rows.flatten() {
                lookup.insert((row.0, row.1), row.2);
            }
        }
    }
    for (sid, agent_id, call_id) in pending {
        let mut title = String::new();
        if let Some(raw) = lookup.get(&(sid.clone(), call_id)) {
            if let Ok(tj) = serde_json::from_str::<Value>(raw) {
                if let Some(t) = tj
                    .get("rawInput")
                    .and_then(|r| r.get("title"))
                    .and_then(Value::as_str)
                {
                    title = t.to_string();
                }
            }
        }
        out.entry(sid)
            .or_default()
            .insert(agent_id, clip(&title, 60));
    }
    out
}
