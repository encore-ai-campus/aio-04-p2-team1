import { useEffect, useRef, useState, type ReactNode } from "react";
import { apiGet, ApiError } from "../../api/client";
import { fmtTime } from "../../components/common";
import { t } from "../../i18n";
import { ChatSkillActions } from "./ChatSkillActions";
import { skillDetailHref, radarSelectionHref } from "./skill-navigation";
import { cardCodeLabel, operationCodeLabel } from "./card-labels";
import { cardInstallDisplay, decodeSkillCard, installRefreshPath, objectValue as obj, textValue as str, SKILL_CARDS_CONTRACT, type AnswerSkillCard, type SkillCardBundle } from "./skill-cards";

const shown = (v: unknown) => typeof v === "boolean" ? t(v ? "skills.filterEnabled" : "skills.filterDisabled")
  : typeof v === "number" ? String(v) : str(v) || t("assistantSkills.unknown");
const rows = (v:unknown) => Array.isArray(v) ? v.slice(0,30).map(obj) : [];
function Field({label,value}:{label:string;value:unknown}) {
  const translated=["descriptionBasis","inspection","inspectionReason","risk","completeness","method","targetState","serverFeature","capability","consent"].includes(label)
    ? cardCodeLabel(value) : label === "operation" ? operationCodeLabel(value) : value;
  return <p><span className="panel-sub">{t(`inlineSkill.${label}`)}: </span>{shown(translated)}</p>;
}
function navHref(card: AnswerSkillCard): string | null {
  const n=obj(card.navigation);
  if (n.target === "skill_manager" && card.kind === "own_skill" && card.current_state === "present") {
    const i=obj(card.identity);
    if (n.machine_id !== i.machine_id || n.source_id !== i.source_id || n.name !== i.name) return null;
    return skillDetailHref({machineId:str(n.machine_id),sourceId:str(n.source_id),name:str(n.name),packageHash:str(n.package_sha256) || undefined});
  }
  if (n.target === "radar" && card.kind === "radar_repo" && n.repo === card.repo && /^[\w.-]+\/[\w.-]+$/.test(str(n.repo)))
    return `#radar?${new URLSearchParams({repo:str(n.repo)})}`;
  if (n.target === "radar_install" && ["candidate_comparison","install_target"].includes(card.kind)
    && n.repo === card.repo && n.commit === card.commit_sha && n.path === card.skill_path)
    return radarSelectionHref({repo:str(n.repo),commit:str(n.commit),path:str(n.path)});
  return null;
}
export function skillCardsIntro(bundle:SkillCardBundle):string {
  const kinds=new Set(bundle.cards.map(card=>card.kind));
  return t(kinds.size === 1 && kinds.has("own_skill") ? "inlineSkill.introOwn"
    : kinds.size === 1 && kinds.has("install_status") ? "inlineSkill.introStatus"
    : kinds.size === 1 && kinds.has("install_target") ? "inlineSkill.introInstallTarget"
    : [...kinds].every(kind=>["radar_repo","catalog_candidate","candidate_comparison","install_target"].includes(kind)) ? "inlineSkill.introCandidates"
    : "inlineSkill.introMixed");
}
function compactDescription(card:AnswerSkillCard):string {
  const korean=str(obj(card.description_ko).text);
  if(korean)return korean;
  if(card.kind === "install_status")return t(`inlineSkill.install.${cardInstallDisplay(card)}`);
  if(card.kind === "install_target")return shown(cardCodeLabel(card.status));
  if(card.kind === "candidate_comparison")return t(`inlineSkill.compare.${["same_package","possible_similar","undetermined","not_installed"].includes(str(card.classification)) ? card.classification : "undetermined"}`);
  const original=str(obj(card.description).text) || str(card.description);
  return /[가-힣]/.test(original) ? original : t("inlineSkill.noKoreanDescription");
}
export function InlineSkillCard({card,snapshot,runId,children}:{card:AnswerSkillCard;snapshot:boolean;runId?:string;children?:ReactNode}) {
  // 챗봇에서 조작한 뒤 다시 읽은 카드가 있으면 그 상태를 보여 준다.
  const [fresh,setFresh]=useState<AnswerSkillCard|null>(null);
  const view=fresh ?? card;
  const href=navHref(view);
  const identity=obj(card.identity), inspection=obj(view.inspection), description=obj(view.description_ko);
  const name=card.kind === "own_skill" ? identity.name : card.name || card.folder_name || card.planned_folder_name || card.repo || card.consent_id;
  const classification=str(card.classification);
  return <article className="as-inline-skill-card">
    <h4>{shown(name)}</h4>
    <p className="as-inline-skill-description">{compactDescription(card)}</p>
    <details className="as-inline-skill-details">
      <summary><span className="as-detail-show">{t("inlineSkill.expand")}</span><span className="as-detail-hide">{t("inlineSkill.collapse")}</span><span className="sr-only"> · {shown(name)}</span></summary>
      <div className="as-inline-skill-detail-body">
    <p className="panel-sub">{t(`inlineSkill.kind.${card.kind}`)}</p>
    {card.kind === "own_skill" && <>
      <p>{shown(description.text || obj(card.description).text)}</p>
      <Field label="descriptionBasis" value={description.text ? description.basis : obj(card.description).provenance}/>
      <Field label="device" value={card.machine_name || identity.machine_id}/><Field label="source" value={identity.source_id}/><Field label="enabled" value={view.enabled}/>
      <Field label="version" value={card.version}/><Field label="package" value={obj(card.package).sha256}/>
      <Field label="inspection" value={inspection.stale === true ? t("inlineSkill.stale") : inspection.state}/>
      {inspection.uninspected_reason && <Field label="inspectionReason" value={inspection.uninspected_reason}/>}
      <Field label="risk" value={inspection.risk}/><Field label="completeness" value={inspection.completeness}/><Field label="observed" value={card.observed_at ? fmtTime(str(card.observed_at)) : null}/>
      <p className="panel-sub">{t("inlineSkill.inspectionScope")}</p>
      {card.current_state !== "present" && <p className="notice">{t("assistantSkills.reselect")}</p>}
    </>}
    {card.kind === "radar_repo" && <>
      <p>{shown(card.description)}</p><Field label="source" value={card.repo}/><Field label="license" value={card.license}/><Field label="observed" value={card.collected_date}/>
      <Field label="stars" value={card.stars}/><Field label="method" value={obj(card.match).method}/>
      <p>{(Array.isArray(card.topics) ? card.topics : []).filter(v=>typeof v === "string").slice(0,10).join(" · ")}</p>
      <p className="panel-sub">{t("inlineSkill.browseOnly")}</p>
    </>}
    {card.kind === "catalog_candidate" && <>
      <Field label="version" value={card.version_id}/><Field label="source" value={card.source_ref}/>
      <Field label="method" value={obj(card.match).method}/><Field label="rank" value={obj(card.match).rank}/>
    </>}
    {["candidate_comparison","install_target"].includes(card.kind) && <>
      <Field label="source" value={card.repo}/><Field label="commit" value={card.commit_sha}/><Field label="path" value={card.skill_path}/>
      <p>{t(`inlineSkill.compare.${["same_package","possible_similar","undetermined","not_installed"].includes(classification) ? classification : "undetermined"}`)}</p>
      {card.kind === "candidate_comparison" && <>
        <Field label="basis" value={card.basis}/><Field label="device" value={card.machine_name || obj(card.local_target).machine_id}/>
        <ul>{rows(card.matched_local).map((v,i)=><li key={i}>{shown(v.name)} · {shown(v.source_id)} · {shown(v.enabled)}</li>)}</ul>
        <Field label="differentPackage" value={Array.isArray(card.same_name_different_package) ? card.same_name_different_package.filter(v=>typeof v === "string").join(" · ") : null}/>
      </>}
      <p className="panel-sub">{t("inlineSkill.unverified")}</p>
    </>}
    {card.kind === "install_target" && <>
      <Field label="targetState" value={card.status}/><Field label="device" value={card.machine_name || card.machine_id}/><Field label="source" value={card.source_id}/>
      <Field label="path" value={card.planned_folder_name}/><Field label="version" value={card.asset_version_id}/><Field label="package" value={card.package_sha256}/><Field label="license" value={card.license_state}/>
      <Field label="serverFeature" value={obj(card.checks).server_feature}/><Field label="capability" value={obj(card.checks).install_capability}/>
      <p className="notice">{t("inlineSkill.executorUnknown")}</p>
      <Field label="licenseAck" value={obj(card.checks).requires_license_acknowledgment === true ? t("inlineSkill.required") : obj(card.checks).requires_license_acknowledgment === false ? t("inlineSkill.notRequired") : null}/>
      <ul>{rows(card.blockers).map((v,i)=><li key={i}>{shown(cardCodeLabel(v.code))}</li>)}</ul>
    </>}
    {card.kind === "install_status" && <>
      <p className={`pill ${cardInstallDisplay(card) === "verified_installed" ? "online" : ["failed","inventory_mismatch"].includes(cardInstallDisplay(card)) ? "danger" : "waiting"}`}>{t(`inlineSkill.install.${cardInstallDisplay(card)}`)}</p>
      <Field label="request" value={card.consent_id}/><Field label="consent" value={card.consent_state}/><Field label="expires" value={card.expires_at ? fmtTime(str(card.expires_at)) : null}/>
      <Field label="device" value={card.machine_name || card.machine_id}/><Field label="source" value={card.source_id}/><Field label="path" value={card.planned_folder_name}/>
      <Field label="version" value={card.asset_version_id}/><Field label="package" value={card.package_sha256}/><Field label="scan" value={obj(card.scan).scan_report_id}/>
      <Field label="risk" value={obj(card.scan).risk}/><Field label="completeness" value={obj(card.scan).completeness}/><Field label="license" value={card.license_state}/>
      <Field label="operation" value={card.operation_status}/><Field label="observed" value={card.observed_at ? fmtTime(str(card.observed_at)) : null}/>
    </>}
    <p className="panel-sub">{t(snapshot ? "inlineSkill.snapshot" : "inlineSkill.currentRead")}</p>
    {href && <a href={href}>{t(card.kind === "install_target" && rows(card.blockers).some(v=>v.code === "operator_required") ? "inlineSkill.reviewOnly" : card.navigation && obj(card.navigation).target === "skill_manager" ? "assistantSkills.manager" : obj(card.navigation).target === "radar" ? "inlineSkill.browse" : "assistantSkills.radar")}</a>}
    {card.kind !== "install_status" && <ChatSkillActions card={card} runId={runId} onReread={setFresh}/>}
    {children}
      </div>
    </details>
  </article>;
}
export function CurrentInstallCard({card,snapshot}:{card:AnswerSkillCard;snapshot:boolean}) {
  const [current,setCurrent]=useState<{card:AnswerSkillCard;snapshot:boolean}|null>({card,snapshot});
  const [busy,setBusy]=useState(false),[error,setError]=useState("");
  const controller=useRef<AbortController|null>(null);
  useEffect(()=>{setCurrent({card,snapshot});setError("");setBusy(false);return ()=>{controller.current?.abort();controller.current=null;};},[card,snapshot]);
  async function refresh(){
    const path=installRefreshPath(card);if(!path || controller.current)return;
    const ctrl=new AbortController();controller.current=ctrl;setBusy(true);setError("");
    try{
      const data=await apiGet<{contract:unknown;snapshot:unknown;card:unknown}>(path,undefined,ctrl.signal);
      const value=decodeSkillCard(data.card);
      if(data.contract !== SKILL_CARDS_CONTRACT || data.snapshot !== false || value?.kind !== "install_status" || value.consent_id !== card.consent_id || value.key !== card.key)throw new Error("invalid_card_response");
      if(!ctrl.signal.aborted)setCurrent({card:value,snapshot:false});
    }catch(e){if(!ctrl.signal.aborted){setCurrent(null);setError(e instanceof ApiError && [401,403,404].includes(e.status) ? t("inlineSkill.unavailable") : t("inlineSkill.refreshFailed"));}}
    finally{if(controller.current===ctrl)controller.current=null;if(!ctrl.signal.aborted)setBusy(false);}
  }
  const controls=<footer className="as-inline-skill-footer"><button type="button" className="btn" aria-label={`${t("inlineSkill.refreshStatus")} (${str(card.consent_id)})`} disabled={busy || !installRefreshPath(card)} onClick={()=>void refresh()}>{t("inlineSkill.refreshStatus")}</button>{error && <p role="status">{error}</p>}</footer>;
  return current ? <InlineSkillCard {...current}>{controls}</InlineSkillCard> : <article className="as-inline-skill-card"><h4>{t("inlineSkill.kind.install_status")}</h4><Field label="request" value={card.consent_id}/>{controls}</article>;
}
export function AnswerSkillCards({runId,bundle}:{runId:string;bundle?:SkillCardBundle|null}) {
  if(!bundle || bundle.run_id !== runId || bundle.status === "withheld")return null;
  // 결과가 없다는 말은 본문에 이미 있다 — 빈 상자를 덧붙이지 않는다.
  if(bundle.status === "empty" && !bundle.cards.length && !bundle.notices.length)return null;
  return <section className="as-inline-skill-cards" aria-label={t("inlineSkill.title")}>
    {bundle.redacted_count > 0 && <p>{t("inlineSkill.redacted")}</p>}
    {bundle.truncated && <p>{t("skillFlow.truncated")}</p>}
    {bundle.status === "empty" && <p>{t("inlineSkill.empty")}</p>}
    {bundle.notices.map((notice,i)=><p className="notice" key={i}>{shown(cardCodeLabel(notice.status))}{notice.reason ? ` · ${shown(cardCodeLabel(notice.reason))}` : ""}</p>)}
    <div className="as-inline-skill-grid">{bundle.cards.map(card=>card.kind === "install_status"
      ? <CurrentInstallCard key={`${runId}:${card.key}`} card={card} snapshot={bundle.snapshot}/>
      : <InlineSkillCard key={`${runId}:${card.key}`} card={card} snapshot={bundle.snapshot} runId={runId}/>)}</div>
    <details className="as-inline-skill-basis"><summary>{t("inlineSkill.queryBasis")}</summary><p className="panel-sub">{t(bundle.snapshot ? "inlineSkill.snapshot" : "inlineSkill.currentRead")} {bundle.observed_at ? fmtTime(bundle.observed_at) : ""}</p></details>
  </section>;
}
