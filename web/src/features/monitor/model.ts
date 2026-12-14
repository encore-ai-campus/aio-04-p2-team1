import { active, terminal, type Agent } from "../../api/metrics";
import type { EventView, RunView } from "../../api/types";
import { modelOf, RUN_STATUSES } from "../../components/common";
import { localeTag, t } from "../../i18n";

/** MonitorPage 순수 로직 — 기간 필터와 상태/모델/클라이언트/이벤트 집계.
 *  React·fetch 없음. 시간 기준값은 인자로 받아 결정적으로 테스트 가능하다. */

export const PERIODS = {
  "24h": { hours: 24, get label() { return t("monitor.period.24h"); } },
  "7d": { hours: 24 * 7, get label() { return t("monitor.period.7d"); } },
  "30d": { hours: 24 * 30, get label() { return t("monitor.period.30d"); } },
} as const;
export type Period = keyof typeof PERIODS;

export const PALETTE = ["#099fff", "#ce7ff3", "#00dd9c", "#e2a354", "#f26d7d", "#7cc4ff", "#b78cff", "#5ee0b0"];

const HOUR_MS = 3600_000;

export function pct(part: number, total: number): string {
  return total > 0 ? `${((part / total) * 100).toFixed(1)}%` : "–";
}

/** ISO 문자열의 파싱 가능 시각(ms). 파싱 불가/누락은 null — 0으로 위장하지 않는다. */
export function timeMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
}

/** 클라이언트 측 기간 필터 — /runs·/events 엔드포인트에 from/to가 없어
 *  최근 수집 페이지(각 최대 200건) 안에서만 집계한다. */
export function filterRunsByCutoff(runItems: RunView[], cutoff: number): RunView[] {
  return runItems.filter((r) => {
    const t = timeMs(r.last_observed_at || r.updated_at || r.created_at);
    return t != null && t >= cutoff;
  });
}

export function filterEventsByCutoff(eventItems: EventView[], cutoff: number): EventView[] {
  return eventItems.filter((e) => {
    const t = timeMs(e.occurred_at || e.received_at);
    return t != null && t >= cutoff;
  });
}

/** 사용자 필터 — 머신 소유자 귀속. 소유자 없는 머신의 데이터는 특정
 *  사용자 것이 아니므로 전체 보기에서만 보인다. machine이 없는 항목도 마찬가지. */
export function filterByUser<T extends { machine_id?: string | null }>(
  items: T[],
  machineOwners: ReadonlyMap<string, string>,
  userId: string,
): T[] {
  if (!userId) return items;
  return items.filter((item) => {
    const mid = item.machine_id ?? "";
    return mid !== "" && machineOwners.get(mid) === userId;
  });
}

export interface RunSummary {
  totalRuns: number;
  statusCounts: Map<string, number>;
  terminalCount: number;
  failedCount: number;
  cancelledCount: number;
  activeCount: number;
  failureRate: number | null;
  orderedStatuses: string[];
  recentFailed: RunView[];
}

export function summarizeRuns(runItems: RunView[]): RunSummary {
  const totalRuns = runItems.length;
  const statusCounts = new Map<string, number>();
  for (const r of runItems) statusCounts.set(r.status, (statusCounts.get(r.status) ?? 0) + 1);
  const terminalCount = runItems.filter((r) => terminal.has(r.status)).length;
  const failedCount = statusCounts.get("failed") ?? 0;
  const cancelledCount = statusCounts.get("cancelled") ?? 0;
  const activeCount = runItems.filter((r) => active.has(r.status)).length;
  const failureRate = terminalCount > 0 ? failedCount / terminalCount : null;

  const orderedStatuses = [
    ...RUN_STATUSES.filter((s) => statusCounts.has(s)),
    ...[...statusCounts.keys()].filter((s) => !(RUN_STATUSES as readonly string[]).includes(s)),
  ];

  const recentFailed = runItems
    .filter((r) => r.status === "failed" || r.status === "cancelled")
    .sort((a, b) => (timeMs(b.last_observed_at || b.updated_at) ?? 0) - (timeMs(a.last_observed_at || a.updated_at) ?? 0))
    .slice(0, 5);

  return {
    totalRuns, statusCounts, terminalCount, failedCount, cancelledCount,
    activeCount, failureRate, orderedStatuses, recentFailed,
  };
}

