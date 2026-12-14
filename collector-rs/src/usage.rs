//! 사용량 1차 집계 — 이벤트 단위 전송을 시간 버킷 합계로 축약한다.

use std::collections::{HashMap, HashSet};

/// (model, hour) 단위 합계.
pub struct UsageBucket {
    pub model: String,
    pub hour: String,
    pub tokens_in: u64,
    pub tokens_out: u64,
    pub calls: u64,
}

impl UsageBucket {
    /// 한 번의 호출을 누적한다.
    pub fn add(&mut self, tokens_in: u64, tokens_out: u64) {
        self.tokens_in += tokens_in;
        self.tokens_out += tokens_out;
        self.calls += 1;
    }
}

/// 이벤트를 받아 (model, hour) 버킷으로 합산한다.
pub struct UsageAgg {
    buckets: HashMap<(String, String), UsageBucket>,
    seen_events: HashSet<String>,
}

impl UsageAgg {
    pub fn new() -> Self {
        Self {
            buckets: HashMap::new(),
            seen_events: HashSet::new(),
        }
    }

    /// 이벤트 하나를 기록한다. 같은 `event_id`는 두 번 세지 않는다.
    pub fn record(
        &mut self,
        event_id: &str,
        model: &str,
        ts_rfc3339: &str,
        tokens_in: u64,
        tokens_out: u64,
    ) {
        if !self.seen_events.insert(event_id.to_string()) {
            return;
        }
        let hour = hour_of(ts_rfc3339);
        let bucket = self
            .buckets
            .entry((model.to_string(), hour.to_string()))
            .or_insert_with(|| UsageBucket {
                model: model.to_string(),
                hour: hour.to_string(),
                tokens_in: 0,
                tokens_out: 0,
                calls: 0,
            });
        bucket.add(tokens_in, tokens_out);
    }

    /// 버킷을 (hour, model) 오름차순으로 반환하고 내부 상태를 비운다.
    pub fn drain(&mut self) -> Vec<UsageBucket> {
        let mut out: Vec<UsageBucket> = self.buckets.drain().map(|(_, bucket)| bucket).collect();
        out.sort_by(|a, b| {
            (a.hour.as_str(), a.model.as_str()).cmp(&(b.hour.as_str(), b.model.as_str()))
        });
        self.seen_events.clear();
        out
    }
}

impl Default for UsageAgg {
    fn default() -> Self {
        Self::new()
    }
}

/// RFC3339 시각에서 시간 버킷(`YYYY-MM-DDTHH`)을 뽑는다. 형식이 짧으면 원문 유지.
fn hour_of(ts: &str) -> &str {
    if ts.len() >= 13 && ts.is_char_boundary(13) {
        &ts[..13]
    } else {
        ts
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hour_of_extracts_prefix() {
        assert_eq!(hour_of("2026-12-09T10:11:12Z"), "2026-12-09T10");
        assert_eq!(hour_of("short"), "short");
    }
}
