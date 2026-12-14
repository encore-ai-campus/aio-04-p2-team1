import { describe, expect, it } from "vitest";
import type { ApiState } from "../../api/hooks";
import type { ItemList, RadarItem, Related, Topic } from "./api";
import { radarApi } from "./api";
import {
  FALLBACK_PLATFORMS,
  filterItems,
  fmtStars,
  licenseShort,
  link,
  name,
  pickListQuery,
  rawItems,
  relatedTopics,
  safeHttp,
  topicCount,
} from "./model";

const state = <T>(data: T | null): ApiState<T> => ({ data, loading: false, error: false });

const item = (over: Partial<RadarItem> = {}): RadarItem => ({
  repo_full_name: "owner/repo",
  repo_url: "https://github.com/owner/repo",
  stars: 100,
  taxonomy: "tools",
  ...over,
});

const queries = (over: Partial<{
  topicReposQ: ApiState<ItemList>;
  trendingQ: ApiState<ItemList>;
  rankingQ: ApiState<ItemList>;
}> = {}) => ({
  topicReposQ: state<ItemList>({ items: [item({ repo_full_name: "t/topic" })] }),
  trendingQ: state<ItemList>({ items: [item({ repo_full_name: "d/trend" })] }),
  rankingQ: state<ItemList>({ items: [item({ repo_full_name: "w/rank" })] }),
  ...over,
});

describe("FALLBACK_PLATFORMS", () => {
  it("defaults to claude/chatgpt/gemini", () => {
    expect(FALLBACK_PLATFORMS).toEqual(["claude", "chatgpt", "gemini"]);
  });
});

describe("name", () => {
  it("prefers repo_full_name over repo", () => {
    expect(name(item({ repo_full_name: "o/r", repo: "fallback" }))).toBe("o/r");
  });
  it("falls back to repo when repo_full_name is empty", () => {
    expect(name(item({ repo_full_name: "", repo: "plain" }))).toBe("plain");
    expect(name(item({ repo_full_name: undefined, repo: "plain" }))).toBe("plain");
  });
  it("returns empty string when neither is set", () => {
    expect(name({})).toBe("");
  });
});

describe("link", () => {
  it("prefers repo_url over url", () => {
    expect(link(item({ repo_url: "https://a", url: "https://b" }))).toBe("https://a");
  });
  it("falls back to url", () => {
    expect(link(item({ repo_url: "", url: "https://b" }))).toBe("https://b");
    expect(link(item({ repo_url: undefined, url: "https://b" }))).toBe("https://b");
  });
  it("returns empty string when neither is set", () => {
    expect(link({})).toBe("");
  });
});

describe("safeHttp", () => {
  it("allows http and https URLs", () => {
    expect(safeHttp("https://example.com/x")).toBe("https://example.com/x");
    expect(safeHttp("http://example.com/x")).toBe("http://example.com/x");
  });
  it("rejects javascript: and data: URLs", () => {
    expect(safeHttp("javascript:alert(1)")).toBe("");
    expect(safeHttp("data:text/html,<script>alert(1)</script>")).toBe("");
  });
  it("rejects protocol-relative, empty and other schemes", () => {
    expect(safeHttp("//evil.com/x")).toBe("");
    expect(safeHttp("")).toBe("");
    expect(safeHttp("ftp://example.com")).toBe("");
    expect(safeHttp("mailto:a@b.c")).toBe("");
  });
  it("rejects uppercase scheme (regex is case-sensitive)", () => {
    expect(safeHttp("HTTPS://example.com")).toBe("");
  });
});

describe("fmtStars", () => {
  it("formats thousands with k suffix", () => {
    expect(fmtStars(1000)).toBe("1k");
    expect(fmtStars(1500)).toBe("1.5k");
    expect(fmtStars(12_345)).toBe("12.3k");
    expect(fmtStars(10_000)).toBe("10k");
  });
  it("keeps values under 1000 as plain numbers", () => {
    expect(fmtStars(0)).toBe("0");
    expect(fmtStars(999)).toBe("999");
  });
  it("treats null/undefined as 0", () => {
    expect(fmtStars(null)).toBe("0");
    expect(fmtStars(undefined)).toBe("0");
  });
});

