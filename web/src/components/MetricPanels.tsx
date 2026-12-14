import { t } from "../i18n";
import { Donut, LineChart } from "./charts";
import { useApi } from "../api/hooks";
import { usageApi, type UsageSummary } from "../features/usage/api";
import { hudApi, type HudTokensResponse } from "../features/usage/hud/api";
import { Icon } from "./icons";

const USAGE_POLL = 60000;

const DASH_CHART_COLORS = [
  "#8AEBFF", "#9DCFDA", "#34D399", "#FFB957", "#FFB4AB", "#A0AEB1",
];

function EmptyMetric({ sub }: { sub?: string }) {
  return (
    <div className="metric-empty-box">
      <Icon name="dollar" size={22} />
      <p>{t("mp.empty")}</p>
      {sub && <small>{sub}</small>}
    </div>
  );
}

const dayLabel = (iso: string) => iso.slice(5).replace("-", "/"); // YYYY-MM-DD → MM/DD

/** usage summary의 daily 버킷은 total_tokens를 내려주지 않는다 —
 *  서버 _group_out과 동일하게 수집된 토큰 필드만 합산(null은 0이 아니라 미수집). */
function dayTotalTokens(d: { input_tokens?: number | null; output_tokens?: number | null; cached_tokens?: number | null; total_tokens?: number | null }): number | null {
  if (d.total_tokens != null) return d.total_tokens;
  // cached_tokens는 input_tokens의 부분집합 — 다시 더하면 중복. 입력·출력이 모두
  // 미수집일 때만 캐시 단독 값을 폴백으로 쓴다.
  const parts = [d.input_tokens, d.output_tokens];
  if (parts.some((v) => v != null)) return parts.reduce<number>((a, v) => a + (v ?? 0), 0);
  return d.cached_tokens ?? null;
}

export function ThroughputPanel({ days = 7, usageData }: { days?: number; usageData?: UsageSummary | null }) {
  const { data: fetched } = useApi<UsageSummary>(usageData === undefined ? usageApi.summary(days) : null, USAGE_POLL);
  const data = usageData !== undefined ? usageData : fetched;
  const daily = data?.daily ?? [];
  const hasData = daily.some((d) => (d.records ?? 0) > 0 || dayTotalTokens(d) != null);
  const tokenM = daily.map((d) => {
    const total = dayTotalTokens(d);
    return total == null ? null : total / 1_000_000;
  });
  const max = Math.max(1, ...daily.map((d) => d.records), ...tokenM.map((v) => v ?? 0));
  return <article className="panel metric-panel">
    <header className="panel-head"><h2>{t("mp.throughput")}</h2>
      <div className="chart-legend">
        <span><i style={{ background: "#8AEBFF" }} />{t("mp.legendReqDay")}</span>
        <span><i style={{ background: "#34D399" }} />{t("mp.legendTokDay")}</span>
      </div>
    </header>
    {hasData ? <LineChart labels={daily.map((d) => dayLabel(d.date))} max={max} width={420} height={158}
      formatY={(value) => Math.round(value).toLocaleString()}
      series={[
        {
          name: t("mp.legendReqDay"),
          color: "#8AEBFF",
          values: daily.map((d) => d.records),
          formatPoint: (v) => t("common.countItems", { n: Math.round(v).toLocaleString() }),
        },
        {
          name: t("mp.legendTokDay"),
          color: "#34D399",
          values: tokenM,
          formatPoint: (v) => `${v.toFixed(2)}M (${Math.round(v * 1_000_000).toLocaleString()})`,
        },
      ]} /> : <EmptyMetric />}
  </article>;
}

const MODEL_TOP = 5;

const MODEL_DISPLAY_NAMES: Record<string, string> = {
  "codex-auto-review": "Codex 자동 리뷰",
};

function formatModelName(model: string): string {
  return MODEL_DISPLAY_NAMES[model] ?? model;
}

