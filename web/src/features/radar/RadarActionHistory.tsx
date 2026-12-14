import { fmtTime } from "../../components/common";
import { t } from "../../i18n";
import { SkillRequestState } from "../skills/components/SkillRequestState";
import type { SkillAction } from "./api";

const actionLabels: Record<string, string> = { scan: "radar.scan", install: "radar.install", delete: "radar.delete" };
const statusLabels: Record<string, string> = {
  queued: "radar.actionQueued", running: "radar.actionRunning", succeeded: "radar.actionSucceeded",
  failed: "radar.actionFailed", cancelled: "radar.actionCancelled",
};

export function RadarActionHistory({ items, repo, machineId, loading, error, status }: {
  items: SkillAction[]; repo: string; machineId: string; loading: boolean; error: boolean; status?: number;
}) {
  const shown = items.filter((item) => item.repo_full_name === repo && (!machineId || item.machine_id === machineId));
  return <section className="radar-history">
    <h3>{t("radarDetail.tab.history")}</h3>
    <p className="panel-sub">{t("skills.historyStored")} {t("skills.historyRecent")}</p>
    <SkillRequestState loading={loading} error={error} status={status} />
    {!loading && !error && (!shown.length ? <p className="radar-content-empty">{t("radarDetail.historyEmpty")}</p>
      : <ol className="radar-history-list">{shown.map((item) => <li key={item.id}>
        <div className="radar-history-row">
          <strong>{actionLabels[item.action] ? t(actionLabels[item.action]) : item.action}</strong>
          <span className={`pill ${item.status === "failed" ? "danger" : item.status === "succeeded" ? "online" : "waiting"}`}>
            {statusLabels[item.status] ? t(statusLabels[item.status]) : item.status}</span>
          <time dateTime={item.created_at}>{fmtTime(item.created_at)}</time>
        </div>
        <p className="panel-sub">{t("radarUi.actionTarget")}: <code>{item.machine_id}</code></p>
        {item.error && <p role="status" className="notice">{item.error}</p>}
        <details><summary>{t("radarDetail.technicalDetails")}</summary><code>{item.id}</code></details>
      </li>)}</ol>)}
  </section>;
}
