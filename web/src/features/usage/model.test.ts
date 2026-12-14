import { describe, expect, it } from "vitest";
import type { ProviderDay, ProviderGroup, UsageBucket, UsageDay } from "./api";
import {
  dailyChart,
  dayLabel,
  donutSegments,
  fmtCost,
  PROVIDER_COLORS,
  providerColorMap,
  stackSeries,
  tokenTotal,
} from "./model";

function bucket(overrides: Partial<UsageBucket> = {}): UsageBucket {
  return {
    records: 0,
    input_tokens: null,
    output_tokens: null,
    cached_tokens: null,
    cost_by_currency: {},
    ...overrides,
  };
}

function provider(key: string, overrides: Partial<ProviderGroup> = {}): ProviderGroup {
  return {
    ...bucket(),
    key,
    label: key.toUpperCase(),
    family: "test",
    ...overrides,
  };
}

function providerDay(date: string, tokens: Record<string, number>, other = 0): ProviderDay {
  return { date, tokens, other };
}

describe("constants", () => {
  it("exposes PROVIDER_COLORS palette", () => {
    expect(PROVIDER_COLORS.length).toBeGreaterThanOrEqual(5);
    expect(new Set(PROVIDER_COLORS).size).toBe(PROVIDER_COLORS.length);
  });
});

describe("fmtCost", () => {
  it("returns dash for empty costs", () => {
    expect(fmtCost({})).toBe("–");
  });

  it("formats finite amounts with 4 decimals and currency prefix", () => {
    expect(fmtCost({ USD: "1.234567" })).toBe("USD 1.2346");
    expect(fmtCost({ KRW: "1000" })).toBe("KRW 1000.0000");
  });

  it("joins multiple currencies with ' / '", () => {
    expect(fmtCost({ USD: "1", EUR: "2" })).toBe("USD 1.0000 / EUR 2.0000");
  });

  it("omits symbol when currency key is empty", () => {
    expect(fmtCost({ "": "3.5" })).toBe("3.5000");
  });

  it("keeps raw string for non-finite or unrepresentable values", () => {
    expect(fmtCost({ USD: "abc" })).toBe("USD abc");
    expect(fmtCost({ USD: "Infinity" })).toBe("USD Infinity");
    // |n| >= 1e15 — 지수 표기로 원래 Decimal 값이 왜곡되는 것을 방지
    expect(fmtCost({ USD: "1e20" })).toBe("USD 1e20");
    expect(fmtCost({ USD: "1234567890123456" })).toBe("USD 1234567890123456");
  });
});

describe("dayLabel", () => {
  it("returns MM/DD slice of ISO date", () => {
    expect(dayLabel("2025-01-15")).toBe("01/15");
    expect(dayLabel("2025-12-31")).toBe("12/31");
    // date-only 문자열 전제 — 타임스탬프가 붙으면 slice 결과가 길어진다
    expect(dayLabel("2025-12-31T00:00:00Z")).toBe("12/31T00:00:00Z");
  });
});

describe("tokenTotal", () => {
  it("sums input+output only — cached is a subset of input", () => {
    expect(tokenTotal(bucket({ input_tokens: 10, output_tokens: 20, cached_tokens: 5 }))).toBe(30);
    expect(tokenTotal(bucket())).toBe(0);
    expect(tokenTotal(bucket({ input_tokens: null, output_tokens: 7, cached_tokens: null }))).toBe(7);
  });

  it("falls back to cached only when input and output are both missing", () => {
    expect(tokenTotal(bucket({ input_tokens: null, output_tokens: null, cached_tokens: 9 }))).toBe(9);
  });

  it("does not double count cache (Claude Desktop sample)", () => {
    expect(tokenTotal(bucket({ input_tokens: 63256, output_tokens: 4, cached_tokens: 40817 }))).toBe(63260);
  });
});

describe("donutSegments", () => {
  it("computes percentages per token kind with fixed colors", () => {
    // 입력 100(캐시 60 포함)·출력 20 → 신규 입력 40, 출력 20, 캐시 60 / 총 120
    const segs = donutSegments(bucket({ input_tokens: 100, output_tokens: 20, cached_tokens: 60 }));
    expect(segs.map((s) => s.name)).toEqual(["input", "output", "cached"]);
    expect(segs.map((s) => Math.round(s.pct * 100) / 100)).toEqual([33.33, 16.67, 50]);
    expect(segs.reduce((a, s) => a + s.pct, 0)).toBeCloseTo(100);
  });

  it("filters out zero-pct segments", () => {
    const segs = donutSegments(bucket({ input_tokens: 100, output_tokens: 0, cached_tokens: null }));
    expect(segs).toEqual([{ name: "input", pct: 100, color: "#099fff" }]);
  });

  it("returns empty array when total is 0 (pct 0 → filtered)", () => {
    expect(donutSegments(bucket())).toEqual([]);
    expect(donutSegments(bucket({ input_tokens: 0, output_tokens: 0, cached_tokens: 0 }))).toEqual([]);
  });
});

