import { beforeEach, expect, it, vi } from "vitest";
import { apiGet, apiPost } from "../../api/client";
import { canPublish, canInstall, install, listUrl, prepare, uninstall, type SkillRow } from "./skill-list-flow";
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiGet:vi.fn(),apiPost:vi.fn()}));
const row:SkillRow={skill_path:"skills/demo",folder_name:"demo",commit_sha:"a".repeat(40),version_id:"v",package_sha256:"b".repeat(64),license_state:"MIT",scan:{id:"s",status:"completed",risk:"low",completeness:"complete",current:true,finding_count:0},duplicates:{basis:"exact-package-sha256",versions:0},installed:[],conflicts:[]};
beforeEach(()=>vi.resetAllMocks());
it("automatically imports and scans one selected folder and waits for actual results",async()=>{
  vi.mocked(apiGet).mockResolvedValueOnce({items:[{...row,version_id:null,scan:null}]}).mockResolvedValueOnce({state:"completed",resource_id:"v"})
    .mockResolvedValueOnce({items:[{...row,scan:null}]}).mockResolvedValueOnce({status:"completed"}).mockResolvedValueOnce({items:[row]});
  vi.mocked(apiPost).mockResolvedValueOnce({job_id:"j"}).mockResolvedValueOnce({scan_id:"s"});
  expect(await prepare("org/repo","pc",{...row,version_id:null,scan:null})).toEqual(row);
  expect(apiPost).toHaveBeenNthCalledWith(1,"/api/v1/asset-imports",expect.objectContaining({source_url:`https://github.com/org/repo/archive/${row.commit_sha}.zip`,skill_path:"skills/demo"}),expect.any(Object));
  expect(apiPost).toHaveBeenNthCalledWith(2,"/api/v1/scans",{asset_version_id:"v"},expect.any(Object));
});
it("blocks stale and high risk results before making any install request",async()=>{
  for(const change of [{current:false},{risk:"high"},{risk:"critical"},{status:"failed"}]){
    const blocked={...row,scan:{...row.scan!,...change}};
    expect(canInstall(blocked)).toBe(false);
    await expect(install("org/repo","pc",blocked,"codex",false)).rejects.toThrow("scan_blocked");
  }
  expect(apiPost).not.toHaveBeenCalled();
});
it("executes consent, plan and apply automatically, and confirms exact installation",async()=>{
  vi.mocked(apiGet).mockResolvedValueOnce({items:[row]}).mockResolvedValueOnce({install:{state:"verified_installed"}});
  vi.mocked(apiPost).mockResolvedValueOnce({id:"c",asset_version_id:"v",machine_id:"pc",skill_source_id:"codex",package_sha256:row.package_sha256,scan_report_id:"s"})
    .mockResolvedValueOnce({consent_id:"c",operation_id:"o",apply_url:"/api/v1/operations/o/apply",expected_version:3,approval_id:"a"}).mockResolvedValueOnce({});
  expect(await install("org/repo","pc",row,"codex",false)).toBe("c");
  expect(apiGet).toHaveBeenCalledWith(listUrl("org/repo","pc"));
  expect(apiPost).toHaveBeenLastCalledWith("/api/v1/operations/o/apply",{expected_version:3,approval_id:"a"},expect.any(Object));
});
it("does not apply a plan with an unexpected URL",async()=>{
  vi.mocked(apiGet).mockResolvedValueOnce({items:[row]});
  vi.mocked(apiPost).mockResolvedValueOnce({id:"c",asset_version_id:"v",machine_id:"pc",skill_source_id:"codex",package_sha256:row.package_sha256,scan_report_id:"s"})
    .mockResolvedValueOnce({consent_id:"c",operation_id:"o",apply_url:"https://elsewhere.test",expected_version:3,approval_id:"a"});
  await expect(install("org/repo","pc",row,"codex",false)).rejects.toThrow("invalid_plan");
  expect(apiPost).toHaveBeenCalledTimes(2);
});
it("deletes the exact installed folder and source instead of the repository basename",async()=>{
  vi.mocked(apiPost).mockResolvedValueOnce({op:{id:"delete-op"}});
  vi.mocked(apiGet).mockResolvedValueOnce({op:{status:"done",completed:true}});
  await uninstall("pc",{source_id:"agents",name:"actual-folder",enabled:false});
  expect(apiPost).toHaveBeenCalledWith("/api/v1/skills/ops",{machine_id:"pc",op:"uninstall",payload:{source_id:"agents",name:"actual-folder"}},expect.any(Object));
});

it("publishes complete current medium scans while withholding partial/stale/blocked risk",()=>{
 expect(canPublish({...row,scan:{...row.scan!,risk:"medium"}})).toBe(true);
 for(const change of [{risk:"unknown"},{risk:"high"},{risk:"critical"},{risk:"medium",completeness:"partial"},{risk:"medium",current:false}])expect(canPublish({...row,scan:{...row.scan!,...change}})).toBe(false);
});