export function ModelPanel({ days = 30, usageData }: { days?: number; usageData?: UsageSummary | null }) {
  const { data: fetched } = useApi<UsageSummary>(usageData === undefined ? usageApi.summary(days) : null, USAGE_POLL);
  const data = usageData !== undefined ? usageData : fetched;
  // 서버 share는 토큰 비중 — 이 패널은 실제 호출 수가 아닌 수집 기록 기준이다.
  const byModel = [...(data?.by_model ?? [])].sort((a, b) => b.records - a.records);
  const totalRecords = byModel.reduce((acc, m) => acc + m.records, 0);
  const hasData = totalRecords > 0;
  const top = byModel.slice(0, MODEL_TOP);
  const restRecords = byModel.slice(MODEL_TOP).reduce((acc, m) => acc + m.records, 0);
  const shareOf = (records: number) => (totalRecords > 0 ? (records / totalRecords) * 100 : 0);
  const segments = [
    ...top.map((m, i) => ({ name: m.key, pct: shareOf(m.records), color: DASH_CHART_COLORS[i % DASH_CHART_COLORS.length] })),
    ...(restRecords > 0 ? [{ name: t("common.other"), pct: shareOf(restRecords), color: DASH_CHART_COLORS[MODEL_TOP % DASH_CHART_COLORS.length] }] : []),
  ];
  const legend = [
    ...top.map((m, i) => ({ key: m.key, name: formatModelName(m.key), pct: shareOf(m.records), color: DASH_CHART_COLORS[i % DASH_CHART_COLORS.length], count: m.records })),
    ...(restRecords > 0 ? [{ key: "__other__", name: t("common.other"), pct: shareOf(restRecords), color: DASH_CHART_COLORS[MODEL_TOP % DASH_CHART_COLORS.length], count: restRecords }] : []),
  ];
  return <article className="panel metric-panel">
    <header className="panel-head">
      <h2>{t("mp.modelShare")} <small>{t("mp.modelShareSub")}</small></h2>
      {hasData && <small style={{ color: "var(--primary)" }}>{t("common.totalCount", { n: totalRecords.toLocaleString() })}</small>}
    </header>
    {hasData ? <div className="model-body"><Donut segments={segments} size={112} thickness={18}
      centerTop={totalRecords.toLocaleString()} centerBottom="" />
      <ul>{legend.map((m) => <li key={m.key}><i style={{ background: m.color }} /><span title={m.name}>{m.name}</span><span style={{ color: m.color }}>{m.pct.toFixed(1)}% ({m.count.toLocaleString()})</span></li>)}</ul>
    </div> : <EmptyMetric />}
  </article>;
}

export function CostPanel({ days: windowDays = 14, usageData: sharedUsage }: { days?: number; usageData?: UsageSummary | null }) {
  const { data } = useApi<HudTokensResponse>(hudApi.tokens(windowDays), USAGE_POLL * 2);
  const { data: fetchedUsage } = useApi<UsageSummary>(sharedUsage === undefined ? usageApi.summary(windowDays) : null, USAGE_POLL);
  const usageData = sharedUsage !== undefined ? sharedUsage : fetchedUsage;
  const byDay = new Map<string, number>();
  let pricedDays = 0;
  for (const d of data?.daily ?? []) {
    if (d.cost_usd == null) continue;
    const v = Number(d.cost_usd);
    if (!Number.isFinite(v)) continue;
    byDay.set(d.day, (byDay.get(d.day) ?? 0) + v);
    pricedDays += 1;
  }
  if (pricedDays === 0) {
    for (const d of usageData?.daily ?? []) {
      const raw = d.cost_by_currency?.USD;
      if (raw == null) continue;
      const v = Number(raw);
      if (!Number.isFinite(v)) continue;
      byDay.set(d.date, (byDay.get(d.date) ?? 0) + v);
      pricedDays += 1;
    }
  }
  const days = [...byDay.keys()].sort();
  const values = days.map((d) => byDay.get(d) ?? 0);
  const hasData = pricedDays > 0;
  const totalUsd = values.reduce((acc, v) => acc + v, 0);
  const max = Math.max(0.01, ...values) * 1.15;
  return <article className="panel metric-panel">
    <header className="panel-head">
      <h2>{t("mp.costTrend")} <small>(USD)</small></h2>
      <small>${hasData ? totalUsd.toFixed(2) : "0.00"}</small>
    </header>
    {hasData ? <LineChart labels={days.map(dayLabel)} max={max} width={420} height={158}
      formatY={(value) => `$${value >= 100 ? Math.round(value) : value.toFixed(value >= 10 ? 1 : 2)}`}
      series={[{ name: "USD", color: "#8AEBFF", values }]}
    /> : <EmptyMetric sub={t("mp.costEmptySub")} />}
  </article>;
}
