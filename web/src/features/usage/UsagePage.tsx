import { useApi } from "../../api/hooks";
import { useState } from "react";
import { fmtTime, fmtTokens } from "../../components/common";
import { LineChart, Donut, StackedBars } from "../../components/charts";
import { Icon } from "../../components/icons";
import { t } from "../../i18n";
import { usageApi, USAGE_POLL_MS, type UsageDay, type UsageSummary } from "./api";
import HudPage from "./hud/HudPage";
import { hudApi, type HudTokensResponse } from "./hud/api";
import { fmtUsd } from "./hud/model";
import {
  dailyChart,
  donutSegments,
  freshInputTokens,
  fmtCost,
  providerColorMap,
  stackSeries,
  tokenTotal,
} from "./model";

const DAY_OPTIONS = [7, 30, 90] as const;

export default function UsagePage() {
  const [tab, setTab] = useState<"aggregate" | "hud">("aggregate");
  const [days, setDays] = useState<number>(30);
  const [groupMode, setGroupMode] = useState<"tool" | "model_provider">("tool");
  const { data, loading, error, status } = useApi<UsageSummary>(
    tab === "aggregate" ? usageApi.summary(days) : null,
    USAGE_POLL_MS,
  );
  // 비용 폴백용 — usage_records.estimated_cost는 보고한 실행만 채워져
  // '–'로 나오는 경우가 많다. HUD 토큰 뷰는 서버 가격표로 USD를 계산하므로
  // 같은 기간의 대체 수치를 여기서 함께 가져온다(쿼터 화면과 동일 출처).
  const hudTokens = useApi<HudTokensResponse>(
    tab === "aggregate" ? hudApi.tokens(days) : null,
    USAGE_POLL_MS,
  );

  if (status === 401 || status === 403) {
    return (
      <div className="page-head">
        <h1>{t("usage.titlePre")}<em>{t("usage.titleEm")}</em>{t("usage.titlePost")}</h1>
        <p className="notice" role="status">
          {t("usage.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("usage.loginPost")}
        </p>
      </div>
    );
  }

  const totals = data?.totals;
  // 일별 HUD 비용 — cost_usd가 기록된 행만 합산한다(null은 미가격이지
  // 0원이 아니므로 0으로 합산하면 "$0.00"으로 오표시된다).
  const hudCostByDay = new Map<string, number>();
  for (const d of hudTokens.data?.daily ?? []) {
    if (d.cost_usd == null) continue;
    const v = Number(d.cost_usd);
    if (!Number.isFinite(v)) continue;
    hudCostByDay.set(d.day, (hudCostByDay.get(d.day) ?? 0) + v);
  }
  const hudWindowCost = [...hudCostByDay.values()].reduce((a, b) => a + b, 0);
  const hasRecordedCost = totals ? Object.keys(totals.cost_by_currency).length > 0 : false;
  const estCostValue = hasRecordedCost
    ? fmtCost(totals!.cost_by_currency)
    : hudCostByDay.size > 0
      ? fmtUsd(hudWindowCost)
      : "–";
  const estCostSub = hasRecordedCost
    ? t("usage.costSrcRecorded", { days: data?.days ?? days })
    : t("usage.costSrcHud", { days: data?.days ?? days });
  /** 일별 표의 비용 셀 — 기록된 estimated_cost가 없으면 같은 날의
   *  HUD 가격표 추정치(USD)로 대체한다. */
  const dayCost = (d: UsageDay): string => {
    const recorded = fmtCost(d.cost_by_currency);
    if (recorded !== "–") return recorded;
    const hud = hudCostByDay.get(d.date);
    return hud != null ? fmtUsd(hud) : "–";
  };
  const daily = data?.daily ?? [];
  const { labels, inputSeries, outputSeries, maxTokens } = dailyChart(daily);
  const totalTokens = totals ? tokenTotal(totals) : 0;
  const donutSegs = totals ? donutSegments(totals) : [];

  const byProvider = data?.by_provider ?? [];
  const byModelProvider = data?.by_model_provider ?? [];
  const activeProviders = groupMode === "model_provider" && byModelProvider.length > 0 ? byModelProvider : byProvider;
  const byModel = data?.by_model ?? [];
  const providerDaily = data?.providers_daily ?? [];
  const trend = data?.trend;
  const provColor = providerColorMap(byProvider);
  const { labels: stackLabels, series: stackSeriesList } = stackSeries(byProvider, providerDaily);

  return (
    <>
      <div className="page-head">
        <h1>{t("usage.titlePre")}<em>{t("usage.titleEm")}</em>{t("usage.titlePost")}</h1>
        <p>{t("usage.desc")}</p>
      </div>

      <div className="skills-tabs usage-tabs" role="group" aria-label={t("usage.tabAria")}>
        <button
          aria-pressed={tab === "aggregate"}
          onClick={() => setTab("aggregate")}
        >
          {t("usage.tabAggregate")}
        </button>
        <button
          aria-pressed={tab === "hud"}
          onClick={() => setTab("hud")}
        >
          {t("usage.tabHud")}
        </button>
      </div>

      {tab === "hud" ? (
        <HudPage />
      ) : (
      <>
      <div className="usage-controls">
        <div className="work-controls" role="tablist" aria-label={t("usage.periodAria")}>
          {DAY_OPTIONS.map((d) => (
            <button
              key={d}
              className={days === d ? "selected" : ""}
              onClick={() => setDays(d)}
              aria-pressed={days === d}
            >
              {t("usage.days", { d })}
            </button>
          ))}
        </div>
        {data && <small className="usage-since">{t("usage.since", { since: data.since })}</small>}
      </div>

      {data?.meta && (
        <p className="usage-since">
          {t("usage.metaLine", {
            days: data.meta.days,
            records: data.meta.record_count,
            last: fmtTime(data.meta.last_collected_at),
          })}
          {data.meta.missing_model_count + data.meta.missing_provider_count + data.meta.missing_cost_count > 0
            ? ` · ${t("usage.metaMissing", {
              model: data.meta.missing_model_count,
              provider: data.meta.missing_provider_count,
              cost: data.meta.missing_cost_count,
            })}`
            : ""}
        </p>
      )}

      {loading && !data ? (
        <p className="empty" role="status">{t("common.loading")}</p>
      ) : error && !data ? (
        <p className="empty" role="status">{t("usage.listFail")}</p>
      ) : !totals || totals.records === 0 ? (
        <section className="panel">
          <div className="panel-body">
            <p className="empty">
              {t("usage.emptyDays", { days })}
            </p>
          </div>
        </section>
      ) : (
        <>
          <section className="kpi-grid kpi-grid-6" aria-label={t("usage.kpiAria")}>
            <KpiCard icon="message" tone="blue" label={t("usage.inputTokens")} value={fmtTokens(totals.input_tokens)} />
            <KpiCard icon="spark" tone="purple" label={t("usage.outputTokens")} value={fmtTokens(totals.output_tokens)} />
            <KpiCard icon="refresh" tone="green" label={t("usage.cacheTokens")} value={fmtTokens(totals.cached_tokens)} />
            <KpiCard icon="dollar" tone="purple" label={t("usage.estCost")} value={estCostValue}
              sub={estCostValue === "–" ? undefined : estCostSub} />
            <KpiCard icon="layers" tone="cyan" label={t("usage.records")} value={String(totals.records)} />
            <KpiCard
              icon="calendar"
              tone="blue"
              label={t("usage.period")}
              value={t("usage.days", { d: data!.days })}
            />
          </section>

          {trend && trend.observed_days > 0 && (
            <section className="panel">
              <header className="panel-head">
                <h2>{t("usage.paceTitle")} <small>{t("usage.paceSub", { last: trend.last_days, prev: trend.prev_days })}</small></h2>
              </header>
              <div className="panel-body">
                <div className="usage-pace">
                  <div><span>{t("usage.dailyAvg")}</span><strong>{trend.daily_avg != null ? fmtTokens(Math.round(trend.daily_avg)) : "–"}</strong></div>
                  <div>
                    <span>{t("usage.vsPrev")}</span>
                    <strong>
                      {trend.delta_pct != null
                        ? `${trend.delta_pct > 0 ? "+" : ""}${trend.delta_pct}%`
                        : "–"}
                    </strong>
                  </div>
                  <div><span>{t("usage.monthProj")}</span><strong>{trend.month_projection != null ? fmtTokens(trend.month_projection) : "–"}</strong></div>
                  <div><span>{t("usage.observedDays")}</span><strong>{t("usage.daysCount", { n: trend.observed_days })}</strong></div>
                </div>
              </div>
            </section>
          )}

          <div className="usage-grid">
            <section className="panel">
              <header className="panel-head">
                <h2>{t("usage.dailyFlow")} <small>{t("usage.dailyFlowSub")}</small></h2>
              </header>
              <div className="panel-body">
                <LineChart
                  labels={labels}
                  max={maxTokens}
                  formatY={fmtTokens}
                  series={[
                    { name: t("usage.legendIn"), color: "#099fff", values: inputSeries },
                    { name: t("usage.legendOut"), color: "#ce7ff3", values: outputSeries },
                  ]}
                />
              </div>
            </section>
            <section className="panel">
              <header className="panel-head"><h2>{t("usage.donutTitle")}</h2></header>
              <div className="panel-body usage-donut-wrap">
                <Donut
                  segments={donutSegs}
                  centerTop={totalTokens ? fmtTokens(totalTokens) : "–"}
                  centerBottom={t("usage.donutCenter")}
                />
                <ul className="usage-legend">
                  <li><i className="usage-swatch" style={{ background: "#099fff" }} />{t("usage.legendFreshIn")} {fmtTokens(freshInputTokens(totals))}</li>
                  <li><i className="usage-swatch" style={{ background: "#ce7ff3" }} />{t("usage.legendOut")} {fmtTokens(totals.output_tokens)}</li>
                  <li><i className="usage-swatch" style={{ background: "#00dd9c" }} />{t("usage.legendCache")} {fmtTokens(totals.cached_tokens)}</li>
                </ul>
              </div>
            </section>
          </div>

          {(byProvider.length > 0 || byModelProvider.length > 0) && (
            <section className="panel">
              <header className="panel-head">
                <h2>{t("usage.providerTitle")} <small>{t("usage.providerSub", { n: activeProviders.length })}</small></h2>
                {byModelProvider.length > 0 && (
                  <div className="view-switch" role="group" aria-label={t("usage.providerTitle")}>
                    <button
                      type="button"
                      aria-pressed={groupMode === "tool"}
                      onClick={() => setGroupMode("tool")}
                    >
                      {t("usage.groupByTool")}
                    </button>
                    <button
                      type="button"
                      aria-pressed={groupMode === "model_provider"}
                      onClick={() => setGroupMode("model_provider")}
                    >
                      {t("usage.groupByModelProvider")}
                    </button>
                  </div>
                )}
              </header>
              <div className="panel-body">
                <table className="usage-table">
                  <thead>
                    <tr>
                      <th>{t("usage.th.aiService")}</th>
                      <th>{t("usage.th.totalTokens")}</th>
                      <th>{t("usage.th.input")}</th>
                      <th>{t("usage.th.output")}</th>
                      <th>{t("usage.th.cache")}</th>
                      <th>{t("usage.th.cost")}</th>
                      <th className="num">{t("usage.th.share")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {activeProviders.map((p) => (
                      <tr key={p.key}>
                        <td>
                          <span className="usage-provider">
                            <i className="usage-swatch" style={{ background: provColor.get(p.key) }} />
                            {p.label}
                            {p.family && p.family !== p.key ? <small>{p.family}</small> : null}
                          </span>
                        </td>
                        <td>{fmtTokens(p.total_tokens ?? null)}</td>
                        <td>{fmtTokens(p.input_tokens)}</td>
                        <td>{fmtTokens(p.output_tokens)}</td>
                        <td>{fmtTokens(p.cached_tokens)}</td>
                        <td>{fmtCost(p.cost_by_currency)}</td>
                        <td className="num">
                          {p.share != null ? (
                            <span className="usage-share">
                              <span className="usage-share-track">
                                <i style={{ width: `${Math.min(100, p.share * 100)}%` }} />
                              </span>
                              {(p.share * 100).toFixed(1)}%
                            </span>
                          ) : "–"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {byModel.length > 0 && (
            <section className="panel">
              <header className="panel-head">
                <h2>{t("usage.modelTitle")} <small>{t("usage.modelSub", { n: byModel.length })}</small></h2>
              </header>
              <div className="panel-body">
                <table className="usage-table">
                  <thead>
                    <tr>
                      <th>{t("runs.f.model")}</th>
                      <th>{t("usage.th.totalTokens")}</th>
                      <th>{t("usage.th.input")}</th>
                      <th>{t("usage.th.output")}</th>
                      <th>{t("usage.th.cache")}</th>
                      <th>{t("usage.th.cost")}</th>
                      <th className="num">{t("usage.th.share")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {byModel.map((m) => (
                      <tr key={m.key}>
                        <td>{m.key ? m.key : t("common.unknown")}</td>
                        <td>{fmtTokens(m.total_tokens ?? null)}</td>
                        <td>{fmtTokens(m.input_tokens)}</td>
                        <td>{fmtTokens(m.output_tokens)}</td>
                        <td>{fmtTokens(m.cached_tokens)}</td>
                        <td>{fmtCost(m.cost_by_currency)}</td>
                        <td className="num">
                          {m.share != null ? `${(m.share * 100).toFixed(1)}%` : "–"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          {stackSeriesList.length > 0 && (
            <section className="panel">
              <header className="panel-head">
                <h2>{t("usage.dailyProvider")} <small>{t("usage.dailyProviderSub", { n: Math.min(5, byProvider.length) })}</small></h2>
              </header>
              <div className="panel-body">
                <StackedBars
                  labels={stackLabels}
                  series={stackSeriesList}
                  formatY={fmtTokens}
                />
                <ul className="usage-legend usage-stack-legend">
                  {stackSeriesList.map((s) => (
                    <li key={s.id}>
                      <i className="usage-swatch" style={{ background: s.color }} />
                      {s.name}
                    </li>
                  ))}
                </ul>
              </div>
            </section>
          )}

          <section className="panel">
            <header className="panel-head">
              <h2>{t("usage.detailTitle")} <small>{t("usage.detailSub", { n: daily.length })}</small></h2>
            </header>
            <div className="panel-body">
              <table className="usage-table">
                <thead>
                  <tr>
                    <th>{t("usage.th.dateUtc")}</th>
                    <th>{t("usage.th.records")}</th>
                    <th>{t("usage.th.input")}</th>
                    <th>{t("usage.th.output")}</th>
                    <th>{t("usage.th.cache")}</th>
                    <th>{t("usage.th.cost")}</th>
                  </tr>
                </thead>
                <tbody>
                  {[...daily].reverse().map((d) => (
                    <tr key={d.date}>
                      <td>{d.date}</td>
                      <td>{d.records}</td>
                      <td>{fmtTokens(d.input_tokens)}</td>
                      <td>{fmtTokens(d.output_tokens)}</td>
                      <td>{fmtTokens(d.cached_tokens)}</td>
                      <td>{dayCost(d)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
      </>
      )}
    </>
  );
}

function KpiCard({
  icon,
  tone,
  label,
  value,
  sub,
}: {
  icon: "message" | "spark" | "refresh" | "dollar" | "layers" | "calendar";
  tone: string;
  label: string;
  value: string;
  /** 비용처럼 출처·기간 설명이 필요한 카드의 보조 문구. */
  sub?: string;
}) {
  return (
    <article className={`kpi-card ${tone}`}>
      <Icon name={icon} size={33} />
      <div>
        <div className="kpi-label">{label}</div>
        <div className="kpi-value">{value}</div>
        {sub ? <small>{sub}</small> : null}
      </div>
    </article>
  );
}
