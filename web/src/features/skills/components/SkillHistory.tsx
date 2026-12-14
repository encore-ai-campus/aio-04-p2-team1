import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { t } from "../../../i18n";
import { skillsApi, type SkillHistoryResponse, type SkillOpRecord } from "../api";
import { SkillRecovery } from "./SkillRecovery";
import { SkillOperationStatus } from "./SkillOperationStatus";

/** 서버에 보관된 결과만 조회한다. 이력 열람은 로컬 작업을 생성하지 않는다. */
export function SkillHistory({ machineId = "", sourceId, name, recoveryAvailable = true }: {
  machineId?: string; sourceId?: string; name?: string; recoveryAvailable?: boolean;
}) {
  const [cursor, setCursor] = useState("");
  const [recovery, setRecovery] = useState<SkillOpRecord | null>(null);
  const [previous, setPrevious] = useState<string[]>([]);
  const query = useApi<SkillHistoryResponse>(skillsApi.history(machineId, cursor), 10_000);
  const items = (query.data?.items ?? []).filter((op) =>
    (!sourceId || op.payload?.source_id === sourceId) && (!name || op.payload?.name === name));
  return <div>
    <p className="panel-sub">{t("skills.historyStored")}</p>
    {query.loading ? <p role="status">{t("common.loading")}</p> : query.error ?
      <p role="status">{query.status === 403 ? t("skills.op.forbidden") : t("skills.historyFail")}</p> : <>
        {!items.length && <p>{t("skills.historyPageEmpty")}</p>}
        <ul className="skill-history-list">{items.map((op) => <li key={op.id}>
          <strong>{String(op.payload?.name ?? op.op ?? "")}</strong>{" · "}<code>{op.op}</code>{" · "}
          <time>{op.created_at}</time>
          <SkillOperationStatus operation={op} />
          {op.result?.backup_id != null && <p className="panel-sub">{t("skills.recoveryNotice")}</p>}
          {op.result?.manual_review_required === true && <p className="notice">{t("skills.manualReview")}</p>}
          {op.recovery_status_request && <button type="button" disabled={!recoveryAvailable} onClick={() => setRecovery(op)}>{t("skillFlow.recovery")}</button>}
        </li>)}</ul>
      </>}
    {recovery && <SkillRecovery record={recovery} close={() => setRecovery(null)} />}
    <div className="work-controls">
      <button disabled={query.loading || !previous.length} onClick={() => {
        setCursor(previous[previous.length - 1] ?? ""); setPrevious(previous.slice(0, -1));
      }}>{t("skills.historyPrevious")}</button>
      <button disabled={query.loading || query.error || !query.data?.next_cursor} onClick={() => {
        setPrevious([...previous, cursor]); setCursor(query.data?.next_cursor ?? "");
      }}>{t("skills.historyNext")}</button>
    </div>
  </div>;
}
