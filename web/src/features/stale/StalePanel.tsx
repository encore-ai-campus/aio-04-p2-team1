import { useApi } from "../../api/hooks";
import type { Page, Run } from "../../api/metrics";
import { dash, fmtTime, RUN_STATUS_LABELS, runPillClass } from "../../components/common";
import { Icon } from "../../components/icons";
import { t } from "../../i18n";
import { idleLabel, lastActivityAt, runHref, STALE_AFTER_MINUTES, STALE_POLL_MS, staleApiPath, staleMoreLabel, workLabel } from "./model";

/** 대시보드 정체 작업 큐 — 서버가 ?stale=1로 걸러 준 run만 표시한다.
 *  작업명은 실행 상세 딥링크(#runs?run=...)로 연결한다. */
export default function StalePanel() {
  const { data, loading, error } = useApi<Page<Run>>(staleApiPath(), STALE_POLL_MS);
  const items = data?.items ?? [];
  const more = staleMoreLabel(data);

  return (
    <section className="panel stale-panel">
      <header className="panel-head">
        <h2>{t("stale.title")} <small>{t("stale.sub", { min: STALE_AFTER_MINUTES })}</small></h2>
        <a className="panel-link" href="#runs">{t("stale.all")} <Icon name="arrow" size={15} /></a>
      </header>
      <div className="work-scroll">
        {loading && !data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : error && !data ? (
          <p className="empty" role="status">{t("stale.loadFail")}</p>
        ) : items.length === 0 ? (
          <p className="empty">{t("stale.empty")}</p>
        ) : (
          <table className="usage-table" aria-label={t("stale.title")}>
            <thead>
              <tr>
                <th>{t("work.col.label")}</th>
                <th>{t("work.col.agent")}</th>
                <th>{t("work.col.status")}</th>
                <th>{t("stale.col.activity")}</th>
                <th>{t("stale.col.idle")}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((run) => {
                const activity = lastActivityAt(run);
                return (
                  <tr key={run.id}>
                    <td title={run.id}>
                      <a href={runHref(run.id)}>{workLabel(run)}</a>
                    </td>
                    <td>{dash(run.client_name)}</td>
                    <td>
                      <span className={`pill ${runPillClass(run.status)}`}>
                        {RUN_STATUS_LABELS[run.status] ?? run.status}
                      </span>
                    </td>
                    <td>{fmtTime(activity)}</td>
                    <td>{idleLabel(activity)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        {more && <p className="usage-since">{more}</p>}
        {error && data && <p className="notice" role="status">{t("common.staleList")}</p>}
      </div>
    </section>
  );
}
