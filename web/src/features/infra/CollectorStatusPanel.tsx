/** 머신 수집기 상태 패널 — spec 009 US3.

GET /api/v1/machines/{id}의 collector_status를 표시한다: 에이전트 버전,
마지막 보고 시각, 소스별 state/sessions/last_error, skill_actions 큐,
서버 계산 staleness(fresh/stale/none) 뱃지. collector_status가 null이면
수동 등록 머신 — '미등록' 안내만 보여준다.
*/

import { dash, fmtTime } from "../../components/common";
import { useApi } from "../../api/hooks";
import { t } from "../../i18n";
import { infraApi, INFRA_POLL_MS, type Machine } from "./api";
import {
  collectorSourceRows,
  SOURCE_STATE_LABELS,
  STALENESS_LABELS,
  stalenessPillClass,
  sourceStatePillClass,
} from "./model";

export function CollectorStatusPanel({ machineId }: { machineId: string }) {
  const detail = useApi<Machine>(infraApi.machineDetail(machineId), INFRA_POLL_MS);
  const status = detail.data?.collector_status ?? null;

  return (
    <section className="panel" aria-label={t("infra.collector.title")}>
      <header className="panel-head">
        <h2>
          {t("infra.collector.title")}{" "}
          <small>{t("infra.collector.sub")}</small>
        </h2>
        {status && (
          <span className={`pill ${stalenessPillClass(status.staleness)}`}>
            {STALENESS_LABELS[status.staleness ?? ""] ?? status.staleness ?? "–"}
          </span>
        )}
      </header>
      <div className="panel-body">
        {detail.loading && !detail.data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : detail.error && !detail.data ? (
          <p className="empty" role="status">{t("infra.collector.loadFail")}</p>
        ) : !status ? (
          <p className="empty">{t("infra.collector.none")}</p>
        ) : (
          <>
            <div className="work-controls" style={{ flexWrap: "wrap", gap: "1rem" }}>
              <span>
                {t("infra.collector.agentVersion")}:{" "}
                <strong>{dash(status.agent_version)}</strong>
              </span>
              <span>
                {t("infra.collector.reportedAt")}: {fmtTime(status.reported_at)}
              </span>
              <span>
                {t("infra.collector.hostLabel")}: {dash(status.host_label)}
              </span>
            </div>

            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("infra.collector.th.source")}</th>
                  <th>{t("infra.collector.th.state")}</th>
                  <th>{t("infra.collector.th.sessions")}</th>
                  <th>{t("infra.collector.th.error")}</th>
                </tr>
              </thead>
              <tbody>
                {collectorSourceRows(status.sources).map((row) => (
                  <tr key={row.key}>
                    <td>{row.key}</td>
                    <td>
                      <span className={`pill ${sourceStatePillClass(row.state)}`}>
                        {SOURCE_STATE_LABELS[row.state] ?? row.state}
                      </span>
                    </td>
                    <td>{row.sessions == null ? "–" : row.sessions}</td>
                    <td style={{ overflowWrap: "anywhere" }}>{dash(row.lastError)}</td>
                  </tr>
                ))}
              </tbody>
            </table>

            <p className="notice" role="status">
              {t("infra.collector.skillActions")}:{" "}
              {t("infra.collector.queue", {
                pending: status.skill_actions?.pending ?? "–",
                running: status.skill_actions?.running ?? "–",
              })}
              {status.skill_actions?.last_error
                ? ` — ${t("infra.collector.lastError")}: ${status.skill_actions.last_error}`
                : ""}
            </p>
          </>
        )}
        {detail.error && detail.data && (
          <p className="notice" role="status">{t("common.staleList")}</p>
        )}
      </div>
    </section>
  );
}
