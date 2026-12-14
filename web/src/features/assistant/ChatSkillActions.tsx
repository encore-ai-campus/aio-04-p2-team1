import { useState } from "react";
import { apiGet, apiPost, ApiError } from "../../api/client";
import { useApi, useIdempotencyKeys } from "../../api/hooks";
import { t } from "../../i18n";
import { InstallPicker } from "../radar/RadarPersonalInstall";
import { getSkillOp, waitSkillOp, type SkillOpRecord } from "../skills/api";
import { decodeSkillCards, objectValue, textValue, type AnswerSkillCard } from "./skill-cards";
import { validRadarSelection, validSkillSelection } from "./skill-navigation";

export function ChatSkillActions({card: answerCard, runId, onReread, onDone}: {card: AnswerSkillCard; runId?: string; onReread?: (card: AnswerSkillCard | null) => void; onDone?: () => void}) {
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
      void settle(response.op.id);
    } catch (error) {
      if(error instanceof ApiError && error.status===409 && error.code==="skill_changed"){
        setPending(null); await rereadCard(); return;
      }
      const unknown=!(error instanceof ApiError) || error.status>=500;
      setUncertain(unknown); setResult(t(unknown?"chatSkill.uncertain":"chatSkill.failed")); setPending(null);
    }
    finally {setBusy(false);}
  }
  // 접수한 작업이 끝날 때까지 기다렸다가 카드를 다시 읽는다. 시간 안에 안 끝나면 새로고침 단추가 남는다.
  async function settle(id: string | number){
    try {
      const op=await waitSkillOp(id,AbortSignal.timeout(30000));
      if(op.status==="failed"){setResult(t("chatSkill.failed"));return;}
      if(onDone){onDone();return;}
      await rereadCard(t("chatSkill.completed"));setOpId(null);
    } catch {/* 접수 상태를 유지한다 */}
  }
  // 다시 읽기만 한다 — 작업은 사용자가 내용을 확인하고 다시 눌러야 접수된다.
  async function rereadCard(done?: string){
    if(!runId){setResult(t("chatSkill.failed"));return;}
    try {
      const data=await apiGet<{skill_cards?:unknown}>(`/api/v1/runtime/runs/${encodeURIComponent(runId)}/skill-cards`);
      const next=decodeSkillCards(data.skill_cards)?.cards.find(c=>c.key===answerCard.key) ?? null;
      setReread(next);onReread?.(next);
      setResult(done ?? t(next?.current_state==="present"?"chatSkill.changed":"chatSkill.reselect"));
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
    {radar && <RadarInstallAction repo={repo} path={selection.path} expanded={expanded} toggle={()=>setExpanded(!expanded)} selection={validRadarSelection(selection)?selection:undefined}/>}
  </div>;
}

type InstalledSkill = {machine_id:string;machine_name?:string;source_id:string;name:string;enabled:boolean;package_sha256?:string};
const list = <T,>(value: unknown): T[] => Array.isArray(value) ? value as T[] : [];

// 이 저장소에서 개인 설치한 Skill이 지금 인벤토리에 있으면 설치 단추 대신 상태와 조작을 보여 준다.
function RadarInstallAction({repo,path,expanded,toggle,selection}:{repo:string;path:string;expanded:boolean;toggle:()=>void;selection?:{repo:string;commit:string;path:string}}) {
  const [tick,setTick]=useState(0);
  const links=useApi<{items?:{asset_version_id:string;skill_path:string}[]}>(`/api/v1/radar/review-assets?${new URLSearchParams({repo,_r:String(tick)})}`,false);
  const consents=useApi<{items?:{asset_version_id:string;machine_id:string;skill_source_id:string;planned_folder_name:string}[]}>(`/api/v1/skills/personal-installs?_r=${tick}`,false);
  const inventory=useApi<{items?:InstalledSkill[]}>(`/api/v1/skills?${new URLSearchParams({limit:"200",_r:String(tick)})}`,false);
  const versions=new Set(list<{asset_version_id:string;skill_path:string}>(links.data?.items)
    .filter(link=>!path || link.skill_path===path).map(link=>link.asset_version_id));
  const mine=list<{asset_version_id:string;machine_id:string;skill_source_id:string;planned_folder_name:string}>(consents.data?.items)
    .filter(consent=>versions.has(consent.asset_version_id));
  const installed=list<InstalledSkill>(inventory.data?.items).filter(skill=>mine.some(consent=>
    consent.machine_id===skill.machine_id && consent.skill_source_id===skill.source_id && consent.planned_folder_name===skill.name));
  // 설치 화면을 닫을 때 다시 읽어 방금 설치한 것을 반영한다.
  const close=()=>{if(expanded)setTick(n=>n+1);toggle();};
  if(installed.length) return <>{installed.map(skill=><div key={`${skill.machine_id}:${skill.source_id}:${skill.name}`}>
    <p><span className="pill online">{t("chatSkill.installed")}</span> {skill.name} · {skill.machine_name || skill.machine_id} · {skill.source_id}</p>
    <ChatSkillActions key={`${tick}:${skill.enabled}`} onDone={()=>setTick(n=>n+1)} card={{kind:"own_skill",key:`installed:${skill.name}`,current_state:"present",enabled:skill.enabled,
      machine_name:skill.machine_name,identity:{machine_id:skill.machine_id,source_id:skill.source_id,name:skill.name},package:{sha256:skill.package_sha256 ?? ""}}}/>
  </div>)}</>;
  return <><button type="button" onClick={close}>{t(expanded?"chatSkill.closeInstall":"chatSkill.install")}</button>
    {expanded && <InstallPicker repo={repo} {...(selection?{selection}:{})}/>}</>;
}
