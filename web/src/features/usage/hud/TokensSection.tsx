import { useEffect, useState } from "react";
import { useApi } from "../../../api/hooks";
import { fmtTokens } from "../../../components/common";
import { StackedBars } from "../../../components/charts";
import { t } from "../../../i18n";
import { hudApi, HUD_SLOW_POLL_MS, type HudProvider, type HudTokensResponse } from "./api";
import { fmtUsd, hudChartSeries, hudModelBreakdown } from "./model";

const TOKEN_DAYS = 14;

/** 14일 토큰/비용 스택 차트 + 모델별 브레이크다운 + Today/7D/30D 합계.
 *  UsageChart·modelBreakdown의 phosphor-hud 포팅. */
export function TokensSection({
  providers,
  costDefault = false,
}: {
  providers: HudProvider[];
  /** prefs.chart_cost — 설정이 켜져 있으면 비용 모드로 시작한다. */
  costDefault?: boolean;
}) {
  const { data, loading, error } = useApi<HudTokensResponse>(
    hudApi.tokens(TOKEN_DAYS),
    HUD_SLOW_POLL_MS,
  );
  const [mode, setMode] = useState<"tokens" | "cost">(costDefault ? "cost" : "tokens");
  // prefs가 늦게 도착하면(최초 폴링) 기본값을 한 번 반영한다.
  useEffect(() => {
    if (costDefault) setMode("cost");
  }, [costDefault]);

  const colorOf = (source: string) => {
    const p = providers.find((x) => x.provider === source || x.instance === source);
    return p?.info.color_hex || undefined;
  };
  const { labels, series } = hudChartSeries(data?.daily ?? [], mode, colorOf);
  const models = hudModelBreakdown(data?.daily ?? []);
  const summary = data?.summary;

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>
          {t("usage.hud.tokensTitle")}{" "}
          <small>{t(mode === "cost" ? "usage.hud.tokensCostSub" : "usage.hud.tokensSub", { n: TOKEN_DAYS })}</small>
        </h2>
        <div className="work-controls" role="tablist" aria-label={t("usage.hud.chartModeAria")}>
          <button aria-pressed={mode === "tokens"} onClick={() => setMode("tokens")}>
            {t("usage.hud.tokensMode")}
          </button>
          <button aria-pressed={mode === "cost"} onClick={() => setMode("cost")}>
            {t("usage.hud.costMode")}
          </button>
        </div>
      </header>
      <div className="panel-body">
        {loading && !data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : error && !data ? (
          <p className="empty" role="status">{t("usage.hud.tokensFail")}</p>
        ) : !data?.daily?.length ? (
          <p className="empty">{t("usage.hud.tokensEmpty")}</p>
        ) : (
          <>
            <StackedBars
              labels={labels}
              series={series}
              formatY={mode === "cost" ? (v) => `$${v.toFixed(2)}` : fmtTokens}
            />
            <ul className="usage-legend usage-stack-legend">
              {series.map((s) => (
                <li key={s.id}>
                  <i className="usage-swatch" style={{ background: s.color }} />
                  {s.name}
                </li>
              ))}
            </ul>
            {summary && (
              <div className="hud-summary">
                <SummaryCell label={t("usage.hud.today")} bucket={summary.today} mode={mode} />
                <SummaryCell label={t("usage.hud.week7")} bucket={summary.week7} mode={mode} />
                <SummaryCell label={t("usage.hud.month30")} bucket={summary.month30} mode={mode} />
              </div>
            )}
            {models.length > 0 && (
              <table className="usage-table hud-model-table">
                <thead>
                  <tr>
                    <th>{t("runs.f.model")}</th>
                    <th className="num">{t("usage.th.totalTokens")}</th>
                    <th className="num">{t("usage.hud.th.cost")}</th>
                    <th className="num">{t("usage.hud.th.unpriced")}</th>
                  </tr>
                </thead>
                <tbody>
                  {models.slice(0, 8).map((m) => (
                    <tr key={m.model}>
                      <td>{m.model}</td>
                      <td className="num">{fmtTokens(m.tokens)}</td>
                      <td className="num">{fmtUsd(m.cost.toFixed(4))}</td>
                      <td className="num">{m.unpriced ? fmtTokens(m.unpriced) : "–"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function SummaryCell({
  label,
  bucket,
  mode,
}: {
  label: string;
  bucket: { tokens?: number; cost_usd?: string | null } | undefined;
  mode: "tokens" | "cost";
}) {
  const value =
    mode === "cost"
      ? fmtUsd(bucket?.cost_usd)
      : fmtTokens(bucket?.tokens ?? null);
  return (
    <div className="hud-summary-cell">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}
