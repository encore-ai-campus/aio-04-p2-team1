import { useState } from "react";
import { apiGet, apiPost, ApiError } from "../../api/client";
import { useApi, useIdempotencyKeys } from "../../api/hooks";
import { t } from "../../i18n";
import { InstallPicker } from "../radar/RadarPersonalInstall";
import { getSkillOp, type SkillOpRecord } from "../skills/api";
import { decodeSkillCards, objectValue, textValue, type AnswerSkillCard } from "./skill-cards";
import { validRadarSelection, validSkillSelection } from "./skill-navigation";

export function ChatSkillActions({card: answerCard, runId}: {card: AnswerSkillCard; runId?: string}) {
  const account=useApi<{current_org_id:string;organizations:{id:string;role:string}[]}>("/api/v1/me",false);
  const operator=!account.loading && !account.error && account.data?.organizations?.some(o=>o.id===account.data?.current_org_id && o.role==="operator");
  const [expanded,setExpanded]=useState(false), [pending,setPending]=useState<"enable"|"disable"|"delete"|null>(null);
  const [busy,setBusy]=useState(false), [result,setResult]=useState(""), [opId,setOpId]=useState<string|number|null>(null), [uncertain,setUncertain]=useState(false);
  // 409 뒤 다시 읽은 카드. null이면 그 카드가 더는 없다(undefined: 다시 읽지 않음).
  const [reread,setReread]=useState<AnswerSkillCard|null>();
  const {idemKeyFor,release}=useIdempotencyKeys();
  const card=reread ?? answerCard;
  const gone=reread===null || (reread!==undefined && reread.current_state!=="present");
  const identity=objectValue(card.identity);
  const target={machineId:textValue(identity.machine_id),sourceId:textValue(identity.source_id),name:textValue(identity.name),packageHash:textValue(objectValue(card.package).sha256)||undefined};
  const own=!gone && card.kind==="own_skill" && card.current_state==="present" && validSkillSelection(target) && typeof card.enabled==="boolean";
  const repo=textValue(card.repo);
  const selection={repo,commit:textValue(card.commit_sha),path:textValue(card.skill_path)};
  const radar=card.kind==="radar_repo" && /^[\w.-]+\/[\w.-]+$/.test(repo) || (["candidate_comparison","install_target"].includes(card.kind) && validRadarSelection(selection));
  if(!operator || (!own && !radar && !(answerCard.kind==="own_skill" && gone))) return null;
  async function execute(){
    if(!pending || busy || !own) return;
    setBusy(true); setResult("");
    const body={
      op:pending==="delete"?"uninstall":"set_enabled",machine_id:target.machineId,
      payload:{source_id:target.sourceId,name:target.name,...(pending==="delete"?{}:{enabled:pending==="enable"})},
      selected:{package_sha256:target.packageHash||"",enabled:card.enabled},
    };
    try {
      const response=await apiPost<{op:SkillOpRecord}>("/api/v1/skills/chat-ops",body,
        {idempotencyKey:idemKeyFor("chat-op",body)});
      if(response.op?.id==null) throw new Error("missing operation id");
      release("chat-op");
      setOpId(response.op.id);setResult(t("chatSkill.queued"));setPending(null);
    } catch (error) {
      if(error instanceof ApiError && error.status===409 && error.code==="skill_changed"){
        setPending(null); await rereadCard(); return;
      }
      const unknown=!(error instanceof ApiError) || error.status>=500;
      setUncertain(unknown); setResult(t(unknown?"chatSkill.uncertain":"chatSkill.failed")); setPending(null);
    }
    finally {setBusy(false);}
  }
  // 다시 읽기만 한다 — 작업은 사용자가 내용을 확인하고 다시 눌러야 접수된다.
  async function rereadCard(){
    if(!runId){setResult(t("chatSkill.failed"));return;}
    try {
      const data=await apiGet<{skill_cards?:unknown}>(`/api/v1/runtime/runs/${encodeURIComponent(runId)}/skill-cards`);
      const next=decodeSkillCards(data.skill_cards)?.cards.find(c=>c.key===answerCard.key) ?? null;
      setReread(next);
      setResult(t(next?.current_state==="present"?"chatSkill.changed":"chatSkill.reselect"));
    } catch {setResult(t("chatSkill.failed"));}
  }
  async function refresh(){
    if(opId==null || busy)return;setBusy(true);
    try {const op=await getSkillOp(opId);setResult(op.status==="failed"?t("chatSkill.failed"):op.completed?t("chatSkill.completed"):t("chatSkill.queued"));}
    catch {setResult(t("chatSkill.refreshFailed"));}finally {setBusy(false);}
  }
  return <div className="as-inline-skill-footer">
    {own && <><button type="button" disabled={busy||opId!==null||uncertain} onClick={()=>setPending(card.enabled?"disable":"enable")}>{t(card.enabled?"chatSkill.disable":"chatSkill.enable")}</button>{" "}
      <button type="button" disabled={busy||opId!==null||uncertain} onClick={()=>setPending("delete")}>{t("chatSkill.delete")}</button>
      {pending && <div role="group" aria-label={t("chatSkill.confirmTitle")}><p>{t("chatSkill.confirm",{action:t(`chatSkill.${pending}`),name:target.name,machine:textValue(card.machine_name) || target.machineId})}</p>
        <button type="button" disabled={busy} onClick={()=>void execute()}>{t("chatSkill.confirmButton")}</button>{" "}<button type="button" disabled={busy} onClick={()=>setPending(null)}>{t("common.cancel")}</button></div>}
      {opId!==null && <button type="button" disabled={busy} onClick={()=>void refresh()}>{t("common.refresh")}</button>}
      {result && <p role="status">{result}</p>}</>}
    {!own && answerCard.kind==="own_skill" && gone && result && <p role="status">{result}</p>}
    {radar && <><button type="button" onClick={()=>setExpanded(!expanded)}>{t(expanded?"chatSkill.closeInstall":"chatSkill.install")}</button>
      {expanded && <InstallPicker repo={repo} {...(validRadarSelection(selection)?{selection}:{})}/>}</>}
  </div>;
}
