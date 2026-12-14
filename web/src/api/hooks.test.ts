import { describe, expect, it } from "vitest";
import { isAuthStatus } from "./hooks";

describe("isAuthStatus", () => {
  it("treats only 401/403 as auth errors that should stop polling", () => {
    expect(isAuthStatus(401)).toBe(true);
    expect(isAuthStatus(403)).toBe(true);
    expect(isAuthStatus(404)).toBe(false);
    expect(isAuthStatus(500)).toBe(false);
    expect(isAuthStatus(undefined)).toBe(false);
  });
});
