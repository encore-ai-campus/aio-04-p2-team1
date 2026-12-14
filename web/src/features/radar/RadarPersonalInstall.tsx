import type { RadarSelection } from "../assistant/skill-navigation";
import { PinnedInstallFlow, InstallExecution } from "./PinnedInstallFlow";
import { useEffect, useRef, useState } from "react";
import { apiPost, ApiError } from "../../api/client";
import { useApi } from "../../api/hooks";
import { Modal, fmtTime } from "../../components/common";
import { t } from "../../i18n";
import { SkillRequestState } from "../skills/components/SkillRequestState";

export interface InstallCandidates {
  request_id?: string; status?: string; commit_sha?: string; truncated?: boolean;
  candidates?: { skill_path: string; folder_name: string }[]; failure_reason?: string;
}
export function validCandidateSelection(data: InstallCandidates | null, path: string) {
  return data?.status === "completed" && /^[a-f0-9]{40}$/i.test(data.commit_sha ?? "")
    && !!data.candidates?.some(candidate => candidate.skill_path === path);
}
export interface PersonalInstall {
  id: string; machine_id?: string; skill_source_id?: string; planned_folder_name?: string;
  package_sha256?: string; expires_at?: string; state?: string;
  asset_version_id?: string; scan_report_id?: string; risk?: string; license_state?: string; completeness?: string;
  install?: { state?: string; operation_id?: string | null; operation_status?: string | null };
}
export function personalInstallPresentation(state?: string): "confirmed" | "checking" | "mismatch" | "not_started" | "failed" | "unknown" | "processing" {
  if (state === "verified_installed") return "confirmed";
  if (state === "awaiting_inventory") return "checking";
  if (state === "inventory_mismatch") return "mismatch";
  if (state === "not_started") return "not_started";
  // 백엔드 operations 상태 기계에서 나가는 전이가 없는 상태는 종결이다 —
  // blocked/partial/rolled_back을 "진행 중"으로 두면 실패가 성공 대기처럼 보인다.
  if (["failed", "cancelled", "rejected", "timed_out", "blocked", "partial", "rolled_back"].includes(state ?? "")) return "failed";
  return !state || state === "unknown" ? "unknown" : "processing";
}
export function PersonalInstallStatus({ item }: { item: PersonalInstall }) {
  const state = item.install?.state ?? "unknown";
  const presentation = personalInstallPresentation(item.install?.state);
  return <article className="skills-card">
    <h4>{item.skill_source_id}/{item.planned_folder_name || "—"}</h4>
    <p>{t("skillFlow.device")}: {item.machine_id || t("assistantSkills.unknown")}</p>
    <p>{t("assistantSkills.request")}: <code>{item.id}</code> · {item.state || t("assistantSkills.unknown")}</p>
    <p>{t("skillFlow.version")}: <code>{item.asset_version_id || t("assistantSkills.unknown")}</code></p>
    <p>{t("assistantSkills.scan")}: <code>{item.scan_report_id || t("assistantSkills.unknown")}</code> · {item.risk || t("assistantSkills.unknown")} · {item.completeness || t("assistantSkills.unknown")}</p>
    <p>{t("personalInstall.license")}: {item.license_state || t("assistantSkills.unknown")}</p>
    <span className={presentation === "confirmed" ? "pill online" : ["failed","mismatch"].includes(presentation) ? "pill danger" : "pill waiting"}>
      {["verified_installed","awaiting_inventory","inventory_mismatch","not_started"].includes(state) ? t(`personalInstall.state.${state}`) : t(`assistantSkills.install.${presentation}`)}
    </span>
    <p>{t("skillFlow.packageHash")}: <code>{item.package_sha256 || "—"}</code></p>
    <p>{t("skillFlow.expiry")}: {fmtTime(item.expires_at)}</p>
    {state === "inventory_mismatch" && <p role="status">{t("personalInstall.manual")}</p>}
    {item.install?.operation_id && <p>{t("personalInstall.operation")}: <code>{item.install.operation_id}</code></p>}
  </article>;
}
export function RecentPersonalInstalls() {
  const [tick, setTick] = useState(0);
  const query = useApi<{items?: PersonalInstall[]}>(`/api/v1/skills/personal-installs?_r=${tick}`, false);
  return <section>
    <h3>{t("personalInstall.recent")}</h3>
    <button type="button" onClick={() => setTick(n => n + 1)}>{t("common.refresh")}</button>
    <SkillRequestState loading={query.loading} error={query.error} status={query.status} />
    {!query.error && !query.loading && !query.data?.items?.length && <p>{t("personalInstall.empty")}</p>}
    {!query.error && <div className="skills-card-grid">{query.data?.items?.map(item => <InstallExecution key={item.id} consentId={item.id} initial={item} />)}</div>}
  </section>;
}
export function RadarPersonalInstall({ repo, selection }: { repo: string; selection?: RadarSelection }) {
  const [open, setOpen] = useState(false);
  const account = useApi<{current_org_id: string; organizations: {id: string; role: string}[]}>("/api/v1/me", false);
  const operator = !account.loading && !account.error && account.data?.organizations?.find(org => org.id === account.data?.current_org_id)?.role === "operator";
  const disabledReason=account.loading ? t("inlineSkill.permissionChecking") : account.error || !account.data ? t("inlineSkill.permissionFailed") : !operator ? t("inlineSkill.code.operator_required") : "";
  return <>
    <button type="button" disabled={!operator} onClick={() => setOpen(true)}>{t("personalInstall.open")}</button>
    {disabledReason && <p className="panel-sub" role="status">{disabledReason}</p>}
    {open && <Modal title={t("personalInstall.open")} close={() => setOpen(false)} className="skill-publication-modal">
      <InstallPicker key={repo} repo={repo} selection={selection} />
    </Modal>}
  </>;
}
export function InstallPicker({ repo, selection }: { repo: string; selection?: RadarSelection }) {
  const [tick, setTick] = useState(0);
  const [selected, setSelected] = useState("");
  const [pinned, setPinned] = useState<{commit: string; path: string} | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const inFlight = useRef(false);
  const query = useApi<InstallCandidates>(`/api/v1/radar/install-candidates?${new URLSearchParams({repo, _r:String(tick)})}`, false);
  const data = query.error ? null : query.data;
  const selectionMatches = !selection || (selection.repo === repo && data?.commit_sha === selection.commit && validCandidateSelection(data, selection.path));
  const selectedPath = selection && selectionMatches ? selection.path : selected;
  const ready = !query.loading && selectionMatches && validCandidateSelection(data, selectedPath);
  async function requestCandidates() {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setMessage(""); setSelected("");
    try {
      await apiPost("/api/v1/radar/install-candidates", {repo});
      setTick(n => n + 1);
    } catch (error) {
      setMessage(error instanceof ApiError ? `${t("personalInstall.error")}: ${error.code ?? `HTTP ${error.status}`}` : t("personalInstall.uncertain"));
    } finally { inFlight.current = false; setBusy(false); }
  }
  // 후보 조회 요청과 결과 확인은 자동으로 한다. 사용자는 폴더만 고른다.
  const requested = useRef(false);
  useEffect(() => {
    if (query.loading) return;
    if (query.status === 404 && !requested.current) { requested.current = true; void requestCandidates(); return; }
    if (!["queued", "running"].includes(data?.status ?? "")) return;
    const timer = setTimeout(() => setTick(n => n + 1), 1500);
    return () => clearTimeout(timer);
  }, [query.loading, query.status, data?.status]);
  // 폴더를 고르면(후보가 하나면 바로) 다음 단계로 넘어간다.
  useEffect(() => {
    const only = data?.candidates?.length === 1 ? data.candidates[0].skill_path : "";
    if (!pinned && ready) setPinned({commit: data!.commit_sha!, path: selectedPath});
    else if (!pinned && !selection && !selected && only) setSelected(only);
  }, [ready, selectedPath, data?.status]);
  const manual = message || data?.status === "failed" || (query.error && query.status !== 404) ? undefined : {display: "none"};
  return <div className="panel-body personal-install-flow">
    <ol className="personal-install-steps" style={{display: "none"}} aria-label={t("personalInstall.steps")}>
      {["pick","import","scan","consent","execute","confirm"].map((step, i) => <li key={step} aria-current={i === 0 && !pinned ? "step" : undefined}>{t(`personalInstall.step.${step}`)}</li>)}
    </ol>
    <p><code>{repo}</code></p>
    {selection && <p><code>{selection.commit} · {selection.path}</code></p>}
    {selection && !query.loading && !selectionMatches && <p role="status" className="notice">{t("assistantSkills.reselect")} <a href="#radar">{t("assistantSkills.reselectLink")}</a></p>}
        <div className="work-controls">
      <button type="button" style={manual} disabled={busy || !!pinned} onClick={() => void requestCandidates()}>{t("personalInstall.load")}</button>
      <button type="button" style={manual} disabled={busy || !!pinned} onClick={() => {setSelected(""); setTick(n => n + 1);}}>{t("common.refresh")}</button>
    </div>
    <SkillRequestState loading={query.loading || busy} error={query.error} status={query.status} />
    {message && <p role="status">{message}</p>}
    {data && data.status !== "completed" && <p role="status">{t("personalInstall.candidateState")}: {data.status || "—"}{data.failure_reason && <> · {data.failure_reason}</>}</p>}
    {data?.commit_sha && <p style={manual}>{t("skillFlow.commit")}: <code title={data.commit_sha}>{data.commit_sha.slice(0,12)}</code></p>}
    {data?.truncated && <p className="notice">{t("personalInstall.truncated")}</p>}
    {data?.status === "completed" && <fieldset disabled={busy || query.loading || !!pinned}>
      <legend>{t("personalInstall.choose")}</legend>
      {data.candidates?.map(candidate => <label className="personal-install-choice" key={candidate.skill_path}>
        <input type="radio" name="install-skill-path" checked={selectedPath === candidate.skill_path} disabled={!!selection} onChange={() => setSelected(candidate.skill_path)} />
        <span>{candidate.folder_name} <code>{candidate.skill_path}</code></span>
      </label>)}
      {!data.candidates?.length && <p>{t("personalInstall.noCandidates")}</p>}
    </fieldset>}
    {ready && <p role="status">{t("personalInstall.selected")}: <code>{selectedPath}</code></p>}
    {ready && !pinned && <button type="button" style={manual} disabled={busy} onClick={() => setPinned({commit: data!.commit_sha!, path:selectedPath})}>{t("personalInstall.continue")}</button>}
    {pinned && <PinnedInstallFlow key={JSON.stringify(pinned)} repo={repo} commit={pinned.commit} path={pinned.path} />}
    {pinned && !selection && (data?.candidates?.length ?? 0) > 1 && <button type="button" onClick={() => {setPinned(null); setSelected("");}}>{t("personalInstall.repick")}</button>}
    <details><summary>{t("personalInstall.recent")}</summary><RecentPersonalInstalls /></details>
  </div>;
}
