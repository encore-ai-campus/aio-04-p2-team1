import { useEffect, useState } from "react";
import { apiPost, ApiError, newIdempotencyKey } from "../../api/client";
import { useApi } from "../../api/hooks";
import {
  radarApi,
  type SkillActionResponse,
  type SkillFinding,
} from "./api";
import { t } from "../../i18n";

/** SkillRadar 상세 팝업의 머신 측 스킬 액션 버튼 — install/delete/scan.
 *
 * 액션은 서버 skill_actions 큐에 쌓이고 머신의 커넥터가 주기적으로 가져가
 * 실행한다. 생성 즉시 액션 id를 추적해 상세를 폴링하고, 종료 상태가
 * 되면 폴링을 멈춘다. scan 결과는 findings 목록으로 표시한다. */

const ACTIVE = new Set(["queued", "running"]);
const ACTION_KINDS = ["install", "scan", "delete"] as const;
type ActionKind = (typeof ACTION_KINDS)[number];

function statusLabel(status: string): string {
  switch (status) {
    case "queued": return t("radar.actionQueued");
    case "running": return t("radar.actionRunning");
    case "succeeded": return t("radar.actionSucceeded");
    case "failed": return t("radar.actionFailed");
    case "cancelled": return t("radar.actionCancelled");
    default: return status;
  }
}

function sevClass(sev?: string): string {
  if (sev === "high") return "pill danger";
  if (sev === "medium") return "pill stale";
  return "pill start";
}

function sevLabel(sev?: string): string {
  if (sev === "high") return t("radar.sevHigh");
  if (sev === "medium") return t("radar.sevMedium");
  if (sev === "low") return t("radar.sevLow");
  return sev || "-";
}

function Findings({ result }: { result?: Record<string, unknown> }) {
  const findings = Array.isArray(result?.findings) ? (result.findings as SkillFinding[]) : [];
  const scanned = typeof result?.files_scanned === "number" ? result.files_scanned : null;
  if (!findings.length && scanned == null) return null;
  const high = findings.filter((f) => f.severity === "high").length;
  const med = findings.filter((f) => f.severity === "medium").length;
  const low = findings.filter((f) => f.severity === "low" || !f.severity).length;
  return (
    <div className="skill-findings">
      <div className="insp-stats">
        <div className="insp-stat">
          <div className="num" style={{ color: high ? "var(--status-risk, #c0392b)" : undefined }}>{high}건</div>
          <div className="lbl">{t("radar.sevHigh")}</div>
        </div>
        <div className="insp-stat">
          <div className="num">{scanned ?? "–"}</div>
          <div className="lbl">{t("radar.filesScannedLabel")}</div>
        </div>
        <div className="insp-stat">
          <div className="num">{findings.length}</div>
          <div className="lbl">{t("radar.findingsLabel")}</div>
        </div>
        <div className="insp-stat">
          <div className="num">{med}/{low}</div>
          <div className="lbl">{t("radar.sevMedLow")}</div>
        </div>
      </div>
      {findings.length > 0 && (
        <ul className="radar-summary">
          {findings.slice(0, 20).map((f, i) => (
            <li key={i}>
              <span className={sevClass(f.severity)}>{sevLabel(f.severity)}</span>{" "}
              {f.rule} — {f.file}:{f.line_hint ?? "?"}
            </li>
          ))}
          {findings.length > 20 && <li>… +{findings.length - 20}</li>}
        </ul>
      )}
      <p className="panel-sub">{t("radar.scanSafetyNote")}</p>
    </div>
  );
}

export type ScanResultHandler = (repo: string, machineId: string, result: Record<string, unknown> | undefined) => void;

export function SkillActionButtons({ repo, machineId, noMachine = false, compact = false, onScanResult }: {
  repo: string; machineId: string; noMachine?: boolean; compact?: boolean; onScanResult?: ScanResultHandler;
}) {
  const [watchedId, setWatchedId] = useState<string | null>(null);
  const [busy, setBusy] = useState<ActionKind | null>(null);
  const [msg, setMsg] = useState("");
  const [tick, setTick] = useState(0);
  const [lastStatus, setLastStatus] = useState("");

  // 종료 상태를 본 뒤에만 폴링을 멈춘다 — watchedId가 바뀌면 상태도 리셋.
  const detailQ = useApi<SkillActionResponse>(
    watchedId ? radarApi.skillAction(watchedId, tick) : null,
    watchedId && (!lastStatus || ACTIVE.has(lastStatus)) ? 3000 : false,
  );
  const shown = detailQ.data ?? null;
  const shownStatus = shown?.status ?? "";
  useEffect(() => {
    if (shown?.action === "scan") onScanResult?.(repo, machineId,
      shown.status === "succeeded" ? shown.result : undefined);
    if (shown?.action === "delete" && shown.status === "succeeded") onScanResult?.(repo, machineId, undefined);
  }, [shown, repo, machineId, onScanResult]);
  useEffect(() => {
    setLastStatus(shownStatus);
  }, [shownStatus]);
  useEffect(() => {
    setLastStatus("");
  }, [watchedId]);

  const submit = async (kind: ActionKind) => {
    if (!machineId || busy) return;
    if (kind === "delete" && !window.confirm(t("radarUi.deleteConfirm", { repo, machine: machineId }))) return;
    setBusy(kind);
    setMsg("");
    try {
      const body = { action: kind, machine_id: machineId };
      const created = await apiPost<SkillActionResponse>(
        radarApi.skillActionCreate(repo),
        body,
        { idempotencyKey: newIdempotencyKey() },
      );
      if (created?.id) {
        setWatchedId(created.id);
        setTick((v) => v + 1);
      }
    } catch (e) {
      setMsg(
        e instanceof ApiError
          ? t("radar.actionFailHttp", { status: e.status })
          : t("radar.actionFail"),
      );
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="work-controls skill-actions">
      {!compact && <p className="radar-action-context">{t("radarUi.actionTarget")}: <code>{machineId || t("common.unknown")}</code>
        <span className="panel-sub">{t("radarUi.localActionScope")}</span></p>}
      {ACTION_KINDS.map((kind) => (
        <button
          key={kind}
          disabled={kind === "install" || !machineId || busy != null || (!!shown && ACTIVE.has(shown.status))}
          title={kind === "install" ? t("skills.installApprovalRequired") : undefined}
          onClick={() => void submit(kind)}
        >
          {busy === kind ? "…" : kind === "install" ? t("radar.install") : kind === "scan" ? t("radar.scan") : compact ? t("radar.delete") : t("radarUi.deleteOnDevice")}
        </button>
      ))}
      {msg && <span className="panel-sub">{msg}</span>}
      <span className="panel-sub">{t("skills.installApprovalRequired")}</span>
      {noMachine && <span className="panel-sub">{t("radar.noMachine")}</span>}
      {shown && (
        <div className="skill-action-status">
          <span className={`pill ${shown.status === "succeeded" ? "online" : shown.status === "failed" ? "danger" : "waiting"}`}>
            {statusLabel(shown.status)}
          </span>
          {shown.error ? <span className="panel-sub">{shown.error}</span> : null}
          {shown.status === "succeeded" && shown.result && (
            <Findings result={shown.result} />
          )}
        </div>
      )}
    </div>
  );
}
