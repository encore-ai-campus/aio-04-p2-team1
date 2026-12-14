import { apiGet, apiPost, newIdempotencyKey } from "../../api/client";

export interface SkillRow {
  skill_path: string; folder_name: string; commit_sha: string; version_id: string | null;
  package_sha256: string | null; license_state?: string;
  description_ko?: string | null;
  scan: {id: string; status: string; risk: string; completeness: string; current: boolean; finding_count: number} | null;
  duplicates: {basis: string; versions: number} | null;
  installed: {source_id: string; name: string; enabled: boolean}[]; conflicts: string[];
}
export interface SkillList {
  empty_reason?: "no_published_items" | null;
  repo: string; discovery: {status: string; failure_reason?: string; truncated?: boolean};
  items: SkillRow[]; inventory_available: boolean;
  sources: {id: string; path: string; reachable: boolean}[];
}
export const listUrl = (repo: string, machine: string) => `/api/v1/radar/skill-list?${new URLSearchParams({repo,machine_id:machine})}`;
export const write = <T,>(url: string, body: unknown) => apiPost<T>(url, body, {idempotencyKey:newIdempotencyKey()});
export async function poll<T>(read:()=>Promise<T>, done:(value:T)=>boolean, signal?:AbortSignal, timeout=180000):Promise<T> {
  const deadline=Date.now()+timeout;
  while(true){
    if(signal?.aborted)throw new Error("cancelled");
    const result=await read();
    if(done(result))return result;
    if(Date.now()>=deadline)throw new Error("status_timeout");
    await new Promise(resolve=>setTimeout(resolve,1500));
  }
}
export function canInstall(row:SkillRow) {
  return !!row.version_id && !!row.package_sha256 && row.scan?.current===true
    && row.scan.status==="completed" && ["low","medium"].includes(row.scan.risk)
    && ["complete","partial"].includes(row.scan.completeness);
}
export function canPublish(row:SkillRow) {
  return canInstall(row) && row.scan?.completeness==="complete"
    && row.duplicates!==null;
}
export async function prepare(repo:string,machine:string,row:SkillRow,forceScan=false,signal?:AbortSignal):Promise<SkillRow> {
  if(!/^[a-f0-9]{40}$/i.test(row.commit_sha))throw new Error("invalid_commit");
  const getRow=async()=>{
    const list=await apiGet<SkillList>(listUrl(repo,machine));
    const found=list.items.find(item=>item.skill_path===row.skill_path && item.commit_sha===row.commit_sha);
    if(!found)throw new Error("source_changed");
    return found;
  };
  let current=await getRow();
  if(!current.version_id){
    const job=await write<{job_id:string}>("/api/v1/asset-imports",{
      source_url:`https://github.com/${repo}/archive/${row.commit_sha}.zip`,ref:row.commit_sha,
      skill_path:row.skill_path,radar_repo:repo,
    });
    const result=await poll(()=>apiGet<{state:string;resource_id:string;error_code?:string}>(`/api/v1/jobs/${encodeURIComponent(job.job_id)}`),
      value=>["completed","failed","cancelled"].includes(value.state),signal);
    if(result.state!=="completed")throw new Error(result.error_code || "import_failed");
    current=await getRow();
    if(current.version_id!==result.resource_id)throw new Error("source_changed");
  }
  if(signal?.aborted)throw new Error("cancelled");
  if(forceScan || !current.scan?.current){
    const scan=await write<{scan_id:string}>("/api/v1/scans",{asset_version_id:current.version_id});
    await poll(()=>apiGet<{status:string}>(`/api/v1/scans/${encodeURIComponent(scan.scan_id)}`),
      value=>["completed","failed","timed_out"].includes(value.status),signal);
    current=await getRow();
    if(current.scan?.id!==scan.scan_id)throw new Error("source_changed");
  }
  return current;
}
export async function install(repo:string,machine:string,row:SkillRow,source:string,licenseAcknowledged:boolean) {
  if(!canInstall(row) || !row.scan)throw new Error("scan_blocked");
  const current=(await apiGet<SkillList>(listUrl(repo,machine))).items.find(r=>r.skill_path===row.skill_path && r.commit_sha===row.commit_sha);
  if(!current || current.version_id!==row.version_id || current.package_sha256!==row.package_sha256
    || current.scan?.id!==row.scan.id || !canInstall(current))throw new Error("source_changed");
  const consent=await write<{id:string;asset_version_id:string;machine_id:string;skill_source_id:string;package_sha256:string;scan_report_id:string}>("/api/v1/skills/personal-installs",{
    asset_version_id:row.version_id,machine_id:machine,skill_source_id:source,
    consent:{scan_report_id:row.scan.id,risk:row.scan.risk,license_state:row.license_state,
      acknowledged:true,...(row.license_state==="unknown"?{license_acknowledged:licenseAcknowledged}:{})},
  });
  if(consent.asset_version_id!==row.version_id || consent.machine_id!==machine || consent.skill_source_id!==source
    || consent.package_sha256!==row.package_sha256 || consent.scan_report_id!==row.scan.id)throw new Error("consent_mismatch");
  const plan=await write<{consent_id:string;operation_id:string;apply_url:string;expected_version:number;approval_id:string}>(`/api/v1/skills/personal-installs/${encodeURIComponent(consent.id)}/operation`,{});
  if(plan.consent_id!==consent.id || !Number.isInteger(plan.expected_version) || !plan.approval_id
    || plan.apply_url!==`/api/v1/operations/${encodeURIComponent(plan.operation_id)}/apply`)throw new Error("invalid_plan");
  await write(plan.apply_url,{expected_version:plan.expected_version,approval_id:plan.approval_id});
  const state=await poll(()=>apiGet<{install:{state:string}}>(`/api/v1/skills/personal-installs/${encodeURIComponent(consent.id)}`),
    value=>["verified_installed","failed","blocked","cancelled","inventory_mismatch","partial","partially_failed","rolled_back"].includes(value.install.state));
  if(state.install.state!=="verified_installed")throw new Error(state.install.state);
  return consent.id;
}
export async function uninstall(machine:string,entry:SkillRow["installed"][number]) {
  const created=await write<{op:{id:string}}>("/api/v1/skills/ops",{machine_id:machine,op:"uninstall",payload:{source_id:entry.source_id,name:entry.name}});
  const result=await poll(()=>apiGet<{op:{status:string;completed?:boolean;error?:string}}>(`/api/v1/skills/op/${encodeURIComponent(created.op.id)}`),
    value=>value.op.status==="failed" || value.op.completed===true);
  if(result.op.status!=="done")throw new Error(result.op.error || "delete_failed");
}
