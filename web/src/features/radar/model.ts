import type { ApiState } from "../../api/hooks";
import type {
  ItemList,
  Period,
  RadarItem,
  RadarRepoDetail,
  Related,
  Topic,
} from "./api";

/** SkillRadar 순수 로직 — 항목 표시명/링크/스타·라이선스 포맷,
 *  목록 소스 선택, 분류·최소스타 필터, 관련 주제 선별. */

export const FALLBACK_PLATFORMS = ["claude", "chatgpt", "gemini"];

export const name = (it: RadarItem | RadarRepoDetail): string => it.repo_full_name || it.repo || "";
export function searchRadarItems(items: RadarItem[], search: string): RadarItem[] {
  const needle = search.trim().toLowerCase();
  return items.filter((item) => `${name(item)} ${item.description ?? ""} ${(item.summary ?? []).join(" ")}`
    .toLowerCase().includes(needle));
}
export const link = (it: RadarItem | RadarRepoDetail): string => it.repo_url || it.url || "";
export const safeHttp = (u: string) => (/^https?:\/\//.test(u) ? u : "");
export const fmtStars = (n?: number | null) => {
  const v = n || 0;
  return v >= 1000 ? `${(v / 1000).toFixed(1).replace(/\.0$/, "")}k` : String(v);
};
const LICENSE_SHORT: Record<string, string> = {
  "Apache-2.0": "Apache-2.0", MIT: "MIT", "BSD-2-Clause": "BSD-2", "BSD-3-Clause": "BSD-3",
  "GPL-3.0": "GPL-3", "GPL-2.0": "GPL-2", "AGPL-3.0": "AGPL-3", "MPL-2.0": "MPL-2.0",
  ISC: "ISC", Unlicense: "Unlicense", "CC0-1.0": "CC0", "0BSD": "0BSD",
};
export const licenseShort = (l?: string) => {
  if (!l) return "";
  if (LICENSE_SHORT[l]) return LICENSE_SHORT[l];
  const g = l.match(/^GPL-(\d+\.0)/);
  if (g) return `GPL-${g[1]}`;
  const b = l.match(/^BSD-(\d)-Clause/);
  if (b) return `BSD-${b[1]}`;
  return l.length > 12 ? l.slice(0, 12) : l;
};

export interface ListQueries {
  topicReposQ: ApiState<ItemList>;
  trendingQ: ApiState<ItemList>;
  rankingQ: ApiState<ItemList>;
}

/** 현재 뷰(repo 상세/주제/기간)에 해당하는 목록 쿼리 상태를 고른다. */
export function pickListQuery(
  topic: string | null,
  period: Period,
  queries: ListQueries,
): ApiState<ItemList> {
  return topic ? queries.topicReposQ : period === "daily" ? queries.trendingQ : queries.rankingQ;
}

/** 목록에 표시할 원본 항목 — repo 상세/주제/기간별 소스를 고른다. */
export function rawItems(
  repoName: string | null,
  topic: string | null,
  period: Period,
  queries: ListQueries,
): RadarItem[] {
  if (repoName) return [];
  if (topic) return queries.topicReposQ.data?.items ?? [];
  return period === "daily"
    ? (queries.trendingQ.data?.items ?? [])
    : (queries.rankingQ.data?.items ?? []);
}

/** 분류·최소 스타 클라이언트 필터. */
export function filterItems(items: RadarItem[], taxFilter: string, minStars: number): RadarItem[] {
  return items.filter((it) => (taxFilter === "all" || it.taxonomy === taxFilter) && (it.stars || 0) >= minStars);
}

export function topicCount(topics: Topic[], topic: string | null): number {
  return topic ? (topics.find((x) => x.topic === topic)?.count ?? 0) : 0;
}

/** 선택 주제를 제외한 관련 주제 상위 8개. */
export function relatedTopics(related: Related[], topic: string | null): Related[] {
  return (related ?? []).filter((r) => r.topic !== topic).slice(0, 8);
}

/** Bound publication lookups by popularity, never alphabetical repository names. */
export function publicationRepos(items: {repo?:string;repo_full_name?:string;stars?:number}[],limit=40):string[] {
 const stars=new Map<string,number>();
 for(const item of items){const repo=item.repo_full_name || item.repo;if(repo)stars.set(repo,Math.max(stars.get(repo)??0,item.stars??0));}
 return [...stars].sort((a,b)=>b[1]-a[1] || a[0].localeCompare(b[0])).slice(0,limit).map(([repo])=>repo);
}
