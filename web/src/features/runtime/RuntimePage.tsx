import { Fragment, useState } from "react";
import { useApi, useCursorStack } from "../../api/hooks";
import type { EventView, Page, RunView } from "../../api/types";
import {
  dash,
  FieldTable,
  fmtTime,
  modelOf,
  RUN_STATUSES,
  RUN_STATUS_LABELS,
  runPillClass,
} from "../../components/common";
import { t } from "../../i18n";
import { Pager } from "../../components/Pager";
import {
  runtimeApi,
  RUNTIME_LIMIT,
  RUNTIME_POLL_MS,
  type RuntimeAgent,
  type RuntimeSession,
} from "./api";
import {
  agentEnabled,
  agentToolNames,
  isRuntimeRun,
} from "./model";

/** 런타임 모듈 읽기 전용 페이지 — 에이전트 정의·런타임 세션·런타임 실행과
 *  실행 이벤트 타임라인. 쓰기(생성/취소/승인)는 v1 범위 밖. */
export default function RuntimePage() {
  const agentsStack = useCursorStack();
  const sessionsStack = useCursorStack();
  const runsStack = useCursorStack();
  const [status, setStatus] = useState("");
  const [selected, setSelected] = useState<RunView | null>(null);
  const [hoveredSessionId, setHoveredSessionId] = useState<string | null>(null);

  const agents = useApi<Page<RuntimeAgent>>(
    runtimeApi.agents({ cursor: agentsStack.cursor || undefined }),
    RUNTIME_POLL_MS,
  );
  const sessions = useApi<Page<RuntimeSession>>(
    runtimeApi.sessions({ cursor: sessionsStack.cursor || undefined }),
    RUNTIME_POLL_MS,
  );
  const runs = useApi<Page<RunView>>(
    runtimeApi.runs({ status, cursor: runsStack.cursor || undefined }),
    RUNTIME_POLL_MS,
  );
  const events = useApi<Page<EventView>>(
    selected ? runtimeApi.runEvents(selected.id) : null,
    RUNTIME_POLL_MS,
  );
  const hoveredEvents = useApi<Page<EventView>>(
    hoveredSessionId ? runtimeApi.sessionEvents(hoveredSessionId) : null,
    0,
  );

  const denied =
    agents.status === 401 || agents.status === 403 ||
    sessions.status === 401 || sessions.status === 403 ||
    runs.status === 401 || runs.status === 403;
  if (denied) {
    return (
      <div className="page-head">
        <h1>{t("runtime.titlePre")}<em>{t("runtime.titleEm")}</em></h1>
        <p className="notice" role="status">
          {t("runtime.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("runtime.loginPost")}
        </p>
      </div>
    );
  }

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
  const isViewerOnly =
    !isAdmin &&
    (userRole === "viewer" || (account.data?.memberships ?? []).some((m) => m.role === "viewer"));

  const rawAgentItems = agents.data?.items ?? [];
  const agentItems = rawAgentItems.filter((a) => {
    if (!isViewerOnly) return true;
    const tools = agentToolNames(a);
    const isAdminTool =
      tools.some((tool) => tool.endsWith("_admin")) ||
      a.name.includes("Administrator") ||
      a.name.includes("Organization");
    const isOwnTool =
      tools.some((tool) => tool.endsWith("_own")) ||
      a.name.includes("Assistant") ||
      a.name.includes("Personal");
    return isOwnTool && !isAdminTool;
  });
  const agentTools = new Map(agentItems.map((a) => [a.id, agentToolNames(a)]));
  const sessionItems = [...(sessions.data?.items ?? [])].sort((a, b) => {
    const ta = new Date(a.updated_at || a.created_at || 0).getTime();
    const tb = new Date(b.updated_at || b.created_at || 0).getTime();
    return tb - ta;
  });
  // 관제 목록은 origin 필터가 없어 페이지 단위로 런타임 행만 추린다 —
  // 런타임 실행이 페이지 경계에 걸치면 다음 페이지에서 이어서 보인다.
  const runItems = (runs.data?.items ?? []).filter(isRuntimeRun);
  const eventItems = events.data?.items ?? [];

  return (
    <>
      <div className="page-head">
        <h1>{t("runtime.titlePre")}<em>{t("runtime.titleEm")}</em></h1>
        <p>{t("runtime.desc")}</p>
      </div>

      <section className="panel">
        <header className="panel-head">
          <h2>{t("runtime.agentsTitle")} <small>{t("runtime.agentsSub")}</small></h2>
        </header>
        <div className="panel-body">
          {agents.loading && !agents.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : agents.error && !agents.data ? (
            <p className="empty" role="status">{t("runtime.agentsFail")}</p>
          ) : agentItems.length === 0 ? (
            <p className="empty">{t("runtime.agentsEmpty")}</p>
          ) : (
            <div className="table-scroll-5">
              <table className="usage-table">
                <thead>
                  <tr>
                    <th>{t("runtime.th.toolName")}</th>
                    <th>{t("runtime.th.toolDesc")}</th>
                    <th>{t("runtime.th.model")}</th>
                    <th>{t("runtime.th.enabled")}</th>
                    <th>{t("runtime.th.lastCalled")}</th>
                  </tr>
                </thead>
                <tbody>
                  {agentItems.map((agent) => {
                    const tools = agentToolNames(agent);
                    return (
                      <tr key={agent.id}>
                        <td title={agent.name}>{tools.length > 0 ? tools.join(", ") : agent.name}</td>
                        <td>{dash(agent.description)}</td>
                        <td title={agent.model ?? ""}>{dash(agent.model)}</td>
                        <td>
                          <span className={`pill ${agentEnabled(agent) ? "end" : "planning"}`}>
                            {agentEnabled(agent) ? t("runtime.enabled") : t("runtime.disabled")}
                          </span>
                        </td>
                        <td>{fmtTime(agent.updated_at || agent.created_at)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          {agents.error && agents.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}
          {(agentsStack.canPrev || agents.data?.next_cursor) && (
            <div className="work-controls">
              <Pager
                canPrev={agentsStack.canPrev}
                canNext={Boolean(agents.data?.next_cursor)}
                loading={agents.loading}
                onPrev={agentsStack.pop}
                onNext={() => agentsStack.push(agents.data?.next_cursor)}
              />
            </div>
          )}
        </div>
      </section>

      <section className="panel">
        <header className="panel-head">
          <h2>{t("runtime.sessionsTitle")} <small>{t("runtime.sessionsSub")}</small></h2>
        </header>
        <div className="panel-body">
          {sessions.loading && !sessions.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : sessions.error && !sessions.data ? (
            <p className="empty" role="status">{t("runtime.sessionsFail")}</p>
          ) : sessionItems.length === 0 ? (
            <p className="empty">{t("runtime.sessionsEmpty")}</p>
          ) : (
            <div className="table-scroll-5">
              <table className="usage-table">
                <thead>
                  <tr>
                    <th>{t("runtime.th.question")}</th>
                    <th>{t("runtime.th.calledTools")}</th>
                    <th>{t("runtime.th.created")}</th>
                    <th>{t("runtime.th.answeredAt")}</th>
                  </tr>
                </thead>
                <tbody onMouseLeave={() => setHoveredSessionId(null)}>
                  {sessionItems.map((session) => {
                    const tools = (session.agent_id ? agentTools.get(session.agent_id) : undefined) ?? [];
                    const sessionRun = runItems.find((r) => r.session_id === session.id) ?? null;
                    const isHovered = hoveredSessionId === session.id;
                    const allHoverEvents = isHovered ? (hoveredEvents.data?.items ?? []) : [];
                    const filteredHoverEvents = allHoverEvents.filter(
                      (ev) => ev.type === "runtime.graph_node" || ev.type === "tool_call",
                    );
                    const nodeEvents = filteredHoverEvents.length > 0 ? filteredHoverEvents : allHoverEvents;
                    return (
                      <Fragment key={session.id}>
                        <tr
                          style={{ cursor: "pointer" }}
                          onMouseEnter={() => setHoveredSessionId(session.id)}
                          onClick={() => { if (sessionRun) setSelected(sessionRun); }}
                        >
                          <td title={session.id}>{session.title || session.id}</td>
                          <td title={tools.join(", ")}>{tools.length > 0 ? tools.join(", ") : "–"}</td>
                          <td>{fmtTime(session.created_at)}</td>
                          <td>{fmtTime(session.updated_at)}</td>
                        </tr>
                        {isHovered && (
                          <tr>
                            <td colSpan={4} style={{ background: "var(--surface-low)", padding: "8px 14px", fontSize: 12, color: "var(--on-surface-variant)" }}>
                              {hoveredEvents.loading && !hoveredEvents.data ? (
                                t("common.loading")
                              ) : nodeEvents.length === 0 ? (
                                t("runtime.eventsEmpty")
                              ) : (
                                <span>
                                  {nodeEvents.map((ev) => {
                                    const p = ev.payload as Record<string, unknown> | null;
                                    const label = (p?.node as string) || (p?.tool as string) || ev.type;
                                    return label;
                                  }).join(" → ")}
                                </span>
                              )}
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          {sessions.error && sessions.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}
          {(sessionsStack.canPrev || sessions.data?.next_cursor) && (
            <div className="work-controls">
              <Pager
                canPrev={sessionsStack.canPrev}
                canNext={Boolean(sessions.data?.next_cursor)}
                loading={sessions.loading}
                onPrev={sessionsStack.pop}
                onNext={() => sessionsStack.push(sessions.data?.next_cursor)}
              />
            </div>
          )}
        </div>
      </section>

      <section className="panel">
        <header className="panel-head">
          <h2>{t("runtime.runsTitle")} <small>{t("runtime.runsSub")}</small></h2>
        </header>
        <div className="work-controls">
          <label>
            {t("runtime.f.status")}{" "}
            <select
              value={status}
              onChange={(event) => {
                setStatus(event.target.value);
                runsStack.reset();
              }}
              aria-label={t("runtime.statusFilter")}
            >
              <option value="">{t("common.all")}</option>
              {RUN_STATUSES.map((key) => (
                <option key={key} value={key}>{RUN_STATUS_LABELS[key]}</option>
              ))}
            </select>
          </label>
          {(runsStack.canPrev || runs.data?.next_cursor) && (
            <Pager
              canPrev={runsStack.canPrev}
              canNext={Boolean(runs.data?.next_cursor)}
              loading={runs.loading}
              onPrev={runsStack.pop}
              onNext={() => runsStack.push(runs.data?.next_cursor)}
            />
          )}
        </div>
        <div className="panel-body">
          {runs.loading && !runs.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : runs.error && !runs.data ? (
            <p className="empty" role="status">{t("runtime.runsFail")}</p>
          ) : runItems.length === 0 ? (
            <p className="empty">
              {status ? t("runtime.runsEmptyStatus", { status: RUN_STATUS_LABELS[status] ?? status }) : t("runtime.runsEmpty")}
            </p>
          ) : (
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("runtime.th.status")}</th>
                  <th>{t("runtime.th.workId")}</th>
                  <th>{t("runtime.th.model")}</th>
                  <th>{t("runtime.th.session")}</th>
                  <th>{t("runtime.th.lastSeen")}</th>
                </tr>
              </thead>
              <tbody>
                {runItems.map((run) => (
                  <tr
                    key={run.id}
                    onClick={() => setSelected(run)}
                    style={{ cursor: "pointer" }}
                    aria-selected={selected?.id === run.id}
                  >
                    <td>
                      <span className={`pill ${runPillClass(run.status)}`}>
                        {RUN_STATUS_LABELS[run.status] ?? run.status}
                      </span>
                    </td>
                    <td title={run.external_run_id ?? run.id}>
                      {dash(run.external_run_id) !== "–" ? run.external_run_id : run.id}
                    </td>
                    <td title={modelOf(run)}>{modelOf(run)}</td>
                    <td title={run.session_external_id ?? ""}>{dash(run.session_external_id)}</td>
                    <td>{fmtTime(run.last_observed_at || run.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {runs.error && runs.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}
        </div>
      </section>

      {selected && (
        <section className="panel">
          <header className="panel-head">
            <h2>
              {t("runtime.detailTitle")} <small>– {selected.external_run_id || selected.id}</small>
            </h2>
            <button className="panel-link" onClick={() => setSelected(null)}>{t("common.close")}</button>
          </header>
          <div className="panel-body">
            <FieldTable rows={[
              [t("runtime.f.id"), selected.id],
              [t("runtime.f.status"), RUN_STATUS_LABELS[selected.status] ?? selected.status],
              [t("runtime.f.model"), modelOf(selected)],
              [t("runtime.f.session"), dash(selected.session_external_id)],
              [t("runtime.f.agent"), dash(selected.client_name)],
              [t("runtime.f.lastObserved"), fmtTime(selected.last_observed_at)],
              [t("runtime.f.created"), fmtTime(selected.created_at)],
              [t("runtime.f.updated"), fmtTime(selected.updated_at)],
            ]} />

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
              {t("runtime.eventsTitle")} <small>{t("runtime.eventsSub", { n: RUNTIME_LIMIT })}</small>
            </h3>
            {events.loading && !events.data ? (
              <p className="empty" role="status">{t("common.loading")}</p>
            ) : events.error && !events.data ? (
              <p className="empty" role="status">{t("runtime.detailFail")}</p>
            ) : eventItems.length === 0 ? (
              <p className="empty">{t("runtime.eventsEmpty")}</p>
            ) : (
              <table className="usage-table">
                <thead>
                  <tr>
                    <th>{t("runtime.th.occurred")}</th>
                    <th>{t("runtime.th.type")}</th>
                    <th>{t("runtime.th.payload")}</th>
                  </tr>
                </thead>
                <tbody>
                  {eventItems.map((event) => {
                    const payload = JSON.stringify(event.payload ?? {});
                    return (
                      <tr key={event.id}>
                        <td>{fmtTime(event.occurred_at || event.received_at)}</td>
                        <td title={event.type}>{event.type}</td>
                        <td title={payload} style={{ overflowWrap: "anywhere" }}>
                          {payload.length > 160 ? `${payload.slice(0, 160)}…` : payload}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {events.error && events.data && (
              <p className="notice" role="status">{t("common.staleDetail")}</p>
            )}
          </div>
        </section>
      )}
    </>
  );
}
