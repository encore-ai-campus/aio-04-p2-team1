import { describe, expect, it } from "vitest";
import type { Agent } from "../../api/metrics";
import type { EventView, RunView } from "../../api/types";
import {
  aggregateAgentStates,
  aggregateByClient,
  aggregateByModel,
  aggregateEventTypes,
  filterByUser,
  filterEventsByCutoff,
  filterRunsByCutoff,
  hourlyEventCounts,
  pct,
  summarizeRuns,
  timeMs,
  PALETTE,
  PERIODS,
} from "./model";

function run(overrides: Partial<RunView> = {}): RunView {
  return {
    id: "run-1",
    session_id: null,
    session_external_id: null,
    external_run_id: null,
    snapshot_id: null,
    project_id: null,
    agent_id: null,
    machine_id: null,
    client_name: null,
    requested_model: null,
    response_model: null,
    model_evidence: null,
    status: "running",
    last_source_epoch: null,
    last_source_sequence: null,
    last_observed_at: null,
    version: null,
    created_at: "2025-01-01T00:00:00Z",
    updated_at: "2025-01-01T00:00:00Z",
    ...overrides,
  };
}

function event(overrides: Partial<EventView> = {}): EventView {
  return {
    id: "evt-1",
    event_id: null,
    connector_id: null,
    type: "run.started",
    occurred_at: null,
    received_at: null,
    receive_cursor: 1,
    session_id: null,
    run_id: null,
    resolved_session_id: null,
    resolved_run_id: null,
    source_epoch: null,
    source_sequence: null,
    payload: {},
    created_at: "2025-01-01T00:00:00Z",
    ...overrides,
  };
}

function agent(overrides: Partial<Agent> = {}): Agent {
  return {
    id: "agent-1",
    display_name: "Agent",
    client_name: "claude",
    model_label: null,
    response_model: null,
    connection_state: "connected",
    reported_work_status: null,
    ...overrides,
  };
}

describe("constants", () => {
  it("exposes PERIODS for 24h/7d/30d", () => {
    expect(PERIODS["24h"].hours).toBe(24);
    expect(PERIODS["7d"].hours).toBe(24 * 7);
    expect(PERIODS["30d"].hours).toBe(24 * 30);
    expect(PERIODS["24h"].label).toBe("24시간");
  });

  it("exposes a non-empty PALETTE", () => {
    expect(PALETTE.length).toBeGreaterThan(0);
  });
});

describe("pct", () => {
  it("formats ratio as one-decimal percent", () => {
    expect(pct(1, 4)).toBe("25.0%");
    expect(pct(1, 3)).toBe("33.3%");
    expect(pct(0, 10)).toBe("0.0%");
  });

  it("returns dash when total is zero or negative (null ≠ 0 semantics)", () => {
    expect(pct(5, 0)).toBe("–");
    expect(pct(0, 0)).toBe("–");
    expect(pct(1, -3)).toBe("–");
  });

  it("allows part greater than total", () => {
    expect(pct(3, 2)).toBe("150.0%");
  });
});

describe("timeMs", () => {
  it("parses a valid ISO string to epoch ms", () => {
    expect(timeMs("2025-01-02T03:04:05Z")).toBe(Date.parse("2025-01-02T03:04:05Z"));
  });

  it("returns null for null/undefined/empty input", () => {
    expect(timeMs(null)).toBeNull();
    expect(timeMs(undefined)).toBeNull();
    expect(timeMs("")).toBeNull();
  });

  it("returns null for unparseable strings instead of 0", () => {
    expect(timeMs("not-a-date")).toBeNull();
    expect(timeMs("2025-13-99T99:99:99Z")).toBeNull();
  });
});

describe("filterRunsByCutoff", () => {
  const cutoff = Date.parse("2025-01-02T00:00:00Z");

  it("keeps runs at or after cutoff and drops earlier ones", () => {
    const items = [
      run({ id: "old", updated_at: "2025-01-01T23:59:59Z" }),
      run({ id: "edge", updated_at: "2025-01-02T00:00:00Z" }),
      run({ id: "new", updated_at: "2025-01-03T00:00:00Z" }),
    ];
    expect(filterRunsByCutoff(items, cutoff).map((r) => r.id)).toEqual(["edge", "new"]);
  });

  it("prefers last_observed_at over updated_at/created_at", () => {
    const items = [
      run({
        id: "a",
        last_observed_at: "2025-01-03T00:00:00Z",
        updated_at: "2025-01-01T00:00:00Z",
      }),
      run({
        id: "b",
        last_observed_at: "2025-01-01T00:00:00Z",
        updated_at: "2025-01-03T00:00:00Z",
      }),
    ];
    expect(filterRunsByCutoff(items, cutoff).map((r) => r.id)).toEqual(["a"]);
  });

  it("falls back to updated_at then created_at", () => {
    const items = [
      run({ id: "by-updated", updated_at: "2025-01-03T00:00:00Z", created_at: "2025-01-01T00:00:00Z" }),
      run({ id: "by-created", updated_at: "", created_at: "2025-01-03T00:00:00Z" }),
    ];
    expect(filterRunsByCutoff(items, cutoff).map((r) => r.id)).toEqual(["by-updated", "by-created"]);
  });

  it("excludes runs with missing or unparseable timestamps", () => {
    const items = [
      run({ id: "none", last_observed_at: null, updated_at: "", created_at: "" }),
      run({ id: "bad", updated_at: "garbage", created_at: "also-garbage" }),
    ];
    expect(filterRunsByCutoff(items, cutoff)).toEqual([]);
  });

  it("returns empty array for empty input", () => {
    expect(filterRunsByCutoff([], cutoff)).toEqual([]);
  });
});

