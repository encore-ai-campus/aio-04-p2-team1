import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { t } from "../../../i18n";
import { skillsApi, type SkillItem, type SkillsResponse } from "../api";
import { deleteConfirmationHref, isTargetExists, reportedInstallName, sameNameSkills } from "../installConflict";
import { SkillRequestState } from "./SkillRequestState";

export function SameNameWarning({ items, machineId, name, failure = false }: {
  items: SkillItem[]; machineId: string; name: string; failure?: boolean;
}) {
  const matches = sameNameSkills(items, machineId, name);
  if (!matches.length) return <p className="panel-sub">{t("skillFlow.nameConflictNotObserved")}</p>;
  return <div className="notice" role="status">
    {!failure && <p>{t("skillFlow.sameNameWarning")}</p>}
    <ul>{matches.map((item) => <li key={`${item.machine_id}:${item.source_id}:${item.name}`}>
      <code>{item.name} · {item.machine_id} · {item.source_id}</code>{" · "}
      {t(item.enabled === false ? "skills.filterDisabled" : "skills.filterEnabled")}{" · "}
      <a href={deleteConfirmationHref({ machineId, sourceId: item.source_id, name: item.name })}>{t("skillFlow.openDeleteConfirmation")}</a>
    </li>)}</ul>
    <p>{t("skillFlow.deleteThenReinstall")}</p>
  </div>;
}

function ReportedNameMatches({ machineId, name, failure = false }: { machineId: string; name: string; failure?: boolean }) {
  const [tick, setTick] = useState(0);
  const query = useApi<SkillsResponse>(machineId && name ? skillsApi.list({ machineId, refreshTick: tick }) : null, 10_000);
  return <>
    <SkillRequestState loading={query.loading} error={query.error} status={query.status} retry={() => setTick((value) => value + 1)} />
    {machineId && name && !query.loading && !query.error && <SameNameWarning items={query.data?.items ?? []} machineId={machineId} name={name} failure={failure} />}
  </>;
}

export function InstallFailureNotice({ result, machineId = "", name }: { result: unknown; machineId?: string; name?: string }) {
  if (!isTargetExists(result)) return null;
  const reportedName = reportedInstallName(result) || name;
  return <div className="skill-install-conflict">
    <p className="notice" role="status">{t("skillFlow.targetExists")}</p>
    {machineId && reportedName ? <ReportedNameMatches machineId={machineId} name={reportedName} failure />
      : <p>{t("skillFlow.conflictTargetMissing")} <a href="#skills">{t("skills.title")}</a></p>}
  </div>;
}

export function InstallNameComparison({ machineId, plannedName }: { machineId: string; plannedName?: string }) {
  const [enteredName, setEnteredName] = useState("");
  const name = plannedName ?? enteredName;
  return <section className="skill-review-form">
    <h3>{t("skillFlow.nameComparison")}</h3>
    {!plannedName && <label>{t("skillFlow.plannedName")}<input value={enteredName} maxLength={255} onChange={(event) => setEnteredName(event.target.value)} /></label>}
    <p className="panel-sub">{t("skillFlow.plannedNameScope")}</p>
    {!machineId && <p>{t("skillFlow.selectDevice")}</p>}
    <ReportedNameMatches machineId={machineId} name={name} />
  </section>;
}
