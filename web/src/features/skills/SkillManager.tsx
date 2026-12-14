import { parseSkillSelection, resolveSkillSelection, type SkillSelection } from "../assistant/skill-navigation";
import { SkillCardDescription } from "./components/SkillCardDescription";
import { licenseShort } from "../radar/model";
/** Skill Manager — 로컬 스킬 인벤토리 목록/주제 필터/3D 그래프 + 관리 ops.
 *  spec 010 US2+US3 — workmateboard v2/features/skills/index.tsx 이식.
 *  모든 변경은 POST /api/v1/skills/ops로 op를 큐잉하고 수집기가 비동기
 *  적용한다. 작업 완료 후 인벤토리 반영 지연도 확인하도록 10초 간격으로 재조회한다. */
import { Suspense, lazy, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import { useApi } from "../../api/hooks";
import type { Page } from "../../api/metrics";
import { useDialogFocus } from "../../components/common";
import { t } from "../../i18n";
import {
  createSkillOp,
  skillsApi,
  waitSkillOp,
  skillOpSettled,
  type SkillItem,
  type SkillOpRecord,
  type SkillsResponse,
} from "./api";
import { RadarTopics } from "../radar/RadarTopics";
// three.js는 무거우므로 3D 탭을 열 때만 로드한다.
const SkillsGraph3D = lazy(() =>
  import("./graph3d").then((m) => ({ default: m.SkillsGraph3D })),
);
import {
  applyFilters,
  canManageSkillMachine,
  effectiveSkillOrgRole,
  groupExtraCount,
  groupSkillInstallations,
  groupSourceIds,
  matchesSkillKey,
  resolveInstallation,
  skillEnabled,
  skillKey,
  resolveSkillDetail,
  skillKpis,
  skillTopic,
  topicLabel,
  skillTopicChoices,
  type SkillAccount,
} from "./model";
import { EnabledSwitch } from "./components/EnabledSwitch";
import { InstallDialog } from "./components/InstallDialog";
import { SkillDetail } from "./components/SkillDetail";
import { SourceSelect } from "./components/SourceSelect";
import { UploadDialog } from "./components/UploadDialog";
import { SkillOperationStatus } from "./components/SkillOperationStatus";
import { SkillHistory } from "./components/SkillHistory";
import { SkillInspectionTags } from "./components/SkillInspectionTags";
import { SkillLibrary } from "./components/SkillLibrary";
import { SkillCollectorStatus } from "./components/SkillCollectorStatus";
import { parseDeleteConfirmation, resolveDeleteTarget, type LocalSkillTarget } from "./installConflict";

const ENABLED_FILTERS = ["all", "true", "false"] as const;
type EnabledFilter = (typeof ENABLED_FILTERS)[number];
type Tab = "list" | "graph";
type DialogKind = "install" | "upload" | null;

/** 해시 진입 판정 — 서버/테스트(Node) 렌더에는 location이 없다. */
const libraryHashOpen = () =>
  typeof window !== "undefined" && window.location.hash.startsWith("#skills?section=");

export default function SkillManager() {
  const localSkillManage = import.meta.env.AGENTCENTER_LOCAL_SKILL_MANAGE === "true";
  const readOnlyPreview = import.meta.env.AGENTCENTER_READ_ONLY_PREVIEW === "true";
  const [libraryOpen, setLibraryOpen] = useState(libraryHashOpen);
  useEffect(() => {
    const change = () => setLibraryOpen(libraryHashOpen());
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  const [tab, setTab] = useState<Tab>("list");
  const [qDraft, setQDraft] = useState("");
  const [q, setQ] = useState("");
  const [source, setSource] = useState("");
  const [machineId, setMachineId] = useState("");
  const [userFilter, setUserFilter] = useState("");
  const [selectedTopic, setSelectedTopic] = useState<string | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [operations, setOperations] = useState<Record<string, SkillOpRecord>>({});
  const controllers = useRef(new Map<string, AbortController>());
  useEffect(() => () => { controllers.current.forEach((ctrl) => ctrl.abort()); }, []);
  const [enabledFilter, setEnabledFilter] = useState<EnabledFilter>("all");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [deleteRequested, setDeleteRequested] = useState(false);
  const [confirmKey, setConfirmKey] = useState<string | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [visibleCount, setVisibleCount] = useState(100);
  const [notice, setNotice] = useState("");
  const [dialog, setDialog] = useState<DialogKind>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  const [viewTarget, setViewTarget] = useState<SkillSelection | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<LocalSkillTarget | null>(null);
  useEffect(() => {
    const readIntent = () => {
      const view = parseSkillSelection(window.location.hash);
      setViewTarget(view);
      if (view) {
        setRefreshTick(n => n + 1);
        setQ(""); setQDraft(""); setSource(""); setEnabledFilter("all"); setMachineId(view.machineId);
        setUserFilter(""); setSelectedTopic(null); setLibraryOpen(false); setSelectedKey(null); setDialog(null); setTab("list"); setDeleteRequested(false);
      }
      const target = parseDeleteConfirmation(window.location.hash);
      setDeleteTarget(target);
      if (target) {
        setQ(""); setQDraft(""); setSource(""); setEnabledFilter("all"); setMachineId(target.machineId);
        setUserFilter(""); setSelectedTopic(null);
        setLibraryOpen(false); setSelectedKey(null); setDialog(null); setTab("list");
      }
    };
    readIntent();
    window.addEventListener("hashchange", readIntent);
    return () => window.removeEventListener("hashchange", readIntent);
  }, []);

  const listPath = skillsApi.list({ q, source, machineId, userId: userFilter, enabled: enabledFilter, refreshTick });
  const { data, loading, error, status } = useApi<SkillsResponse>(listPath, 10_000);
  const machines = useApi<Page<{ id: string; name: string; owner_user_id?: string | null }>>("/api/v1/machines?limit=200", 10_000);
  const members = useApi<{ items: { user_id: string; display_name: string; email: string; role: string }[] }>("/api/v1/org/members", false);
  const account = useApi<SkillAccount>("/api/v1/me", false);

  const machineOwners = useMemo(
    () => new Map((machines.data?.items ?? []).map((m) => [m.id, m.owner_user_id ?? ""])),
    [machines.data],
  );
  const knownMachineOwners = useMemo(() => {
    const owners = new Map(machineOwners);
    for (const item of data?.items ?? []) {
      if (item.machine_id && typeof item.owner_user_id === "string" && !owners.has(item.machine_id)) {
        owners.set(item.machine_id, item.owner_user_id);
      }
    }
    return owners;
  }, [machineOwners, data]);
  const accountReady = !account.loading && !account.error && !!account.data?.user?.id;
  const authzAccount = accountReady && account.data ? account.data : undefined;
  const effectiveRole = effectiveSkillOrgRole(authzAccount);
  const canManageMachine = (machine: string | undefined, itemOwner?: string | null) =>
    canManageSkillMachine(authzAccount, machine, knownMachineOwners, itemOwner);
  const manageDisabledReason = (machine: string | undefined, itemOwner?: string | null) => {
    if (canManageMachine(machine, itemOwner)) return undefined;
    if (account.loading) return t("common.loading");
    if (!accountReady) return t("inlineSkill.permissionFailed");
    return effectiveRole === "viewer" ? t("personalInstall.notOwner") : t("skills.op.forbidden");
  };
  const operatorReadOps = effectiveRole === "operator";
  // 사용자 필터 드롭다운은 머신을 하나라도 소유한 사용자만 표시 —
  // 머신 없는 사용자는 수집 데이터를 낼 수 없어 선택 의미가 없다.
  const machineOwnerIds = new Set(
    [...machineOwners.values()].filter((id) => id !== ""),
  );
  const filterableMembers = (members.data?.items ?? []).filter((m) =>
    machineOwnerIds.has(m.user_id),
  );
  // 선택한 사용자의 머신이 모두 사라지면 옵션에서 빠진다 — 표시는 전체인데
  // 목록만 필터되는 어중간한 상태를 막기 위해 선택을 해제한다.
  useEffect(() => {
    if (userFilter && members.data && machines.data && !filterableMembers.some((m) => m.user_id === userFilter)) {
      setUserFilter("");
    }
  }, [userFilter, filterableMembers, members.data, machines.data]);

  const sources = data?.sources ?? [];
  const rawItems = data?.items ?? [];
  const opsPending = data?.ops_pending ?? 0;

  // 서버가 user_id/email·machine_id 필터를 SQL에서 적용하므로 여기서는
  // 같은 머신·같은 콘텐츠 설치만 카드로 묶는다. /machines 첫 페이지에 없는
  // 머신까지 클라이언트 소유자 맵으로 다시 걸러내면 내 스킬이 사라진다.
  const baseItems = useMemo(
    () => groupSkillInstallations(applyFilters(rawItems, { q, source, enabled: enabledFilter })),
    [rawItems, q, source, enabledFilter],
  );
  // 구버전 수집기는 SKILL.md frontmatter license를 보내지 않는다 — 같은 스킬의
  // 다른 머신 설치가 선언한 license를 이름으로 폴백해 "없음" 오표시를 막는다.
  // 서버 필터가 이미 소유자 범위를 제한했으므로 확산 없이 표시만 보완한다.
  const licenseByName = useMemo(() => {
    const map = new Map<string, string>();
    for (const it of rawItems) {
      const license = it.license?.trim();
      if (license && license !== "unknown" && !map.has(it.name)) map.set(it.name, license);
    }
    return map;
  }, [rawItems]);
  // 적용 중인 주제가 현재 필터 결과에 없으면 선택지에서 사라져 해제할 수 없게 된다 —
  // 선택된 주제는 count 0이라도 항상 선택지에 유지한다.
  const topicChoices = useMemo(() => {
    const choices = skillTopicChoices(baseItems);
    if (selectedTopic && !choices.some((c) => c.topic === selectedTopic)) {
      choices.push({ topic: selectedTopic, count: 0 });
    }
    return choices;
  }, [baseItems, selectedTopic]);
  const items = useMemo(() => applyFilters(baseItems, { topic: selectedTopic ?? undefined }), [baseItems, selectedTopic]);
  const kpis = useMemo(() => skillKpis(items, sources, opsPending), [items, sources, opsPending]);
  // 재조회 중에는 items가 잠시 비어 상세 모달이 언마운트된다. 그러면 모달 내부 상태
  // (삭제 확인 단계 등)가 초기화되므로, 선택 항목을 ref로 유지해 재사용한다.
  const lastSelected = useRef<SkillItem | null>(null);
  // 그룹 카드가 매칭되면 키가 지목하는 설치 행을 고른다 — 삭제 네비게이션이
  // 비primary 설치를 지목해도 op이 정확한 (source,name)에 적용되게 한다.
  const selectedGroup = items.find((i) => matchesSkillKey(i, selectedKey)) ?? null;
  const foundSelected = selectedGroup ? resolveInstallation(selectedGroup, selectedKey) : null;
  if (foundSelected && !error) lastSelected.current = foundSelected;
  const selected = resolveSkillDetail(selectedKey, foundSelected, lastSelected.current, loading, error);
  const selectedManageReason = selected
    ? manageDisabledReason(selected.machine_id, selected.owner_user_id)
    : undefined;
  const detailDialogRef = useDialogFocus(selected !== null);
  // 카드의 삭제 버튼 → 화면 중앙 삭제 확인 팝업(상세 모달과 별개).
  // 확인창은 열 때 지목한 설치에 고정한다 — 갱신으로 primary가 바뀌어도
  // 확인한 대상과 삭제되는 대상이 달라지면 안 된다.
  const confirmGroup = confirmKey ? items.find((i) => matchesSkillKey(i, confirmKey)) ?? null : null;
  const confirmItem = confirmGroup ? resolveInstallation(confirmGroup, confirmKey) : null;
  const confirmManageReason = confirmItem
    ? manageDisabledReason(confirmItem.machine_id, confirmItem.owner_user_id)
    : undefined;
  const confirmDialogRef = useDialogFocus(confirmItem !== null);
  useEffect(() => {
    if (error || (!loading && !foundSelected)) {
      lastSelected.current = null;
      setSelectedKey(null);
    }
  }, [error, loading, foundSelected]);

  // Re-resolve the exact installation from a fresh API response, never from a chat label.
  useEffect(() => {
    if (!viewTarget || loading || q || source || selectedTopic || enabledFilter !== "all" || userFilter || machineId !== viewTarget.machineId) return;
    const target = error ? null : resolveSkillSelection(rawItems, viewTarget);
    if (target) { setDeleteRequested(false); setSelectedKey(skillKey(target)); }
    else setNotice(t("assistantSkills.reselect"));
    setViewTarget(null);
    if (typeof window !== "undefined" && parseSkillSelection(window.location.hash))
      window.history.replaceState(window.history.state, "", "#skills");
  }, [viewTarget, loading, error, rawItems, q, source, enabledFilter, machineId, userFilter, selectedTopic]);
  // Resolve navigation after stale selection cleanup, so a settled lookup keeps its new selection.
  useEffect(() => {
    if (!deleteTarget || loading || q || source || selectedTopic || enabledFilter !== "all" || userFilter || machineId !== deleteTarget.machineId) return;
    const target = !error ? resolveDeleteTarget(rawItems, deleteTarget) : null;
    if (target) { setDeleteRequested(true); setSelectedKey(skillKey(target)); }
    else setNotice(t("skillFlow.deleteTargetUnavailable"));
    setDeleteTarget(null);
    // Consume navigation intent only. No uninstall or retry request is issued here.
    if (typeof window !== "undefined" && parseDeleteConfirmation(window.location.hash))
      window.history.replaceState(window.history.state, "", "#skills");
  }, [deleteTarget, loading, error, rawItems, q, source, enabledFilter, machineId, userFilter, selectedTopic]);

  // 필터가 바뀌면 표시 개수를 초기화한다.
  useEffect(() => { setVisibleCount(100); }, [q, source, enabledFilter, machineId, userFilter, selectedTopic]);
  const visibleItems = items.slice(0, visibleCount);

  const bump = () => setRefreshTick((v) => v + 1);

  /** op 생성 공통 래퍼 — 성공 시 목록 갱신+pending 안내, 실패는 예외 전파. */
  const runOp = async (
    op: Parameters<typeof createSkillOp>[0],
    payload: Record<string, unknown>,
    onAccepted?: (record: SkillOpRecord) => void,
  ): Promise<SkillOpRecord | null> => {
    if (readOnlyPreview && !(localSkillManage && (op === "set_enabled" || op === "uninstall"))) { setNotice(t("skills.previewReadOnly")); return null; }
    const payloadMachine = String(payload.machine_id ?? "");
    const ownershipBlocked = manageDisabledReason(payloadMachine);
    if (ownershipBlocked) { setNotice(ownershipBlocked); return null; }
    const key = skillKey({ source_id: String(payload.source_id ?? ""), name: String(payload.name ?? ""),
      machine_id: String(payload.machine_id ?? "") });
    if (controllers.current.has(key)) return null;
    const available = sources.some((s) => s.id === payload.source_id && s.machine_id === payload.machine_id && s.reachable === true);
    if (!available) { setNotice(t("skills.sourceUnavailable")); return null; }
    const ctrl = new AbortController();
    controllers.current.set(key, ctrl);
    const update = (rec: SkillOpRecord) => {
      if (!ctrl.signal.aborted) setOperations((old) => ({ ...old, [key]: { ...rec, op: rec.op ?? op } }));
    };
    update({ op, status: "submitting" });
    let created: SkillOpRecord | undefined;
    try {
      const rec = await createSkillOp(op, payload);
      created = rec;
      if (ctrl.signal.aborted) return null;
      if (rec.id == null) throw new Error(t("skills.operationMissing"));
      update(rec);
      if (rec.status !== "failed") onAccepted?.(rec);
      const done = skillOpSettled(rec) ? rec : await waitSkillOp(rec.id, ctrl.signal, update);
      created = done;
      bump();
      if (done.status === "failed") throw new Error(done.error || t("skills.operation.failed"));
      if (op === "uninstall" && !ctrl.signal.aborted) setNotice(t("skills.delete.completed", { name: String(payload.name ?? "") }));
      return done;
    } catch (e) {
      if (ctrl.signal.aborted) return null;
      const uncertain = created?.id != null || !(e instanceof ApiError) || e.status >= 500;
      update({ ...created, op, status: uncertain && created?.status !== "failed" ? "unknown" : "failed",
        error: e instanceof ApiError ? `${e.message}${e.code ? ` (${e.code})` : ""}` : e instanceof Error ? e.message : String(e) });
      if (e instanceof ApiError && e.status === 403) {
        setNotice(`${t("skills.op.forbidden")}${e.code ? ` (${e.code})` : ""}`);
        return null;
      }
      throw e;
    } finally {
      controllers.current.delete(key);
    }
  };

  // 선택된 스킬이 있을 때만 상세 모달을 렌더한다 — Stitch 중앙 팝업 패턴.
  const detailModal = selected ? (
    <dialog
      className="skill-modal"
      aria-label={selected.name}
      ref={detailDialogRef}
      onCancel={() => setSelectedKey(null)}
      onClick={(e) => { if (e.target === e.currentTarget) setSelectedKey(null); }}
    >
      <SkillDetail
        key={`${skillKey(selected)}:${deleteRequested ? "delete" : "detail"}`}
        item={selected}
        fileActionsDisabled={readOnlyPreview || !operatorReadOps}
        recoveryAvailable={operatorReadOps}
        disabledReason={readOnlyPreview && !localSkillManage ? t("skills.previewReadOnly") : selectedManageReason ?? (!sources.some((s) => s.id === selected.source_id && s.machine_id === selected.machine_id && s.reachable === true)
          ? t("skills.sourceUnavailable") : undefined)}
        operation={operations[skillKey(selected)]}
        initialConfirmDelete={deleteRequested}
        onOp={(op,payload)=>runOp(op,payload,op === "uninstall" ? () => {
          setSelectedKey(current => current === skillKey(selected) ? null : current); setDeleteRequested(false);
        } : undefined)}
        onNotice={setNotice}
        onDeleted={() => { setSelectedKey(null); bump(); }}
        onClose={() => setSelectedKey(null)}
      />
    </dialog>
  ) : null;

  const confirmDelete = async () => {
    if (!confirmItem || confirmBusy || confirmManageReason) return;
    setConfirmBusy(true);
    let accepted = false;
    try {
      // Only wait for POST acceptance in the dialog. runOp continues tracking in this Manager.
      await runOp("uninstall", {
        source_id: confirmItem.source_id, name: confirmItem.name, machine_id: confirmItem.machine_id,
      }, () => {
        accepted = true;
        setConfirmKey(null);
        setConfirmBusy(false);
      });
    } catch (e) {
      setNotice(e instanceof ApiError ? `HTTP ${e.status}` : String(e));
    } finally {
      // An older background delete must not change a newly opened dialog's submitting state.
      if (!accepted) setConfirmBusy(false);
    }
  };
  const confirmModal = confirmItem ? (
    <dialog
      className="skill-confirm-modal"
      aria-labelledby="skill-confirm-title"
      ref={confirmDialogRef}
      onCancel={() => { if (!confirmBusy) setConfirmKey(null); }}
      onClick={(e) => { if (e.target === e.currentTarget && !confirmBusy) setConfirmKey(null); }}
    >
      <h2 id="skill-confirm-title">{t("skills.deleteDialog.title", { name: confirmItem.name })}</h2>
      <p>{t("skills.delete.body", { name: confirmItem.name })}</p>
      <p className="panel-sub">{t("skills.delete.pendingNote")}</p>
      {confirmManageReason && <p className="notice" role="status">{confirmManageReason}</p>}
      <div className="skill-confirm-actions">
        <button type="button" disabled={confirmBusy} onClick={() => setConfirmKey(null)}>{t("skills.delete.cancel")}</button>
        <button type="button" className="skill-danger" disabled={confirmBusy || !!confirmManageReason} onClick={() => void confirmDelete()}>
          {confirmBusy ? t("skills.detail.saving") : t("skills.delete.confirm")}
        </button>
      </div>
    </dialog>
  ) : null;

  const selectSkill = (key: string, confirmDelete = false) => { setDeleteRequested(confirmDelete); setSelectedKey(key); };

  const tabs: { key: Tab; label: string }[] = [
    { key: "list", label: t("skills.tab.list") },
    { key: "graph", label: t("skills.tab.graph") },
  ];

  return (
    <div className="skill-ui">
      {readOnlyPreview && <p className="notice" role="status">{t(localSkillManage ? "skills.previewManage" : "skills.previewReadOnly")}</p>}
      <div className="page-head">
        <div className="skills-page-heading"><h1>{t("skills.title")}</h1>
        </div>
        <p>{t("skills.desc")}</p>
      </div>

      <details className="panel" open={libraryOpen} onToggle={(e) => setLibraryOpen(e.currentTarget.open)}>
        <summary>{t("skillFlow.library")}</summary>
        {libraryOpen && <SkillLibrary />}
      </details>
      <SkillCollectorStatus machineId={machineId} />

      <section className="panel skills-panel">
        <header className="panel-head">
          <h2>{t("skills.localTitle")}</h2>
          <div className="work-controls" style={{ border: 0, padding: 0 }}>
            <button onClick={() => { setDialog("install"); }}>{t("skills.install")}</button>
            <button onClick={() => { setDialog("upload"); }}>{t("skills.upload")}</button>
            <button onClick={bump}>{t("common.refresh")}</button>
            {opsPending > 0 && <span className="pill waiting">{t("skills.kpi.opsPending")}: {opsPending}</span>}
          </div>
        </header>
        <div className="panel-body">
          {/* 뷰 탭 */}
          <div className="skills-tabs" role="tablist">
            {tabs.map((tb) => (
              <button
                key={tb.key}
                role="tab"
                aria-pressed={tab === tb.key}
                onClick={() => setTab(tb.key)}
              >
                {tb.label}
              </button>
            ))}
          </div>

          {notice && (
            <p className="notice" role="status">
              {notice}
              <button onClick={() => setNotice("")}>✕</button>
            </p>
          )}

          {/* 소스 연결 상태 배너 — reachable=false가 명시된 소스만 경고 대상 */}
          {sources.length > 0 && !sources.some((s) => s.reachable !== false) && (
            <p className="notice" role="status">{t("skills.noSourceReachable")}</p>
          )}

          {tab === "list" && (
            <>
              {/* KPI */}
              <div className="skills-kpi-grid">
                {([
                  [t("skills.kpi.total"), kpis.total],
                  [t("skills.kpi.enabled"), kpis.enabled],
                  [t("skills.kpi.disabled"), kpis.disabled],
                  [t("skills.kpi.sources"), kpis.sources],
                  [t("skills.kpi.opsPending"), kpis.opsPending],
                ] as const).map(([label, val]) => (
                  <div key={label} className="skills-kpi">
                    <span className="skills-kpi-label">{label}</span>
                    <span className="skills-kpi-value">{val}</span>
                  </div>
                ))}
              </div>

              {/* 검색 + 필터 */}
              <form
                className="work-controls"
                onSubmit={(e) => {
                  e.preventDefault();
                  setQ(qDraft.trim());
                }}
              >
                <label className="search">
                  <input
                    value={qDraft}
                    onChange={(e) => setQDraft(e.target.value)}
                    placeholder={t("skills.searchPh")}
                    aria-label={t("skills.searchPh")}
                  />
                </label>
                <button type="submit">{t("skills.searchBtn")}</button>
                <select aria-label={t("radar.machine")} value={machineId} onChange={(e) => { setMachineId(e.target.value); setSource(""); }}>
                  <option value="">{t("skills.allDevices")}</option>
                  {(machines.data?.items ?? []).map((m) =>
                    <option key={m.id} value={m.id}>{m.name || m.id}</option>)}
                </select>
                <label className="usage-since">
                  {t("skills.userFilter")}{" "}
                  <select
                    value={userFilter}
                    onChange={(event) => setUserFilter(event.target.value)}
                    aria-label={t("skills.userFilterAria")}
                    style={{ minWidth: 240 }}
                  >
                    <option value="">{t("skills.userAll")}</option>
                    {filterableMembers.map((m) => (
                      <option key={m.user_id} value={m.user_id}>
                        {m.email || m.display_name || m.user_id}
                      </option>
                    ))}
                  </select>
                </label>
                <SourceSelect sources={sources} value={source} onChange={setSource} allowAll />
                <span className="skills-filter-group">
                  {ENABLED_FILTERS.map((f) => (
                    <button
                      key={f}
                      type="button"
                      aria-pressed={enabledFilter === f}
                      onClick={() => setEnabledFilter(f)}
                    >
                      {f === "all" ? t("skills.filterAll") : f === "true" ? t("skills.filterEnabled") : t("skills.filterDisabled")}
                    </button>
                  ))}
                </span>
              </form>

              <div className="skills-topic-filter">
                <RadarTopics topics={topicChoices} selected={selectedTopic} loading={loading} error={error}
                  title={t("skills.topicFilter")} labelTopic={topicLabel} emptyLabel={t("skills.topicsEmpty")}
                  note={t("skills.topicFilterScope")} onClear={() => setSelectedTopic(null)}
                  onSelect={(value) => setSelectedTopic((current) => current === value ? null : value)} />
              </div>

              {loading ? <p className="empty" role="status">{t("skills.loading")}</p>
                : status === 401 ? <p className="notice" role="status"><a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("skills.loginPost")}</p>
                : error ? <p className="empty" role="status">{t("skills.listFail")}</p>
                : !items.length ? <p className="empty">{t("skills.empty")}</p>
                : (
                  <div className="skills-card-grid skills-local-grid">
                    {visibleItems.map((it) => {
                      const key = skillKey(it);
                      const enabled = skillEnabled(it);
                      const operation = operations[key];
                      const pending = !!operation && !skillOpSettled(operation);
                      const available = sources.some((s) => s.id === it.source_id && s.machine_id === it.machine_id && s.reachable === true);
                      const manageReason = manageDisabledReason(it.machine_id, it.owner_user_id);
                      const manageBlocked = !!manageReason;
                      // 우선순위: 수집기 선언 → 같은 스킬 설치 → 카탈로그 매치 → GitHub 수집값.
                      // GitHub 값은 표시 전용이며 위 값들을 덮어쓰지 않는다.
                      const declaredLicense = it.license?.trim() || licenseByName.get(it.name);
                      const catalogLicense = it.asset_matches?.[0]?.license_state;
                      const githubLicense = it.github_license?.trim();
                      const declared = (declaredLicense && declaredLicense !== "unknown" ? declaredLicense : "");
                      // catalog/license_state의 "unknown"은 판정 불가 — GitHub 값이 없으면 미확인 pill을 유지한다.
                      const catalog = (catalogLicense && catalogLicense !== "unknown" ? catalogLicense : "");
                      const github = (githubLicense && githubLicense !== "unknown" ? githubLicense : "");
                      const fromGithub = !declared && !catalog && !!github;
                      const license = declared || catalog || github || (catalogLicense === "unknown" ? "unknown" : "");
                      return (
                        <article className="skills-card" key={key}>
                          <header className="skills-card-head">
                            <h2 className="skills-card-title">
                              <button
                                type="button"
                                className="skills-card-name"
                                disabled={pending}
                                onClick={() => selectSkill(key)}
                              >
                                {it.name}
                              </button>
                            </h2>
                            <div className="skills-card-tags">
                              {it.version && <span className="mono skills-card-ver">{it.version}</span>}
                            </div>
                          </header>
                          <div className="skills-card-chips">
                            {license && license !== "unknown" ? (
                              <span
                                className="pill"
                                title={fromGithub
                                  ? t("skills.license.githubScope", { repo: it.github_repo || "" })
                                  : t("radarUi.licenseScope")}
                              >
                                {fromGithub && <span className="pill-source">{t("skills.license.github")}</span>}
                                {licenseShort(license)}
                              </span>
                            ) : license === "unknown" ? (
                              // 카탈로그가 판정하지 못한 것과 미선언은 다르다 — unknown은 미확인으로 표기.
                              <span className="pill stale" title={t("radarUi.licenseScope")}>{t("skills.license.unknown")}</span>
                            ) : (
                              <span className="pill stale" title={t("radarUi.licenseScope")}>{t("skills.license.none")}</span>
                            )}
                            <span className="pill start" title={groupExtraCount(it) > 0 ? groupSourceIds(it).join(", ") : undefined}>{it.source_id}{groupExtraCount(it) > 0 ? ` +${groupExtraCount(it)}` : ""}</span>
                            <span className="pill">{topicLabel(skillTopic(it))}</span>
                            <span className={`pill ${enabled ? "online" : "stale"}`}>
                              {enabled ? t("skills.filterEnabled") : t("skills.filterDisabled")}
                            </span>
                            {it.parse_error && <span className="pill danger" title={it.parse_error}>{t("skills.col.parseError")}</span>}
                            {it.has_skill_md === false && <span className="pill stale">{t("skills.col.noSkillMd")}</span>}
                            {(it.file_count ?? 0) > 1 && <span className="pill">{t("skills.detail.files", { n: it.file_count ?? 0 })}</span>}
                            {it.machine_name && <span className="pill">{it.machine_name}</span>}
                            {it.radar_stars !== undefined && (
                              <span className="pill" title={t("skills.radar.desc", { text: it.radar_description || it.radar_summary || "" })}>
                                {t("skills.radar.stars", { n: it.radar_stars })}
                              </span>
                            )}
                            {!!it.radar_topics?.length && (
                              <span className="pill" title={t("skills.radar.desc", { text: it.radar_description || "" })}>
                                {t("skills.radar.topics", { topics: it.radar_topics.slice(0, 3).join(", ") })}
                              </span>
                            )}

                          </div>
                          <SkillCardDescription item={it} />
                          <SkillInspectionTags neutral showIntegrity={false} inspection={it.inspection} integrity={it.integrity} review={it.review} upstream={it.upstream} />
                          <footer className="skills-card-foot">
                            <span className="skills-card-actions">
                              <button
                                type="button"
                                className="panel-link skills-card-detail"
                                disabled={pending}
                                onClick={() => selectSkill(key)}
                              >
                                {t("skills.card.detail")}
                              </button>
                              <EnabledSwitch
                                enabled={enabled}
                                disabled={(readOnlyPreview && !localSkillManage) || pending || !available || manageBlocked}
                                label={it.name}
                                onToggle={() => {
                                  void (async () => {
                                    try {
                                      const rec = await runOp("set_enabled", {
                                        source_id: it.source_id,
                                        name: it.name,
                                        machine_id: it.machine_id,
                                        enabled: !enabled,
                                      });
                                      if (rec?.completed) setNotice(t("skills.operation.completed"));
                                    } catch (e) {
                                      setNotice(e instanceof ApiError ? `HTTP ${e.status}` : String(e));
                                    }
                                  })();
                                }}
                              />
                              <button type="button" className="skill-danger" disabled={(readOnlyPreview && !localSkillManage) || pending || !available || manageBlocked}
                                onClick={() => setConfirmKey(key)}>{t("skills.detail.delete")}</button>
                            </span>
                          </footer>
                          {!available && <p className="panel-sub">{t("skills.sourceUnavailable")}</p>}
                          {manageReason && <p className="panel-sub" role="status">{manageReason}</p>}
                          <SkillOperationStatus operation={operation} />
                        </article>
                      );
                    })}
                  </div>
                )
              }
              {items.length > visibleCount && (
                <p className="empty">
                  <button onClick={() => setVisibleCount((v) => v + 200)}>
                    {t("skills.showMore", { n: Math.min(200, items.length - visibleCount) })}
                  </button>
                </p>
              )}
            </>
          )}

          {tab === "graph" && (
            loading ? <p className="empty" role="status">{t("skills.loading")}</p>
              : status === 401 ? <p className="notice" role="status"><a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("skills.loginPost")}</p>
              : error ? <p className="empty" role="status">{t("skills.listFail")}</p>
              : (
                <div className="skills-graph-col">
                  <Suspense fallback={<p className="empty">{t("common.loading")}</p>}>
                    <SkillsGraph3D
                      items={items}
                      selectedKey={selectedKey}
                      onSelect={(it) => selectSkill(skillKey(it))}
                    />
                  </Suspense>
                </div>
              )
          )}
        </div>
      </section>

      <details className="panel">
        <summary>{t("skills.limits.title")}</summary>
        <ul>
          <li>{t("skills.limits.async")}</li>
          <li>{t("skills.limits.scan")}</li>
          <li>{t("skills.limits.korean")}</li>
          <li>{t("skills.limits.recovery")}</li>
          <li>{t("skills.limits.disabled")}</li>
        </ul>
      </details>

      {dialog === "install" && (
        <InstallDialog sources={sources} onClose={() => setDialog(null)} onOp={runOp} onDone={bump} />
      )}
      {dialog === "upload" && (
        <UploadDialog sources={sources} onClose={() => setDialog(null)} onOp={runOp} onDone={bump} />
      )}
      {detailModal}
      {confirmModal}
      <details className="panel" onToggle={(e) => setShowHistory(e.currentTarget.open)}>
        <summary>{t("skills.serverHistory")}</summary>
        {showHistory && <SkillHistory key={machineId} machineId={machineId} recoveryAvailable={operatorReadOps} />}
      </details>
    </div>
  );
}