describe("filterEventsByCutoff", () => {
  const cutoff = Date.parse("2025-01-02T00:00:00Z");

  it("keeps events at or after cutoff, prefers occurred_at", () => {
    const items = [
      event({ id: "old", occurred_at: "2025-01-01T00:00:00Z", received_at: "2025-01-03T00:00:00Z" }),
      event({ id: "new", occurred_at: "2025-01-02T12:00:00Z" }),
      event({ id: "fallback", occurred_at: null, received_at: "2025-01-02T00:00:00Z" }),
    ];
    expect(filterEventsByCutoff(items, cutoff).map((e) => e.id)).toEqual(["new", "fallback"]);
  });

  it("excludes events with unparseable timestamps", () => {
    const items = [event({ occurred_at: "bad", received_at: "worse" })];
    expect(filterEventsByCutoff(items, cutoff)).toEqual([]);
  });
});

describe("summarizeRuns", () => {
  it("counts statuses, terminal/active and failure rate", () => {
    const items = [
      run({ status: "completed" }),
      run({ status: "completed" }),
      run({ status: "failed" }),
      run({ status: "cancelled" }),
      run({ status: "running" }),
      run({ status: "waiting_input" }),
      run({ status: "queued" }),
    ];
    const s = summarizeRuns(items);
    expect(s.totalRuns).toBe(7);
    expect(s.statusCounts.get("completed")).toBe(2);
    expect(s.terminalCount).toBe(4); // completed+failed+cancelled
    expect(s.failedCount).toBe(1);
    expect(s.cancelledCount).toBe(1);
    expect(s.activeCount).toBe(2); // running + waiting_input
    expect(s.failureRate).toBeCloseTo(1 / 4);
  });

  it("returns failureRate null when no terminal runs (null ≠ 0)", () => {
    const s = summarizeRuns([run({ status: "running" }), run({ status: "queued" })]);
    expect(s.failureRate).toBeNull();
    expect(s.terminalCount).toBe(0);
  });

  it("orders statuses by RUN_STATUSES then unknown statuses", () => {
    const items = [
      run({ status: "weird" }),
      run({ status: "failed" }),
      run({ status: "queued" }),
      run({ status: "aaa-custom" }),
    ];
    const s = summarizeRuns(items);
    // queued(2) < failed(3) in RUN_STATUSES order; unknowns appended after
    expect(s.orderedStatuses).toEqual(["queued", "failed", "weird", "aaa-custom"]);
  });

  it("recentFailed collects failed+cancelled sorted newest first, capped at 5", () => {
    const items = [
      ...Array.from({ length: 7 }, (_, i) =>
        run({
          id: `f${i}`,
          status: "failed",
          last_observed_at: `2025-01-0${i + 1}T00:00:00Z`,
        }),
      ),
      run({ id: "ok", status: "completed", last_observed_at: "2025-01-09T00:00:00Z" }),
      run({ id: "run", status: "running", last_observed_at: "2025-01-10T00:00:00Z" }),
    ];
    const s = summarizeRuns(items);
    expect(s.recentFailed).toHaveLength(5);
    expect(s.recentFailed[0].id).toBe("f6"); // newest first
    expect(s.recentFailed.map((r) => r.id)).not.toContain("ok");
    expect(s.recentFailed.map((r) => r.id)).not.toContain("run");
  });

  it("recentFailed falls back to updated_at and treats missing time as 0", () => {
    const items = [
      run({ id: "cancel", status: "cancelled", last_observed_at: null, updated_at: "2025-01-05T00:00:00Z" }),
      run({ id: "notime", status: "failed", last_observed_at: null, updated_at: "2025-01-01T00:00:00Z" }),
    ];
    const s = summarizeRuns(items);
    expect(s.recentFailed.map((r) => r.id)).toEqual(["cancel", "notime"]);
  });

  it("handles empty input", () => {
    const s = summarizeRuns([]);
    expect(s.totalRuns).toBe(0);
    expect(s.statusCounts.size).toBe(0);
    expect(s.failureRate).toBeNull();
    expect(s.orderedStatuses).toEqual([]);
    expect(s.recentFailed).toEqual([]);
  });
});

