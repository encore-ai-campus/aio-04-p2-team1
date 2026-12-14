import { describe, expect, it } from "vitest";
import {
  approveErrorKey,
  DEVICE_STATUSES,
  deviceCodeFromHash,
  devicePillClass,
  formatUserCode,
  isCompleteUserCode,
  normalizeUserCode,
} from "./model";

describe("normalizeUserCode", () => {
  it("uppercases and drops separators", () => {
    expect(normalizeUserCode("abcd-efgh")).toBe("ABCDEFGH");
    expect(normalizeUserCode("  ab cd  ")).toBe("ABCD");
    expect(normalizeUserCode("ab!0c")).toBe("AB0C");
  });

  it("keeps excess characters so validation can reject them", () => {
    expect(normalizeUserCode("ABCD-EFGH-Z")).toBe("ABCDEFGHZ");
  });
});

describe("formatUserCode", () => {
  it("inserts the hyphen after 4 characters only", () => {
    expect(formatUserCode("abcdefgh")).toBe("ABCD-EFGH");
    expect(formatUserCode("abcd")).toBe("ABCD");
    expect(formatUserCode("abcde")).toBe("ABCD-E");
    expect(formatUserCode("abcd-efgh")).toBe("ABCD-EFGH");
    expect(formatUserCode("")).toBe("");
  });
});

describe("isCompleteUserCode", () => {
  it("accepts exactly 8 alphanumerics once normalized", () => {
    expect(isCompleteUserCode("ABCD-EFGH")).toBe(true);
    expect(isCompleteUserCode("abcd efgh")).toBe(true);
  });

  it("rejects short or empty input", () => {
    expect(isCompleteUserCode("ABCD-EFG")).toBe(false);
    expect(isCompleteUserCode("ABC-DEF")).toBe(false);
    expect(isCompleteUserCode("")).toBe(false);
  });

  it("rejects over-long input instead of truncating to a valid prefix", () => {
    expect(isCompleteUserCode("ABCDEFGHZZ")).toBe(false);
    expect(isCompleteUserCode("ABCD-EFGH-ZZ")).toBe(false);
    expect(isCompleteUserCode("ABCDEFGHZ")).toBe(false);
  });
});

describe("deviceCodeFromHash", () => {
  it("reads the code from the #device and #infra queries", () => {
    expect(deviceCodeFromHash("#device?code=abcd-efgh")).toBe("ABCD-EFGH");
    expect(deviceCodeFromHash("#device?code=abcd%2Defgh")).toBe("ABCD-EFGH");
    expect(deviceCodeFromHash("#infra?code=abcd-efgh")).toBe("ABCD-EFGH");
    expect(deviceCodeFromHash("#infra?code=abcd%2Defgh")).toBe("ABCD-EFGH");
  });

  it("ignores other routes and missing/partial codes", () => {
    expect(deviceCodeFromHash("#device")).toBe("");
    expect(deviceCodeFromHash("#device?foo=1")).toBe("");
    expect(deviceCodeFromHash("#runs?code=ABCD-EFGH")).toBe("");
    expect(deviceCodeFromHash("#device?code=AB")).toBe("AB");
  });

  it("does not turn an over-long hash code into a valid lookup", () => {
    expect(isCompleteUserCode(deviceCodeFromHash("#infra?code=ABCDEFGHZZ"))).toBe(false);
  });
});

describe("approveErrorKey", () => {
  it("maps auth and 404/409/410 to distinct messages", () => {
    expect(approveErrorKey(401)).toBe("device.errAuth");
    expect(approveErrorKey(403)).toBe("device.errForbidden");
    expect(approveErrorKey(404)).toBe("device.errUnknown");
    expect(approveErrorKey(409)).toBe("device.errConflict");
    expect(approveErrorKey(410)).toBe("device.errExpired");
    expect(approveErrorKey(500)).toBe("device.errGeneric");
    expect(approveErrorKey(0)).toBe("device.errGeneric");
  });
});

describe("devicePillClass", () => {
  it("maps enrollment statuses to pill tones", () => {
    expect(devicePillClass("pending")).toBe("waiting");
    expect(devicePillClass("approved")).toBe("running");
    expect(devicePillClass("consumed")).toBe("end");
    expect(devicePillClass("expired")).toBe("danger");
    expect(devicePillClass("other")).toBe("start");
  });

  it("lists the contract statuses", () => {
    expect(DEVICE_STATUSES).toEqual(["pending", "approved", "consumed", "expired"]);
  });
});