export interface ModelAgg {
  total: number;
  completed: number;
  /** 결과를 보고한 run 수(completed+failed) — 성공률의 분모. */
  reported: number;
  terminal: number;
  failed: number;
  lastSeen: string | null;
}

export interface ClientAgg {
  total: number;
  active: number;
  failed: number;
}

export function aggregateByModel(runItems: RunView[]): [string, ModelAgg][] {
  const modelMap = new Map<string, ModelAgg>();
  for (const r of runItems) {
    const key = modelOf(r, t("common.unknown"));
    const agg = modelMap.get(key) ?? { total: 0, completed: 0, reported: 0, terminal: 0, failed: 0, lastSeen: null };
    agg.total += 1;
    if (r.status === "completed") agg.completed += 1;
    if (r.status === "completed" || r.status === "failed") agg.reported += 1;
    if (terminal.has(r.status)) agg.terminal += 1;
    if (r.status === "failed") agg.failed += 1;
    const seen = r.last_observed_at || r.updated_at;
    if (seen && (agg.lastSeen == null || (timeMs(seen) ?? 0) > (timeMs(agg.lastSeen) ?? 0))) agg.lastSeen = seen;
    modelMap.set(key, agg);
  }
  return [...modelMap.entries()].sort((a, b) => b[1].total - a[1].total);
}

export function aggregateByClient(runItems: RunView[]): [string, ClientAgg][] {
  const clientMap = new Map<string, ClientAgg>();
  for (const r of runItems) {
    const key = r.client_name || t("common.unknown");
    const agg = clientMap.get(key) ?? { total: 0, active: 0, failed: 0 };
    agg.total += 1;
    if (active.has(r.status)) agg.active += 1;
    if (r.status === "failed") agg.failed += 1;
    clientMap.set(key, agg);
  }
  return [...clientMap.entries()].sort((a, b) => b[1].total - a[1].total);
}

/** 이벤트 유형 상위 N개 + 전체 건수. */
export function aggregateEventTypes(
  eventItems: EventView[],
  limit = 8,
): { rows: [string, number][]; total: number } {
  const typeCounts = new Map<string, number>();
  for (const e of eventItems) {
    const type = e.type || t("monitor.noType");
    typeCounts.set(type, (typeCounts.get(type) ?? 0) + 1);
  }
  const rows = [...typeCounts.entries()].sort((a, b) => b[1] - a[1]).slice(0, limit);
  return { rows, total: eventItems.length };
}

export interface HourlyEvents {
  counts: number[];
  labels: string[];
}

/** 시간대 히스토그램은 선택 기간과 무관하게 "최근 24시간" 고정 —
 *  occurred_at 우선, 없으면 received_at으로 버킷팅한다.
 *  nowMs 생략 시 호출 시점의 Date.now()를 사용한다. */
export function hourlyEventCounts(eventItems: EventView[], nowMs = Date.now()): HourlyEvents {
  const windowStart = Math.floor(nowMs / HOUR_MS) * HOUR_MS - 23 * HOUR_MS;
  const counts = new Array<number>(24).fill(0);
  for (const e of eventItems) {
    const t = timeMs(e.occurred_at || e.received_at);
    if (t == null || t < windowStart || t > nowMs) continue;
    counts[Math.min(23, Math.floor((t - windowStart) / HOUR_MS))] += 1;
  }
  const labels = counts.map((_, i) => {
    const d = new Date(windowStart + i * HOUR_MS);
    return i % 3 === 0
      ? d.toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit", hour12: false })
      : "";
  });
  return { counts, labels };
}

export function aggregateAgentStates(agentItems: Agent[]): [string, number][] {
  const agentStateCounts = new Map<string, number>();
  for (const a of agentItems) {
    const key = a.connection_state || t("common.unknown");
    agentStateCounts.set(key, (agentStateCounts.get(key) ?? 0) + 1);
  }
  return [...agentStateCounts.entries()].sort((a, b) => b[1] - a[1]);
}
