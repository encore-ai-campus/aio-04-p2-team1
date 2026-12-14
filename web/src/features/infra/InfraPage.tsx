import { useState, type FormEvent } from "react";
import { apiPatch, apiPost } from "../../api/client";
import { useApi, useCursorStack, useIdempotencyKeys } from "../../api/hooks";
import type { Page } from "../../api/metrics";
import { dash, fmtTime } from "../../components/common";
import { t } from "../../i18n";
import { Pager } from "../../components/Pager";
import { CollectorStatusPanel } from "./CollectorStatusPanel";
import DeviceApprovalSection from "../device/DeviceApprovalSection";
import { osDisplay } from "./MachineDirectory";
import FleetStrip from "./FleetStrip";
import {
  infraApi,
  INFRA_POLL_MS,
  PROJECT_LIMIT,
  type Machine,
  type MachineDraft,
  type Project,
  type WriteMessage,
} from "./api";
import {
  DEVICE_TYPES,
  deviceTypeOptions,
  editDraftFor,
  projectPillClass,
  PROJECT_STATUS_LABELS,
  scopeLabel,
  STALENESS_LABELS,
  stalenessPillClass,
  writeMessage,
} from "./model";

function WriteNotice({ message }: { message: WriteMessage | null }) {
  if (!message) return null;
  if (message.status === 401) {
    return (
      <p className="notice" role="status">
        {t("infra.loginRequiredPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("infra.loginRequiredPost")}
      </p>
    );
  }
  return <p className="notice" role="status">{message.text}</p>;
}

export default function InfraPage() {
  const { cursor, canPrev, push, pop } = useCursorStack();
  const { idemKeyFor, release } = useIdempotencyKeys();
  const [editing, setEditing] = useState<Machine | null>(null);
  const [draft, setDraft] = useState<MachineDraft>({ name: "", os: "", os_version: "", device_type: "desktop", project_ids: [] });
  const [busy, setBusy] = useState(false);
  const [createMsg, setCreateMsg] = useState<WriteMessage | null>(null);
  const [editMsg, setEditMsg] = useState<WriteMessage | null>(null);
  const [projectMsg, setProjectMsg] = useState<WriteMessage | null>(null);
  const [projectName, setProjectName] = useState("");
  const [projectBusy, setProjectBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const machines = useApi<Page<Machine>>(
    infraApi.machines({ cursor, refresh }),
    INFRA_POLL_MS,
  );
  const projects = useApi<Page<Project>>(
    infraApi.projects(refresh),
    INFRA_POLL_MS,
  );

  const denied = machines.status === 401 || machines.status === 403
    || projects.status === 401 || projects.status === 403;
  if (denied) {
    return (
      <>
        <div className="page-head">
          <h1>{t("infra.titlePre")}<em>{t("infra.titleEm")}</em></h1>
        </div>
        <DeviceApprovalSection />
        <p className="notice" role="status">
          {t("infra.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("infra.loginPost")}
        </p>
      </>
    );
  }

  const machineItems = machines.data?.items ?? [];
  const machineNext = machines.data?.next_cursor ?? null;
  const projectItems = projects.data?.items ?? [];
  const projectNames = new Map(projectItems.map((p) => [p.id, p.name]));
  // PATCH는 active 프로젝트만 허용(_validate_project_ids) — 비활성은
  // 선택지에서 제외하되 이름 매핑에는 남겨 기존 scope 표시를 유지한다.
  const activeProjects = projectItems.filter((p) => p.status === "active");
  const activeProjectIds = new Set(activeProjects.map((p) => p.id));

  function startEdit(machine: Machine) {
    setEditing(machine);
    // 비활성 프로젝트는 서버가 404로 거부 — draft에서 미리 제외한다.
    // 프로젝트 목록 미로드 시에는 판정할 수 없으므로 원래 범위를 유지한다.
    const { draft: next, stripped } = editDraftFor(
      machine,
      projects.data ? activeProjectIds : null,
    );
    setDraft(next);
    setEditMsg(
      stripped > 0
        ? { status: 200, text: t("infra.strippedInactive", { n: stripped }) }
        : null,
    );
    setCreateMsg(null);
  }

  async function saveMachine() {
    if (!editing) return;
    if (!draft.name.trim()) {
      setEditMsg({ status: 422, text: t("infra.nameRequired") });
      return;
    }
    if (editing.version == null) {
      setEditMsg({ status: 0, text: t("infra.noVersion") });
      return;
    }
    setBusy(true);
    setEditMsg(null);
    try {
      const patchBody = {
        expected_version: editing.version,
        name: draft.name.trim(),
        os: draft.os.trim(),
        os_version: draft.os_version.trim(),
        device_type: draft.device_type,
        project_ids: draft.project_ids,
      };
      await apiPatch<Machine>(
        infraApi.machineDetail(editing.id),
        patchBody,
        idemKeyFor(`machine-patch-${editing.id}`, patchBody),
      );
      release(`machine-patch-${editing.id}`);
      setEditing(null);
      setCreateMsg({ status: 200, text: t("infra.machineSaved") });
      setRefresh((n) => n + 1);
    } catch (error) {
      const message = writeMessage(error, t("infra.machineSaveFallback"));
      setEditMsg(message);
      if (message.status === 409) {
        setEditing(null);
        setRefresh((n) => n + 1);
      }
    } finally {
      setBusy(false);
    }
  }

  async function createMachine(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const name = String(data.get("name") ?? "").trim();
    if (!name) {
      setCreateMsg({ status: 422, text: t("infra.nameRequired") });
      return;
    }
    const projectIds = data.getAll("project_ids").filter((v): v is string => typeof v === "string" && v !== "");
    const body = {
      name,
      os: String(data.get("os") ?? "").trim(),
      os_version: String(data.get("os_version") ?? "").trim(),
      device_type: String(data.get("device_type") ?? "desktop") || "desktop",
      project_ids: projectIds,
    };
    setBusy(true);
    setCreateMsg(null);
    try {
      await apiPost<Machine>(infraApi.machineCreate(), body, {
        idempotencyKey: idemKeyFor("machine-create", body),
      });
      release("machine-create");
      form.reset();
      setCreateMsg({ status: 201, text: t("infra.machineCreated") });
      setRefresh((n) => n + 1);
    } catch (error) {
      setCreateMsg(writeMessage(error, t("infra.machineCreateFallback")));
    } finally {
      setBusy(false);
    }
  }

  async function createProject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = projectName.trim();
    if (!name) {
      setProjectMsg({ status: 422, text: t("infra.nameRequired") });
      return;
    }
    setProjectBusy(true);
    setProjectMsg(null);
    try {
      const body = { name };
      await apiPost<Project>(infraApi.projectCreate(), body, {
        idempotencyKey: idemKeyFor("project-create", body),
      });
      release("project-create");
      setProjectName("");
      setProjectMsg({ status: 201, text: t("infra.projectCreated") });
      setRefresh((n) => n + 1);
    } catch (error) {
      setProjectMsg(writeMessage(error, t("infra.projectCreateFallback")));
    } finally {
      setProjectBusy(false);
    }
  }

  return (
    <>
      <div className="page-head">
        <h1>{t("infra.titlePre")}<em>{t("infra.titleEm")}</em></h1>
        <p>{t("infra.desc")}</p>
      </div>

      <DeviceApprovalSection />

      <section className="panel">
        <header className="panel-head">
          <h2>{t("infra.machineList")} <small>{t("infra.machineSub")}</small></h2>
        </header>
        <FleetStrip />
        <div className="work-controls">
          {(canPrev || machineNext) && (
            <Pager
              canPrev={canPrev}
              canNext={Boolean(machineNext)}
              loading={machines.loading}
              onPrev={pop}
              onNext={() => push(machineNext)}
            />
          )}
        </div>
        <div className="panel-body">
          {machines.loading && !machines.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : machines.error && !machines.data ? (
            <p className="empty" role="status">{t("infra.machineListFail")}</p>
          ) : machineItems.length === 0 ? (
            <p className="empty">{t("infra.machineEmpty")}</p>
          ) : (
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("infra.th.name")}</th>
                  <th>OS</th>
                  <th>{t("infra.th.type")}</th>
                  <th>{t("infra.th.project")}</th>
                  <th>{t("infra.th.created")}</th>
                  <th>{t("infra.th.updated")}</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {machineItems.map((machine) => (
                  <tr key={machine.id} aria-selected={editing?.id === machine.id}>
                    <td>
                      {dash(machine.name)}
                      {machine.collector_status_at && (
                        <>
                          {" "}
                          <span
                            className={`pill ${stalenessPillClass(machine.staleness)}`}
                            title={fmtTime(machine.collector_status_at)}
                          >
                            {STALENESS_LABELS[machine.staleness ?? ""] ?? machine.staleness}
                          </span>
                        </>
                      )}
                    </td>
                    <td>{osDisplay(machine.os, machine.os_version) || "–"}</td>
                    <td>{dash(machine.device_type)}</td>
                    <td title={scopeLabel(machine.project_scope, projectNames)} style={{ overflowWrap: "anywhere" }}>
                      {machine.project_scope.length ? t("common.itemCount", { n: machine.project_scope.length }) : "–"}
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>{fmtTime(machine.created_at)}</td>
                    <td style={{ whiteSpace: "nowrap" }}>{fmtTime(machine.updated_at)}</td>
                    <td>
                      <button onClick={() => startEdit(machine)}>{t("infra.edit")}</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {machines.error && machines.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}

          <form className="work-controls" onSubmit={createMachine} aria-label={t("infra.machineFormAria")}>
            <label>
              {t("infra.name")} <input name="name" required maxLength={200} placeholder={t("infra.namePlaceholder")} aria-label={t("infra.nameAria")} />
            </label>
            <label>
              OS <input name="os" maxLength={128} placeholder={t("infra.osPlaceholder")} aria-label={t("infra.osAria")} />
            </label>
            <label>
              {t("infra.version")} <input name="os_version" maxLength={128} placeholder={t("infra.versionPlaceholder")} aria-label={t("infra.versionAria")} />
            </label>
            <label>
              {t("infra.deviceType")}{" "}
              <select name="device_type" defaultValue="desktop" aria-label={t("infra.deviceAria")}>
                {DEVICE_TYPES.map((dt) => <option key={dt} value={dt}>{dt}</option>)}
              </select>
            </label>
            <label>
              {t("infra.project")}{" "}
              <select name="project_ids" multiple size={3} aria-label={t("infra.projectAria")} style={{ minWidth: 140 }}>
                {activeProjects.map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
            </label>
            <button type="submit" disabled={busy}>{t("infra.register")}</button>
          </form>
          <WriteNotice message={createMsg} />
        </div>
      </section>

      {editing && (
        <section className="panel">
          <header className="panel-head">
            <h2>
              {t("infra.editTitle")} <small>{t("infra.editSub", { name: editing.name, version: dash(editing.version) })}</small>
            </h2>
            <button className="panel-link" onClick={() => setEditing(null)}>{t("common.close")}</button>
          </header>
          <div className="panel-body">
            <form
              className="work-controls"
              onSubmit={(event) => { event.preventDefault(); void saveMachine(); }}
              aria-label={t("infra.machineEditAria")}
            >
              <label>
                {t("infra.name")} <input value={draft.name} maxLength={200} onChange={(e) => setDraft({ ...draft, name: e.target.value })} aria-label={t("infra.nameAria")} />
              </label>
              <label>
                OS <input value={draft.os} maxLength={128} onChange={(e) => setDraft({ ...draft, os: e.target.value })} aria-label={t("infra.osAria")} />
              </label>
              <label>
                {t("infra.version")} <input value={draft.os_version} maxLength={128} onChange={(e) => setDraft({ ...draft, os_version: e.target.value })} aria-label={t("infra.versionAria")} />
              </label>
              <label>
                {t("infra.deviceType")}{" "}
                <select
                  value={draft.device_type}
                  onChange={(e) => setDraft({ ...draft, device_type: e.target.value })}
                  aria-label={t("infra.deviceAria")}
                >
                  {deviceTypeOptions(editing.device_type || draft.device_type).map((dt) => (
                    <option key={dt} value={dt}>{dt}</option>
                  ))}
                </select>
              </label>
              <label>
                {t("infra.project")}{" "}
                <select
                  multiple
                  size={3}
                  value={draft.project_ids}
                  onChange={(e) =>
                    setDraft({ ...draft, project_ids: [...e.target.selectedOptions].map((o) => o.value) })
                  }
                  aria-label={t("infra.projectAria")}
                  style={{ minWidth: 140 }}
                >
                  {activeProjects.map((p) => (
                    <option key={p.id} value={p.id}>{p.name}</option>
                  ))}
                </select>
              </label>
              <button type="submit" disabled={busy}>{t("infra.save")}</button>
            </form>
            <WriteNotice message={editMsg} />
          </div>
        </section>
      )}

      {editing && <CollectorStatusPanel machineId={editing.id} />}

      <section className="panel">
        <header className="panel-head">
          <h2>{t("infra.projectList")} <small>{t("infra.projectSub", { n: PROJECT_LIMIT })}</small></h2>
        </header>
        <div className="panel-body">
          {projects.loading && !projects.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : projects.error && !projects.data ? (
            <p className="empty" role="status">{t("infra.projectListFail")}</p>
          ) : projectItems.length === 0 ? (
            <p className="empty">{t("infra.projectEmpty")}</p>
          ) : (
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("infra.th.name")}</th>
                  <th>{t("infra.th.status")}</th>
                  <th>{t("infra.th.created")}</th>
                  <th>{t("infra.th.updated")}</th>
                </tr>
              </thead>
              <tbody>
                {projectItems.map((project) => (
                  <tr key={project.id}>
                    <td>{dash(project.name)}</td>
                    <td>
                      <span className={`pill ${projectPillClass(project.status)}`}>
                        {PROJECT_STATUS_LABELS[project.status] ?? project.status}
                      </span>
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>{fmtTime(project.created_at)}</td>
                    <td style={{ whiteSpace: "nowrap" }}>{fmtTime(project.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {projects.error && projects.data && (
            <p className="notice" role="status">{t("common.staleList")}</p>
          )}

          <form className="work-controls" onSubmit={createProject} aria-label={t("infra.projectFormAria")}>
            <label>
              {t("infra.name")} <input value={projectName} maxLength={200} onChange={(e) => setProjectName(e.target.value)} placeholder={t("infra.namePlaceholder")} aria-label={t("infra.projectNameAria")} />
            </label>
            <button type="submit" disabled={projectBusy}>{t("infra.register")}</button>
          </form>
          <WriteNotice message={projectMsg} />
        </div>
      </section>
    </>
  );
}
