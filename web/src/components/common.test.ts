import { describe, expect, it } from "vitest";
import { modelWithEffort } from "./common";

describe("modelWithEffort", () => {
  it("appends the observed effort label", () => {
    expect(modelWithEffort({ response_model: "gpt-6-sol", reasoning_effort: "low" })).toBe("gpt-6-sol (Low)");
    expect(modelWithEffort({ response_model: "claude-sonnet-5-5", reasoning_effort: "MEDIUM" }))
      .toBe("claude-sonnet-5-5 (Medium)");
    expect(modelWithEffort({ requested_model: "m", reasoning_effort: "high" })).toBe("m (High)");
  });

  it("returns the bare model when effort is missing or not an observed value", () => {
    expect(modelWithEffort({ response_model: "m" })).toBe("m");
    expect(modelWithEffort({ response_model: "m", reasoning_effort: null })).toBe("m");
    expect(modelWithEffort({ response_model: "m", reasoning_effort: "xhigh" })).toBe("m");
  });

  it("does not repeat a level that Antigravity already suffixes onto the model id", () => {
    expect(modelWithEffort({ response_model: "claude-sonnet-5-5-medium", reasoning_effort: "medium" }))
      .toBe("claude-sonnet-5-5 (Medium)");
    // 다른 강도 접미사는 모델명의 일부로 보고 그대로 둔다.
    expect(modelWithEffort({ response_model: "foo-high", reasoning_effort: "low" })).toBe("foo-high (Low)");
  });

  it("uses the fallback when there is no model", () => {
    expect(modelWithEffort({ reasoning_effort: "low" })).toBe("–");
    expect(modelWithEffort({}, "n/a")).toBe("n/a");
  });
});
