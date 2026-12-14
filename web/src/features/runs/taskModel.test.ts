import { describe, expect, it } from "vitest";
import {
  isTaskDone,
  parseTasksResponse,
  phaseProgress,
  taskStatusClass,
  tasksProgress,
} from "./taskModel";

describe("parseTasksResponse", () => {
  it("parses a collected snapshot response", () => {
    expect(
      parseTasksResponse({
        collection_state: "collected",
        agent_client: "omp",
        phases: [
          {
            name: "Backend",
            tasks: [
              { content: "Enforce verified email", status: "completed" },
              { content: "Expose API", status: "in_progress" },
            ],
          },
        ],
        progress: { done: 1, total: 2 },
        truncated: false,
        fingerprint: "abc",
        source_observed_at: "2026-12-12T05:14:03Z",
        updated_at: "2026-12-12T05:14:11Z",
      }),
    ).toEqual({
      collectionState: "collected",
      agentClient: "omp",
      phases: [
        {
          name: "Backend",
          tasks: [
            { content: "Enforce verified email", status: "completed" },
            { content: "Expose API", status: "in_progress" },
          ],
        },
      ],
      progress: { done: 1, total: 2 },
      truncated: false,
      fingerprint: "abc",
      sourceObservedAt: "2026-12-12T05:14:03Z",
      updatedAt: "2026-12-12T05:14:11Z",
    });
  });

  it("keeps an empty phases array as a collected empty list", () => {
    const parsed = parseTasksResponse({
      collection_state: "collected",
      phases: [],
      progress: { done: 0, total: 0 },
    });
    expect(parsed?.collectionState).toBe("collected");
    expect(parsed?.collectionState === "collected" ? parsed.phases : null).toEqual([]);
  });

  it("parses not_available and unsupported as distinct collection states", () => {
    expect(
      parseTasksResponse({ collection_state: "not_available", phases: null, progress: null }),
    ).toEqual({ collectionState: "not_available", phases: null, progress: null });
    expect(
      parseTasksResponse({ collection_state: "unsupported", phases: null, progress: null }),
    ).toEqual({ collectionState: "unsupported", phases: null, progress: null });
  });

  it("rejects malformed roots, states and phase structures without throwing", () => {
    expect(parseTasksResponse(null)).toBeNull();
    expect(parseTasksResponse("collected")).toBeNull();
    expect(parseTasksResponse([])).toBeNull();
    expect(parseTasksResponse({ collection_state: "sometimes", phases: [] })).toBeNull();
    expect(parseTasksResponse({ collection_state: "collected" })).toBeNull();
    expect(parseTasksResponse({ collection_state: "collected", phases: null })).toBeNull();
    expect(parseTasksResponse({ collection_state: "collected", phases: [{}] })).toBeNull();
    expect(
      parseTasksResponse({
        collection_state: "collected",
        phases: [{ name: "Backend", tasks: [{ content: "x" }] }],
      }),
    ).toBeNull();
    expect(
      parseTasksResponse({
        collection_state: "collected",
        phases: [{ name: "Backend", tasks: [{ content: "", status: "pending" }] }],
      }),
    ).toBeNull();
  });

  it("rejects contradictory non-collected payloads that still carry a list", () => {
    expect(
      parseTasksResponse({
        collection_state: "not_available",
        phases: [{ name: "Backend", tasks: [] }],
        progress: null,
      }),
    ).toBeNull();
    expect(
      parseTasksResponse({
        collection_state: "unsupported",
        phases: null,
        progress: { done: 1, total: 2 },
      }),
    ).toBeNull();
  });

  it("preserves unknown task statuses exactly", () => {
    const parsed = parseTasksResponse({
      collection_state: "collected",
      phases: [{ name: "P", tasks: [{ content: "T", status: "paused" }] }],
    });
    expect(parsed?.collectionState).toBe("collected");
    if (parsed?.collectionState === "collected") {
      expect(parsed.phases[0].tasks[0].status).toBe("paused");
    }
  });

  it("drops malformed optional metadata instead of rejecting the task list", () => {
    const parsed = parseTasksResponse({
      collection_state: "collected",
      agent_client: 42,
      phases: [],
      progress: { done: "1", total: 2 },
      truncated: "yes",
      fingerprint: 9,
      source_observed_at: null,
      updated_at: 7,
    });
    expect(parsed?.collectionState).toBe("collected");
    if (parsed?.collectionState === "collected") {
      expect(parsed.agentClient).toBeNull();
      expect(parsed.progress).toBeNull();
      expect(parsed.truncated).toBe(false);
      expect(parsed.fingerprint).toBeNull();
      expect(parsed.sourceObservedAt).toBeNull();
      expect(parsed.updatedAt).toBeNull();
    }
  });
});

describe("task progress and status helpers", () => {
  it("counts completed and abandoned tasks as done", () => {
    expect(isTaskDone("completed")).toBe(true);
    expect(isTaskDone("abandoned")).toBe(true);
    expect(isTaskDone("in_progress")).toBe(false);
    expect(isTaskDone("pending")).toBe(false);
    expect(isTaskDone("paused")).toBe(false);
  });

  it("computes phase and total progress from the normalized phases", () => {
    const phases = [
      {
        name: "A",
        tasks: [
          { content: "done", status: "completed" },
          { content: "closed", status: "abandoned" },
          { content: "next", status: "pending" },
        ],
      },
      { name: "B", tasks: [{ content: "active", status: "in_progress" }] },
    ];
    expect(phaseProgress(phases[0])).toEqual({ done: 2, total: 3 });
    expect(tasksProgress(phases)).toEqual({ done: 2, total: 4 });
  });

  it("maps known statuses and reserves a distinct class for unknown values", () => {
    expect(taskStatusClass("pending")).toBe("task-status-pending");
    expect(taskStatusClass("in_progress")).toBe("task-status-in-progress");
    expect(taskStatusClass("completed")).toBe("task-status-completed");
    expect(taskStatusClass("abandoned")).toBe("task-status-abandoned");
    expect(taskStatusClass("paused")).toBe("task-status-unknown");
  });
});