describe("aggregateByModel", () => {
  it("groups by response_model, then requested_model, then fallback", () => {
    const items = [
      run({ id: "1", response_model: "gpt-4o", requested_model: "req-1" }),
      run({ id: "2", response_model: null, requested_model: "claude-x" }),
      run({ id: "3", response_model: null, requested_model: null }),
      run({ id: "4", response_model: "gpt-4o", requested_model: null, status: "failed" }),
    ];
    const agg = aggregateByModel(items);
    expect(agg.map(([k]) => k)).toEqual(["gpt-4o", "claude-x", "미확인"]);
    const gpt = agg[0][1];
    expect(gpt.total).toBe(2);
    expect(gpt.failed).toBe(1);
    expect(gpt.completed).toBe(0);
    expect(gpt.terminal).toBe(1); // failed only
  });

  it("counts completed and terminal separately", () => {
    const items = [
      run({ status: "completed" }),
      run({ status: "cancelled" }),
      run({ status: "running" }),
    ];
    const [[, agg]] = aggregateByModel(items);
    expect(agg.completed).toBe(1);
    expect(agg.terminal).toBe(2);
    expect(agg.reported).toBe(1); // cancelled는 결과 미보고 — 성공률 분모에서 제외
    expect(agg.failed).toBe(0);
  });

  it("tracks lastSeen as the newest observed timestamp", () => {
    const items = [
      run({ response_model: "m", last_observed_at: "2025-01-02T00:00:00Z", updated_at: "2025-01-05T00:00:00Z" }),
      run({ response_model: "m", last_observed_at: "2025-01-03T00:00:00Z", updated_at: "2025-01-01T00:00:00Z" }),
      run({ response_model: "m", last_observed_at: null, updated_at: "2025-01-04T00:00:00Z" }),
    ];
    const [[, agg]] = aggregateByModel(items);
    // seen = last_observed_at || updated_at — run3은 last_observed가 없어
    // updated_at(01-04)이 쓰이고 이것이 최대값
    expect(agg.lastSeen).toBe("2025-01-04T00:00:00Z");
  });

  it("keeps lastSeen null when no timestamps exist", () => {
    const [[, agg]] = aggregateByModel([run({ updated_at: "", created_at: "" })]);
    // updated_at "" → seen falsy → lastSeen 유지
    expect(agg.lastSeen).toBeNull();
  });

  it("sorts by total descending and handles empty input", () => {
    const items = [
      run({ id: "a", response_model: "rare" }),
      run({ id: "b", response_model: "common" }),
      run({ id: "c", response_model: "common" }),
    ];
    expect(aggregateByModel(items)[0][0]).toBe("common");
    expect(aggregateByModel([])).toEqual([]);
  });
});

describe("aggregateByClient", () => {
  it("groups by client_name with 미확인 fallback", () => {
    const items = [
      run({ id: "1", client_name: "claude", status: "running" }),
      run({ id: "2", client_name: "claude", status: "failed" }),
      run({ id: "3", client_name: null, status: "completed" }),
      run({ id: "4", client_name: "", status: "waiting_approval" }),
    ];
    const agg = aggregateByClient(items);
    expect(agg.map(([k]) => k)).toEqual(["claude", "미확인"]);
    expect(agg[0][1]).toEqual({ total: 2, active: 1, failed: 1 });
    // 미확인 그룹: completed(비활성) + waiting_approval(활성)
    expect(agg[1][1]).toEqual({ total: 2, active: 1, failed: 0 });
  });

  it("sorts by total descending and handles empty input", () => {
    const items = [
      run({ client_name: "a" }),
      run({ client_name: "b" }),
      run({ client_name: "b" }),
    ];
    expect(aggregateByClient(items)[0][0]).toBe("b");
    expect(aggregateByClient([])).toEqual([]);
  });
});

describe("aggregateEventTypes", () => {
  it("counts event types sorted descending with total", () => {
    const items = [
      event({ type: "run.started" }),
      event({ type: "run.started" }),
      event({ type: "run.finished" }),
      event({ type: "run.failed" }),
      event({ type: "run.failed" }),
      event({ type: "run.failed" }),
    ];
    const { rows, total } = aggregateEventTypes(items);
    expect(total).toBe(6);
    expect(rows[0]).toEqual(["run.failed", 3]);
    expect(rows).toContainEqual(["run.started", 2]);
  });

  it("groups empty/missing type under (유형 없음)", () => {
    const items = [event({ type: "" }), event({ type: "" }), event({ type: "x" })];
    const { rows } = aggregateEventTypes(items);
    expect(rows[0]).toEqual(["(유형 없음)", 2]);
  });

  it("respects the limit parameter", () => {
    const items = Array.from({ length: 12 }, (_, i) => event({ type: `t${i % 12}` }));
    const { rows } = aggregateEventTypes(items, 5);
    expect(rows).toHaveLength(5);
    // 기본값 8
    expect(aggregateEventTypes(items).rows).toHaveLength(8);
  });

  it("handles empty input", () => {
    expect(aggregateEventTypes([])).toEqual({ rows: [], total: 0 });
  });
});

