import { useMemo, useEffect, useRef, useState } from "react";
import Header from "./components/Header";
import KpiCards from "./components/KpiCards";
import { ThroughputPanel, ModelPanel, CostPanel } from "./components/MetricPanels";
import EventStream, { toEventRow } from "./components/EventStream";
import WorkTable, { toWorkRow } from "./components/WorkTable";
import AgentChatbot from "./components/AgentChatbot";
import SkillManager from "./features/skills/SkillManager";
import SkillRadar from "./features/radar/SkillRadar";
import UsagePage from "./features/usage/UsagePage";
import { usageApi, type UsageSummary } from "./features/usage/api";
import { useApi } from "./api/hooks";
import MonitorPage from "./features/monitor/MonitorPage";
import SessionsPage from "./features/sessions/SessionsPage";
import { RecentConversations } from "./features/sessions/ConversationTurns";
import RuntimePage from "./features/runtime/RuntimePage";
import AuditPage from "./features/audit/AuditPage";
import InfraPage from "./features/infra/InfraPage";
import { MachineDirectoryProvider, useMachineDirectory } from "./features/infra/MachineDirectory";
import { Icon } from "./components/icons";
import { active, useDashboardMetrics, type Run } from "./api/metrics";
import { Modal } from "./components/common";
import { ensureLang, getLang, setLang, t, type Lang } from "./i18n";

type View = "dashboard" | "monitor" | "sessions" | "runtime" | "audit" | "infra" | "skills" | "radar" | "usage";

const viewFromHash = (): View =>
  (location.hash === "#radar" || location.hash.startsWith("#radar?")) ? "radar"
    : (location.hash === "#skills" || location.hash.startsWith("#skills?")) ? "skills"
    : location.hash === "#usage" ? "usage"
    : (location.hash === "#sessions" || location.hash === "#runs" || location.hash.startsWith("#runs?")) ? "sessions"
    : location.hash === "#monitor" ? "monitor"
    : location.hash === "#runtime" ? "runtime"
    : location.hash === "#audit" ? "audit"
    : (location.hash === "#infra" || location.hash.startsWith("#infra?") || location.hash === "#device" || location.hash.startsWith("#device?")) ? "infra"
    : "dashboard";

/** 세션이 끝난 run은 run 상태가 뒤처져 있어도 진행 중이 아니다. */
export function isLiveRun(run: Run): boolean {
  return active.has(run.status) && !run.session_ended_at;
}

export default function App() {
  return (
    <MachineDirectoryProvider>
      <AppShell />
    </MachineDirectoryProvider>
  );
}

