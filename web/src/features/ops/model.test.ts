import { describe, expect, it } from "vitest";
import { ApiError } from "../../api/client";
import type { Approval } from "../../api/types";
import {
  ACTION_LABELS,
  ACTIONS,
  CANCELLABLE,
  canApplyOperation,
  decisionPillClass,
  findApprovedApply,
  OPERATION_STATUSES,
  RETRYABLE,
  STATUS_LABELS,
  statusPillClass,
  TERMINAL,
  actionErrorMessage,
} from "./model";

function makeApproval(overrides: Partial<Approval> = {}): Approval {
  return {
    id: "appr-1",
    organization_id: "org-1",
    operation_id: "op-1",
    purpose: "apply",
    plan_hash: "hash-1",
    expected_version: 3,
    decision: "pending",
    requested_by: "user-1",
    decided_by: "",
    expires_at: "2999-01-01T00:00:00Z",
    decided_at: null,
    scope_snapshot: null,
    created_at: "2024-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("constants", () => {
  it("OPERATION_STATUSES has unique entries", () => {
    expect(new Set(OPERATION_STATUSES).size).toBe(OPERATION_STATUSES.length);
    expect(OPERATION_STATUSES).toContain("awaiting_approval");
    expect(OPERATION_STATUSES).toContain("rollback_pending");
  });

  it("STATUS_LABELS covers every OPERATION_STATUSES", () => {
    for (const s of OPERATION_STATUSES) {
      expect(STATUS_LABELS[s]).toBeTruthy();
    }
  });

  it("ACTIONS derives from ACTION_LABELS keys", () => {
    expect([...ACTIONS].sort()).toEqual(Object.keys(ACTION_LABELS).sort());
    expect(ACTIONS).toContain("merge_apply");
  });

  it("CANCELLABLE/RETRYABLE/TERMINAL are disjoint and cover known statuses", () => {
    for (const s of CANCELLABLE) {
      expect(RETRYABLE.has(s)).toBe(false);
      expect(TERMINAL.has(s)).toBe(false);
    }
    expect(CANCELLABLE.has("awaiting_approval")).toBe(true);
    expect(CANCELLABLE.has("rollback_pending")).toBe(false);
    expect(RETRYABLE.has("failed")).toBe(true);
    expect(RETRYABLE.has("blocked")).toBe(true);
    expect(TERMINAL.has("completed")).toBe(true);
    expect(TERMINAL.has("rolled_back")).toBe(true);
    expect(TERMINAL.has("failed")).toBe(false);
  });
});

describe("statusPillClass", () => {
  it("maps active statuses to running", () => {
    for (const s of ["scanning", "applying", "verifying"]) {
      expect(statusPillClass(s)).toBe("running");
    }
  });

  it("maps waiting statuses to waiting", () => {
    expect(statusPillClass("awaiting_approval")).toBe("waiting");
    expect(statusPillClass("rollback_pending")).toBe("waiting");
  });

  it("maps planned to start", () => {
    expect(statusPillClass("planned")).toBe("start");
  });

  it("maps blocked/partial to stale", () => {
    expect(statusPillClass("blocked")).toBe("stale");
    expect(statusPillClass("partial")).toBe("stale");
  });

  it("maps failed to planning", () => {
    expect(statusPillClass("failed")).toBe("planning");
  });

  it("maps terminal outcomes to end", () => {
    for (const s of ["completed", "rolled_back", "cancelled"]) {
      expect(statusPillClass(s)).toBe("end");
    }
  });

  it("returns empty string for unknown status", () => {
    expect(statusPillClass("bogus")).toBe("");
    expect(statusPillClass("")).toBe("");
  });
});

describe("decisionPillClass", () => {
  it("approved -> online, pending -> waiting, else stale", () => {
    expect(decisionPillClass("approved")).toBe("online");
    expect(decisionPillClass("pending")).toBe("waiting");
    expect(decisionPillClass("rejected")).toBe("stale");
    expect(decisionPillClass("")).toBe("stale");
  });
});

