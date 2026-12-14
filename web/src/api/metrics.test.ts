import { describe, expect, it } from "vitest";
import { filterByMemberMachines, successStats, type Run } from "./metrics";

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "run-1",
    external_run_id: null,
    session_id: null,
    session_external_id: null,
    client_name: null,
    agent_id: null,
    status: "running",
    created_at: "2025-01-01T00:00:00Z",
    updated_at: "2025-01-01T00:00:00Z",
    last_observed_at: null,
    ...overrides,
  };
}

describe("successStats", () => {
  it("divides only by runs that reported a result (completed+failed)", () => {
    const s = successStats([
      run({ id: "c", status: "completed" }),
      run({ id: "f", status: "failed" }),
      run({ id: "x", status: "cancelled" }),
      run({ id: "r", status: "running" }),
    ], true);
    expect(s.success).toBe(0.5);
    expect(s.reported).toBe(2);
    expect(s.total).toBe(4);
    expect(s.cancelled).toBe(1);
  });

  it("counts session-ended but non-terminal runs separately, not as success data", () => {
    const s = successStats([
      run({ id: "c", status: "completed" }),
      run({ id: "open", status: "running", session_ended_at: "2025-01-02T00:00:00Z" }),
      // terminal cancelled is session-ended by definition but not open
      run({ id: "x", status: "cancelled", session_ended_at: "2025-01-02T00:00:00Z" }),
    ], true);
    expect(s.success).toBe(1);
    expect(s.reported).toBe(1);
    expect(s.sessionEndedOpen).toBe(1);
  });

  it("returns null success when no result was reported or the page is truncated", () => {
    expect(successStats([run({ id: "x", status: "cancelled" })], true).success).toBeNull();
    expect(successStats([run({ status: "completed" })], false).success).toBeNull();
    expect(successStats([], true).success).toBeNull();
  });
});

describe("filterByMemberMachines", () => {
  const items = [
    { id: "a", machine_id: "m1" },
    { id: "b", machine_id: "m2" },
    { id: "c", machine_id: null },
    { id: "d" },
  ];

  it("null/undefined 세트면 무필터 — 원본 그대로", () => {
    expect(filterByMemberMachines(items, null)).toHaveLength(4);
    expect(filterByMemberMachines(items, undefined)).toHaveLength(4);
  });

  it("세트가 있으면 그 머신의 항목만 통과", () => {
    const out = filterByMemberMachines(items, new Set(["m1"]));
    expect(out.map((i) => i.id)).toEqual(["a"]);
  });

  it("machine_id가 없거나 null인 항목은 필터 활성 시 항상 제외", () => {
    const out = filterByMemberMachines(items, new Set(["m1", "m2"]));
    expect(out.map((i) => i.id)).toEqual(["a", "b"]);
  });

  it("빈 세트는 '팀원 소유 머신 없음' — 전부 제외 (무필터와 다르다)", () => {
    expect(filterByMemberMachines(items, new Set())).toHaveLength(0);
  });
});
