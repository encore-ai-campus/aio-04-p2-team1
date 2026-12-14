//! `UsageAgg` 수용 테스트 — (model, hour) 합산, 중복 이벤트 무시, drain 정렬·비움.

use agentcenter_collector::usage::UsageAgg;

#[test]
fn sums_tokens_and_calls_per_model_hour() {
    let mut agg = UsageAgg::new();
    agg.record("e1", "model-a", "2026-12-09T10:00:00Z", 10, 5);
    agg.record("e2", "model-a", "2026-12-09T10:59:59+09:00", 20, 7);

    let buckets = agg.drain();

    assert_eq!(buckets.len(), 1);
    assert_eq!(buckets[0].model, "model-a");
    assert_eq!(buckets[0].hour, "2026-12-09T10");
    assert_eq!(buckets[0].tokens_in, 30);
    assert_eq!(buckets[0].tokens_out, 12);
    assert_eq!(buckets[0].calls, 2);
}

#[test]
fn ignores_duplicate_event_ids() {
    let mut agg = UsageAgg::new();
    agg.record("dup", "model-a", "2026-12-09T10:00:00Z", 10, 5);
    agg.record("dup", "model-a", "2026-12-09T10:00:00Z", 99, 99);

    let buckets = agg.drain();

    assert_eq!(buckets.len(), 1);
    assert_eq!(buckets[0].tokens_in, 10);
    assert_eq!(buckets[0].tokens_out, 5);
    assert_eq!(buckets[0].calls, 1);
}

#[test]
fn drains_sorted_by_hour_then_model_and_clears() {
    let mut agg = UsageAgg::new();
    agg.record("e1", "model-b", "2026-12-09T11:30:00Z", 1, 1);
    agg.record("e2", "model-a", "2026-12-09T12:00:00Z", 2, 2);
    agg.record("e3", "model-a", "2026-12-09T11:00:00Z", 3, 3);

    let buckets = agg.drain();
    let order: Vec<(&str, &str)> = buckets
        .iter()
        .map(|b| (b.hour.as_str(), b.model.as_str()))
        .collect();

    assert_eq!(
        order,
        vec![
            ("2026-12-09T11", "model-a"),
            ("2026-12-09T11", "model-b"),
            ("2026-12-09T12", "model-a"),
        ]
    );
    assert_eq!(buckets.iter().map(|b| b.calls).sum::<u64>(), 3);

    assert!(agg.drain().is_empty());
}
