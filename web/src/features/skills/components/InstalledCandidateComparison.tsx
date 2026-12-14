import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { t } from "../../../i18n";
import { useMachineDirectory } from "../../infra/MachineDirectory";
import { skillsApi, type SkillsResponse } from "../api";
import { SHA256, type SkillCandidate } from "../publication";
import { SkillRequestState } from "./SkillRequestState";
import { InstallNameComparison } from "./InstallConflictNotice";

export function InstalledCandidateComparison({ candidates }: { candidates: SkillCandidate[] }) {
  const directory = useMachineDirectory();
  const [machine, setMachine] = useState("");
  const [tick, setTick] = useState(0);
  const query = useApi<SkillsResponse>(machine ? skillsApi.list({ machineId: machine, refreshTick: tick }) : null, 10_000);
  return <section className="skill-review-form">
    <h3>{t("skillFlow.localComparison")}</h3>
    <label>{t("skillFlow.device")}<select value={machine} disabled={!directory.ready} onChange={(e) => setMachine(e.target.value)}>
      <option value="">{t("skillFlow.selectDevice")}</option>
      {directory.items.map((item) => <option key={item.id} value={item.id}>{item.name} · {item.id}</option>)}
    </select></label>
    <p className="panel-sub">{t("skillFlow.localComparisonScope")}</p>
    <InstallNameComparison machineId={machine} />
    <SkillRequestState loading={query.loading} error={query.error} status={query.status} retry={() => setTick((v) => v + 1)} />
    {machine && !query.error && !query.loading && <ul>{candidates.map((candidate) => {
      const matches = (query.data?.items ?? []).filter((local) => local.machine_id === machine && local.package_identity === "computed"
        && local.asset_match_basis === "skill-package-content-v1-exact" && SHA256.test(local.package_sha256 ?? "")
        && local.asset_matches?.some((match) => match.asset_id === candidate.asset_id && match.version_id === candidate.version_id));
      return <li key={`${candidate.asset_id}:${candidate.version_id}`}><strong>{candidate.name || candidate.asset_id}</strong> · <code>{candidate.version_id}</code>
        {!matches.length ? <p>{t("skillFlow.noLocalMatch")}</p> : <ul>{matches.map((local) => <li key={`${local.source_id}:${local.name}`}>
          {local.name} · {local.source_id} · {t(local.enabled === true ? "skills.filterEnabled" : local.enabled === false ? "skills.filterDisabled" : "skillFlow.state.missing")}
        </li>)}</ul>}
      </li>;
    })}</ul>}
  </section>;
}
