import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { Modal } from "../../../components/common";
import { t } from "../../../i18n";
import { radarApi, type SkillTargetsResponse } from "../../radar/api";
import { publicationApi, type SkillAsset, type SkillAssetPage } from "../publication";
import { SkillRequestState } from "./SkillRequestState";
import { SkillVersionReview, type SkillReviewTarget } from "./SkillVersionReview";
import { SkillCollectorStatus } from "./SkillCollectorStatus";
import { InstallNameComparison } from "./InstallConflictNotice";

export function SkillLibrary() {
  const [catalog, setCatalog] = useState(() =>
    typeof window === "undefined" || !window.location.hash.includes("section=review"));
  const [cursor, setCursor] = useState("");
  const [previous, setPrevious] = useState<string[]>([]);
  const [tick, setTick] = useState(0);
  const [target, setTarget] = useState<SkillReviewTarget | null>(null);
  const list = useApi<SkillAssetPage>(`${publicationApi.list(catalog, cursor)}&_r=${tick}`, 15_000);
  const asset = useApi<SkillAsset>(target ? publicationApi.asset(target.assetId) : null, false);
  return <section className="panel skill-library">
    <header className="panel-head"><h2>{t("skillFlow.library")}</h2>
      <button type="button" onClick={() => setTick((v) => v + 1)}>{t("common.refresh")}</button></header>
    <div className="panel-body">
      <div className="work-controls">{[true, false].map((value) => <button type="button" key={String(value)} aria-pressed={catalog === value}
        onClick={() => { setCatalog(value); setCursor(""); setPrevious([]); }}>{t(value ? "skillFlow.catalog" : "skillFlow.review")}</button>)}</div>
      <p className="panel-sub">{t(catalog ? "skillFlow.catalogScope" : "skillFlow.reviewScope")}</p>
      <SkillRequestState loading={list.loading} error={list.error} status={list.status} retry={() => setTick((v) => v + 1)} />
      {!list.error && !list.loading && !list.data?.items?.length && <p>{t("skillFlow.emptyList")}</p>}
      {!list.error && <div className="skills-card-grid">{(list.data?.items ?? []).map((item) => {
        const version = item.asset_version_id || item.latest_version?.id;
        return <article className="skills-card" key={`${item.id}:${version}`}>
          <h3>{item.name}</h3><p>{item.description_ko}</p><code>{version || "—"}</code>
          {catalog && <span className="pill">{t(item.service_catalog_eligible === true && item.registration_state === "approved"
            ? "skillFlow.publishable" : "skillFlow.notPublishable")}</span>}
          <button type="button" disabled={!version} onClick={() => version && setTarget({ assetId: item.id, versionId: version })}>{t("skillFlow.reviewVersion")}</button>
        </article>;
      })}</div>}
      {!catalog && <div className="work-controls">
        <button type="button" disabled={list.loading || !previous.length} onClick={() => { setCursor(previous[previous.length - 1] || ""); setPrevious(previous.slice(0, -1)); }}>{t("skills.historyPrevious")}</button>
        <button type="button" disabled={list.loading || list.error || !list.data?.next_cursor} onClick={() => { setPrevious([...previous, cursor]); setCursor(list.data?.next_cursor || ""); }}>{t("skills.historyNext")}</button>
      </div>}
      {target && <Modal title={t("skillFlow.reviewVersion")} close={() => setTarget(null)} className="skill-publication-modal">
        <div className="panel-body">
          <SkillRequestState loading={asset.loading} error={asset.error} status={asset.status} />
          <label>{t("skillFlow.version")}<select value={target.versionId} onChange={(e) => setTarget({ ...target, versionId: e.target.value })}>
            <option value={target.versionId}>{target.versionId}</option>
            {(asset.data?.id === target.assetId ? asset.data.versions ?? [] : []).filter((v) => v.id !== target.versionId).map((v) => <option key={v.id} value={v.id}>{v.id}</option>)}
          </select></label>
          <SkillVersionReview key={`${target.assetId}:${target.versionId}`} {...target} onSelect={setTarget} />
          <InstallTarget key={target.versionId} />
        </div>
      </Modal>}
    </div>
  </section>;
}

function InstallTarget() {
  const targets = useApi<SkillTargetsResponse>(radarApi.skillTargets(), 15_000);
  const [machine, setMachine] = useState("");
  return <section className="skill-review-form">
    <h3>{t("skillFlow.installTarget")}</h3>
    <SkillRequestState loading={targets.loading} error={targets.error} status={targets.status} />
    <label>{t("skillFlow.device")}<select value={machine} onChange={(e) => setMachine(e.target.value)} disabled={targets.error || targets.loading}>
      <option value="">{t("skillFlow.selectDevice")}</option>
      {(targets.data?.items ?? []).map((item) => <option key={`${item.machine_id}:${item.connector_id}`} value={item.machine_id}>{item.name} · {item.machine_id}</option>)}
    </select></label>
    <SkillCollectorStatus machineId={machine} />
    <InstallNameComparison machineId={machine} />
    <p className="notice">{t("skillFlow.installDisconnected")}</p>
    <button type="button" disabled>{t("skillFlow.requestInstall")}</button>
  </section>;
}
