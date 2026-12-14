import { useState } from "react";
import { t } from "../../../i18n";
import type { SkillItem } from "../api";
import { SHA256 } from "../publication";
import { SkillVersionReview } from "./SkillVersionReview";

/** Only server-provided exact package matches may resolve a local Skill to an Asset. */
export function LocalAssetReview({ item, onNavigate }: { item: SkillItem; onNavigate?: () => void }) {
  const [selected, setSelected] = useState("");
  const matches = item.package_identity === "computed" && item.asset_match_basis === "skill-package-content-v1-exact"
    && SHA256.test(item.package_sha256 ?? "") ? (item.asset_matches ?? []).filter((match) => !!match.asset_id && !!match.version_id) : [];
  const target = matches.find((match) => `${match.asset_id}:${match.version_id}` === selected);
  return <section>
    {!matches.length ? <p className="notice">{t("skillFlow.installedMappingMissing")}</p> : <>
      <p className="panel-sub">{t("skillFlow.exactLocalMapping")}</p>
      <label>{t("skillFlow.version")}<select value={target ? selected : ""} onChange={(e) => setSelected(e.target.value)}>
        <option value="">{t("skillFlow.selectMappedVersion")}</option>
        {matches.map((match) => <option key={`${match.asset_id}:${match.version_id}`} value={`${match.asset_id}:${match.version_id}`}>
          {match.name || match.asset_id} · {match.version_id}
        </option>)}
      </select></label>
      {item.asset_matches_truncated && <p>{t("skillFlow.truncated")}</p>}
      {target && <SkillVersionReview key={`${selected}:${item.package_sha256}`} assetId={target.asset_id} versionId={target.version_id} expectedPackageHash={item.package_sha256} />}
    </>}
    <a href="#skills?section=review" onClick={onNavigate}>{t("skillFlow.openLibrary")}</a>
  </section>;
}
