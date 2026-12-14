import { Fragment, useMemo, useState } from "react";
import { useApi, useCursorStack } from "../../api/hooks";
import type { Page } from "../../api/metrics";
import { dash, fmtTime } from "../../components/common";
import { Pager } from "../../components/Pager";
import { t } from "../../i18n";
import { auditApi, AUDIT_POLL_MS, type AuditItem } from "./api";
import { detailsJson, filterAuditItems, pillClass, truncate } from "./model";

/** 서버측 actor_type 값 — deps.py scope.kind(session/api_key/connector)와
 *  services의 수동 기록(user/system)에서 확인한 값들. */
const ACTOR_TYPES = ["session", "api_key", "connector", "user", "system", "service"] as const;

/** action equality 필터용 datalist 제안 — src/agentcenter 라우터/서비스의
 *  ctx._audit·audit_svc.record 호출에서 확인한 action 문자열. */
const ACTION_SUGGESTIONS = [
  "approval_decided", "approval_requested", "artifact_deleted", "artifact_download",
  "asset_import_enqueued", "asset_source_created", "auth_login_oidc", "auth_logout",
  "auth_oidc_failed", "auth_signup_oidc", "command_claimed", "command_results_recorded",
  "command_write_grant_issued", "conflict_check_queued", "connector_enrolled",
  "connector_enrollment_created", "connector_revoked", "inventory_snapshot_ingested",
  "inventory_snapshot_rejected", "machine_created", "machine_updated",
  "manual_agent_registered", "manual_agent_updated", "merge_proposal_created",
  "merge_proposal_patched", "observability_events_batch", "observability_heartbeat",
  "observability_ingest_rejected", "observability_run_viewed", "operation_blocked",
  "operation_cancel_classified", "operation_cancelled", "operation_created",
  "operation_restore_blocked", "operation_retried", "operation_scan_queued",
  "operation_rollback_prepared", "org_personal_created", "project_created",
  "radar_collect_enqueued", "readme_analysis_enqueued", "scan_queued",
] as const;

/** decision equality 필터용 datalist 제안 — 승인/작업 상태 전이 값들. */
const DECISION_SUGGESTIONS = [
  "approved", "rejected", "denied", "deny", "pending", "expired", "invalidated",
  "voided", "applied", "planned", "rollback_pending",
] as const;

