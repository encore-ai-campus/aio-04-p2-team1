import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { fmtTokens } from "../../../components/common";
import { t } from "../../../i18n";
import { hudApi, HUD_SLOW_POLL_MS, type HudDevStatsResponse } from "./api";
import { fmtUsd } from "./model";

/** DevStats 스트립 — PR/커밋 today·7d·30d, 주간 속도, LinearB 티어,
 *  ROI·PR당 비용/토큰/가치. phosphor-hud DevStatsView 포팅.
 *  클릭 시 상세 수치 팝오버를 펼친다. */
export function DevStatsStrip() {
  const { data, loading, error } = useApi<HudDevStatsResponse>(hudApi.devstats(), HUD_SLOW_POLL_MS);
  const [open, setOpen] = useState(false);

  const ds = data?.devstats;
  const problem = data?.problem ?? null;
  const eff = ds?.efficiency;

  if (loading && !data) {
    return (
      <section className="panel">
        <div className="panel-body"><p className="empty" role="status">{t("common.loading")}</p></div>
      </section>
    );
  }
  if ((error && !data) || problem || !ds) {
    return (
      <section className="panel">
        <div className="panel-body">
          <p className="empty">{problem ?? t("usage.hud.devstatsFail")}</p>
        </div>
      </section>
    );
  }

  const num = (v: number | null | undefined) => (v == null ? "–" : String(v));
  const weekly = (v: number | null | undefined) => (v == null ? "–" : v.toFixed(1));

  return (
    <section className="panel hud-devstats">
      <button
        type="button"
        className="hud-devstats-head"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <h2>
          {t("usage.hud.devstatsTitle")}{" "}
          {ds.login && <small>@{ds.login}</small>}
        </h2>
        <span className="hud-devstats-summary">
          <span><b>{num(ds.merged_today)}</b> {t("usage.hud.mergedToday")}</span>
          <span><b>{num(ds.commits_today)}</b> {t("usage.hud.commitsToday")}</span>
          <span><b>{weekly(ds.prs_per_week)}</b> {t("usage.hud.prsWeek")}</span>
          {ds.placement?.label && <span className="hud-tier">{ds.placement.label}</span>}
          {eff?.roi != null && <span>ROI <b>{eff.roi.toFixed(2)}</b></span>}
        </span>
        <span className={`hud-caret${open ? " open" : ""}`}>▸</span>
      </button>
      {open && (
        <div className="panel-body hud-devstats-detail">
          <div className="hud-devstats-grid">
            <StatGroup title={t("usage.hud.grpMerged")} rows={[
              [t("usage.hud.today"), num(ds.merged_today)],
              [t("usage.hud.d7"), num(ds.merged_7)],
              [t("usage.hud.d30"), num(ds.merged_30)],
            ]} />
            <StatGroup title={t("usage.hud.grpOpened")} rows={[
              [t("usage.hud.today"), num(ds.opened_today)],
              [t("usage.hud.d7"), num(ds.opened_7)],
              [t("usage.hud.d30"), num(ds.opened_30)],
            ]} />
            <StatGroup title={t("usage.hud.grpCommits")} rows={[
              [t("usage.hud.today"), num(ds.commits_today)],
              [t("usage.hud.d7"), num(ds.commits_7)],
              [t("usage.hud.d30"), num(ds.commits_30)],
              [t("usage.hud.localCommits"), num(ds.local_commits_7)],
            ]} />
            <StatGroup title={t("usage.hud.grpEfficiency")} rows={[
              [t("usage.hud.prsWeek"), weekly(ds.prs_per_week)],
              [t("usage.hud.roi"), eff?.roi != null ? eff.roi.toFixed(2) : "–"],
              [t("usage.hud.costPerPr"), eff?.cost_per_pr != null ? fmtUsd(eff.cost_per_pr) : "–"],
              [t("usage.hud.tokensPerPr"), eff?.tokens_per_pr != null ? fmtTokens(Math.round(eff.tokens_per_pr)) : "–"],
              [t("usage.hud.valuePerPr"), eff?.value_per_pr != null ? fmtUsd(eff.value_per_pr) : "–"],
              [t("usage.hud.apiValue"), eff?.api_value_usd != null ? fmtUsd(eff.api_value_usd) : "–"],
              [t("usage.hud.spend"), eff?.spend_usd != null ? fmtUsd(eff.spend_usd) : "–"],
            ]} />
          </div>
          {ds.placement?.label && (
            <p className="hud-tier-detail">
              {t("usage.hud.placement")}: <strong>{ds.placement.label}</strong>
              {ds.placement.top_percent != null &&
                ` · ${t("usage.hud.topPercent", { n: ds.placement.top_percent })}`}
            </p>
          )}
        </div>
      )}
    </section>
  );
}

function StatGroup({ title, rows }: { title: string; rows: [string, string][] }) {
  return (
    <div className="hud-stat-group">
      <h3>{title}</h3>
      <dl>
        {rows.map(([k, v]) => (
          <div key={k}><dt>{k}</dt><dd>{v}</dd></div>
        ))}
      </dl>
    </div>
  );
}
