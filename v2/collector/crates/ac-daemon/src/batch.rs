use super::*;

impl super::Daemon {
    pub(crate) async fn flush(
        &self,
        source: &str,
        diff: ac_sources::claude::ClaudeDiff,
        recovered: bool,
    ) -> anyhow::Result<()> {
        if diff.events.is_empty() && !recovered {
            return Ok(());
        }
        if !diff.events.is_empty() {
            let result = self.post_batch_chunked(&diff.events).await?;
            let rejected = rejections(&result, &diff.events);
            // Python 패리티: 항목 단위 거부는 로깅 후 상태 커밋 — 동일
            // event_id는 서버가 동일하게 판정하므로 재시도는 wedge만 만든다.
            for id in rejected.iter().take(3) {
                tracing::warn!(source, event_id = %id, "event rejected by server");
            }
            if !rejected.is_empty() {
                tracing::warn!(
                    source,
                    rejected = rejected.len(),
                    sent = diff.events.len(),
                    "batch had rejected/unresolved events"
                );
            }
            tracing::info!(
                source,
                sent = diff.events.len(),
                results = result.results.len(),
                "batch accepted"
            );
        }
        let mut state = diff.state;
        self.store.save(&mut state)?;
        Ok(())
    }

    /// events/batch 단일 요청 상한(서버 observability_batch_max_events=200)
    /// 대응 — Python `_ChunkedHTTP` 포팅. 청크 크기는 상한의 절반(100).
    /// 한 청크라도 실패하면 Err — 상태를 저장하지 않아 다음 틱에 동일
    /// 이벤트 id로 재전송되고, 이미 수용된 청크는 서버가 duplicate로 판정.
    pub(crate) async fn post_batch_chunked(
        &self,
        events: &[EventEnvelope],
    ) -> anyhow::Result<BatchResult> {
        const CHUNK: usize = 100;
        if events.len() <= CHUNK {
            return Ok(self.client.batch(events).await?);
        }
        let mut results = Vec::with_capacity(events.len());
        for chunk in events.chunks(CHUNK) {
            let part = self.client.batch(chunk).await?;
            results.extend(part.results);
        }
        Ok(BatchResult { results })
    }
}
