import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { t } from "../../../i18n";
import { publicationApi, type ReviewLink } from "../publication";
import { SkillRequestState } from "./SkillRequestState";
import { SkillVersionReview, type SkillReviewTarget } from "./SkillVersionReview";

export function RadarReviewLinks({ repo }: { repo: string }) {
  const [target, setTarget] = useState<SkillReviewTarget | null>(null);
  const [tick, setTick] = useState(0);
  const links = useApi<{ items?: ReviewLink[]; truncated?: boolean }>(`${publicationApi.links(repo)}&_r=${tick}`, 15_000);
  return <section className="skill-review-form">
    <h3>{t("skillFlow.review")}</h3>
    <a href="#skills?section=catalog">{t("skillFlow.openLibrary")}</a>
    <SkillRequestState loading={links.loading} error={links.error} status={links.status} retry={() => setTick((v) => v + 1)} />
    {!links.error && !links.loading && !links.data?.items?.length && <p>{t("skillFlow.mappingMissing")}</p>}
    {!links.error && <ul>{(links.data?.items ?? []).filter((link) => link.radar_repo === repo).map((link) => <li key={link.id}>
      <code>{link.skill_path} · {link.commit_sha}</code>{" "}
      <button type="button" onClick={() => setTarget({ assetId: link.asset_id, versionId: link.asset_version_id })}>{t("skillFlow.reviewVersion")}</button>
      {link.radar_snapshot_changed && <p className="notice">{t("skillFlow.snapshotChanged")}</p>}
    </li>)}</ul>}
    {links.data?.truncated && <p>{t("skillFlow.truncated")}</p>}
    {target && <><button type="button" onClick={() => setTarget(null)}>{t("common.close")}</button>
      <SkillVersionReview key={`${target.assetId}:${target.versionId}`} {...target} onSelect={setTarget} /></>}
  </section>;
}
