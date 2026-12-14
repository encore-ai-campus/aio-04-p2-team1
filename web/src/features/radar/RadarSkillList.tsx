import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import { useApi } from "../../api/hooks";
import { Modal } from "../../components/common";
import { t } from "../../i18n";
import { canPublish, install, listUrl, uninstall, type SkillList, type SkillRow } from "./skill-list-flow";

type Account={user:{id:string};current_org_id:string;organizations:{id:string;role:string}[]};
export function inspectionLabel(row:SkillRow) {
  if(!row.scan)return t("radarList.uninspected");
  if(!row.scan.current)return t(["queued","running"].includes(row.scan.status)?"radarList.checking":"radarList.recheck");
  return `${t(`radarList.risk.${row.scan.risk}`)} · ${t("radarList.findings",{n:row.scan.finding_count})}${row.scan.completeness==="partial"?` · ${t("radarList.partial")}`:""}`;
}
export function MediumRiskNotice({row,confirmation=false}:{row:SkillRow;confirmation?:boolean}) {
  if(row.scan?.risk!=="medium")return null;
  return confirmation?<p className="notice radar-medium-caution">{t("radarList.mediumCaution")}</p>:<span className="pill radar-medium-badge">{t("radarList.caution")}</span>;
}
export function RadarSkillList({repo,machineId,published}:{repo:string;machineId:string;published?:SkillList}) {
  const [tick,setTick]=useState(0);
  const [expanded,setExpanded]=useState(false);
  const [page,setPage]=useState(0);
  const listId=useId();
  const [busy,setBusy]=useState("");
  const [message,setMessage]=useState("");
  const [review,setReview]=useState<SkillRow[]|null>(null);
  const [selected,setSelected]=useState<Set<string>>(new Set());
  useEffect(()=>{setSelected(new Set());setReview(null);},[repo,machineId]);
  const [source,setSource]=useState("");
  const [licenseAck,setLicenseAck]=useState(false);
  const lock=useRef(false);
  const abort=useRef(new AbortController());
  useEffect(()=>{const controller=new AbortController();abort.current=controller;return ()=>controller.abort();},[]);
  const account=useApi<Account>("/api/v1/me",30000);
  const machine=useApi<{owner_user_id?:string}>(machineId?`/api/v1/machines/${encodeURIComponent(machineId)}`:null,10000);
  const query=useApi<SkillList>(published?null:`${listUrl(repo,machineId)}&_r=${tick}`,busy?2000:10000);
  const data=published??(!query.error && Array.isArray(query.data?.items) && query.data?.discovery?query.data:null);
  const rows=(data?.items??[]).filter(canPublish);
  const totalPages=Math.max(1,Math.ceil(rows.length/10));
  const currentPage=Math.min(page,totalPages-1);
  const visibleRows=rows.slice(currentPage*10,currentPage*10+10);
  useEffect(()=>setPage(current=>Math.min(current,totalPages-1)),[totalPages]);
  // skill-ops-authz-v2 — 멤버십만 있으면 역할·소유권 무관하게 설치/삭제할 수 있다.
  const member=(account.data?.organizations??[]).some(o=>o.id===account.data?.current_org_id);
  const owner=member && !!machineId && !!account.data?.user?.id && !machine.error && !!machine.data;
  const available=(data?.sources??[]).filter(s=>s.reachable);
  const selectedSource=source || available.find(s=>s.id==="codex")?.id || available[0]?.id || "";
  const destination=available.find(s=>s.id===selectedSource);
  const accessReason=account.loading || (!!machineId && machine.loading)?t("radarList.accessChecking")
    : account.error || !account.data?.user?.id?t("radarList.loginRequired")
    : !member?t("radarList.operatorRequired")
    : !machineId?t("radarList.selectDevice")
    : machine.error || !machine.data?t("radarList.deviceUnavailable")
    : !destination?t("radarList.sourceUnavailable"):"";
  const rowKey=(row:SkillRow)=>`${row.commit_sha}:${row.skill_path}`;
  const eligible=(row:SkillRow)=>canPublish(row) && !row.installed.length && !row.conflicts.includes(selectedSource);
  const targets=rows.filter(eligible);
  const picked=targets.filter(row=>selected.has(rowKey(row)));
  const reviewConflict=!!review && (review.some(row=>row.conflicts.includes(selectedSource)) || new Set(review.map(row=>row.folder_name.toLowerCase())).size!==review.length);
  function openReview(items:SkillRow[]){if(!items.length || lock.current)return;setReview(items);setLicenseAck(false);}
  function failure(error:unknown){
    if(abort.current.signal.aborted)return;
    setMessage(error instanceof ApiError?`${t("radarList.failed")} (${error.code||error.status})`
      : error instanceof Error && error.message==="status_timeout"?t("radarList.timeout"):t("radarList.failed"));
  }
  async function confirmInstall(){
    if(lock.current || !review?.length || !owner || !destination || reviewConflict || (review.some(row=>row.license_state==="unknown") && !licenseAck))return;
    const batch=review;lock.current=true;setBusy(batch[0].skill_path);setReview(null);
    let completed=0;
    try{
      for(const row of batch){
        if(abort.current.signal.aborted)break;
        setBusy(row.skill_path);setMessage(t("radarList.batchProgress",{n:completed+1,total:batch.length,name:row.folder_name}));
        await install(repo,machineId,row,selectedSource,licenseAck);
        completed++;
        if(!abort.current.signal.aborted){setSelected(previous=>{const next=new Set(previous);next.delete(rowKey(row));return next;});setTick(n=>n+1);}
      }
      if(!abort.current.signal.aborted)setMessage("");
    }catch(e){if(!abort.current.signal.aborted)setMessage(t("radarList.batchStopped",{n:completed,total:batch.length})+" "+(e instanceof ApiError?e.code||e.status:e instanceof Error?e.message:t("radarList.failed")));}
    finally{lock.current=false;if(!abort.current.signal.aborted){setBusy("");setTick(n=>n+1);}}
  }

  async function remove(row:SkillRow,entry:SkillRow["installed"][number]){
    if(lock.current || !owner || !window.confirm(t("radarList.deleteConfirm",{name:entry.name,source:entry.source_id})))return;
    lock.current=true;setBusy(row.skill_path);setMessage(t("radarList.deleting"));
    try{await uninstall(machineId,entry);if(!abort.current.signal.aborted)setMessage(t("radarList.deleted"));}
    catch(e){failure(e);}finally{lock.current=false;if(!abort.current.signal.aborted){setBusy("");setTick(n=>n+1);}}
  }
  const installedCount=rows.filter(row=>row.installed.length>0).length;
  if(!rows.length)return data?.empty_reason==="no_published_items"?<p className="empty">{t("radarAccess.noPublished")}</p>:null;
  return <section className="radar-skill-list" aria-label={t("radarList.label")}>
    <div className="radar-skill-list-heading"><strong>{t("radarList.passed")} · {rows.length}</strong>
      <button type="button" aria-expanded={expanded} aria-controls={listId} aria-haspopup="dialog" onClick={()=>{setExpanded(true);setPage(0);}}>{t("radarList.view")}</button>
    </div>
    {expanded && <Modal className="radar-skill-list-modal" title={`${repo} · ${t("radarList.passed")} · ${rows.length}`} close={()=>setExpanded(false)}><div id={listId} className="radar-skill-list-popup-body">
    {accessReason && <p className="notice radar-skill-access" role="status">{accessReason}</p>}
    <div className="radar-bulk-toolbar">
      <label><input type="checkbox" disabled={!owner || !!busy || !targets.length} checked={!!targets.length && picked.length===targets.length} onChange={e=>setSelected(e.target.checked?new Set(targets.map(rowKey)):new Set())}/>{t("radarList.selectAll")}</label>
      <span aria-live="polite">{t("radarList.selectedCount",{n:picked.length,total:targets.length})}</span>
      <button type="button" disabled={!owner || !!busy || !destination || !picked.length} onClick={()=>openReview(picked)}>{t("radarList.installSelected",{n:picked.length})}</button>
      <button type="button" disabled={!owner || !!busy || !destination || !targets.length} onClick={()=>openReview(targets)}>{t("radarList.installAll",{n:targets.length})}</button>
    </div>
    <div className="radar-skill-rows" tabIndex={0} role="region" aria-label={t("radarList.scrollArea")}>{visibleRows.map(row=><article className="radar-skill-row" key={`${row.commit_sha}:${row.skill_path}`}>
      <div className="radar-skill-info"><div className="radar-skill-select"><input type="checkbox" aria-label={t("radarList.selectSkill",{name:row.folder_name})} disabled={!owner || !!busy || !eligible(row)} checked={eligible(row) && selected.has(rowKey(row))} onChange={e=>{const checked=e.target.checked;setSelected(previous=>{const next=new Set(previous);if(checked)next.add(rowKey(row));else next.delete(rowKey(row));return next;});}}/><div><strong>{row.folder_name}</strong></div></div>
      <p className={`radar-skill-description${row.description_ko?.trim()?"":" is-missing"}`} title={row.description_ko?.trim() || undefined}>{row.description_ko?.trim() || t("radarList.descriptionMissing")}</p>
      <small className="panel-sub radar-skill-path">{row.skill_path}</small>
      <div className="radar-skill-badges">
        <span className={`pill ${row.scan?.current && ["high","critical"].includes(row.scan.risk)?"danger":""}`}>{t("radarList.security")}: {inspectionLabel(row)}</span>
        <MediumRiskNotice row={row}/>
        <span className="pill" title={t("radarList.duplicateScope")}>{t("radarList.duplicates")}: {row.duplicates?t("radarList.exactCount",{n:row.duplicates.versions}):t("radarList.uninspected")}</span>
        <span className={`pill ${row.installed.length?"online":""}`}>{row.installed.length?t("radarList.installed"):data?.inventory_available && !!row.package_sha256?t("radarList.notInstalled"):t("radarList.inventoryUnknown")}</span>
      </div>
      {row.installed.map(entry=><small className="panel-sub" key={`${entry.source_id}:${entry.name}`}>{entry.source_id}/{entry.name} · {t(entry.enabled?"radarList.enabled":"radarList.disabled")}</small>)}
      {!!row.conflicts.length && <p className="notice">{t("radarList.nameConflict")}: {row.conflicts.join(", ")}</p>}
      </div><div className="work-controls radar-skill-actions">
        {!row.installed.length && <button type="button" title={accessReason || (available.every(s=>row.conflicts.includes(s.id))?t("radarList.nameConflict"):undefined)} disabled={!owner || !!busy || !destination || available.every(s=>row.conflicts.includes(s.id)) || !canPublish(row)} onClick={()=>openReview([row])}>{t("radar.install")}</button>}
        {row.installed.map(entry=><button type="button" key={`${entry.source_id}:${entry.name}`} title={accessReason || undefined} disabled={!owner || !!busy} onClick={()=>void remove(row,entry)}>{t("radar.delete")} · {entry.source_id}</button>)}
      </div>
    </article>)}</div>
    {totalPages>1 && <nav className="radar-skill-pagination" aria-label={t("radarList.pagination")}>
      <button type="button" disabled={currentPage===0} onClick={()=>setPage(current=>Math.max(0,current-1))}>{t("radarList.previous")}</button>
      <span aria-live="polite">{t("radarList.page",{page:currentPage+1,total:totalPages})}</span>
      <button type="button" disabled={currentPage>=totalPages-1} onClick={()=>setPage(current=>Math.min(totalPages-1,current+1))}>{t("radarList.next")}</button>
    </nav>}
    <p className="radar-install-count" role="status">{data?.inventory_available?t("radarList.installedTotal",{n:installedCount,total:rows.length}):t("radarList.inventoryUnknown")}</p>
    {message && <p role="status">{message}</p>}
    </div></Modal>}
    {!expanded && message && <p role="status">{message}</p>}
    {review && <Modal title={t("radarList.confirmTitle")} close={()=>setReview(null)}>
      <div className="panel-body radar-install-review">
        <h3>{t("radarList.reviewCount",{n:review.length})}</h3><p>{repo}</p>
        <div className="radar-bulk-review">{review.map(row=><div key={rowKey(row)}><strong>{row.folder_name}</strong><small className="panel-sub">{row.skill_path}</small><p>{t("radarList.security")}: {inspectionLabel(row)} · {t("radarList.duplicates")}: {t("radarList.exactCount",{n:row.duplicates?.versions??0})}</p><MediumRiskNotice row={row} confirmation/><p>{t("personalInstall.license")}: {row.license_state}</p><small>{destination?.path}/{row.folder_name}</small></div>)}</div>
        <label>{t("personalInstall.source")}<select value={selectedSource} onChange={e=>setSource(e.target.value)}>{available.map(s=><option key={s.id} value={s.id}>{s.id}</option>)}</select></label>
        <p>{t("radarList.batchScope")}</p>
        <p className="notice">{t("personalInstall.noAdmin")}</p>
        {review.some(row=>row.license_state==="unknown") && <label className="personal-install-choice"><input type="checkbox" checked={licenseAck} onChange={e=>setLicenseAck(e.target.checked)}/>{t("personalInstall.licenseAck")}</label>}
        {reviewConflict && <p className="notice">{t("radarList.nameConflict")}</p>}
        <button type="button" disabled={!destination || reviewConflict || (review.some(row=>row.license_state==="unknown") && !licenseAck)} onClick={()=>void confirmInstall()}>{t("radarList.confirmInstall")}</button>
      </div>
    </Modal>}
  </section>;
}
