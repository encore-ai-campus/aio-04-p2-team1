import { t } from "../../../i18n";
import type { SkillOpRecord } from "../api";
import { InstallFailureNotice } from "./InstallConflictNotice";
import { isTargetExists } from "../installConflict";

export function SkillOperationStatus({ operation }: { operation?: SkillOpRecord }) {
  if (!operation) return null;
  const state = operation.status === "submitting" ? "submitting" : operation.status === "failed" ? "failed" : operation.status === "unknown" ? "unknown" : operation.completed === true
    ? "completed" : operation.status === "done" ? "awaiting_inventory"
    : operation.status === "running" ? "running" : "queued";
  return <><span role="status" className="skill-operation-status">
    <span className={`pill ${state === "failed" ? "danger" : state === "completed" ? "online" : "waiting"}`}>
      {t(operation.op === "uninstall" && state === "queued" ? "skills.delete.queued" : state === "completed" && operation.inventory_state === "not_required" ? "skillFlow.checkCompleted" : `skills.operation.${state}`)}
    </span>
    {operation.error && <span>{operation.error}</span>}
    {operation.result?.backup_id != null && <span>{t("skills.backupId")}: {String(operation.result.backup_id)}</span>}
  </span>
    {operation.status === "failed" && ["install", "install_git", "upload"].includes(operation.op ?? "") &&
      <InstallFailureNotice result={isTargetExists(operation.result) ? operation.result : operation.error} machineId={operation.machine_id}
        name={typeof operation.payload?.name === "string" ? operation.payload.name : undefined} />}
  </>;
}
