import { describe, expect, it } from "vitest";
import type { EventView } from "../../api/types";
import { buildSteps, fmtDelta, hasStepDetailGap, parseRunStep, stepDetail } from "./StepTrace";

function event(overrides: Partial<EventView>): EventView {
  return {
    id: "evt-1",
    event_id: null,
    connector_id: null,
    type: "run_state_changed",
    occurred_at: "2024-01-01T00:00:00Z",
    received_at: "2024-01-01T00:00:01Z",
    receive_cursor: 1,
    session_id: null,
    run_id: null,
    resolved_session_id: null,
    resolved_run_id: null,
    source_epoch: null,
    source_sequence: null,
    payload: {},
    created_at: "2024-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("stepDetail", () => {
  it("combines the collected status and doing fields", () => {
    expect(stepDetail({ status: "running", doing: "Bash" })).toBe("작업 중 · Bash");
  });

  it("summarizes usage deltas and cost", () => {
    expect(
      stepDetail({
        input_tokens: 10,
        output_tokens: 20,
        cached_tokens: 0,
        tool_calls: 3,
        estimated_cost: "0.5",
        currency: "USD",
      }),
    ).toBe("입력 10 · 출력 20 · 캐시 0 · 도구 호출 3 · USD 0.5");
  });

  it("prefers response_model over requested_model", () => {
    expect(stepDetail({ response_model: "gpt-5", requested_model: "auto" })).toBe("gpt-5");
    expect(stepDetail({ requested_model: "auto" })).toBe("auto");
  });

  it("returns a dash when no displayable field exists", () => {
    expect(stepDetail({})).toBe("–");
    expect(stepDetail({ unrelated: true })).toBe("–");
  });

  it("clips long summaries", () => {
    const detail = stepDetail({ doing: "x".repeat(300) });
    expect(detail).toHaveLength(161);
    expect(detail.endsWith("…")).toBe(true);
  });
});

describe("buildSteps", () => {
  it("sorts by receive_cursor and computes deltas from occurred_at", () => {
    const steps = buildSteps([
      event({ id: "c", receive_cursor: 3, occurred_at: "2024-01-01T00:00:03Z" }),
      event({ id: "a", receive_cursor: 1, occurred_at: "2024-01-01T00:00:00Z" }),
      event({ id: "b", receive_cursor: 2, occurred_at: "2024-01-01T00:00:05Z" }),
    ]);
    expect(steps.map((s) => s.id)).toEqual(["a", "b", "c"]);
    expect(steps.map((s) => s.deltaMs)).toEqual([null, 5000, null]);
  });

  it("falls back to received_at and leaves unparsable timestamps without a delta", () => {
    const steps = buildSteps([
      event({ id: "a", occurred_at: null, received_at: "2024-01-01T00:00:00Z" }),
      event({ id: "b", occurred_at: "not-a-date", received_at: "2024-01-01T00:00:02Z" }),
      event({ id: "c", occurred_at: "2024-01-01T00:00:10Z" }),
    ]);
    expect(steps.map((s) => s.at)).toEqual([
      "2024-01-01T00:00:00Z",
      "not-a-date",
      "2024-01-01T00:00:10Z",
    ]);
    expect(steps.map((s) => s.deltaMs)).toEqual([null, null, 10000]);
  });

  it("does not report a delta for out-of-order events", () => {
    const steps = buildSteps([
      event({ id: "a", occurred_at: "2024-01-01T00:00:10Z" }),
      event({ id: "b", occurred_at: "2024-01-01T00:00:05Z" }),
    ]);
    expect(steps[1].deltaMs).toBeNull();
  });

  it("handles an empty list", () => {
    expect(buildSteps([])).toEqual([]);
  });
});

describe("fmtDelta", () => {
  it("formats sub-second, seconds and minutes", () => {
    expect(fmtDelta(null)).toBe("–");
    expect(fmtDelta(500)).toBe("1초 미만");
    expect(fmtDelta(5000)).toBe("5초");
    expect(fmtDelta(65000)).toBe("1분 5초");
    expect(fmtDelta(120000)).toBe("2분");
  });
});

describe("hasStepDetailGap", () => {
  it("reports a gap when no event carries tool/error/retry fields", () => {
    expect(hasStepDetailGap([])).toBe(true);
    expect(hasStepDetailGap([event({ payload: { status: "running" } })])).toBe(true);
  });

  it("reports no gap when an event actually carries a tool or error field", () => {
    expect(hasStepDetailGap([event({ payload: { tool_name: "Bash" } })])).toBe(false);
    expect(hasStepDetailGap([event({ payload: { error: "boom" } })])).toBe(false);
  });

  it("reports no gap when a run_step event is present", () => {
    expect(
      hasStepDetailGap([event({ type: "run_step", payload: { name: "read" } })]),
    ).toBe(false);
  });
});

describe("parseRunStep", () => {
  it("parses a completed step with duration and retry count", () => {
    expect(
      parseRunStep({
        step_key: "step-1",
        name: "Read file",
        kind: "tool",
        status: "completed",
        duration_ms: 1500,
        attempt: 2,
        error: null,
        result_summary: "ok",
      }),
    ).toEqual({
      stepKey: "step-1",
      name: "Read file",
      status: "completed",
      durationMs: 1500,
      attempt: 2,
      error: null,
    });
  });

  it("parses a failed step and clips a long error", () => {
    const step = parseRunStep({
      step_key: "s",
      name: "Bash",
      status: "failed",
      duration_ms: 0,
      attempt: 0,
      error: "x".repeat(400),
    });
    expect(step?.status).toBe("failed");
    expect(step?.attempt).toBe(0);
    expect(step?.error).toHaveLength(161);
    expect(step?.error?.endsWith("…")).toBe(true);
  });

  it("rejects missing required fields and bad types", () => {
    expect(parseRunStep(null)).toBeNull();
    expect(parseRunStep("run_step")).toBeNull();
    expect(parseRunStep([])).toBeNull();
    expect(parseRunStep({ name: "Read", status: "completed" })).not.toBeNull();
    expect(parseRunStep({ step_key: "s", status: "completed" })).toBeNull();
    expect(parseRunStep({ step_key: "s", name: "Read" })).toBeNull();
    expect(parseRunStep({ step_key: "s", name: "", status: "completed" })).toBeNull();
    expect(parseRunStep({ step_key: "s", name: "Read", status: "running" })).toBeNull();
  });

  it("defends against non-numeric duration and attempt", () => {
    const step = parseRunStep({
      step_key: "s",
      name: "Read",
      status: "completed",
      duration_ms: "1500",
      attempt: -1,
      error: 42,
    });
    expect(step).toEqual({
      stepKey: "s",
      name: "Read",
      status: "completed",
      durationMs: null,
      attempt: 0,
      error: null,
    });
  });
});

describe("buildSteps with run_step", () => {
  it("attaches parsed step data only to run_step events", () => {
    const steps = buildSteps([
      event({
        id: "a",
        receive_cursor: 1,
        type: "run_step",
        payload: { step_key: "k", name: "Read", status: "completed" },
      }),
      event({
        id: "b",
        receive_cursor: 2,
        payload: { step_key: "k", name: "Ignored", status: "completed" },
      }),
    ]);
    expect(steps[0].runStep?.name).toBe("Read");
    expect(steps[1].runStep).toBeNull();
    expect(steps[1].detail).toBe("완료");
  });
});
