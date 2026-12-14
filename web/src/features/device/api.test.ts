import { describe, expect, it } from "vitest";

import { deviceApprovalPayload, deviceVerifyPath, loginHref } from "./api";

describe("loginHref", () => {
  it("keeps the device code in the post-login hash route", () => {
    expect(loginHref("ABCD-2345")).toBe(
      "/api/v1/auth/oidc/login?next=%23device%3Fcode%3DABCD-2345",
    );
  });
});

describe("explicit enrollment organization parameters", () => {
  it("adds organization_id to device verify lookup when selected", () => {
    expect(deviceVerifyPath("ABCD-2345", 0, "org shared")).toBe(
      "/api/v1/collector/device/verify?code=ABCD-2345&organization_id=org%20shared",
    );
  });

  it("omits organization_id from lookup and approval when there is no explicit target", () => {
    expect(deviceVerifyPath("ABCD-2345")).toBe(
      "/api/v1/collector/device/verify?code=ABCD-2345",
    );
    expect(deviceApprovalPayload("ABCD-2345")).toEqual({ user_code: "ABCD-2345" });
  });

  it("passes the selected organization in the approval payload", () => {
    expect(deviceApprovalPayload("ABCD-2345", "org-shared")).toEqual({
      user_code: "ABCD-2345",
      organization_id: "org-shared",
    });
  });
});
