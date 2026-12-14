import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import type { RunView } from "../../api/types";

vi.mock("../../api/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/hooks")>();
  return { ...actual, useApi: vi.fn() };
});

vi.stubGlobal("location", { hash: "" });

const { default: RunsPage } = await import("./RunsPage");

function runView(overrides: Partial<RunView> & Pick<RunView, "id" | "external_run_id">): RunView {
  return {
    session_id: "session-1",
    session_external_id: "external-session-1",
    snapshot_id: null,
    project_id: null,
    agent_id: null,
    machine_id: null,
    client_name: "omp",
    requested_model: "gpt-test",
    response_model: null,
    model_evidence: "reported",
    status: "running",
    last_source_epoch: null,
    last_source_sequence: null,
    last_observed_at: "2026-12-12T05:14:03Z",
    version: 1,
    created_at: "2026-12-12T05:00:00Z",
    updated_at: "2026-12-12T05:14:03Z",
    ...overrides,
  };
}

function mockRunsList(items: RunView[]): void {
  vi.mocked(useApi).mockReturnValue({
    data: {
      items,
      next_cursor: null,
      meta: { total: items.length, shown: items.length, limit: 50, last_observed_at: "2026-12-12T05:14:03Z" },
    },
    loading: false,
    error: false,
  });
}

describe("RunsPage task progress chip", () => {
  it("renders progress only for runs with collected task progress", () => {
    mockRunsList([
      runView({ id: "run-progress", external_run_id: "with-progress", task_progress: { done: 7, total: 12 } }),
      runView({ id: "run-null", external_run_id: "without-progress", task_progress: null }),
      runView({ id: "run-absent", external_run_id: "legacy-progress" }),
    ]);

    const html = renderToStaticMarkup(<RunsPage embedded />);

    expect(html).toContain("완료 7/12");
    expect(html.match(/task-progress/g)).toHaveLength(1);
    expect(html).not.toContain("완료 0/0");
  });

  it("shows the chip at done=0 with positive total (initial in-progress state)", () => {
    mockRunsList([
      runView({ id: "run-start", external_run_id: "starting", task_progress: { done: 0, total: 5 } }),
    ]);

    const html = renderToStaticMarkup(<RunsPage embedded />);

    expect(html).toContain("완료 0/5");
  });

  it("hides the chip when progress is 0/0 (cleared list)", () => {
    // 비워진 목록의 0/0 칩은 빈 체크리스트와 같은 노이즈 — 미표시가 정직.
    mockRunsList([
      runView({ id: "run-zero", external_run_id: "zero-progress", task_progress: { done: 0, total: 0 } }),
    ]);

    const html = renderToStaticMarkup(<RunsPage embedded />);

    expect(html).not.toContain("task-progress");
    expect(html).not.toContain("완료 0/0");
  });
});