describe("dailyChart", () => {
  it("builds labels/series and maxTokens", () => {
    const daily: UsageDay[] = [
      { ...bucket({ input_tokens: 100, output_tokens: 50 }), date: "2025-01-01" },
      { ...bucket({ input_tokens: null, output_tokens: 200 }), date: "2025-01-02" },
      { ...bucket({ input_tokens: 10, output_tokens: null }), date: "2025-01-03" },
    ];
    const chart = dailyChart(daily);
    expect(chart.labels).toEqual(["01/01", "01/02", "01/03"]);
    expect(chart.inputSeries).toEqual([100, null, 10]);
    expect(chart.outputSeries).toEqual([50, 200, null]);
    expect(chart.maxTokens).toBe(200);
  });

  it("maxTokens is at least 1 even with empty/all-null data", () => {
    expect(dailyChart([]).maxTokens).toBe(1);
    expect(dailyChart([{ ...bucket(), date: "2025-01-01" }]).maxTokens).toBe(1);
    expect(dailyChart([]).labels).toEqual([]);
    expect(dailyChart([]).inputSeries).toEqual([]);
  });
});

describe("providerColorMap", () => {
  it("assigns palette colors cyclically by provider key", () => {
    const groups = Array.from({ length: PROVIDER_COLORS.length + 1 }, (_, i) =>
      provider(`p${i}`),
    );
    const map = providerColorMap(groups);
    expect(map.get("p0")).toBe(PROVIDER_COLORS[0]);
    expect(map.get(`p${PROVIDER_COLORS.length}`)).toBe(PROVIDER_COLORS[0]); // wrap
    expect(map.size).toBe(groups.length);
  });

  it("returns empty map for empty input", () => {
    expect(providerColorMap([]).size).toBe(0);
  });
});

describe("stackSeries", () => {
  const daily = [
    providerDay("2025-01-01", { claude: 100, gpt: 50 }, 10),
    providerDay("2025-01-02", { claude: 200 }, 5),
  ];

  it("builds one series per top provider with token lookups defaulting to 0", () => {
    const { labels, series } = stackSeries(
      [provider("claude"), provider("gpt")],
      daily,
    );
    expect(labels).toEqual(["01/01", "01/02"]);
    expect(series).toHaveLength(3); // claude, gpt, 기타
    expect(series[0]).toMatchObject({
      name: "CLAUDE",
      color: PROVIDER_COLORS[0],
      values: [100, 200],
    });
    expect(series[1].values).toEqual([50, 0]); // gpt는 01-02에 없음 → 0
    expect(series[2]).toMatchObject({ name: "기타", values: [10, 5], color: "#5a7184" });
  });

  it("omits 기타 series when all other values are 0", () => {
    const { series } = stackSeries(
      [provider("claude")],
      [providerDay("2025-01-01", { claude: 1 }, 0)],
    );
    expect(series).toHaveLength(1);
  });

  it("keeps only top 5 providers", () => {
    const groups = Array.from({ length: 7 }, (_, i) => provider(`p${i}`));
    const days = [providerDay("2025-01-01", { p0: 1, p5: 5, p6: 6 }, 0)];
    const { series } = stackSeries(groups, days);
    expect(series.map((s) => s.id)).toEqual(["p0", "p1", "p2", "p3", "p4"]);
    // p5/p6은 top5 밖 — 토큰이 있어도 시리즈 없음
  });

  it("guarantees unique ids even for duplicate/empty keys", () => {
    const groups = [provider(""), provider(""), provider("x")];
    const { series } = stackSeries(groups, [providerDay("2025-01-01", { "": 1, x: 2 }, 0)]);
    const ids = series.map((s) => s.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids).toContain("(미확인)");
    expect(ids).toContain("_(미확인)");
  });

  it("names series from provider label, not key", () => {
    const { series } = stackSeries(
      [provider("claude", { label: "Claude Sonnet" })],
      [providerDay("2025-01-01", { claude: 1 }, 0)],
    );
    expect(series[0].name).toBe("Claude Sonnet");
  });

  it("handles empty providerDaily", () => {
    const { labels, series } = stackSeries([provider("a")], []);
    expect(labels).toEqual([]);
    expect(series[0].values).toEqual([]);
  });
});