describe("hourlyEventCounts", () => {
  const nowMs = Date.parse("2025-01-10T12:30:00Z");
  // windowStart = floor(now/1h)*1h - 23h = 2025-01-09T13:00:00Z
  const windowStart = Date.parse("2025-01-09T13:00:00Z");

  it("returns 24 buckets and 24 labels", () => {
    const { counts, labels } = hourlyEventCounts([], nowMs);
    expect(counts).toHaveLength(24);
    expect(labels).toHaveLength(24);
    expect(counts.every((c) => c === 0)).toBe(true);
    // 3시간 간격으로만 라벨 — 최소 하나는 비어 있지 않다
    expect(labels.some((l) => l.length > 0)).toBe(true);
  });

  it("buckets events into the correct hour", () => {
    const items = [
      event({ id: "b0", occurred_at: "2025-01-09T13:00:00Z" }), // windowStart → bucket 0
      event({ id: "b23", occurred_at: "2025-01-10T12:30:00Z" }), // nowMs → bucket 23
      event({ id: "b5", occurred_at: "2025-01-09T18:00:00Z" }), // +5h → bucket 5
    ];
    const { counts } = hourlyEventCounts(items, nowMs);
    expect(counts[0]).toBe(1);
    expect(counts[5]).toBe(1);
    expect(counts[23]).toBe(1);
    expect(counts.reduce((a, b) => a + b, 0)).toBe(3);
  });

  it("excludes events outside the 24h window or with bad timestamps", () => {
    const items = [
      event({ id: "before", occurred_at: "2025-01-09T12:59:59Z" }),
      event({ id: "after", occurred_at: "2025-01-10T12:30:01Z" }),
      event({ id: "bad", occurred_at: "garbage", received_at: "also-bad" }),
      event({ id: "none", occurred_at: null, received_at: null }),
    ];
    const { counts } = hourlyEventCounts(items, nowMs);
    expect(counts.every((c) => c === 0)).toBe(true);
  });

  it("falls back to received_at when occurred_at is missing", () => {
    const items = [event({ occurred_at: null, received_at: "2025-01-09T14:00:00Z" })];
    const { counts } = hourlyEventCounts(items, nowMs);
    expect(counts[1]).toBe(1); // 13:00 + 1h
  });

  it("windowStart is hour-aligned regardless of minute offset", () => {
    // nowMs가 12:30이어도 버킷 경계는 13:00 시작 — 12:59 이벤트는 제외됨을 위에서 확인
    expect(windowStart % 3600_000).toBe(0);
  });
});

describe("aggregateAgentStates", () => {
  it("counts connection_state sorted descending with 미확인 fallback", () => {
    const items = [
      agent({ connection_state: "connected" }),
      agent({ connection_state: "connected" }),
      agent({ connection_state: "disconnected" }),
      agent({ connection_state: "" }),
      agent({ connection_state: null as unknown as string }),
    ];
    const agg = aggregateAgentStates(items);
    // total desc; 동률(connected/미확인 = 2)은 Map 삽입 순서 유지
    expect(agg).toEqual([
      ["connected", 2],
      ["미확인", 2],
      ["disconnected", 1],
    ]);
  });

  it("handles empty input", () => {
    expect(aggregateAgentStates([])).toEqual([]);
  });
});

describe("filterByUser", () => {
  it("빈 userId는 전체를 반환한다", () => {
    const items = [{ machine_id: "m1" }, { machine_id: "m2" }];
    expect(filterByUser(items, new Map([["m1", "u1"]]), "")).toHaveLength(2);
  });

  it("머신 소유자와 일치하는 항목만 남긴다", () => {
    const items = [{ machine_id: "m1" }, { machine_id: "m2" }, { machine_id: null }];
    const owners = new Map([["m1", "u1"], ["m2", "u2"]]);
    const out = filterByUser(items, owners, "u1");
    expect(out).toHaveLength(1);
    expect(out[0].machine_id).toBe("m1");
  });

  it("소유자 없는 머신·머신 없는 항목은 사용자 뷰에서 제외된다", () => {
    const items = [{ machine_id: "m3" }, { machine_id: null }, {}];
    const out = filterByUser(items, new Map(), "u1");
    expect(out).toHaveLength(0);
  });
});
