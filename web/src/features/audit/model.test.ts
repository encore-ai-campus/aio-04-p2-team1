import { describe, expect, it } from "vitest";
import type { AuditItem } from "./api";
import { auditApi } from "./api";
import { detailsJson, filterAuditItems, pillClass, truncate } from "./model";

const item = (over: Partial<AuditItem> = {}): AuditItem => ({
  id: "a1",
  organization_id: "org",
  actor_type: "user",
  actor_id: "user-1",
  operation_id: null,
  action: "machine.update",
  decision: "approved",
  reason: "정기 점검",
  request_id: "req-1",
  redacted_details: null,
  recorded_at: "2024-01-01T00:00:00Z",
  ...over,
});

describe("pillClass", () => {
  it("maps allow decisions to 'running'", () => {
    for (const d of ["approved", "allowed", "applied", "permit", "accepted"]) {
      expect(pillClass(d)).toBe("running");
    }
  });
  it("maps deny decisions to 'waiting'", () => {
    for (const d of ["denied", "rejected", "deny", "invalidated", "voided"]) {
      expect(pillClass(d)).toBe("waiting");
    }
  });
  it("is case-insensitive", () => {
    expect(pillClass("APPROVED")).toBe("running");
    expect(pillClass("Denied")).toBe("waiting");
  });
  it("falls back to 'start' for unknown decisions", () => {
    for (const d of ["pending", "unknown", "", "error"]) {
      expect(pillClass(d)).toBe("start");
    }
  });
});

describe("detailsJson", () => {
  it("returns empty string for null/undefined details", () => {
    expect(detailsJson(item({ redacted_details: null }))).toBe("");
    expect(detailsJson(item({ redacted_details: undefined as unknown as null }))).toBe("");
  });
  it("pretty-prints objects with 2-space indent", () => {
    const out = detailsJson(item({ redacted_details: { a: 1, b: { c: 2 } } }));
    expect(out).toBe(JSON.stringify({ a: 1, b: { c: 2 } }, null, 2));
    expect(out).toContain('\n  "a": 1');
  });
  it("handles empty object", () => {
    expect(detailsJson(item({ redacted_details: {} }))).toBe("{}");
  });
  it("falls back to String() when JSON.stringify throws", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    const out = detailsJson(item({ redacted_details: circular }));
    expect(out).toBe(String(circular));
    expect(out).toBe("[object Object]");
  });
});

describe("truncate", () => {
  it("returns dash for null/undefined/empty", () => {
    expect(truncate(null)).toBe("–");
    expect(truncate(undefined)).toBe("–");
    expect(truncate("")).toBe("–");
  });
  it("returns short strings unchanged", () => {
    expect(truncate("hello")).toBe("hello");
    expect(truncate("a".repeat(24))).toBe("a".repeat(24));
  });
  it("truncates at the boundary with ellipsis", () => {
    const long = "x".repeat(25);
    expect(truncate(long)).toBe(`${"x".repeat(24)}…`);
    expect(truncate(long, 10)).toBe(`${"x".repeat(10)}…`);
    expect(truncate("1234567890", 10)).toBe("1234567890");
  });
});

describe("filterAuditItems", () => {
  const items = [
    item({ id: "a1", action: "machine.update", actor_id: "user-1", request_id: "req-1" }),
    item({ id: "a2", action: "project.create", actor_id: "admin-9", request_id: "req-2", operation_id: "op-77", reason: "긴급 복구" }),
    item({ id: "a3", action: "audit.export", actor_id: "svc-bot", request_id: null as unknown as string, operation_id: null, reason: "" }),
  ];

  it("returns all items for empty or whitespace search", () => {
    expect(filterAuditItems(items, "")).toEqual(items);
    expect(filterAuditItems(items, "   ")).toEqual(items);
  });

  it("matches action case-insensitively", () => {
    expect(filterAuditItems(items, "MACHINE.UPDATE").map((i) => i.id)).toEqual(["a1"]);
    expect(filterAuditItems(items, "project").map((i) => i.id)).toEqual(["a2"]);
  });

  it("matches actor_id, request_id, operation_id, reason and id", () => {
    expect(filterAuditItems(items, "admin-9").map((i) => i.id)).toEqual(["a2"]);
    expect(filterAuditItems(items, "req-2").map((i) => i.id)).toEqual(["a2"]);
    expect(filterAuditItems(items, "op-77").map((i) => i.id)).toEqual(["a2"]);
    expect(filterAuditItems(items, "복구").map((i) => i.id)).toEqual(["a2"]);
    expect(filterAuditItems(items, "a3").map((i) => i.id)).toEqual(["a3"]);
  });

  it("trims the search term", () => {
    expect(filterAuditItems(items, "  a1  ").map((i) => i.id)).toEqual(["a1"]);
  });

  it("returns empty array when nothing matches", () => {
    expect(filterAuditItems(items, "zzz-no-match")).toEqual([]);
  });

  it("handles empty input", () => {
    expect(filterAuditItems([], "x")).toEqual([]);
  });
});

describe("auditApi.list", () => {
  it("builds query with limit and optional filters", () => {
    expect(auditApi.list()).toBe("/api/v1/audit-logs?limit=50");
    const url = auditApi.list({
      actorType: "user",
      action: " machine.update ",
      decision: "approved",
      cursor: "cur-1",
      refreshTick: 7,
      limit: 10,
    });
    expect(url).toContain("limit=10");
    expect(url).toContain("actor_type=user");
    expect(url).toContain("action=machine.update");
    expect(url).toContain("decision=approved");
    expect(url).toContain("cursor=cur-1");
    expect(url).toContain("refresh=7");
  });

  it("omits blank action/decision and absent optional params", () => {
    const url = auditApi.list({ action: "   ", decision: " " });
    expect(url).not.toContain("action=");
    expect(url).not.toContain("decision=");
    expect(url).not.toContain("cursor=");
    expect(url).not.toContain("refresh=");
  });
});
