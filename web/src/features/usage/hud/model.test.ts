import { describe, expect, it } from "vitest";
import type { HudProvider, HudTokenDay, HudWindow } from "./api";
import {
  fmtAccountPrice,
  fmtCountdown,
  fmtMonthlySums,
  fmtUsd,
  forecastText,
  hudBarTone,
  hudChartSeries,
  hudDailyTotals,
  hudModelBreakdown,
  hudRows,
  isGroupCollapsed,
  SHOW_ALL_HIDDEN_SENTINEL,
  sumMonthlyPrices,
  windowKind,
} from "./model";

const NOW = Date.parse("2026-01-10T12:00:00Z");
const iso = (ms: number) => new Date(NOW + ms).toISOString();

function win(over: Partial<HudWindow> = {}): HudWindow {
  return {
    label: "5H",
    kind: "quota",
    used_percent: 50,
    resets_at: null,
    window_seconds: 18000,
    active_session: true,
    ...over,
  };
}

describe("hudBarTone", () => {
  it("maps thresholds 70/90", () => {
    expect(hudBarTone(69.9)).toBe("ok");
    expect(hudBarTone(70)).toBe("warn");
    expect(hudBarTone(89.9)).toBe("warn");
    expect(hudBarTone(90)).toBe("danger");
    expect(hudBarTone(null)).toBeNull();
    expect(hudBarTone(undefined)).toBeNull();
  });
});

describe("windowKind", () => {
  it("normalizes measure kinds", () => {
    expect(windowKind(win({ kind: "quota" }))).toBe("quota");
    expect(windowKind(win({ kind: "balance" }))).toBe("balance");
    expect(windowKind(win({ kind: "meter" }))).toBe("meter");
    expect(windowKind(win({ kind: "weird" }))).toBe("other");
  });
});

describe("fmtCountdown", () => {
  it("formats d/h/m buckets", () => {
    expect(fmtCountdown(iso(2 * 86400000 + 4 * 3600000 + 30 * 60000), NOW)).toBe("2d 4h");
    expect(fmtCountdown(iso(3 * 3600000 + 12 * 60000), NOW)).toBe("3h 12m");
    expect(fmtCountdown(iso(45 * 60000), NOW)).toBe("45m");
    expect(fmtCountdown(iso(-1000), NOW)).not.toBe("–"); // 리셋 지남 → resetNow 문구
    expect(fmtCountdown(null, NOW)).toBe("–");
    expect(fmtCountdown("not-a-date", NOW)).toBe("–");
  });
});

describe("forecastText", () => {
  it("rate kind includes rate and reset relation", () => {
    const w = win({
      forecast: {
        kind: "rate",
        rate_per_hour: 3.1,
        hits_limit_at: iso(3600000),
        before_reset: true,
      },
    });
    const text = forecastText(w);
    expect(text).toBeTruthy();
    expect(text).toContain("3.1%/h");
  });

  it("non-rate kinds return stable messages", () => {
    for (const kind of ["steady", "measuring", "limitReached", "noSession"]) {
      expect(forecastText(win({ forecast: { kind } }))).toBeTruthy();
    }
    expect(forecastText(win({ forecast: null }))).toBeNull();
    expect(forecastText(win({ forecast: { kind: "rate", rate_per_hour: null } }))).toBeNull();
  });
});

function provider(instance: string, name = instance): HudProvider {
  return {
    instance,
    provider: instance,
    info: { id: instance, name, monogram: name.slice(0, 1), color_hex: "#fff" },
    state: "ok",
    windows: [],
    enabled: true,
  };
}

