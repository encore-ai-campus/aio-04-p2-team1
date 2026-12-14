import { describe, expect, it } from "vitest";
import { personalInstallPresentation } from "./RadarPersonalInstall";

/** 백엔드 operations 상태 기계의 종결 상태가 "진행 중"으로 보이면 안 된다. */
describe("personalInstallPresentation", () => {
  it("종결 실패 상태를 failed로 분류한다", () => {
    for (const state of ["failed", "blocked", "partial", "rolled_back", "cancelled", "rejected", "timed_out"]) {
      expect(personalInstallPresentation(state), state).toBe("failed");
    }
  });

  it("정상·중간 상태 분류는 유지한다", () => {
    expect(personalInstallPresentation("verified_installed")).toBe("confirmed");
    expect(personalInstallPresentation("awaiting_inventory")).toBe("checking");
    expect(personalInstallPresentation("inventory_mismatch")).toBe("mismatch");
    expect(personalInstallPresentation("applying")).toBe("processing");
    expect(personalInstallPresentation(undefined)).toBe("unknown");
  });
});
