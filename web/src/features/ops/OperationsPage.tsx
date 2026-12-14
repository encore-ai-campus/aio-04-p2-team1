import { useEffect, useState } from "react";
import { apiPost } from "../../api/client";
import { useApi, useIdempotencyKeys } from "../../api/hooks";
import type { Page } from "../../api/metrics";
import type {
  OperationDetail,
  OperationListItem,
} from "../../api/types";
import { DECISION_LABELS, dash, fmtTime, Modal, shortHash } from "../../components/common";
import { t } from "../../i18n";
import { auditApi } from "../audit/api";
import type { AuditItem } from "../audit/api";
import { detailsJson, pillClass, truncate } from "../audit/model";
import { opsApi, OPS_POLL_MS } from "./api";
import { InstallFailureNotice } from "../skills/components/InstallConflictNotice";
import {
  ACTION_LABELS,
  ACTIONS,
  actionErrorMessage,
  canApplyOperation,
  CANCELLABLE,
  decisionPillClass,
  findApprovedApply,
  OPERATION_STATUSES,
  RETRYABLE,
  STATUS_LABELS,
  statusPillClass,
  TERMINAL,
} from "./model";

/** 변경 운영(Operations) — spec 003/004/006 변경 관리 백엔드의 운영 뷰.
 *
 * 목록 + 상태/액션 필터 + 상세(대상·스캔·승인·복구) + 상태가 허용하는
 * 작업(scan / approval-requests / apply / cancel / rollback prepare /
 * retry)을 제공한다. 모든 쓰기 요청은 Idempotency-Key를 붙인다.
 *
 * 의도적으로 제공하지 않는 것:
 * - rollback mode=execute — 승인된 rollback 계획의 approval_id·
 *   plan_hash(rollback_plan_hash)·expected_version 조합이 필요하고,
 *   어떤 승인 행이 실행 승인인지 UI 계약만으로 확정할 수 없어 보류.
 * - 변경 계획 생성(POST /operations) — asset_version·targets 스키마가
 *   복잡해 별도 폼 설계가 필요(후속 작업).
 */
