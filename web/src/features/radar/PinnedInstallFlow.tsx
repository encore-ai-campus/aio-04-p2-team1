import { useEffect, useRef, useState } from "react";
import { apiGet, apiPost, ApiError, newIdempotencyKey } from "../../api/client";
import { t } from "../../i18n";
import { PersonalInstallStatus, type PersonalInstall } from "./RadarPersonalInstall";

type Job = { state?: string; resource_id?: string; error_code?: string };
type Link = { asset_id: string; asset_version_id: string; skill_path: string; commit_sha: string; skill_path_status?: string };
type Version = { id: string; content_hash: string; manifest?: {provenance?: {selected_skill_path?: string}; license?: string; skill_package?: {package_sha256?: string}} };
type Asset = { name?: string; license?: string; versions?: Version[] };
type Scan = { id: string; asset_version_id: string; content_hash: string; rule_version: string; status: string; risk: string; completeness: string; findings?: unknown[]; uninspected?: unknown[] };
type Account = { user: {id: string}; current_org_id: string; organizations: {id: string; role: string}[] };
type Machine = { id: string; name?: string; owner_user_id?: string };
type Source = { id: string; reachable?: boolean };
type Plan = {operation_status?: string; consent_id: string; operation_id: string; expected_version: number; approval_id: string; apply_url: string};
const sleep=(ms:number)=>new Promise(resolve=>setTimeout(resolve,ms));
export function safeApply(plan: Plan) {
  return !!plan.operation_id && plan.apply_url === `/api/v1/operations/${encodeURIComponent(plan.operation_id)}/apply`
    && Number.isInteger(plan.expected_version) && !!plan.approval_id;
}
export function scanAllowsConsent(scan: Scan | null, version: Version | null) {
  return !!scan && !!version && scan.asset_version_id === version.id && !!version.content_hash
    && scan.content_hash === version.content_hash && !!scan.rule_version && scan.status === "completed"
    && ["low", "medium"].includes(scan.risk) && ["complete", "partial"].includes(scan.completeness);
}
function errorText(e: unknown) {
  return e instanceof ApiError ? `${t("personalInstall.error")}: ${e.code ?? `HTTP ${e.status}`}` : t("personalInstall.uncertain");
}
export function InstallExecution({ consentId, initial, auto }: {consentId: string; initial?: PersonalInstall; auto?: boolean}) {
  const [consent,setConsent]=useState<PersonalInstall | null>(initial ?? null);
  const [plan,setPlan]=useState<Plan | null>(null);
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState("");
  const lock=useRef(false);
  const key=useRef(newIdempotencyKey());
  const alive=useRef(true);
  const started=useRef(false);
  // auto: 사용자가 이미 "동의하고 설치"를 눌렀다 — 계획 생성·실행·확인을 이어서 한다.
  async function install(){
    setBusy(true);setMessage("");
    try {
      const result=await apiPost<Plan>(`/api/v1/skills/personal-installs/${encodeURIComponent(consentId)}/operation`,{});
      if(!safeApply(result) || result.consent_id!==consentId)throw new Error("invalid plan");
      await apiPost(result.apply_url,{expected_version:result.expected_version,approval_id:result.approval_id},{idempotencyKey:key.current});
      if(alive.current)setMessage(t("personalInstall.installing"));
      for(let i=0;i<60 && alive.current;i++){
        await sleep(2000);
        const next=await apiGet<PersonalInstall>(`/api/v1/skills/personal-installs/${encodeURIComponent(consentId)}`);
        if(!alive.current)return;
        setConsent(next);
        if(["verified_installed","inventory_mismatch","failed","cancelled","rejected","timed_out"].includes(next.install?.state ?? "")){setMessage("");return;}
      }
    } catch(e) {if(alive.current)setMessage(errorText(e));}
    finally {if(alive.current)setBusy(false);}
  }
  useEffect(()=>{alive.current=true;if(auto && !started.current){started.current=true;void install();}return ()=>{alive.current=false;};},[]);
  async function action(kind: "refresh" | "plan" | "apply") {
    if(lock.current)return;
    lock.current=true;setBusy(true);setMessage("");
    try {
      if(kind==="refresh"){
        const result=await apiGet<PersonalInstall>(`/api/v1/skills/personal-installs/${encodeURIComponent(consentId)}`);
        if(alive.current)setConsent(result);
      } else if(kind==="plan"){
        if(!consent || consent.state!=="valid" || consent.install?.operation_id)return;
        const result=await apiPost<Plan>(`/api/v1/skills/personal-installs/${encodeURIComponent(consentId)}/operation`,{});
        if(!safeApply(result) || result.consent_id!==consentId)throw new Error("invalid plan");
        if(alive.current){setPlan(result);setConsent({...consent,install:{state:result.operation_status || "awaiting_approval",operation_id:result.operation_id}});}
      } else {
        if(!plan || !safeApply(plan))return;
        await apiPost(plan.apply_url,{expected_version:plan.expected_version,approval_id:plan.approval_id},{idempotencyKey:key.current});
        if(alive.current){setPlan(null);setMessage(t("personalInstall.submitted"));}
      }
    } catch(e) {
      if(alive.current){
        setMessage(errorText(e));
        if(kind==="plan" && !(e instanceof ApiError))setConsent(null);
        if(e instanceof ApiError && [401,403,409].includes(e.status)){setPlan(null);setConsent(null);}
      }
    } finally {lock.current=false;if(alive.current)setBusy(false);}
  }
  return <section>
    <h3>{t("personalInstall.step.execute")}</h3>
    {consent && <PersonalInstallStatus item={consent}/>}
    {!auto && <p className="notice">{t("personalInstall.noAdmin")}</p>}
    <div className="work-controls">
      <button type="button" style={auto && !message?{display:"none"}:undefined} disabled={busy} onClick={()=>void action("refresh")}>{t("common.refresh")}</button>
      <button type="button" style={auto?{display:"none"}:undefined} disabled={busy || !consent || consent.state!=="valid" || !!consent.install?.operation_id || !!plan} onClick={()=>void action("plan")}>{t("personalInstall.plan")}</button>
      {plan && <><code>{plan.operation_id}</code><button type="button" disabled={busy} onClick={()=>void action("apply")}>{t("personalInstall.apply")}</button></>}
    </div>
    {message && <p role="status">{message}</p>}
    {!auto && <p className="panel-sub">{t("personalInstall.reconsent")}</p>}
  </section>;
}
export function PinnedInstallFlow({repo,commit,path}: {repo:string;commit:string;path:string}) {
  const [job,setJob]=useState<{id:string;status?:Job} | null>(null);
  const [version,setVersion]=useState<Version | null>(null);
  const [license,setLicense]=useState("unknown");
  const [folder,setFolder]=useState("");
  const [scan,setScan]=useState<Scan | null>(null);
  const [account,setAccount]=useState<Account | null>(null);
  const [machines,setMachines]=useState<Machine[]>([]);
  const [machine,setMachine]=useState("");
  const [sources,setSources]=useState<Source[]>([]);
  const [source,setSource]=useState("");
  const [ack,setAck]=useState(false);
  const [licenseAck,setLicenseAck]=useState(false);
  const [consent,setConsent]=useState<PersonalInstall | null>(null);
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState("");
  const lock=useRef(false);
  const keys=useRef(new Map<string,string>());
  const alive=useRef(true);
  const started=useRef(false);
  useEffect(()=>{alive.current=true;if(!started.current){started.current=true;void run(prepare);}return ()=>{alive.current=false;};},[]);
  const post=<T,>(url:string,body:unknown)=>{
    const slot=JSON.stringify([url,body]);
    if(!keys.current.has(slot))keys.current.set(slot,newIdempotencyKey());
    return apiPost<T>(url,body,{idempotencyKey:keys.current.get(slot)}).then(result=>{keys.current.delete(slot);return result;});
  };
  async function run(work:()=>Promise<void>) {
    if(lock.current)return;
    lock.current=true;setBusy(true);setMessage("");
    try{await work();}catch(e){if(alive.current){setMessage(errorText(e));setAck(false);setLicenseAck(false);
      if(e instanceof ApiError && [401,403,409].includes(e.status)){setConsent(null);setVersion(null);setScan(null);setSources([]);setSource("");}
    }}finally{lock.current=false;if(alive.current)setBusy(false);}
  }
  async function startImport(){
    const result=await post<{job_id:string}>("/api/v1/asset-imports",{source_url:`https://github.com/${repo}/archive/${commit}.zip`,ref:commit,skill_path:path,radar_repo:repo});
    if(alive.current){setJob({id:result.job_id});setVersion(null);setScan(null);setConsent(null);}
    return result.job_id;
  }
  async function refreshImport(jobId=job?.id){
    if(!jobId)return null;
    const result=await apiGet<Job>(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
    if(!alive.current)return null;
    setJob({id:jobId,status:result});
    if(result.state==="failed")throw new ApiError(409,result.error_code || "import_failed","import failed");
    if(result.state!=="completed" || !result.resource_id)return null;
    const links=await apiGet<{items?:Link[]}>(`/api/v1/radar/review-assets?${new URLSearchParams({repo})}`);
    const matches=links.items?.filter(l=>l.asset_version_id===result.resource_id && l.commit_sha===commit && l.skill_path===path && l.skill_path_status==="selected_from_import") ?? [];
    if(matches.length!==1)throw new Error("version mapping unavailable");
    const asset=await apiGet<Asset>(`/api/v1/assets/${encodeURIComponent(matches[0].asset_id)}`);
    const target=asset.versions?.find(v=>v.id===result.resource_id);
    if(!/^[a-f0-9]{64}$/i.test(target?.manifest?.skill_package?.package_sha256 ?? ""))throw new Error("package unavailable");
    if(!target?.manifest)throw new Error("manifest unavailable");
    let declared=target.manifest.license?.trim() || "";
    if(["","unverified","unknown","noassertion","none","other"].includes(declared.toLowerCase()))declared=asset.license?.trim() || "";
    if(["","unverified","unknown","noassertion","none","other"].includes(declared.toLowerCase()))declared="unknown";
    if(alive.current){setVersion(target);setFolder(target.manifest.provenance?.selected_skill_path?.replace(/\/+$/, "").split("/").pop() || asset.name || "");setLicense(declared);setScan(null);setAck(false);setLicenseAck(false);}
    return target;
  }
  async function loadSources(id:string){
    const inventory=await apiGet<{sources?:Source[]}>(`/api/v1/skills?${new URLSearchParams({machine_id:id})}`);
    const usable=(inventory.sources ?? []).filter(s=>["codex","claude","agents"].includes(s.id));
    if(alive.current){setSources(usable);setSource(usable.find(s=>s.id==="claude" && s.reachable)?.id ?? usable.find(s=>s.reachable)?.id ?? "");}
  }
  async function loadDevices(){
    const me=await apiGet<Account>("/api/v1/me");
    const devices=await apiGet<{items?:Machine[]}>("/api/v1/machines?limit=200");
    if(!alive.current)return;
    setAccount(me);setMachines(devices.items ?? []);
    const own=(devices.items ?? []).find(m=>m.owner_user_id===me.user.id);
    if(own){setMachine(own.id);await loadSources(own.id);}
  }
  // 폴더를 고른 뒤 동의 전까지(가져오기·검사·대상 확인)는 자동으로 진행한다. 설치는 동의 단추로만 시작한다.
  async function prepare(){
    const jobId=await startImport();
    let target:Version | null | undefined=null;
    for(let i=0;i<60 && alive.current && !target;i++){await sleep(1500);target=await refreshImport(jobId);}
    if(!target || !alive.current)return;
    const queued=await post<{scan_id:string}>("/api/v1/scans",{asset_version_id:target.id});
    for(let i=0;i<60 && alive.current;i++){
      await sleep(1500);
      const next=await apiGet<Scan>(`/api/v1/scans/${encodeURIComponent(queued.scan_id)}`);
      if(!alive.current)return;
      setScan(next);
      if(!["queued","running"].includes(next.status))break;
    }
    if(alive.current)await loadDevices();
  }
  const manual=message ? undefined : {display:"none"};
  const operator=account?.organizations?.find(o=>o.id===account.current_org_id)?.role==="operator";
  const owner=!!account?.user.id && machines.some(m=>m.id===machine && m.owner_user_id===account.user.id);
  const reachable=sources.some(s=>s.id===source && s.reachable===true);
  const eligible=scanAllowsConsent(scan,version) && operator && owner && reachable && ack && (license!=="unknown" || licenseAck);
  return <section className="personal-install-flow">
    {!consent && !message && !scanAllowsConsent(scan,version) && !(scan && !["queued","running"].includes(scan.status)) && <p role="status">{t("personalInstall.preparing")}</p>}
    {scan && !["queued","running"].includes(scan.status) && !scanAllowsConsent(scan,version) && <p className="notice">{t("personalInstall.scanBlocked")}</p>}
    <details open={!!message}><summary>{t("personalInstall.details")}</summary>
    <p><code>{repo} · {commit} · {path}</code></p>
    <div className="work-controls">
      <button type="button" style={manual} disabled={busy || (!!job && job.status?.state!=="failed")} onClick={()=>void run(async()=>{await startImport();})}>{t("personalInstall.importPinned")}</button>
      <button type="button" style={manual} disabled={busy || !job} onClick={()=>void run(async()=>{await refreshImport();})}>{t("personalInstall.refreshImport")}</button>
    </div>
    {job && <p role="status">{job.status?.state || "queued"} {job.status?.error_code}</p>}
    {version && <>
      <p>{t("skillFlow.version")}: <code>{version.id}</code></p>
      <p>{t("skillFlow.packageHash")}: <code>{version.manifest?.skill_package?.package_sha256}</code></p>
      <h3>{t("personalInstall.step.scan")}</h3>
      <button type="button" style={manual} disabled={busy || !!scan || !!consent} onClick={()=>void run(async()=>{
        const result=await post<{scan_id:string}>("/api/v1/scans",{asset_version_id:version.id});
        if(alive.current)setScan({id:result.scan_id,asset_version_id:version.id,content_hash:version.content_hash,rule_version:"",status:"queued",risk:"unknown",completeness:"unknown"});
      })}>{t("personalInstall.scan")}</button>
      {scan && <button type="button" style={manual} disabled={busy || !!consent} onClick={()=>void run(async()=>{
        const result=await apiGet<Scan>(`/api/v1/scans/${encodeURIComponent(scan.id)}`);
        if(alive.current){setScan(result);setAck(false);setLicenseAck(false);}
      })}>{t("personalInstall.refreshScan")}</button>}
      {scan && <div>
        <p role="status">{scan.status} · {scan.risk} · {scan.completeness}</p>
        <p>{t("personalInstall.rules")}: <code>{scan.rule_version}</code></p>
        <pre className="skill-md-view">{JSON.stringify({findings:scan.findings,uninspected:scan.uninspected},null,2)}</pre>
      </div>}
      {scan && !consent && <button type="button" disabled={busy || ["queued","running"].includes(scan.status)} onClick={()=>{setScan(null);setAck(false);setLicenseAck(false);}}>{t("personalInstall.newScan")}</button>}
    </>}
    </details>
    {version && <>
      <button type="button" style={manual} disabled={busy || !!consent} onClick={()=>void run(async()=>{
        setAccount(null);setMachine("");setSources([]);setSource("");setAck(false);setLicenseAck(false);
        await loadDevices();
      })}>{t("personalInstall.devices")}</button>
      <fieldset disabled={busy || !!consent}>
        <label>{t("skillFlow.device")}<select value={machine} onChange={e=>{
          const id=e.target.value;setMachine(id);setSources([]);setSource("");setAck(false);setLicenseAck(false);
          if(id)void run(()=>loadSources(id));
        }}><option value="">{t("skillFlow.selectDevice")}</option>
          {machines.map(m=><option key={m.id} value={m.id} disabled={!account?.user.id || m.owner_user_id!==account.user.id}>{m.name || m.id} · {m.id}{m.owner_user_id!==account?.user.id ? ` · ${t("personalInstall.notOwner")}` : ""}</option>)}
        </select></label>
        <button type="button" style={manual} disabled={!owner} onClick={()=>void run(async()=>{
          setSources([]);setSource("");setAck(false);setLicenseAck(false);
          await loadSources(machine);
        })}>{t("personalInstall.sources")}</button>
        <label>{t("personalInstall.source")}<select value={source} onChange={e=>{setSource(e.target.value);setAck(false);}}>
          <option value="">—</option>{sources.map(s=><option key={s.id} value={s.id} disabled={!s.reachable}>{s.id}{!s.reachable ? ` · ${t("personalInstall.unreachable")}` : ""}</option>)}
        </select></label>
        <p className={license==="unknown" ? "notice" : "panel-sub"}>{t("personalInstall.license")}: {license}</p>
        <p>{t("personalInstall.installPath")}: {source || "—"}/{folder || "—"}</p>
        <label className="personal-install-choice"><input type="checkbox" checked={ack && (license!=="unknown" || licenseAck)} onChange={e=>{setAck(e.target.checked);setLicenseAck(e.target.checked);}}/><span>{t("personalInstall.ack")}{license==="unknown" && <> {t("personalInstall.licenseAck")}</>}</span></label>
        <button type="button" disabled={!eligible} onClick={()=>void run(async()=>{
          if(!eligible || !scan)return;
          const result=await post<PersonalInstall>("/api/v1/skills/personal-installs",{asset_version_id:version.id,machine_id:machine,skill_source_id:source,consent:{scan_report_id:scan.id,risk:scan.risk,license_state:license,acknowledged:true,...(license==="unknown" ? {license_acknowledged:true} : {})}});
          if(result.asset_version_id!==version.id || result.machine_id!==machine || result.skill_source_id!==source
            || result.package_sha256!==version.manifest?.skill_package?.package_sha256 || result.scan_report_id!==scan.id
            || result.risk!==scan.risk || result.license_state!==license || result.planned_folder_name!==folder)throw new Error("consent binding mismatch");
          if(alive.current)setConsent(result);
        })}>{t("personalInstall.saveConsent")}</button>
      </fieldset>
    </>}
    {consent && <><button type="button" style={manual} disabled={busy} onClick={()=>{setConsent(null);setAck(false);setLicenseAck(false);setScan(null);}}>{t("personalInstall.reviewAgain")}</button><InstallExecution key={consent.id} consentId={consent.id} initial={consent} auto/></>}
    {message && <p role="alert">{message}</p>}
  </section>;
}