describe("licenseShort", () => {
  it("returns empty string for missing license", () => {
    expect(licenseShort(undefined)).toBe("");
    expect(licenseShort("")).toBe("");
  });
  it("maps known SPDX ids to short forms", () => {
    expect(licenseShort("MIT")).toBe("MIT");
    expect(licenseShort("BSD-3-Clause")).toBe("BSD-3");
    expect(licenseShort("CC0-1.0")).toBe("CC0");
    expect(licenseShort("MPL-2.0")).toBe("MPL-2.0");
  });
  it("expands GPL and BSD variant suffixes", () => {
    expect(licenseShort("GPL-3.0-only")).toBe("GPL-3.0");
    expect(licenseShort("GPL-2.0-or-later")).toBe("GPL-2.0");
    expect(licenseShort("BSD-2-Clause-Patent")).toBe("BSD-2");
  });
  it("truncates unknown licenses longer than 12 chars", () => {
    expect(licenseShort("Some Weird License")).toBe("Some Weird L");
    expect(licenseShort("WTFPL")).toBe("WTFPL");
    expect(licenseShort("123456789012")).toBe("123456789012");
    expect(licenseShort("1234567890123")).toBe("123456789012");
  });
});

describe("pickListQuery", () => {
  it("returns topicReposQ when a topic is selected", () => {
    const q = queries();
    expect(pickListQuery("ml", "week", q)).toBe(q.topicReposQ);
    expect(pickListQuery("ml", "daily", q)).toBe(q.topicReposQ);
  });
  it("returns trendingQ for daily period without topic", () => {
    const q = queries();
    expect(pickListQuery(null, "daily", q)).toBe(q.trendingQ);
  });
  it("returns rankingQ for week/month periods", () => {
    const q = queries();
    expect(pickListQuery(null, "week", q)).toBe(q.rankingQ);
    expect(pickListQuery(null, "month", q)).toBe(q.rankingQ);
  });
});

describe("rawItems", () => {
  it("returns empty when a repo detail is open", () => {
    expect(rawItems("owner/repo", null, "daily", queries())).toEqual([]);
    expect(rawItems("owner/repo", "ml", "daily", queries())).toEqual([]);
  });
  it("returns topic repo items when topic selected", () => {
    const items = rawItems(null, "ml", "month", queries());
    expect(items[0]?.repo_full_name).toBe("t/topic");
  });
  it("returns trending items for daily, ranking for week/month", () => {
    expect(rawItems(null, null, "daily", queries())[0]?.repo_full_name).toBe("d/trend");
    expect(rawItems(null, null, "week", queries())[0]?.repo_full_name).toBe("w/rank");
    expect(rawItems(null, null, "month", queries())[0]?.repo_full_name).toBe("w/rank");
  });
  it("returns empty array when query data is missing", () => {
    expect(rawItems(null, null, "daily", queries({ trendingQ: state<ItemList>(null) }))).toEqual([]);
    expect(rawItems(null, "ml", "daily", queries({ topicReposQ: state<ItemList>(null) }))).toEqual([]);
    expect(rawItems(null, null, "week", queries({ rankingQ: state<ItemList>({ status: "empty" }) }))).toEqual([]);
  });
});

describe("filterItems", () => {
  const items = [
    item({ repo_full_name: "a", taxonomy: "tools", stars: 50 }),
    item({ repo_full_name: "b", taxonomy: "ml", stars: 200 }),
    item({ repo_full_name: "c", taxonomy: "ml", stars: undefined }),
  ];

  it("keeps everything when taxonomy is 'all' and minStars is 0", () => {
    expect(filterItems(items, "all", 0)).toHaveLength(3);
  });
  it("filters by taxonomy", () => {
    expect(filterItems(items, "ml", 0).map((i) => i.repo_full_name)).toEqual(["b", "c"]);
  });
  it("filters by minimum stars with inclusive boundary", () => {
    expect(filterItems(items, "all", 50).map((i) => i.repo_full_name)).toEqual(["a", "b"]);
    expect(filterItems(items, "all", 51).map((i) => i.repo_full_name)).toEqual(["b"]);
  });
  it("treats missing stars as 0", () => {
    expect(filterItems(items, "all", 1).map((i) => i.repo_full_name)).toEqual(["a", "b"]);
  });
  it("returns empty array for empty input", () => {
    expect(filterItems([], "all", 0)).toEqual([]);
  });
});