export default function OperationsPage() {
  const [status, setStatus] = useState("");
  const [action, setAction] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [listTick, setListTick] = useState(0);
  const list = useApi<Page<OperationListItem>>(
    opsApi.list({ status, action, tick: listTick }),
    OPS_POLL_MS,
  );

  const items = list.data?.items ?? [];
  const authBlocked = list.status === 401 || list.status === 403;

  return (
    <>
      <div className="page-head">
        <h1>{t("ops.titlePre")}<em>{t("ops.titleEm")}</em></h1>
        <p>{t("ops.desc")}</p>
      </div>

      {authBlocked ? (
        <p className="notice" role="status">
          {t("ops.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("ops.loginPost")}
          {list.status === 403 ? t("common.insufficientRole") : ""}
        </p>
      ) : null}

      <section className="panel">
        <header className="panel-head">
          <h2>
            {t("ops.listTitle")}{" "}
            <small>{t("ops.listSub")}</small>
          </h2>
          <small>{items.length ? t("common.totalCount", { n: items.length }) : ""}</small>
        </header>
        <div className="work-controls">
          <label>
            {t("sessions.statusLabel")}{" "}
            <select
              value={status}
              onChange={(e) => setStatus(e.target.value)}
              aria-label={t("ops.statusFilter")}
            >
              <option value="">{t("common.all")}</option>
              {OPERATION_STATUSES.map((s) => (
                <option key={s} value={s}>
                  {STATUS_LABELS[s]}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t("ops.actionLabel")}{" "}
            <select
              value={action}
              onChange={(e) => setAction(e.target.value)}
              aria-label={t("ops.actionFilter")}
            >
              <option value="">{t("common.all")}</option>
              {ACTIONS.map((a) => (
                <option key={a} value={a}>
                  {ACTION_LABELS[a]}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="panel-body">
          {list.loading && !list.data ? (
            <p className="empty" role="status">
              {t("common.loading")}
            </p>
          ) : list.error && !list.data ? (
            <p className="empty" role="status">
              {t("ops.listFail")}
            </p>
          ) : items.length === 0 ? (
            <p className="empty">
              {status || action
                ? t("ops.emptyFiltered")
                : t("ops.empty")}
            </p>
          ) : (
            <table className="usage-table" aria-label={t("ops.listAria")}>
              <thead>
                <tr>
                  <th>{t("ops.th.status")}</th>
                  <th>{t("runs.th.workId")}</th>
                  <th>{t("ops.th.opAction")}</th>
                  <th className="num">{t("ops.targetsTitle")}</th>
                  <th>{t("ops.f.planHash")}</th>
                  <th>{t("ops.f.created")}</th>
                  <th>{t("ops.f.updated")}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((op) => (
                  <tr
                    key={op.id}
                    onClick={() => setSelectedId(op.id)}
                    style={{ cursor: "pointer" }}
                    aria-selected={selectedId === op.id}
                  >
                    <td>
                      <span className={`pill ${statusPillClass(op.status)}`}>
                        {STATUS_LABELS[op.status] ?? op.status}
                      </span>
                    </td>
                    <td title={op.id}>
                      {op.id.length > 14 ? `${op.id.slice(0, 12)}…` : op.id}
                    </td>
                    <td>{ACTION_LABELS[op.action] ?? dash(op.action)}</td>
                    <td className="num">{op.target_count ?? "–"}</td>
                    <td
                      title={op.plan_hash || ""}
                      style={{ fontFamily: "ui-monospace, monospace" }}
                    >
                      {shortHash(op.plan_hash)}
                    </td>
                    <td>{fmtTime(op.created_at)}</td>
                    <td>{fmtTime(op.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {list.error && list.data ? (
            <p className="notice" role="status">
              {t("common.staleList")}
            </p>
          ) : null}
        </div>
      </section>

      {selectedId ? (
        <Modal
          title={t("ops.detailTitle", { id: shortHash(selectedId) })}
          close={() => setSelectedId(null)}
        >
          <OperationDetailPanel
            key={selectedId}
            opId={selectedId}
            onChanged={() => setListTick((tick) => tick + 1)}
          />
        </Modal>
      ) : null}
    </>
  );
}

function OperationDetailPanel({
  opId,
  onChanged,
}: {
  opId: string;
  onChanged: () => void;
}) {
  const [tick, setTick] = useState(0);
  const detail = useApi<OperationDetail>(
    opsApi.detail(opId, tick),
    OPS_POLL_MS,
  );
  const [busy, setBusy] = useState<string | null>(null);
  const [armed, setArmed] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(
    null,
  );
  // 같은 동작의 재시도는 같은 Idempotency-Key를 재사용한다 — 응답 유실 후
  // 재클릭이 서버에서 중복 실행(예: retry의 새 operation 생성)되지 않게.
  // 성공하면 키를 버려 다음 의도적 동작은 새 키를 받는다.
  const { idemKeyFor, release } = useIdempotencyKeys();

  const refresh = () => {
    setTick((tick) => tick + 1);
    onChanged();
  };

  const runAction = async (
    key: string,
    path: string,
    body: unknown,
    okText: string,
    destructive = false,
  ) => {
    // 파괴적 동작은 두 번 클릭 확인 — 첫 클릭은 armed 상태만 만든다.
    if (destructive && armed !== key) {
      setArmed(key);
      setNotice(null);
      return;
    }
    setBusy(key);
    setNotice(null);
    try {
      await apiPost(path, body, { idempotencyKey: idemKeyFor(key, body) });
      release(key);
      setNotice({ ok: true, text: okText });
      setArmed(null);
      refresh();
    } catch (err) {
      const mapped = actionErrorMessage(err);
      setNotice({ ok: false, text: mapped.text });
      if (mapped.kind === "conflict" || mapped.kind === "auth") refresh();
    } finally {
      setBusy(null);
    }
  };

  const d = detail.data;
  const status = d?.status ?? "";
  // 상태가 폴링으로 바뀌면 이전 armed 확인 상태를 해제한다 — 버튼이
  // 사라졌다 돌아와도 한 번의 클릭으로 파괴 동작이 실행되지 않게.
  useEffect(() => {
    setArmed(null);
  }, [status]);
  const approvals = d?.approvals ?? [];
  const approvedApply = findApprovedApply(approvals);
  const canApply = canApplyOperation(status, approvals, d?.version);
  const authBlocked = detail.status === 401 || detail.status === 403;

  const actionDefs: {
    key: string;
    label: string;
    run: () => void;
    destructive?: boolean;
    disabled?: boolean;
    hint?: string;
  }[] = [];

  if (d) {
    if (status === "planned") {
      actionDefs.push({
        key: "scan",
        label: t("ops.act.scan"),
        run: () =>
          void runAction(
            "scan",
            opsApi.scan(d.id),
            {},
            t("ops.act.scanOk"),
          ),
      });
    }
    if (status === "awaiting_approval") {
      actionDefs.push({
        key: "approval-request",
        label: t("ops.act.approvalReq"),
        run: () =>
          void runAction(
            "approval-request",
            opsApi.approvalRequests(d.id),
            { purpose: "apply" },
            t("ops.act.approvalReqOk"),
          ),
      });
      actionDefs.push({
        key: "apply",
        label: t("ops.act.apply"),
        disabled: !canApply,
        hint: approvedApply
          ? undefined
          : t("ops.act.applyHint"),
        run: () => {
          if (!canApply || !approvedApply || d.version == null) return;
          void runAction(
            "apply",
            opsApi.apply(d.id),
            {
              approval_id: approvedApply.id,
              plan_hash: approvedApply.plan_hash,
              expected_version: d.version,
            },
            t("ops.act.applyOk"),
          );
        },
      });
    }
    if (CANCELLABLE.has(status)) {
      actionDefs.push({
        key: "cancel",
        label: t("common.cancel"),
        destructive: true,
        run: () =>
          void runAction(
            "cancel",
            opsApi.cancel(d.id),
            {},
            t("ops.act.cancelOk"),
            true,
          ),
      });
    }
    if (d.recovery?.supported && status !== "rollback_pending") {
      actionDefs.push({
        key: "rollback-prepare",
        label: t("ops.act.rollbackPrep"),
        destructive: true,
        run: () =>
          void runAction(
            "rollback-prepare",
            opsApi.rollback(d.id),
            { mode: "prepare" },
            t("ops.act.rollbackOk"),
            true,
          ),
      });
    }
    if (RETRYABLE.has(status)) {
      actionDefs.push({
        key: "retry",
        label: t("ops.act.retry"),
        run: () =>
          void runAction(
            "retry",
            opsApi.retry(d.id),
            {},
            t("ops.act.retryOk"),
          ),
      });
    }
  }

  const audit = useApi<Page<AuditItem>>(
    auditApi.list({ operationId: opId, limit: 100, refreshTick: tick }),
    30000,
  );
  const auditItems = audit.data?.items ?? [];
  const auditDenied = audit.status === 401 || audit.status === 403;

  return (
    <div aria-label={t("ops.detailAria", { id: opId })}>
      <div className="panel-body" style={{ paddingTop: 0 }}>
        {detail.loading && !d ? (
          <p className="empty" role="status">
            {t("ops.detailLoading")}
          </p>
        ) : detail.error && !d ? (
          <p className="empty" role="status">
            {t("ops.detailFail")}
            {authBlocked ? t("common.authHint") : ""}
          </p>
        ) : d ? (
          <>
            {notice ? (
              <p
                className="notice"
                role="status"
                style={
                  notice.ok
                    ? { borderLeftColor: "#00cd9a", background: "#0d2a20" }
                    : undefined
                }
              >
                {notice.text}
              </p>
            ) : null}

            <h3 style={{ fontSize: 14, margin: "8px 0 4px" }}>{t("ops.sectionInfo")}</h3>
            <table className="usage-table">
              <tbody>
                {(
                  [
                    [t("ops.f.internalId"), d.id],
                    [t("ops.f.action"), ACTION_LABELS[d.action] ?? dash(d.action)],
                    [
                      t("ops.f.status"),
                      `${STATUS_LABELS[d.status] ?? d.status} (${d.status})`,
                    ],
                    [t("ops.f.planHash"), d.plan_hash || "–"],
                    [t("ops.f.version"), d.version != null ? String(d.version) : "–"],
                    [
                      t("ops.f.parentOp"),
                      d.parent_operation_id
                        ? d.parent_operation_id.length > 14
                          ? `${d.parent_operation_id.slice(0, 12)}…`
                          : d.parent_operation_id
                        : "–",
                    ],
                    [t("ops.f.assetVersion"), dash(d.asset_version_id)],
                    [t("ops.f.mergeProposal"), dash(d.merge_proposal_id)],
                    [t("ops.f.expectedSnapshot"), dash(d.expected_snapshot_id)],
                    [t("ops.f.creator"), dash(d.created_by)],
                    [t("ops.f.created"), fmtTime(d.created_at)],
                    [t("ops.f.updated"), fmtTime(d.updated_at)],
                  ] as [string, string][]
                ).map(([label, value]) => (
                  <tr key={label}>
                    <th style={{ width: "22%" }}>{label}</th>
                    <td style={{ overflowWrap: "anywhere" }}>{value}</td>
                  </tr>
                ))}
              </tbody>
            </table>

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
              {t("ops.targetsTitle")} <small>– {t("common.itemCount", { n: d.targets.length })}</small>
            </h3>
            {d.targets.length === 0 ? (
              <p className="empty">{t("ops.targetsEmpty")}</p>
            ) : (
              <table className="usage-table" aria-label={t("ops.targetsAria")}>
                <thead>
                  <tr>
                    <th>{t("ops.th.machine")}</th>
                    <th>{t("ops.th.client")}</th>
                    <th>{t("ops.th.project")}</th>
                    <th>{t("ops.th.scope")}</th>
                    <th>{t("ops.th.status")}</th>
                    <th>{t("ops.th.beforeAfter")}</th>
                  </tr>
                </thead>
                <tbody>
                  {d.targets.map((target) => (
                    <tr key={target.id}>
                      <td title={target.machine_id}>{dash(target.machine_id)}</td>
                      <td title={target.client_id}>{dash(target.client_id)}</td>
                      <td title={target.project_id}>{dash(target.project_id)}</td>
                      <td>{dash(target.scope)}</td>
                      <td>{STATUS_LABELS[target.status] ?? dash(target.status)}
                        {d.action === "install" && target.status === "failed" &&
                          <InstallFailureNotice result={target.result} machineId={target.machine_id} />}
                      </td>
                      <td
                        title={`${target.before_ref || "–"} → ${target.after_ref || "–"}`}
                        style={{ overflowWrap: "anywhere" }}
                      >
                        {dash(target.before_ref)} → {dash(target.after_ref)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>{t("ops.scanTitle")}</h3>
            {d.scan ? (
              <table className="usage-table">
                <tbody>
                  {(
                    [
                      [t("ops.th.status"), d.scan.status || "–"],
                      [t("ops.f.risk"), d.scan.risk || "–"],
                      [t("ops.f.completeness"), d.scan.completeness || "–"],
                      [t("ops.f.ruleVersion"), d.scan.rule_version || "–"],
                      [t("ops.f.scannedAt"), fmtTime(d.scan.created_at)],
                    ] as [string, string][]
                  ).map(([label, value]) => (
                    <tr key={label}>
                      <th style={{ width: "22%" }}>{label}</th>
                      <td>{value}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="empty">{t("ops.scanEmpty")}</p>
            )}

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
              {t("ops.approvalsTitle")} <small>– {t("common.countItems", { n: approvals.length })}</small>
            </h3>
            {approvals.length === 0 ? (
              <p className="empty">{t("ops.approvalsEmpty")}</p>
            ) : (
              <table className="usage-table" aria-label={t("ops.approvalsAria")}>
                <thead>
                  <tr>
                    <th>{t("ops.th.purpose")}</th>
                    <th>{t("ops.th.decision")}</th>
                    <th>{t("ops.f.planHash")}</th>
                    <th>{t("ops.th.requester")}</th>
                    <th>{t("ops.th.decider")}</th>
                    <th>{t("ops.th.expires")}</th>
                    <th>{t("ops.th.decidedAt")}</th>
                  </tr>
                </thead>
                <tbody>
                  {approvals.map((a) => (
                    <tr key={a.id}>
                      <td>{a.purpose || "–"}</td>
                      <td>
                        <span className={`pill ${decisionPillClass(a.decision)}`}>
                          {DECISION_LABELS[a.decision] ?? a.decision}
                        </span>
                      </td>
                      <td
                        title={a.plan_hash || ""}
                        style={{ fontFamily: "ui-monospace, monospace" }}
                      >
                        {shortHash(a.plan_hash)}
                      </td>
                      <td>{dash(a.requested_by)}</td>
                      <td>{dash(a.decided_by)}</td>
                      <td>{a.expires_at ? fmtTime(a.expires_at) : "–"}</td>
                      <td>{a.decided_at ? fmtTime(a.decided_at) : "–"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>{t("ops.recoveryTitle")}</h3>
            <p className="empty" style={{ paddingTop: 0 }}>
              {d.recovery?.supported
                ? t("ops.recoverySupported")
                : t("ops.recoveryUnsupported")}
            </p>

            <div className="work-controls" style={{ padding: "8px 2px" }}>
              {actionDefs.map((def) => (
                <span key={def.key} style={{ display: "inline-flex", gap: 4, alignItems: "center" }}>
                  <button
                    type="button"
                    disabled={busy != null || def.disabled}
                    title={def.hint}
                    onClick={def.run}
                  >
                    {busy === def.key
                      ? t("common.busy")
                      : armed === def.key
                        ? t("ops.armed")
                        : def.label}
                  </button>
                  {def.hint ? (
                    <small className="empty" style={{ padding: 0 }}>
                      {def.hint}
                    </small>
                  ) : null}
                </span>
              ))}
              {actionDefs.length === 0 && !TERMINAL.has(status) ? (
                <small className="empty" style={{ padding: 0 }}>
                  {t("ops.noActions", { status: STATUS_LABELS[status] ?? status })}
                </small>
              ) : null}
              {actionDefs.length === 0 && TERMINAL.has(status) ? (
                <small className="empty" style={{ padding: 0 }}>
                  {t("ops.terminalNote", { status: STATUS_LABELS[status] ?? status })}
                </small>
              ) : null}
            </div>
            {detail.error && detail.data ? (
              <p className="notice" role="status">
                {t("common.staleDetail")}
              </p>
            ) : null}
          </>
        ) : null}

        <h3 style={{ fontSize: 13, margin: "16px 0 6px" }}>
          {t("ops.auditTitle")}{" "}
          <small>{t("ops.auditSub")}</small>
        </h3>
        {audit.loading && !audit.data ? (
          <p className="empty" role="status">
            {t("ops.auditLoading")}
          </p>
        ) : auditDenied ? (
          <p className="empty">
            {t("ops.auditDenied")}
          </p>
        ) : audit.error && !audit.data ? (
          <p className="empty" role="status">
            {t("ops.auditFail")}
          </p>
        ) : auditItems.length === 0 ? (
          <p className="empty">{t("ops.auditEmpty")}</p>
        ) : (
          <table className="usage-table">
            <thead>
              <tr>
                <th>{t("ops.th.recordedAt")}</th>
                <th>{t("ops.th.actor")}</th>
                <th>{t("ops.th.action")}</th>
                <th>{t("ops.th.decision")}</th>
                <th>{t("ops.th.reason")}</th>
                <th>{t("ops.th.details")}</th>
              </tr>
            </thead>
            <tbody>
              {auditItems.map((item) => {
                const json = detailsJson(item);
                return (
                  <tr key={item.id}>
                    <td style={{ whiteSpace: "nowrap" }}>{fmtTime(item.recorded_at)}</td>
                    <td title={`${item.actor_type}:${item.actor_id}`}>
                      {dash(item.actor_type)}{" "}
                      <small>{truncate(item.actor_id, 18)}</small>
                    </td>
                    <td title={item.action}>{truncate(item.action, 32)}</td>
                    <td>
                      <span className={`pill ${pillClass(item.decision)}`}>
                        {dash(item.decision)}
                      </span>
                    </td>
                    <td
                      title={item.reason}
                      style={{ maxWidth: 220, overflowWrap: "anywhere" }}
                    >
                      {truncate(item.reason, 40)}
                    </td>
                    <td>
                      {json ? (
                        <details>
                          <summary style={{ cursor: "pointer" }}>{t("ops.view")}</summary>
                          <pre
                            style={{
                              margin: "6px 0 0",
                              fontSize: 11,
                              whiteSpace: "pre-wrap",
                              wordBreak: "break-all",
                            }}
                          >
                            {json}
                          </pre>
                        </details>
                      ) : (
                        dash(null)
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
