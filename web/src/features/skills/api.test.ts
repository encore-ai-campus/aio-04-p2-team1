import { afterEach, describe, expect, it, vi } from "vitest";
import { apiGet, apiPost } from "../../api/client";
import { createSkillOp, skillOpSettled, skillsApi, waitSkillOp } from "./api";

vi.mock("../../api/client", () => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
afterEach(() => { vi.useRealTimers(); vi.resetAllMocks(); });

describe("Skill API contracts", () => {
  it("keeps execution done separate from inventory completion", () => {
    expect(skillOpSettled({ status: "done", completed: false, inventory_state: "pending" })).toBe(false);
    expect(skillOpSettled({ status: "done", completed: true })).toBe(true);
    expect(skillOpSettled({ status: "failed" })).toBe(true);
    expect(skillOpSettled({ status: "unknown" })).toBe(false);
  });
  it("sends machine identity outside the operation payload", async () => {
    vi.mocked(apiPost).mockResolvedValue({ op: { id: "op-1", status: "queued" } });
    await createSkillOp("set_enabled", { machine_id: "device-a", source_id: "claude", name: "demo", enabled: false });
    expect(apiPost).toHaveBeenCalledWith("/api/v1/skills/ops", { op: "set_enabled", machine_id: "device-a",
      payload: { source_id: "claude", name: "demo", enabled: false } });
  });
  it("sends the selected owner and device filters as server query parameters", () => {
    const url = new URL(skillsApi.list({ machineId: "device/a", userId: "u-bob", q: " audit " }), "http://localhost");
    expect(url.searchParams.get("machine_id")).toBe("device/a");
    expect(url.searchParams.get("user_id")).toBe("u-bob");
    expect(url.searchParams.get("q")).toBe("audit");
  });
  it("accepts email as an alternative owner filter and omits blank filters", () => {
    const byEmail = new URL(skillsApi.list({ email: "bob@example.com" }), "http://localhost");
    expect(byEmail.searchParams.get("email")).toBe("bob@example.com");
    expect(byEmail.searchParams.get("user_id")).toBeNull();
    expect(skillsApi.list()).toBe("/api/v1/skills");
    expect(skillsApi.list({ userId: "  ", email: "", machineId: "" })).toBe("/api/v1/skills");
  });
  it("encodes device and opaque history cursor without changing scope", () => {
    const url = new URL(skillsApi.history("device/a", "opaque+value="), "http://localhost");
    expect(url.searchParams.get("machine_id")).toBe("device/a");
    expect(url.searchParams.get("cursor")).toBe("opaque+value=");
    expect(url.searchParams.get("limit")).toBe("20");
  });
  it("continues querying through inventory delay without replaying a mutation", async () => {
    vi.useFakeTimers();
    vi.mocked(apiGet).mockResolvedValueOnce({ op: { status: "done", completed: false } })
      .mockRejectedValueOnce(new Error("temporary network failure"))
      .mockResolvedValueOnce({ op: { status: "done", completed: true } });
    const wait = waitSkillOp("operation/one", new AbortController().signal);
    await vi.advanceTimersByTimeAsync(6000);
    expect((await wait).completed).toBe(true);
    expect(apiGet).toHaveBeenCalledTimes(3);
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("stops on cancellation and does not leave a polling timer", async () => {
    vi.useFakeTimers();
    vi.mocked(apiGet).mockResolvedValue({ op: { status: "queued" } });
    const ctrl = new AbortController();
    const wait = waitSkillOp("operation", ctrl.signal);
    const assertion = expect(wait).rejects.toHaveProperty("name", "AbortError");
    await vi.advanceTimersByTimeAsync(0);
    ctrl.abort();
    await assertion;
    expect(vi.getTimerCount()).toBe(0);
  });
  it("stops on authorization loss instead of retrying indefinitely", async () => {
    vi.useFakeTimers();
    const forbidden = Object.assign(new Error("forbidden"), { status: 403 });
    vi.mocked(apiGet).mockRejectedValue(forbidden);
    await expect(waitSkillOp("operation", new AbortController().signal)).rejects.toBe(forbidden);
    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("preserves failure evidence without claiming completion", async () => {
    const result = { status: "failed", completed: false, error: "permission denied",
      result: { backup_id: "recorded-backup", manual_review_required: true } };
    vi.mocked(apiGet).mockResolvedValue({ op: result });
    expect(await waitSkillOp("operation", new AbortController().signal)).toEqual(result);
  });
});