export default function AuditPage() {
  const [actorType, setActorType] = useState("");
  const [action, setAction] = useState("");
  const [decision, setDecision] = useState("");
  const [search, setSearch] = useState("");
  // 기본은 노이즈 제외 — 커넥터 heartbeat·이벤트 수집 감사가 페이지를
  // 채우지 않도록 서버측 필터로 첫 화면을 관리 결정·보안 사건 위주로 둔다.
  const [includeNoise, setIncludeNoise] = useState(false);
  const { cursor, canPrev, push, pop, reset } = useCursorStack();
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  const list = useApi<Page<AuditItem>>(
    auditApi.list({ actorType, action, decision, cursor, refreshTick, includeNoise }),
    AUDIT_POLL_MS,
  );

  const items = list.data?.items ?? [];
  const next = list.data?.next_cursor ?? null;

  /** 클라이언트측 필터 — 현재 페이지에 로드된 항목만 대상으로 한다.
   *  서버 equality 필터가 아니므로 "로드된 페이지 내 검색"으로 표기한다. */
  const filtered = useMemo(
    () => filterAuditItems(items, search),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- items는 data?.items ?? [] 파생
    [list.data, search],
  );

  const denied = list.status === 401 || list.status === 403;
  if (denied) {
    return (
      <div className="page-head">
        <h1>{t("audit.titlePre")}<em>{t("audit.titleEm")}</em></h1>
        <p className="notice" role="status">
          {list.status === 403
            ? t("audit.denied403")
            : (
              <>
                {t("audit.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("audit.loginPost")}
              </>
            )}
        </p>
      </div>
    );
  }

  return (
    <>
      <div className="page-head">
        <h1>{t("audit.titlePre")}<em>{t("audit.titleEm")}</em></h1>
        <p>{t("audit.desc")}</p>
      </div>

      <section className="panel">
        <header className="panel-head">
          <h2>
            {t("audit.sectionTitle")} <small>{t("audit.sectionSub")}</small>
          </h2>
        </header>
        <div className="work-controls">
          <label>
            {t("audit.actorType")}{" "}
            <select
              value={actorType}
              onChange={(event) => { setActorType(event.target.value); reset(); }}
              aria-label={t("audit.actorAria")}
            >
              <option value="">{t("common.all")}</option>
              {ACTOR_TYPES.map((key) => (
                <option key={key} value={key}>{key}</option>
              ))}
            </select>
          </label>
          <label>
            {t("audit.action")}{" "}
            <input
              list="audit-action-suggestions"
              value={action}
              onChange={(event) => { setAction(event.target.value); reset(); }}
              placeholder={t("audit.actionPlaceholder")}
              aria-label={t("audit.actionAria")}
              style={{ width: 220 }}
            />
          </label>
          <label>
            {t("audit.decision")}{" "}
            <input
              list="audit-decision-suggestions"
              value={decision}
              onChange={(event) => { setDecision(event.target.value); reset(); }}
              placeholder={t("audit.decisionPlaceholder")}
              aria-label={t("audit.decisionAria")}
              style={{ width: 140 }}
            />
          </label>
          <datalist id="audit-action-suggestions">
            {ACTION_SUGGESTIONS.map((s) => <option key={s} value={s} />)}
          </datalist>
          <datalist id="audit-decision-suggestions">
            {DECISION_SUGGESTIONS.map((s) => <option key={s} value={s} />)}
          </datalist>
          <label>
            <input
              type="checkbox"
              checked={includeNoise}
              onChange={(event) => { setIncludeNoise(event.target.checked); reset(); }}
            />{" "}
            {t("audit.includeNoise")}
          </label>
          <span className="search">
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder={t("audit.searchPlaceholder")}
              aria-label={t("audit.searchAria")}
            />
          </span>
          <button
            onClick={() => setRefreshTick((tick) => tick + 1)}
            disabled={list.loading}
          >
            {t("audit.refresh")}
          </button>
          {(canPrev || next) && (
            <Pager
              canPrev={canPrev}
              canNext={Boolean(next)}
              loading={list.loading}
              onPrev={pop}
              onNext={() => push(next)}
            />
          )}
        </div>
        <div className="panel-body">
          {list.loading && !list.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : list.error && !list.data ? (
            <p className="empty" role="status">{t("audit.listFail")}</p>
          ) : filtered.length === 0 ? (
            <p className="empty">
              {items.length === 0
                ? t("audit.emptyNone")
                : t("audit.emptySearch")}
            </p>
          ) : (
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("audit.th.recordedAt")}</th>
                  <th>{t("audit.th.actor")}</th>
                  <th>{t("audit.th.action")}</th>
                  <th>{t("audit.th.decision")}</th>
                  <th>{t("audit.th.reason")}</th>
                  <th>{t("audit.th.requestId")}</th>
                  <th>{t("audit.th.operationId")}</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((item) => {
                  const open = expandedId === item.id;
                  const json = detailsJson(item);
                  return (
                    <Fragment key={item.id}>
                      <tr
                        onClick={() => setExpandedId(open ? null : item.id)}
                        style={{ cursor: "pointer" }}
                        aria-selected={open}
                        title={json ? t("audit.expandTitle") : undefined}
                      >
                        <td style={{ whiteSpace: "nowrap" }}>{fmtTime(item.recorded_at)}</td>
                        <td title={`${item.actor_type}:${item.actor_id}`}>
                          {dash(item.actor_type)} <small>{truncate(item.actor_id, 18)}</small>
                        </td>
                        <td title={item.action}>{truncate(item.action, 32)}</td>
                        <td>
                          <span className={`pill ${pillClass(item.decision)}`}>
                            {dash(item.decision)}
                          </span>
                        </td>
                        <td title={item.reason} style={{ maxWidth: 220, overflowWrap: "anywhere" }}>
                          {truncate(item.reason, 40)}
                        </td>
                        <td title={item.request_id} style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
                          {truncate(item.request_id, 14)}
                        </td>
                        <td title={item.operation_id ?? ""} style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
                          {truncate(item.operation_id, 14)}
                        </td>
                      </tr>
                      {open && (
                        <tr>
                          <td colSpan={7} style={{ background: "var(--surface-low)", padding: "10px 14px" }}>
                            <table className="usage-table">
                              <tbody>
                                <tr><th style={{ width: "18%" }}>{t("audit.f.recordId")}</th><td>{item.id}</td></tr>
                                <tr><th>{t("audit.f.org")}</th><td>{dash(item.organization_id)}</td></tr>
                                <tr><th>{t("audit.f.actorType")}</th><td>{dash(item.actor_type)}</td></tr>
                                <tr><th>{t("audit.f.actorId")}</th><td style={{ overflowWrap: "anywhere" }}>{dash(item.actor_id)}</td></tr>
                                <tr><th>{t("audit.f.action")}</th><td>{dash(item.action)}</td></tr>
                                <tr><th>{t("audit.f.decision")}</th><td>{dash(item.decision)}</td></tr>
                                <tr><th>{t("audit.f.reason")}</th><td style={{ overflowWrap: "anywhere" }}>{dash(item.reason)}</td></tr>
                                <tr><th>{t("audit.f.requestId")}</th><td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>{dash(item.request_id)}</td></tr>
                                <tr><th>{t("audit.f.operationId")}</th><td style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>{dash(item.operation_id)}</td></tr>
                                <tr><th>{t("audit.f.recordedAt")}</th><td>{fmtTime(item.recorded_at)}</td></tr>
                              </tbody>
                            </table>
                            <h3 style={{ fontSize: 13, margin: "10px 0 4px" }}>
                              {t("audit.maskedTitle")} <small>{t("audit.maskedSub")}</small>
                            </h3>
                            {json ? (
                              <pre
                                title={json}
                                style={{
                                  margin: 0,
                                  maxHeight: 260,
                                  overflow: "auto",
                                  fontSize: 12,
                                  whiteSpace: "pre-wrap",
                                  overflowWrap: "anywhere",
                                }}
                              >
                                {json}
                              </pre>
                            ) : (
                              <p className="empty">{t("audit.detailEmpty")}</p>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          )}
          {list.error && list.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}
        </div>
      </section>
    </>
  );
}
