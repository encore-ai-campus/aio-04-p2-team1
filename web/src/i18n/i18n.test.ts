import { describe, expect, it } from "vitest";
import { getLang, t } from "./index";
import { ko } from "./ko";
import { en } from "./en";

describe("i18n dictionaries", () => {
  it("en has the same keys as ko", () => {
    expect(Object.keys(en).sort()).toEqual(Object.keys(ko).sort());
  });

  it("ko has no empty values", () => {
    for (const [key, value] of Object.entries(ko)) {
      expect(value, key).not.toBe("");
    }
  });

  it("labels sampled usage rows without claiming actual LLM calls", () => {
    expect(ko["kpi.llmRequests1d"]).toBe("사용량 수집 (24h)");
    expect(en["kpi.llmRequests1d"]).toBe("Usage records (24h)");
    expect(ko["mp.modelShareSub"]).toBe("(수집 기록 기준)");
    expect(en["mp.legendReqDay"]).toBe("Usage records (unit: count)");
  });
});

describe("t()", () => {
  it("returns the ko string by default and interpolates vars", () => {
    expect(getLang()).toBe("ko");
    expect(t("common.close")).toBe("닫기");
    expect(t("header.alerts", { n: 3 })).toBe("알림 3건");
  });

  it("falls back to the key for unknown keys", () => {
    expect(t("no.such.key")).toBe("no.such.key");
  });
});
