import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import { apiPost } from "../../api/client";
import { RadarSkillList, MediumRiskNotice } from "./RadarSkillList";
import type { SkillList, SkillRow } from "./skill-list-flow";
vi.mock("../../api/hooks",()=>({useApi:vi.fn()}));
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
const row:SkillRow={skill_path:"skills/demo",folder_name:"demo",commit_sha:"a".repeat(40),version_id:"v",package_sha256:"b".repeat(64),license_state:"MIT",scan:{id:"s",status:"completed",risk:"low",completeness:"complete",current:true,finding_count:0},duplicates:{basis:"exact-package-sha256",versions:2},installed:[],conflicts:[]};
let rows:SkillRow[];let own:boolean;
beforeEach(()=>{vi.clearAllMocks();rows=[row];own=true;
  vi.mocked(useApi).mockImplementation(path=>({loading:false,error:false,data:path==="/api/v1/me"?{user:{id:"u"},current_org_id:"org",organizations:[{id:"org",role:"operator"}]}:path?.includes("/machines/")?{owner_user_id:own?"u":"other"}:{repo:"org/repo",discovery:{status:"completed"},items:rows,inventory_available:true,sources:[{id:"codex",path:"test/skills",reachable:true}]} satisfies SkillList}));
});
it("starts folded and does not mount rows or install actions",()=>{
 rows=Array.from({length:25},(_,i)=>({...row,skill_path:`skills/demo-${i}`,folder_name:`demo-${i}`}));
 const html=renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>);
 expect(html).toContain("보안·중복 검사 통과");expect(html).toContain("25");
 expect(html).toContain('aria-haspopup="dialog"');expect(html).toContain('aria-expanded="false"');expect(html).toContain("목록 보기");
 expect(html).not.toContain('class="radar-skill-row"');
 expect(html).not.toContain("demo-0");expect(html).not.toContain("다음 페이지");
 expect(apiPost).not.toHaveBeenCalled();
});
it("also starts folded for installed Skills",()=>{
 rows=[{...row,installed:[{source_id:"agents",name:"actual-folder",enabled:false}]}];
 const html=renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>);
 expect(html).toContain('aria-haspopup="dialog"');expect(html).toContain('aria-expanded="false"');
 expect(html).not.toContain("actual-folder");expect(html).not.toContain("삭제 · agents");
});
it("does not present uninspected or unavailable inventory as safe or uninstalled",()=>{
 rows=[{...row,version_id:null,package_sha256:null,scan:null,duplicates:null}];
 const html=renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>);
 expect(html).toBe("");
 expect(html).not.toContain("발견 0건");expect(html).not.toContain("같은 패키지 0개");
});
it("disables installation for high risk and non-owner devices",()=>{
 rows=[{...row,scan:{...row.scan!,risk:"high",finding_count:4}}];
 expect(renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>)).toBe("");
 rows=[row];own=false;
 expect(renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>)).not.toMatch(/<button[^>]*>설치<\/button>/);
});

it.each(["critical","unknown"])("withholds %s risk instead of showing a disabled candidate",risk=>{
 rows=[{...row,scan:{...row.scan!,risk}}];
 expect(renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>)).toBe("");
});
it("withholds partial or stale inspections",()=>{
 for(const scan of [{...row.scan!,completeness:"partial"},{...row.scan!,current:false}]){
  rows=[{...row,scan}];expect(renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>)).toBe("");
 }
});

it("keeps medium-risk Skills listed and labels caution in both list and confirmation",()=>{
 const medium={...row,scan:{...row.scan!,risk:"medium",finding_count:2}};
 rows=[medium];expect(renderToStaticMarkup(<RadarSkillList repo="org/repo" machineId="pc"/>)).toContain("목록 보기");
 expect(renderToStaticMarkup(<MediumRiskNotice row={medium}/>)).toContain("주의");
 expect(renderToStaticMarkup(<MediumRiskNotice row={medium} confirmation/>)).toContain("중간 위험도");
 expect(renderToStaticMarkup(<MediumRiskNotice row={row}/>)).toBe("");
});
