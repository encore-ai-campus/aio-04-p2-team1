import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Run } from "./api/metrics";
import App, { isLiveRun } from "./App";

afterEach(() => {
  vi.unstubAllGlobals();
});

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "run-1",
    external_run_id: null,
    session_id: "sess-1",
    session_external_id: null,
    client_name: null,
    agent_id: null,
    status: "running",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    last_observed_at: null,
    ...overrides,
  };
}

describe("isLiveRun", () => {
  it("counts active statuses without an ended session", () => {
    expect(isLiveRun(run())).toBe(true);
    expect(isLiveRun(run({ status: "waiting_input" }))).toBe(true);
  });

  it("excludes completed runs and runs whose session already ended", () => {
    expect(isLiveRun(run({ status: "completed" }))).toBe(false);
    expect(isLiveRun(run({ session_ended_at: "2026-01-01T01:00:00Z" }))).toBe(false);
  });
});

describe("approval center removal", () => {
  it("does not expose the approval center even when its old hash is opened", () => {
    vi.stubGlobal("location", { hash: "#approvals" });
    const html = renderToStaticMarkup(createElement(App));
    expect(html).not.toContain('href="#ops"');
    expect(html).not.toContain('href="#assistant"');
    expect(html).not.toContain('href="#approvals"');
    expect(html).not.toContain("승인 센터");
    expect(html).not.toContain("Approval Center");
  });
});
