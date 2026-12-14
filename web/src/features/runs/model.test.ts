import { describe, expect, it } from "vitest";
import type { EventView } from "../../api/types";
import { fmtCost, parseRunFromHash, payloadSummary, pick, pickRaw, pickTime, runHref, sortHistory } from "./model";

function event(overrides: Partial<EventView>): EventView {
  return {
    id: "evt-1",
    event_id: null,
    connector_id: null,
    type: "run.status",
    occurred_at: null,
    received_at: null,
    receive_cursor: 0,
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

describe("fmtCost", () => {
  it("returns dash for null, undefined and empty string", () => {
    expect(fmtCost(null, "USD")).toBe("–");
    expect(fmtCost(undefined, "USD")).toBe("–");
    expect(fmtCost("", "USD")).toBe("–");
  });

  it("prefixes the currency when provided", () => {
    expect(fmtCost("1.25", "USD")).toBe("USD 1.25");
  });

  it("returns the bare cost when currency is null, undefined or empty", () => {
    expect(fmtCost("1.25", null)).toBe("1.25");
    expect(fmtCost("1.25", undefined)).toBe("1.25");
    expect(fmtCost("1.25", "")).toBe("1.25");
  });

  it("does not treat '0' or decimal strings as empty", () => {
    expect(fmtCost("0", "KRW")).toBe("KRW 0");
    expect(fmtCost("0.0001", null)).toBe("0.0001");
  });
});

describe("payloadSummary", () => {
  it("returns compact JSON for small payloads", () => {
    expect(payloadSummary({ a: 1 })).toBe('{"a":1}');
  });

  it("truncates payloads longer than 140 chars with an ellipsis", () => {
    const payload = { text: "x".repeat(200) };
    const summary = payloadSummary(payload);
    expect(summary).toHaveLength(141); // 140 chars + ellipsis
    expect(summary.endsWith("…")).toBe(true);
    expect(summary.startsWith(JSON.stringify(payload).slice(0, 10))).toBe(true);
  });

  it("returns exactly 140 chars without ellipsis at the boundary", () => {
    // {"v":"..."} wrapper adds 8 chars; pick inner length to hit exactly 140
    const inner = "y".repeat(140 - '{"v":""}'.length);
    const summary = payloadSummary({ v: inner });
    expect(summary).toHaveLength(140);
    expect(summary.endsWith("…")).toBe(false);
  });

  it("returns dash for unserializable payloads (circular refs, BigInt)", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    expect(payloadSummary(circular)).toBe("–");
    expect(payloadSummary({ big: BigInt(1) })).toBe("–");
  });
});

describe("pickRaw", () => {
  it("returns null for a null row or missing key", () => {
    expect(pickRaw(null, "name")).toBeNull();
    expect(pickRaw({}, "name")).toBeNull();
  });

  it("returns non-empty strings as-is and empty strings as null", () => {
    expect(pickRaw({ name: "agent-1" }, "name")).toBe("agent-1");
    expect(pickRaw({ name: "" }, "name")).toBeNull();
  });

  it("stringifies numbers", () => {
    expect(pickRaw({ count: 42 }, "count")).toBe("42");
    expect(pickRaw({ count: 0 }, "count")).toBe("0");
  });

  it("returns null for booleans, objects, arrays and undefined", () => {
    expect(pickRaw({ flag: true }, "flag")).toBeNull();
    expect(pickRaw({ obj: { a: 1 } }, "obj")).toBeNull();
    expect(pickRaw({ list: [1] }, "list")).toBeNull();
    expect(pickRaw({ v: undefined }, "v")).toBeNull();
  });
});

describe("pick", () => {
  it("returns the raw value when present", () => {
    expect(pick({ name: "agent-1" }, "name")).toBe("agent-1");
    expect(pick({ n: 7 }, "n")).toBe("7");
  });

  it("falls back to dash for missing/empty values and null rows", () => {
    expect(pick(null, "name")).toBe("–");
    expect(pick({}, "name")).toBe("–");
    expect(pick({ name: "" }, "name")).toBe("–");
  });
});

describe("pickTime", () => {
  it("formats a valid ISO timestamp", () => {
    const result = pickTime({ at: "2024-06-01T12:30:00Z" }, "at");
    expect(result).not.toBe("–");
    expect(result).toContain("2024");
  });

  it("returns dash for null row, missing key, empty string and invalid dates", () => {
    expect(pickTime(null, "at")).toBe("–");
    expect(pickTime({}, "at")).toBe("–");
    expect(pickTime({ at: "" }, "at")).toBe("–");
    expect(pickTime({ at: "not-a-date" }, "at")).toBe("–");
  });
});

describe("sortHistory", () => {
  it("sorts events by receive_cursor ascending", () => {
    const events = [
      event({ id: "c", receive_cursor: 30 }),
      event({ id: "a", receive_cursor: 10 }),
      event({ id: "b", receive_cursor: 20 }),
    ];
    expect(sortHistory(events).map((e) => e.id)).toEqual(["a", "b", "c"]);
  });

  it("returns a new array without mutating the input", () => {
    const events = [event({ receive_cursor: 2 }), event({ receive_cursor: 1 })];
    const sorted = sortHistory(events);
    expect(sorted).not.toBe(events);
    expect(events[0].receive_cursor).toBe(2);
    expect(sorted[0].receive_cursor).toBe(1);
  });

  it("handles empty and single-element arrays", () => {
    expect(sortHistory([])).toEqual([]);
    const single = [event({ receive_cursor: 5 })];
    expect(sortHistory(single).map((e) => e.receive_cursor)).toEqual([5]);
  });
});

describe("runHref", () => {
  it("builds the #runs?run= deep link with encoded ids", () => {
    expect(runHref("run-1")).toBe("#runs?run=run-1");
    expect(runHref("a/b c")).toBe("#runs?run=a%2Fb%20c");
  });

  it("round-trips through parseRunFromHash", () => {
    expect(parseRunFromHash(runHref("run-1"))).toBe("run-1");
    expect(parseRunFromHash(runHref("a/b c"))).toBe("a/b c");
  });
});

describe("parseRunFromHash", () => {
  it("returns the run id for #runs?run=<id>", () => {
    expect(parseRunFromHash("#runs?run=abc")).toBe("abc");
    expect(parseRunFromHash("runs?run=abc")).toBe("abc");
    expect(parseRunFromHash("#runs?status=running&run=abc")).toBe("abc");
  });

  it("returns null when there is no run param", () => {
    expect(parseRunFromHash("#runs")).toBeNull();
    expect(parseRunFromHash("#runs?run=")).toBeNull();
    expect(parseRunFromHash("#runs?status=running")).toBeNull();
    expect(parseRunFromHash("")).toBeNull();
    expect(parseRunFromHash("#")).toBeNull();
  });

  it("ignores run params on other views", () => {
    expect(parseRunFromHash("#usage?run=abc")).toBeNull();
    expect(parseRunFromHash("#runswrong?run=abc")).toBeNull();
  });
});
