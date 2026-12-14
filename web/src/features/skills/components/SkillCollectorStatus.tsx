import { useApi } from "../../../api/hooks";
import { fmtTime } from "../../../components/common";
import { t } from "../../../i18n";
import { infraApi, type Machine } from "../../infra/api";
import { SkillRequestState } from "./SkillRequestState";

export function SkillCollectorStatus({ machineId }: { machineId: string }) {
  const query = useApi<Machine>(machineId ? infraApi.machineDetail(machineId) : null, 15_000);
  if (!machineId) return null;
  const data = query.data?.id === machineId ? query.data : null;
  const freshness = data?.collector_status?.staleness ?? data?.staleness;
  return <div className="skill-collector-status">
    <SkillRequestState loading={query.loading} error={query.error} status={query.status} />
    {!query.error && data && <p>{t("skillFlow.collectorReport")}: {t(`skillFlow.freshness.${["fresh", "stale"].includes(freshness ?? "") ? freshness : "unknown"}`)}
      {" · "}{fmtTime(data.collector_status?.reported_at ?? data.collector_status_at)}</p>}
    <p className="panel-sub">{t("skillFlow.collectorCaution")}</p>
  </div>;
}
