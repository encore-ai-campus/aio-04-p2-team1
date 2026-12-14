import { t } from "../../i18n";
import type { ProviderDay, ProviderGroup, UsageBucket, UsageDay } from "./api";

/** UsagePage 순수 로직 — 비용/일자 포맷, 차트 시리즈·도넛 세그먼트 계산. */

/** phosphor-hud의 프로바이더 행 색상 팔레트에 대응하는 순환 색상표. */
export const PROVIDER_COLORS = [
  "#099fff", "#ce7ff3", "#00dd9c", "#e2a354", "#f26d7d",
  "#7cc4ff", "#b78cff", "#5ee0b0", "#ffb27a", "#8be9a8",
];

export function fmtCost(costs: Record<string, string>): string {
  const entries = Object.entries(costs);
  if (!entries.length) return "–";
  return entries
    .map(([cur, v]) => {
      const n = Number(v);
      // 유한·표현 가능 범위 밖 값은 원문 유지 — Number 변환 시
      // 정밀도 손실/지수 표기로 원래 Decimal 값이 왜곡된다.
      const amount =
        Number.isFinite(n) && Math.abs(n) < 1e15 ? n.toFixed(4) : v;
      // 통화 미수집("")은 USD로 간주하지 않고 기호 없이 표시한다.
      return cur ? `${cur} ${amount}` : amount;
    })
    .join(" / ");
}

export function dayLabel(iso: string): string {
  return iso.slice(5).replace("-", "/"); // MM/DD
}

/** 총 토큰 = 입력 + 출력. cached_tokens는 input_tokens의 부분집합(수집기가
 *  캐시 읽기를 포함한 전체 입력을 보낸다)이므로 다시 더하면 중복이다.
 *  입력·출력이 모두 미수집일 때만 캐시 단독 측정값을 폴백으로 쓴다. */
export function tokenTotal(totals: UsageBucket): number {
  if (totals.input_tokens == null && totals.output_tokens == null) {
    return totals.cached_tokens ?? 0;
  }
  return (totals.input_tokens ?? 0) + (totals.output_tokens ?? 0);
}

export interface DonutSegment {
  name: string;
  pct: number;
  color: string;
}

/** 도넛·범례 공용 신규 입력 = 전체 입력 - 캐시 읽기 (미수집 시 null). */
export function freshInputTokens(totals: UsageBucket): number | null {
  if (totals.input_tokens == null) return null;
  return Math.max(0, totals.input_tokens - (totals.cached_tokens ?? 0));
}

export function donutSegments(totals: UsageBucket): DonutSegment[] {
  const total = tokenTotal(totals);
  const cached = totals.cached_tokens ?? 0;
  // 캐시는 입력의 일부 — 겹치지 않도록 입력 조각은 캐시를 뺀 신규 입력만 쓴다.
  const freshInput = freshInputTokens(totals) ?? 0;
  return [
    { name: "input", pct: total ? (freshInput / total) * 100 : 0, color: "#099fff" },
    { name: "output", pct: total ? ((totals.output_tokens ?? 0) / total) * 100 : 0, color: "#ce7ff3" },
    { name: "cached", pct: total ? (cached / total) * 100 : 0, color: "#00dd9c" },
  ].filter((s) => s.pct > 0);
}

export interface DailyChart {
  labels: string[];
  inputSeries: (number | null)[];
  outputSeries: (number | null)[];
  maxTokens: number;
}

export function dailyChart(daily: UsageDay[]): DailyChart {
  const labels = daily.map((d) => dayLabel(d.date));
  const inputSeries = daily.map((d) => d.input_tokens);
  const outputSeries = daily.map((d) => d.output_tokens);
  const maxTokens = Math.max(
    1,
    ...inputSeries.map((v) => v ?? 0),
    ...outputSeries.map((v) => v ?? 0),
  );
  return { labels, inputSeries, outputSeries, maxTokens };
}

/** 프로바이더 key → 순환 팔레트 색상. */
export function providerColorMap(byProvider: ProviderGroup[]): Map<string, string> {
  return new Map(
    byProvider.map((p, i) => [p.key, PROVIDER_COLORS[i % PROVIDER_COLORS.length]]),
  );
}

export interface StackSeries {
  id: string;
  name: string;
  color: string;
  values: number[];
}

/** 상위 5개 프로바이더 + "기타" 스택 시리즈.
 *  시리즈 id는 React key 전용 — provider key/표시명과 무관하게 유일성을 보장. */
export function stackSeries(
  byProvider: ProviderGroup[],
  providerDaily: ProviderDay[],
): { labels: string[]; series: StackSeries[] } {
  const usedIds = new Set<string>();
  const uniqueId = (base: string) => {
    let id = base || "(미확인)";
    while (usedIds.has(id)) id = `_${id}`;
    usedIds.add(id);
    return id;
  };
  const colors = providerColorMap(byProvider);
  const topProviders = byProvider.slice(0, 5);
  const series: StackSeries[] = [
    ...topProviders.map((p) => ({
      id: uniqueId(p.key),
      name: p.label,
      color: colors.get(p.key) ?? "#5a7184",
      values: providerDaily.map((d) => d.tokens[p.key] ?? 0),
    })),
    ...(providerDaily.some((d) => d.other > 0)
      ? [{
          id: uniqueId("__other__"),
          name: t("common.other"),
          color: "#5a7184",
          values: providerDaily.map((d) => d.other),
        }]
      : []),
  ];
  return { labels: providerDaily.map((d) => dayLabel(d.date)), series };
}