describe("hudRows", () => {
  const providers = [
    provider("claude", "Claude"),
    provider("codex", "Codex"),
    provider("antigravity", "Antigravity"),
    provider("gemini", "Gemini"),
  ];
  const groups = [{ key: "group:google", name: "Google AI", members: ["antigravity", "gemini"] }];

  it("groups members and leaves singles (default visible set when prefs null)", () => {
    const rows = hudRows(providers, groups, null);
    // gemini는 기본 표시 세트 밖이라 prefs 미설정 시 숨김.
    expect(rows.map((r) => r.type)).toEqual(["group", "provider", "provider"]);
    const g = rows[0];
    if (g.type === "group") expect(g.members.map((m) => m.instance)).toEqual(["antigravity"]);
    const singles = rows.filter((r) => r.type === "provider").map((r) => r.type === "provider" ? r.provider.instance : "");
    expect(singles).toEqual(["claude", "codex"]);
  });

  it("applies hidden prefs", () => {
    const rows = hudRows(providers, groups, { hidden: ["codex"] });
    const instances = rows.flatMap((r) => (r.type === "provider" ? [r.provider.instance] : []));
    expect(instances).toEqual(["claude"]);
    // 그룹 멤버 숨김은 멤버 단위로 걸러진다.
    const rows2 = hudRows(providers, groups, { hidden: ["gemini"] });
    const g = rows2.find((r) => r.type === "group");
    if (g?.type === "group") expect(g.members.map((m) => m.instance)).toEqual(["antigravity"]);
  });

  it("show-all sentinel exposes every row, including non-default providers", () => {
    const rows = hudRows(providers, groups, { hidden: [SHOW_ALL_HIDDEN_SENTINEL] });
    const members = rows.flatMap((r) => (r.type === "group" ? r.members.map((m) => m.instance) : [r.provider.instance]));
    expect(members).toEqual(["antigravity", "gemini", "claude", "codex"]);
  });

  it("row_order overrides default order", () => {
    const rows = hudRows(providers, groups, { row_order: ["codex"] });
    const first = rows[0];
    // codex는 그룹이 아니므로 단독 행 — row_order 첫 항목이 앞에 와야 한다.
    expect(first.type === "provider" && first.provider.instance === "codex").toBe(true);
  });
});

describe("isGroupCollapsed", () => {
  it("accepts both key forms", () => {
    expect(isGroupCollapsed({ collapsed_groups: ["group:google"] }, "group:google")).toBe(true);
    expect(isGroupCollapsed({ collapsed_groups: ["google"] }, "group:google")).toBe(true);
    expect(isGroupCollapsed(null, "group:google")).toBe(false);
  });
});

function day(day: string, source: string, model: string, tokens: number, cost: string | null = null): HudTokenDay {
  return { day, source, model, tokens, cost_usd: cost, unpriced_tokens: 0 };
}

describe("hudDailyTotals / hudChartSeries / hudModelBreakdown", () => {
  const daily = [
    day("2026-01-01", "claude", "opus", 100, "1.00"),
    day("2026-01-01", "codex", "gpt", 50, "0.50"),
    day("2026-01-02", "claude", "opus", 200, "2.00"),
  ];

  it("sums per day", () => {
    const totals = hudDailyTotals(daily);
    expect(totals).toHaveLength(2);
    expect(totals[0]).toEqual({ day: "2026-01-01", tokens: 150, cost: 1.5 });
  });

  it("builds stacked series per source in tokens and cost modes", () => {
    const tok = hudChartSeries(daily, "tokens");
    expect(tok.labels).toEqual(["01/01", "01/02"]);
    const claude = tok.series.find((s) => s.id === "claude");
    expect(claude?.values).toEqual([100, 200]);
    const cost = hudChartSeries(daily, "cost");
    const claudeCost = cost.series.find((s) => s.id === "claude");
    expect(claudeCost?.values).toEqual([1, 2]);
  });

  it("breaks down by model sorted desc", () => {
    const rows = hudModelBreakdown(daily);
    expect(rows[0].model).toBe("opus");
    expect(rows[0].tokens).toBe(300);
    expect(rows[0].cost).toBeCloseTo(3);
  });
});

describe("fmt helpers", () => {
  it("fmtUsd", () => {
    expect(fmtUsd("1.23")).toBe("$1.23");
    expect(fmtUsd(0)).toBe("$0.00");
    expect(fmtUsd(null)).toBe("–");
    expect(fmtUsd("abc")).toBe("–");
  });

  it("fmtAccountPrice", () => {
    expect(fmtAccountPrice({ monthly_price: 100, currency: "USD" })).toBe("$100");
    expect(fmtAccountPrice({ monthly_price: 100, currency: "usd" })).toBe("$100");
    expect(fmtAccountPrice({ monthly_price: 290000, currency: "KRW" })).toContain("290,000");
    expect(fmtAccountPrice({})).toBeNull();
  });

  it("sumMonthlyPrices normalizes currency keys", () => {
    expect(sumMonthlyPrices([
      { monthly_price: 20, currency: "usd" },
      { monthly_price: 30, currency: "USD" },
      { monthly_price: null },
    ])).toEqual({ USD: 50 });
    expect(sumMonthlyPrices([{}])).toBeUndefined();
  });

  it("fmtMonthlySums", () => {
    expect(fmtMonthlySums({ USD: 320, KRW: 290000 })).toContain("USD 320");
    expect(fmtMonthlySums({})).toBe("–");
  });
});