describe("findApprovedApply", () => {
  it("finds approval with purpose=apply and decision=approved", () => {
    const approvals = [
      makeApproval({ id: "rb", purpose: "rollback", decision: "approved" }),
      makeApproval({ id: "ap", purpose: "apply", decision: "approved" }),
    ];
    expect(findApprovedApply(approvals)?.id).toBe("ap");
  });

  it("ignores pending apply and approved non-apply purposes", () => {
    const approvals = [
      makeApproval({ id: "p", purpose: "apply", decision: "pending" }),
      makeApproval({ id: "r", purpose: "rollback", decision: "approved" }),
    ];
    expect(findApprovedApply(approvals)).toBeUndefined();
  });

  it("returns first match in order", () => {
    const approvals = [
      makeApproval({ id: "first", purpose: "apply", decision: "approved" }),
      makeApproval({ id: "second", purpose: "apply", decision: "approved" }),
    ];
    expect(findApprovedApply(approvals)?.id).toBe("first");
  });

  it("empty list -> undefined", () => {
    expect(findApprovedApply([])).toBeUndefined();
  });
});

describe("canApplyOperation", () => {
  const approvedApply = makeApproval({
    purpose: "apply",
    decision: "approved",
  });

  it("true only when awaiting_approval + approved apply + version present", () => {
    expect(canApplyOperation("awaiting_approval", [approvedApply], 3)).toBe(true);
  });

  it("false for non-awaiting statuses", () => {
    for (const s of ["planned", "scanning", "applying", "failed", "completed"]) {
      expect(canApplyOperation(s, [approvedApply], 3)).toBe(false);
    }
  });

  it("false when no approved apply approval", () => {
    expect(
      canApplyOperation("awaiting_approval", [makeApproval({ decision: "pending" })], 3),
    ).toBe(false);
    expect(canApplyOperation("awaiting_approval", [], 3)).toBe(false);
  });

  it("false when version is null or undefined", () => {
    expect(canApplyOperation("awaiting_approval", [approvedApply], null)).toBe(false);
    expect(canApplyOperation("awaiting_approval", [approvedApply], undefined)).toBe(false);
  });

  it("version 0 is still a valid version", () => {
    expect(canApplyOperation("awaiting_approval", [approvedApply], 0)).toBe(true);
  });
});

describe("actionErrorMessage", () => {
  it("maps ApiError statuses to contextual messages", () => {
    expect(actionErrorMessage(new ApiError(409, "x"))).toMatchObject({
      kind: "conflict",
      status: 409,
    });
    expect(actionErrorMessage(new ApiError(409, "x")).text).toContain("상태가 변경");
    expect(actionErrorMessage(new ApiError(403, "x")).text).toContain("operator");
    expect(actionErrorMessage(new ApiError(401, "x")).text).toContain("로그인");
    expect(actionErrorMessage(new ApiError(422, "x")).text).toContain("422");
    expect(actionErrorMessage(new ApiError(404, "x")).text).toContain("404");
    expect(actionErrorMessage(new ApiError(500, "x")).text).toContain("처리하지 못했습니다");
  });

  it("maps conflict codes to specific invalid/expired/drift reasons", () => {
    expect(actionErrorMessage(new ApiError(409, "x", "approval_expired")).text).toContain("만료");
    expect(actionErrorMessage(new ApiError(409, "x", "approval_invalid")).text).toContain("무효");
    expect(actionErrorMessage(new ApiError(409, "x", "plan_hash_mismatch")).text).toContain("계획이 변경");
    expect(actionErrorMessage(new ApiError(409, "x", "configuration_drift")).text).toContain("drift");
    expect(actionErrorMessage(new ApiError(409, "x", "shared_dependency")).text).toContain("대상에 포함되지 않은 다른 머신");
  });

  it("non-ApiError -> fallback", () => {
    const info = actionErrorMessage(new Error("boom"));
    expect(info.status).toBe(0);
    expect(info.text).toContain("처리하지 못했습니다");
    expect(actionErrorMessage("string").text).toContain("처리하지 못했습니다");
    expect(actionErrorMessage(null).text).toContain("처리하지 못했습니다");
  });
});