describe("topicCount", () => {
  const topics: Topic[] = [
    { topic: "ml", count: 12 },
    { topic: "agents", count: 7 },
  ];
  it("returns count for the selected topic", () => {
    expect(topicCount(topics, "ml")).toBe(12);
    expect(topicCount(topics, "agents")).toBe(7);
  });
  it("returns 0 for unknown or null topic", () => {
    expect(topicCount(topics, "unknown")).toBe(0);
    expect(topicCount(topics, null)).toBe(0);
  });
  it("returns 0 for empty topic list", () => {
    expect(topicCount([], "ml")).toBe(0);
  });
});

describe("relatedTopics", () => {
  const related: Related[] = Array.from({ length: 12 }, (_, i) => ({
    topic: `t${i}`,
    score: 12 - i,
  }));

  it("excludes the selected topic and caps at 8", () => {
    const out = relatedTopics(related, "t3");
    expect(out).toHaveLength(8);
    expect(out.some((r) => r.topic === "t3")).toBe(false);
    expect(out[0]?.topic).toBe("t0");
  });
  it("returns up to 8 when nothing is excluded", () => {
    expect(relatedTopics(related, null)).toHaveLength(8);
    expect(relatedTopics(related, "not-present")).toHaveLength(8);
  });
  it("handles null/empty input", () => {
    expect(relatedTopics(null as unknown as Related[], "x")).toEqual([]);
    expect(relatedTopics([], "x")).toEqual([]);
  });
});

describe("radarApi URL builders", () => {
  it("trending builds platform/lang/date params", () => {
    expect(radarApi.trending({ platform: "claude", lang: "ko", date: "2024-01-01", refreshTick: 3 })).toBe(
      "/api/v1/radar/trending?platform=claude&lang=ko&date=2024-01-01&_r=3",
    );
    expect(radarApi.trending({ platform: "claude", lang: "en", refreshTick: 0 })).toBe(
      "/api/v1/radar/trending?platform=claude&lang=en&_r=0",
    );
  });
  it("ranking normalizes non-week periods to month", () => {
    expect(radarApi.ranking({ period: "week", platform: "p", lang: "l", refreshTick: 1 })).toContain("period=week");
    expect(radarApi.ranking({ period: "month", platform: "p", lang: "l", refreshTick: 1 })).toContain("period=month");
  });
  it("topicRepos encodes topic and pins limit=20", () => {
    const url = radarApi.topicRepos({ topic: "ai/ml", platform: "claude", lang: "ko", refreshTick: 2 });
    expect(url).toContain("topic=ai%2Fml");
    expect(url).toContain("limit=20");
    expect(url).toContain("_r=2");
  });
  it("relatedTopics encodes the topic param and pins refreshTick", () => {
    expect(radarApi.relatedTopics("llm agents", 3)).toBe("/api/v1/radar/related-topics?topic=llm+agents&_r=3");
  });
  it("repo encodes the repo name path segment", () => {
    expect(radarApi.repo("owner/re po", "ko")).toBe("/api/v1/radar/repo/owner%2Fre%20po?lang=ko");
  });
  it("static endpoints", () => {
    expect(radarApi.status()).toBe("/api/v1/radar/status");
    expect(radarApi.topics(4)).toBe("/api/v1/radar/topics?_r=4");
    expect(radarApi.run()).toBe("/api/v1/radar/run");
    expect(radarApi.dates("claude", 5)).toBe("/api/v1/radar/dates?platform=claude&_r=5");
  });
});
