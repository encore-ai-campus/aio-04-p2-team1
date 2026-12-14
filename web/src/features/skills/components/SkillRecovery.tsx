import { useEffect, useRef, useState } from "react";
import { useApi } from "../../../api/hooks";
import { Modal, FieldTable } from "../../../components/common";
import { t } from "../../../i18n";
import { createSkillOp, waitSkillOp, skillOpSettled, skillsApi, type SkillOpRecord, type SkillsResponse } from "../api";
import { blockLabel, skillUiError } from "../publication";
import { SkillOperationStatus } from "./SkillOperationStatus";
import { SkillRequestState } from "./SkillRequestState";

/** Checking recovery is an explicit collector command; opening this dialog only reads inventory. */
export function SkillRecovery({ record, close }: { record: SkillOpRecord; close: () => void }) {
  const template = record.recovery_status_request;
  const inventory = useApi<SkillsResponse>(template ? skillsApi.list({ machineId: template.machine_id }) : null, 10_000);
  const [operation, setOperation] = useState<SkillOpRecord>();
  const [verified, setVerified] = useState<SkillOpRecord>();
  const [busy, setBusy] = useState(false);
  const [locked, setLocked] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [message, setMessage] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => { controller.current?.abort(); }, []);
  const available = !!template && !inventory.loading && !inventory.error && inventory.data?.sources?.some((source) =>
    source.id === template.payload.source_id && source.machine_id === template.machine_id && source.reachable === true);
  const validTemplate = !!template && template.op === "recovery_status"
    && template.machine_id === record.machine_id && String(template.payload.operation_id) === String(record.id)
    && template.payload.source_id === record.payload?.source_id;
  const result = verified?.result;
  const restorable = (op?: SkillOpRecord) => op?.status !== "failed" && op?.result?.restore_available === true
    && op.result.backup_state === "ready" && op.result.manual_review_required === false
    && op.result.restore_requires_confirmation === true && op.result.restore_enabled === false
    && typeof op.result.backup_id === "string" && /^[a-f0-9]{32}$/i.test(op.result.backup_id);
  const run = async (restore: boolean) => {
    if (!template || !validTemplate || !available || controller.current || locked || (restore && (!confirm || !restorable(verified)))) return;
    const ctrl = new AbortController(); controller.current = ctrl; setBusy(true); setMessage(""); setConfirm(false);
    let queued: SkillOpRecord | undefined;
    const execute = async (op: "recovery_status" | "restore", payload: Record<string, unknown>) => {
      ctrl.signal.throwIfAborted();
      const created = await createSkillOp(op, { ...payload, machine_id: template.machine_id });
      queued = created;
      if (ctrl.signal.aborted) return created;
      setOperation(created);
      if (created.id == null) throw new Error("Missing operation ID");
      const done = skillOpSettled(created) ? created : await waitSkillOp(created.id, ctrl.signal, setOperation);
      return done;
    };
    try {
      // Recheck integrity and conflicts immediately before an explicitly confirmed restore.
      const checked = await execute("recovery_status", { ...template.payload,
        ...(template.payload.operation_id != null ? { operation_id: String(template.payload.operation_id) } : {}) });
      if (ctrl.signal.aborted) return;
      setVerified(checked); setOperation(checked);
      if (restore) {
        if (!restorable(checked) || checked.result?.backup_id !== result?.backup_id) {
          setMessage(t("skillFlow.recoveryChanged")); return;
        }
        const done = await execute("restore", { source_id: template.payload.source_id, backup_id: checked.result?.backup_id, confirmed: true });
        if (!ctrl.signal.aborted) { setOperation(done); setVerified(undefined); setLocked(true); }
      }
    } catch (error) {
      if (!ctrl.signal.aborted) {
        setMessage(skillUiError(error)); setLocked(true);
        setOperation({ ...queued, status: queued?.status === "failed" ? "failed" : "unknown" });
      }
    } finally { controller.current = null; if (!ctrl.signal.aborted) setBusy(false); }
  };
  return <Modal title={t("skillFlow.recovery")} close={close}>
    <div className="panel-body skill-form">
      <FieldTable rows={[[t("skillFlow.device"), template?.machine_id || "—"], [t("skillFlow.source"), template?.payload.source_id || "—"],
        [t("skillFlow.operation"), String(record?.id ?? "—")], [t("skillFlow.backup"), String(result?.backup_id ?? template?.payload.backup_id ?? "—")],
        ]} />
      <SkillRequestState loading={inventory.loading} error={inventory.error} status={inventory.status} />
      {(!available || !validTemplate) && <p className="notice">{t("skills.sourceUnavailable")}</p>}
      <p>{t("skillFlow.recoveryCheckNotice")}</p>
      <button type="button" disabled={!available || !validTemplate || busy || locked} onClick={() => void run(false)}>{t("skillFlow.checkRecovery")}</button>
      {operation && <SkillOperationStatus operation={operation} />}
      {result && <>
        <FieldTable rows={[[t("skillFlow.receipt"), String(result.receipt_state ?? "—")], [t("skillFlow.backupState"), String(result.backup_state ?? "—")]]} />
        {Array.isArray(result.restore_block_reasons) && <ul>{result.restore_block_reasons.map((reason) => <li key={String(reason)}>{blockLabel(String(reason))}</li>)}</ul>}
        {result.manual_review_required === true && <p className="notice">{t("skills.manualReview")}</p>}
      </>}
      <p>{t("skillFlow.restoreDisabled")}</p>
      <label><input type="checkbox" checked={confirm} disabled={!restorable(verified) || busy || locked} onChange={(e) => setConfirm(e.target.checked)} />{t("skillFlow.confirmRestore")}</label>
      <button type="button" disabled={!available || !validTemplate || !restorable(verified) || !confirm || busy || locked} onClick={() => void run(true)}>{t("skillFlow.restore")}</button>
      {message && <p className="notice" role="status">{message}</p>}
      {locked && <p>{t("skillFlow.noAutomaticRetry")}</p>}
    </div>
  </Modal>;
}