function AppShell() {
  const [view, setView] = useState<View>(viewFromHash);
  const [live, setLive] = useState(true);
  const [hours, setHours] = useState(24);
  const [metricDays, setMetricDays] = useState<7 | 30>(7);
  const metricUsage = useApi<UsageSummary>(view === "dashboard" ? usageApi.summary(metricDays) : null, 60000);
  const account = useApi<{
    user?: { role?: string };
    current_org_id?: string;
    organizations?: { id: string; role: string }[];
  }>("/api/v1/me", false);
  // 감사 로그는 조직 멤버십 role이 operator 이상이어야 한다(백엔드 RBAC).
  // 전역 user.role은 admin만 operator로 승격 인정(deps.py USER_ROLE_TO_RBAC).
  const orgRole = account.data?.organizations?.find(
    (o) => o.id === account.data?.current_org_id,
  )?.role;
  const isAdmin = orgRole === "operator" || account.data?.user?.role === "admin";
  const [machineId, setMachineId] = useState("");
  const [memberId, setMemberId] = useState("");
  const [userScope, setUserScope] = useState<"" | "admin" | "viewer">("");
  const [alertsOpen, setAlertsOpen] = useState(false);
  const [lang, setLangState] = useState<Lang>(getLang);
  // 빠른 연속 언어 전환 시 마지막 요청만 적용한다(이전 로드가 늦게 끝나 덮어쓰는 것 방지).
  const langReq = useRef(0);
  const { byId: machinesById, ready: machinesReady } = useMachineDirectory();

  // 디렉터리 로드 후 선택 머신이 사라졌으면 필터를 해제한다 — 삭제된
  // 머신에 고정된 machine_id가 /agents?machine_id= 404로 대시보드를
  // 깨지 않게 한다.
  useEffect(() => {
    if (machinesReady && machineId && !machinesById.has(machineId)) setMachineId("");
  }, [machinesReady, machineId, machinesById]);

  // 팀원 필터 정합성 — 선택 팀원이 머신을 하나도 소유하지 않게 되면 필터를
  // 해제하고(옵션에서 빠진 채 집계만 필터되는 어중간한 상태 방지), 선택 머신이
  // 그 팀원의 소유가 아니면 머신 필터를 해제한다(두 필터의 모순 조합 방지).
  const memberMachineIds = useMemo(() => {
    // 디렉터리 미완성(최초 로드·폴링 순간 실패)엔 무필터로 둔다 — 빈 세트로
    // 필터가 걸려 대시보드 전체가 공백이 되고 해제 UI까지 사라지는 회귀 방지.
    if (!memberId || !machinesReady) return null;
    return new Set(
      [...machinesById.values()].filter((m) => m.owner_user_id === memberId).map((m) => m.id),
    );
  }, [memberId, machinesById]);
  useEffect(() => {
    if (!machinesReady || !memberId) return;
    if (!memberMachineIds || memberMachineIds.size === 0) {
      setMemberId("");
      return;
    }
    if (machineId && !memberMachineIds.has(machineId)) setMachineId("");
  }, [machinesReady, memberId, memberMachineIds, machineId]);

  // 대시보드/다이얼로그가 보일 때만 지표 폴링·이벤트 스트림을 켠다.
  const data = useDashboardMetrics(live, hours, view === "dashboard" || alertsOpen, machineId, view === "dashboard" ? memberMachineIds : null);
  const accessError = [data.agents.status, data.runs.status, data.history.status].includes(401);
  const agents = data.agents.data?.items ?? [];
  const runs = data.recentRuns;
  const agentCount = data.agents.data ? agents.filter((agent) => agent.connection_state === "online" && agent.runtime_state === "running").length : null;
  const sessionCount = data.runs.data
    ? new Set(runs.filter((run) => isLiveRun(run) && run.session_id).map((run) => run.session_id)).size
    : null;
  const events = data.events.map(toEventRow);
  const alerts = events.filter((event) => event.level === "WARN" || event.level === "ERROR");
  const dataError = data.agents.error || data.runs.error || data.history.error;
  const work = runs
    .filter(
      (run) =>
        !run.session_ended_at &&
        run.client_name !== "local-agent" &&
        run.client_name !== "agentcenter-runtime" &&
        !run.session_external_id?.startsWith("host:") &&
        !run.session_external_id?.startsWith("runtime:") &&
        !(run as { is_review_thread?: boolean }).is_review_thread,
    )
    .map((run) =>
      toWorkRow(run, run.machine_id ? machinesById.get(run.machine_id)?.name : undefined),
    );
  const hostAgents = (data.agents.data?.items ?? []).filter((a) => a.client_name === "local-agent");
  const hostOnlineCount = hostAgents.filter((a) => a.connection_state === "online").length;
  const hostNames = hostAgents.map((a) => {
    const name = (a.machine_id ? machinesById.get(a.machine_id)?.name : undefined) || a.display_name || "PC";
    return `${name}: ${a.connection_state === "online" ? "온라인" : "오프라인"}`;
  });
  const hostStatus =
    hostAgents.length === 0
      ? null
      : hostAgents.length === 1
        ? {
            name: (hostAgents[0].machine_id ? machinesById.get(hostAgents[0].machine_id)?.name : undefined) || hostAgents[0].display_name || "PC",
            online: hostAgents[0].connection_state === "online",
            title: hostNames[0],
          }
        : {
            name: `호스트 ${hostOnlineCount}/${hostAgents.length}`,
            online: hostOnlineCount > 0,
            title: hostNames.join(" | "),
          };

  useEffect(() => {
    const update = () => setView(viewFromHash());
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);

  useEffect(() => {
    // 앱이 렌더하는 컨테이너(#root) 안만 관찰한다 — body 전체 subtree를
    // 보면 앱 외부 DOM 변경에도 mark()가 불필요하게 실행된다.
    const root = document.getElementById("root");
    if (!root) return;
    const mark = () => {
      root.querySelectorAll<HTMLElement>(".panel-body:has(.usage-table)")
        .forEach((el) => { if (!el.hasAttribute("tabindex")) el.tabIndex = 0; });
    };
    mark();
    const mo = new MutationObserver(mark);
    mo.observe(root, { childList: true, subtree: true });
    return () => mo.disconnect();
  }, []);

  const rawRuns = data.runs.data?.items ?? [];
  const lastRun = rawRuns[rawRuns.length - 1];
  const lastRunMs = lastRun ? Date.parse(lastRun.last_observed_at || lastRun.updated_at || lastRun.created_at) : NaN;
  const hasMoreInWindow =
    Boolean(data.runs.data?.next_cursor) &&
    Number.isFinite(lastRunMs) &&
    lastRunMs >= Date.now() - hours * 3600_000;
  return (
    <>
      <Header {...{ live, hours, lang }}
        section={t(`section.${view === "radar" ? "radar" : view}`)}
        setLive={setLive} setHours={setHours}
        alertCount={alerts.length} onAlerts={() => setAlertsOpen(true)}
        onLang={(next) => {
          // 사전 청크를 먼저 받은 뒤 언어를 바꿔 키 노출 없이 전환한다.
          const req = ++langReq.current;
          void ensureLang(next).then(() => {
            if (req !== langReq.current) return;
            setLang(next);
            setLangState(next);
          });
        }}
        machineId={view === "dashboard" ? machineId : ""}
        onMachine={view === "dashboard" ? setMachineId : undefined}
        memberId={view === "dashboard" ? memberId : ""}
        onMember={view === "dashboard" ? setMemberId : undefined}
        showHours={view === "dashboard"}
        hostStatus={hostStatus} />
      <aside className="sidebar">
        <nav aria-label={t("nav.aria")}>
          <a href="#" className={view === "dashboard" ? "selected" : ""} aria-current={view === "dashboard" ? "page" : undefined}><Icon name="layers" size={18} />{t("nav.dashboard")}</a>
          <p className="nav-group">{t("nav.groupObserve")}</p>
          <a href="#sessions" className={`nav-sub${view === "sessions" ? " selected" : ""}`} aria-current={view === "sessions" ? "page" : undefined}><Icon name="message" size={18} />{t("nav.sessions")}</a>
          <a href="#runtime" className={`nav-sub${view === "runtime" ? " selected" : ""}`} aria-current={view === "runtime" ? "page" : undefined}><Icon name="spark" size={18} />{t("nav.runtime")}</a>
          <a href="#monitor" className={`nav-sub${view === "monitor" ? " selected" : ""}`} aria-current={view === "monitor" ? "page" : undefined}><Icon name="latency" size={18} />{t("nav.monitor")}</a>
          <p className="nav-group">{t("nav.groupOps")}</p>
          <a href="#infra" className={`nav-sub${view === "infra" ? " selected" : ""}`} aria-current={view === "infra" ? "page" : undefined}><Icon name="robot" size={18} />{t("nav.infra")}</a>
          {isAdmin && <a href="#audit" className={`nav-sub${view === "audit" ? " selected" : ""}`} aria-current={view === "audit" ? "page" : undefined}><Icon name="code" size={18} />{t("nav.audit")}</a>}
          <p className="nav-group">{t("nav.groupAssets")}</p>
          <a href="#usage" className={`nav-sub${view === "usage" ? " selected" : ""}`} aria-current={view === "usage" ? "page" : undefined}><Icon name="dollar" size={18} />{t("nav.usage")}</a>
          <a href="#skills" className={`nav-sub${view === "skills" ? " selected" : ""}`} aria-current={view === "skills" ? "page" : undefined}><Icon name="box" size={18} />{t("nav.skills")}</a>
          <a href="#radar" className={`nav-sub${view === "radar" ? " selected" : ""}`} aria-current={view === "radar" ? "page" : undefined}><Icon name="search" size={18} />{t("nav.radar")}</a>
        </nav>
      </aside>
      <main className="page">
        {view === "skills" ? <SkillManager /> : view === "radar" ? <SkillRadar /> : view === "usage" ? <UsagePage /> : view === "monitor" ? <MonitorPage /> : view === "sessions" ? <SessionsPage /> : view === "runtime" ? <RuntimePage /> : view === "audit" ? (
          isAdmin ? <AuditPage /> : account.loading ? null : (
            <div className="page-head">
              <h1>{t("audit.titlePre")}<em>{t("audit.titleEm")}</em></h1>
              <p className="notice" role="status">{t("audit.denied403")}</p>
            </div>
          )
        ) : view === "infra" ? <InfraPage /> : <>
          <div className="page-head">
            <div className="page-head-main">
              <h1>{t("section.dashboard")}</h1>
              <p>{t("dash.subtitle")}</p>
            </div>
            {isAdmin && (
              <div className="work-controls" style={{ padding: 0 }}>
                <select
                  aria-label="사용자 권한별 조회"
                  value={userScope}
                  onChange={(e) => setUserScope(e.target.value as "" | "admin" | "viewer")}
                >
                  <option value="">전체</option>
                  <option value="admin">관리자</option>
                  <option value="viewer">일반 사용자</option>
                </select>
              </div>
            )}
          </div>
          {accessError && <div className="notice" role="status">{t("dash.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("dash.loginPost")}</div>}
          {dataError && !accessError && <p className="notice" role="status">{t("dash.loadFail")}</p>}
          <KpiCards
            agentCount={agentCount == null ? null : `${agentCount}${data.agents.data?.next_cursor ? "+" : ""}`}
            sessionCount={sessionCount == null ? null : String(sessionCount)} />
          <WorkTable rows={work} hasMore={hasMoreInWindow} />
          <RecentConversations />
          <section className="panel-section" aria-label={t("mp.sectionTitle")}>
            <div className="panel-section-head">
              <div className="panel-section-title">
                <h2>{t("mp.sectionTitle")}</h2>
                {memberId && <small className="panel-scope-hint">{t("mp.orgWideHint")}</small>}
              </div>
              <div className="view-switch" role="group" aria-label={t("mp.sectionTitle")}>
                <button type="button" aria-pressed={metricDays === 7} onClick={() => setMetricDays(7)}>{t("mp.days7")}</button>
                <button type="button" aria-pressed={metricDays === 30} onClick={() => setMetricDays(30)}>{t("mp.days30")}</button>
              </div>
            </div>
            <div className="metrics-grid">
              <ThroughputPanel days={metricDays} usageData={metricUsage.data} />
              <ModelPanel days={metricDays} usageData={metricUsage.data} />
              <CostPanel days={metricDays} usageData={metricUsage.data} />
            </div>
          </section>
        </>}
      </main>
      {alertsOpen && <Modal title={t("dash.modalAlerts")} close={() => setAlertsOpen(false)}>
        <EventStream events={alerts} />
      </Modal>}
      <AgentChatbot />
    </>
  );
}
