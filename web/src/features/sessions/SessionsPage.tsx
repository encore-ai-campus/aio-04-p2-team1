import { useEffect, useState } from "react";
import { useApi, useCursorStack } from "../../api/hooks";
import type { EventView, Page, RunView } from "../../api/types";
import {
  dash,
  FieldTable,
  modelOf,
  RUN_STATUS_LABELS,
  runPillClass,
} from "../../components/common";
import { t } from "../../i18n";
import { Pager } from "../../components/Pager";
import { MachineField, useMachineDirectory } from "../infra/MachineDirectory";
import RunsPage, { RunDetailPanel } from "../runs/RunsPage";
import { runsApi } from "../runs/api";
import { SessionConversation } from "./ConversationTurns";
import { sessionsApi, SESSIONS_LIMIT, SESSIONS_POLL_MS, type SessionView } from "./api";
import {
  agentLabel,
  cleanSessionTitle,
  currentSession,
  fmtSessionTime,
  latestModelBySession,
  latestTitleBySession,
  SESSION_STATUS_LABELS,
  sessionLabel,
  sessionPillClass,
  sessionTitleParts,
  summarizeSessions,
} from "./model";

const SESSION_STATUS_KEYS = ["", "active", "ended"] as const;

type HistoryMode = "sessions" | "runs";

function modeFromHash(): HistoryMode {
  return location.hash === "#runs" || location.hash.startsWith("#runs?") ? "runs" : "sessions";
}

export function SessionDetailHeading({
  session,
  titleMap,
  hostName,
}: {
  session: SessionView;
  titleMap: Map<string, string>;
  hostName?: string | null;
}) {
  const matched =
    titleMap.get(session.id) ||
    (session.external_session_id ? titleMap.get(session.external_session_id) : undefined);
  const label =
    cleanSessionTitle(session.title, hostName) ||
    cleanSessionTitle(matched, hostName) ||
    sessionLabel(session);
  return (
    <h2>
      {t("sessions.detailTitle")} <small>– {label}</small>
    </h2>
  );
}

