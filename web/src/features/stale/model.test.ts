import { describe, expect, it } from "vitest";
import type { Page, Run } from "../../api/metrics";
import { idleLabel, lastActivityAt, runHref, staleApiPath, staleMoreLabel, workLabel } from "./model";

function run(overrides: Partial<Run>): Run {
  return {
    id: "run-1",
    external_run_id: null,
    session_id: "sess-1",
    session_external_id: "sess-ext-1",
    client_name: "claude-code",
    agent_id: null,
    status: "running",
    created_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:10:00Z",
    last_observed_at: null,
    ...overrides,
  };
}

describe("staleApiPath", () => {
  it("requests the server-side stale filter with a bounded limit", () => {
    const path = staleApiPath();
    expect(path).toContain("/api/v1/runs?");
    expect(path).toContain("stale=1");
    expect(path).toContain("limit=50");
  });
});

describe("staleMoreLabel", () => {
  const page = (items: Run[], next_cursor: string | null, total?: number): Page<Run> => ({
    items,
    next_cursor,
    ...(total == null ? {} : { meta: { total, shown: items.length, limit: 50 } }),
  });

  it("reports the number of rows cut off using meta.total", () => {
    expect(staleMoreLabel(page([run({})], "c2", 3))).toContain("2");
  });

  it("falls back to a 'more' note when only next_cursor exists", () => {
    expect(staleMoreLabel(page([run({})], "c2"))).toBeTruthy();
  });

  it("returns null when everything is shown", () => {
    expect(staleMoreLabel(page([run({})], null, 1))).toBeNull();
    expect(staleMoreLabel(null)).toBeNull();
  });
});

describe("runHref", () => {
  it("links a stale row to the run deep link", () => {
    expect(runHref("run-1")).toBe("#runs?run=run-1");
    expect(runHref("a/b")).toBe("#runs?run=a%2Fb");
  });
});

describe("lastActivityAt", () => {
  it("prefers last_observed_at and falls back to updated_at", () => {
    expect(lastActivityAt(run({ last_observed_at: "2024-01-01T01:00:00Z" })))
      .toBe("2024-01-01T01:00:00Z");
    expect(lastActivityAt(run({ last_observed_at: "" })))
      .toBe("2024-01-01T00:10:00Z");
    expect(lastActivityAt(run({ last_observed_at: null })))
      .toBe("2024-01-01T00:10:00Z");
  });
});

describe("workLabel", () => {
  it("uses external_run_id, then session id, then internal id", () => {
    expect(workLabel(run({ external_run_id: "ext-9" }))).toBe("ext-9");
    expect(workLabel(run({ external_run_id: null, session_external_id: "sess-ext-1" })))
      .toBe("sess-ext-1");
    expect(workLabel(run({ external_run_id: null, session_external_id: null })))
      .toBe("run-1");
  });
});

describe("idleLabel", () => {
  const now = Date.parse("2024-01-01T12:00:00Z");

  it("returns dash for unparseable or future timestamps", () => {
    expect(idleLabel("not-a-date", now)).toBe("–");
    expect(idleLabel("2024-01-01T13:00:00Z", now)).toBe("–");
  });

  it("formats minutes, hours and days", () => {
    expect(idleLabel("2024-01-01T11:15:00Z", now)).toBe("45분");
    expect(idleLabel("2024-01-01T09:00:00Z", now)).toBe("3시간");
    expect(idleLabel("2023-12-30T12:00:00Z", now)).toBe("2일");
  });
});