export default function SessionsPage() {
  const [mode, setMode] = useState<HistoryMode>(modeFromHash);
  const [status, setStatus] = useState("");
  const [clientDraft, setClientDraft] = useState("");
  const [clientName, setClientName] = useState("");
  const { cursor, canPrev, push, pop, reset } = useCursorStack();
  const [selected, setSelected] = useState<SessionView | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [userScope, setUserScope] = useState<"" | "admin" | "viewer">("");
  const { byId: machinesById } = useMachineDirectory();
  const account = useApi<{
    user?: { role?: string };
    role?: string;
    memberships?: Array<{ role?: string }>;
  }>("/api/v1/me", false);
  const userRole = account.data?.user?.role ?? account.data?.role;
  const isAdminPath = typeof window !== "undefined" && window.location.pathname.startsWith("/admin");
  const isAdmin =
    isAdminPath ||
    userRole === "operator" ||
    userRole === "admin" ||
    (account.data?.memberships ?? []).some((m) => m.role === "operator" || m.role === "admin");
  const isViewerOnly = Boolean(account.data) && !isAdmin;

  useEffect(() => {
    const sync = () => setMode(modeFromHash());
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  const switchMode = (nextMode: HistoryMode) => {
    setMode(nextMode);
    window.history.replaceState(null, "", nextMode === "runs" ? "#runs" : "#sessions");
  };

  const list = useApi<Page<SessionView>>(
    mode === "sessions" ? sessionsApi.list({ status, clientName, cursor }) : null,
    SESSIONS_POLL_MS,
  );

  // 백엔드 수정 없이 세션 행의 최신 모델을 표시하기 위해 최근 Run 목록을 프론트에서 매핑한다.
  const recentRuns = useApi<Page<RunView>>(
    mode === "sessions" ? runsApi.list({ limit: 200 }) : null,
    SESSIONS_POLL_MS,
  );

  // run_step 이벤트를 건너뛰고 payload.title을 가진 세션/상태 이벤트만 조회해 정상 세션 타이틀을 매핑한다.
  const stateEvents = useApi<Page<EventView>>(
    mode === "sessions" ? "/api/v1/events?type=run_state_changed&limit=200" : null,
    SESSIONS_POLL_MS,
  );
  const startEvents = useApi<Page<EventView>>(
    mode === "sessions" ? "/api/v1/events?type=session_started&limit=200" : null,
    SESSIONS_POLL_MS,
  );

  // runs의 session_id 필터는 외부/내부 id 모두 허용 — 외부 id 우선.
  const sessionKey = selected ? selected.external_session_id || selected.id : "";
  const runs = useApi<Page<RunView>>(
    mode === "sessions" && selected ? sessionsApi.runsForSession(sessionKey) : null,
    SESSIONS_POLL_MS,
  );

  const header = (
    <div className="page-head">
      <div className="page-head-main">
        <h1>{t("sessions.titlePre")}<em>{t("sessions.titleEm")}</em></h1>
        <p>{mode === "runs" ? t("runs.desc") : t("sessions.desc")}</p>
      </div>
      {!isViewerOnly && (
        <div className="work-controls" style={{ padding: 0 }}>
          <select
            aria-label="사용자 권한별 조회"
            value={userScope}
            onChange={(e) => { setUserScope(e.target.value as "" | "admin" | "viewer"); reset(); }}
          >
            <option value="">전체</option>
            <option value="admin">관리자</option>
            <option value="viewer">일반 사용자</option>
          </select>
        </div>
      )}
      <div className="view-switch" role="group" aria-label={t("sessions.switchAria")}>
        <button
          type="button"
          aria-pressed={mode === "sessions"}
          onClick={() => switchMode("sessions")}
        >
          {t("sessions.tabSessions")}
        </button>
        <button
          type="button"
          aria-pressed={mode === "runs"}
          onClick={() => switchMode("runs")}
        >
          {t("sessions.tabRuns")}
        </button>
      </div>
    </div>
  );

  if (mode === "runs") {
    return (
      <>
        {header}
        <RunsPage embedded />
      </>
    );
  }

  const denied = list.status === 401 || list.status === 403 || runs.status === 401 || runs.status === 403;
  if (denied) {
    return (
      <>
        {header}
        <p className="notice" role="status">
          {t("sessions.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("sessions.loginPost")}
        </p>
      </>
    );
  }

  const items = (list.data?.items ?? []).filter(
    (s) =>
      s.client_name !== "local-agent" &&
      s.client_name !== "agentcenter-runtime" &&
      !s.external_session_id?.startsWith("host:") &&
      !s.external_session_id?.startsWith("runtime:") &&
      !(s as SessionView & { is_review_thread?: boolean }).is_review_thread,
  );
  const next = list.data?.next_cursor ?? null;
  useEffect(() => {
    if (!list.loading && list.data && items.length === 0 && next) {
      push(next);
    }
  }, [list.loading, list.data, items.length, next, push]);
  const runItems = runs.data?.items ?? [];
  const current = currentSession(items, selected);
  const summary = summarizeSessions(items);
  const modelMap = latestModelBySession(recentRuns.data?.items ?? []);
  const titleMap = latestTitleBySession([
    ...(stateEvents.data?.items ?? []),
    ...(startEvents.data?.items ?? []),
  ]);

  return (
    <>
      {header}

      <section className="kpi-grid kpi-grid-4" aria-label={t("sessions.kpiAria")}>
        <article className="kpi-card">
          <span className="kpi-label">{t("sessions.kpiTotal")}</span>
          <div className="kpi-value">{list.data ? summary.total : "–"}</div>
        </article>
        <article className="kpi-card primary">
          <span className="kpi-label">{t("sessions.kpiActive")}</span>
          <div className="kpi-value">{list.data ? summary.active : "–"}</div>
        </article>
        <article className="kpi-card">
          <span className="kpi-label">{t("sessions.kpiEnded")}</span>
          <div className="kpi-value">{list.data ? summary.ended : "–"}</div>
        </article>
        <article className="kpi-card green">
          <span className="kpi-label">{t("sessions.kpiRuns")}</span>
          <div className="kpi-value">{list.data ? summary.runs.toLocaleString() : "–"}</div>
        </article>
      </section>

      <section className="panel-section">
        <div className="panel-section-head">
          <div className="panel-section-title">
            <h2>{t("sessions.listTitle")}</h2>
            <span className="panel-section-meta">{t("sessions.listSub")}</span>
          </div>
          <div className="work-controls" style={{ padding: 0 }}>
            <label>
              {t("sessions.statusLabel")}
              <select
                value={status}
                onChange={(event) => {
                  setStatus(event.target.value);
                  reset();
                }}
                aria-label={t("sessions.statusFilter")}
              >
                {SESSION_STATUS_KEYS.map((value) => (
                  <option key={value} value={value}>
                    {value === "" ? t("common.all") : SESSION_STATUS_LABELS[value] ?? value}
                  </option>
                ))}
              </select>
            </label>
            <form
              onSubmit={(event) => {
                event.preventDefault();
                setClientName(clientDraft.trim());
                reset();
              }}
            >
              <label>
                {t("sessions.client")}
                <input
                  type="search"
                  value={clientDraft}
                  onChange={(event) => setClientDraft(event.target.value)}
                  placeholder="client_name"
                  aria-label={t("sessions.clientAria")}
                />
              </label>
              <button type="submit">{t("common.apply")}</button>
            </form>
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
        </div>

        {list.loading && !list.data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : list.error && !list.data ? (
          <p className="empty" role="status">{t("sessions.listFail")}</p>
        ) : items.length === 0 ? (
          <p className="empty">
            {status || clientName
              ? t("sessions.emptyFiltered")
              : t("sessions.empty")}
          </p>
        ) : (
          <div className="table-frame">
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("sessions.th.session")}</th>
                  <th>{t("sessions.th.host")}</th>
                  <th>{t("sessions.th.agent")}</th>
                  <th>{t("sessions.th.modelDetail")}</th>
                  <th>{t("sessions.th.status")}</th>
                  <th className="num">{t("sessions.th.runCount")}</th>
                  <th>{t("sessions.th.started")}</th>
                  <th>{t("sessions.th.lastActivity")}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const hostName = item.machine_id
                    ? machinesById.get(item.machine_id)?.name ?? item.machine_id.slice(0, 8)
                    : "–";
                  const matchedTitle =
                    titleMap.get(item.id) ||
                    (item.external_session_id ? titleMap.get(item.external_session_id) : undefined) ||
                    null;
                  const parts = sessionTitleParts(item, matchedTitle, hostName === "–" ? null : hostName);
                  const modelName =
                    modelMap.get(item.id) ||
                    (item.external_session_id ? modelMap.get(item.external_session_id) : undefined) ||
                    "–";
                  const pillTone = item.status === "active" ? "active" : sessionPillClass(item.status);
                  return (
                    <tr
                      key={item.id}
                      onClick={() => {
                        setSelected(item);
                        setSelectedRunId(null);
                      }}
                      style={{ cursor: "pointer" }}
                      aria-selected={selected?.id === item.id}
                    >
                      <td title={sessionLabel(item)}>
                        <div className="session-title-cell">
                          <span className={`session-title-main${item.status === "active" ? " is-active" : ""}`}>
                            {parts.title}
                          </span>
                          <span className="session-title-sub">{parts.shortId}</span>
                        </div>
                      </td>
                      <td className="td-mono" title={item.machine_id ?? ""}>{hostName}</td>
                      <td className="td-mono td-muted" title={item.client_name ?? ""}>{agentLabel(item)}</td>
                      <td className="td-secondary" title={modelName}>{modelName}</td>
                      <td>
                        <span className={`pill ${pillTone}`}>
                          {SESSION_STATUS_LABELS[item.status] ?? item.status}
                        </span>
                      </td>
                      <td className="num td-mono">{dash(item.run_count)}</td>
                      <td className="td-mono td-muted">{fmtSessionTime(item.started_at)}</td>
                      <td className="td-mono td-muted">{fmtSessionTime(item.updated_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {list.error && list.data && (
          <p className="notice" role="status">{t("common.staleList")}</p>
        )}
      </section>

      {current && (
        <section className="panel">
          <header className="panel-head">
            <SessionDetailHeading
              session={current}
              titleMap={titleMap}
              hostName={current.machine_id ? machinesById.get(current.machine_id)?.name ?? null : null}
            />
            <button
              className="panel-link"
              type="button"
              onClick={() => {
                setSelected(null);
                setSelectedRunId(null);
              }}
            >
              {t("common.close")}
            </button>
          </header>
          <div className="panel-body">
            <h3 style={{ fontSize: 14, margin: "8px 0 6px" }}>{t("sessions.sectionInfo")}</h3>
            <div className="table-frame">
              <FieldTable rows={[
                [t("sessions.f.internalId"), current.id],
                [t("sessions.f.externalSessionId"), dash(current.external_session_id)],
                [t("sessions.f.agent"), agentLabel(current)],
                [t("sessions.f.client"), dash(current.client_name)],
                [t("sessions.f.machine"), <MachineField key="m" id={current.machine_id} />],
                [t("sessions.f.project"), dash(current.project_id)],
                [t("sessions.f.status"), SESSION_STATUS_LABELS[current.status] ?? current.status],
                [t("sessions.f.runCount"), dash(current.run_count)],
                [t("sessions.f.started"), fmtSessionTime(current.started_at)],
                [t("sessions.f.ended"), fmtSessionTime(current.ended_at)],
                [t("sessions.f.created"), fmtSessionTime(current.created_at)],
                [t("sessions.f.updated"), fmtSessionTime(current.updated_at)],
              ]} />
            </div>

            <SessionConversation key={current.id} sessionId={current.id} />

            <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", flexWrap: "wrap", gap: 8, margin: "16px 0 6px" }}>
              <h3 style={{ fontSize: 14, margin: 0 }}>
                {t("sessions.runsTitle")} <small>{t("sessions.runsSub", { n: SESSIONS_LIMIT })}</small>
              </h3>
              {runItems.length > 0 && <small>{t("sessions.runsClickHint")}</small>}
            </div>
            {runs.loading && !runs.data ? (
              <p className="empty" role="status">{t("sessions.runsLoading")}</p>
            ) : runs.error && !runs.data ? (
              <p className="empty" role="status">{t("sessions.runsFail")}</p>
            ) : runItems.length === 0 ? (
              <p className="empty">{t("sessions.runsEmpty")}</p>
            ) : (
              <div className="table-frame">
                <table className="usage-table">
                  <thead>
                    <tr>
                      <th>{t("sessions.th.status")}</th>
                      <th>{t("sessions.th.workId")}</th>
                      <th>{t("sessions.th.model")}</th>
                      <th>{t("sessions.th.lastSeen")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {runItems.map((run) => (
                      <tr
                        key={run.id}
                        onClick={() => setSelectedRunId(run.id)}
                        style={{ cursor: "pointer" }}
                        aria-selected={selectedRunId === run.id}
                      >
                        <td>
                          <span className={`pill ${runPillClass(run.status)}`}>
                            {RUN_STATUS_LABELS[run.status] ?? run.status}
                          </span>
                        </td>
                        <td title={run.external_run_id ?? run.id} className="td-id">
                          {run.external_run_id || run.id}
                        </td>
                        <td title={modelOf(run)} className="td-secondary">{modelOf(run)}</td>
                        <td className="td-mono td-muted">{fmtSessionTime(run.last_observed_at || run.updated_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {runs.error && runs.data && (
              <p className="notice" role="status">{t("sessions.runsStale")}</p>
            )}
          </div>
        </section>
      )}

      {selectedRunId && (
        <RunDetailPanel
          runId={selectedRunId}
          onClose={() => setSelectedRunId(null)}
          onNotFound={() => setSelectedRunId(null)}
        />
      )}
    </>
  );
}
