import { isValidElement, type ReactElement, type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { apiGet, apiPost } from "../../api/client";
import { InstallExecution, PinnedInstallFlow } from "./PinnedInstallFlow";
const driver=vi.hoisted(()=>({cursor:0,slots:[] as unknown[]}));
vi.mock("react",async original=>({...await original<typeof import("react")>(),
  useState:<T,>(initial:T)=>{const i=driver.cursor++;if(!(i in driver.slots))driver.slots[i]=initial;return [driver.slots[i],(next:T | ((old:T)=>T))=>{driver.slots[i]=typeof next==="function" ? (next as (old:T)=>T)(driver.slots[i] as T) : next;}];},
  useRef:<T,>(initial:T)=>{const i=driver.cursor++;if(!(i in driver.slots))driver.slots[i]={current:initial};return driver.slots[i];},
  useEffect:()=>{},
}));
vi.mock("../../api/hooks",()=>({useApi:()=>({loading:false,error:false,data:null})}));
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiPost:vi.fn(),apiGet:vi.fn()}));
type Node=ReactElement<Record<string,unknown> & {children?:ReactNode}>;
function find(node:ReactNode,label:string):Node | undefined{
  if(Array.isArray(node)){for(const child of node){const result=find(child,label);if(result)return result;}return;}
  if(!isValidElement<Record<string,unknown> & {children?:ReactNode}>(node))return;
  return node.type==="button" && node.props.children===label ? node : find(node.props.children,label);
}
function render(){driver.cursor=0;return InstallExecution({consentId:"c",initial:{id:"c",state:"valid"}});}
async function click(label:string){const node=find(render(),label)!;expect(node.props.disabled).not.toBe(true);await (node.props.onClick as ()=>Promise<void>)();}
beforeEach(()=>{vi.clearAllMocks();driver.slots=[];driver.cursor=0;});
it("separates plan from explicit apply and retains the same apply idempotency key after an uncertain response",async()=>{
  const plan={consent_id:"c",operation_id:"op",expected_version:3,approval_id:"a",apply_url:"/api/v1/operations/op/apply"};
  vi.mocked(apiPost).mockResolvedValueOnce(plan);
  render();expect(apiPost).not.toHaveBeenCalled();
  await click("동의에 따른 설치 계획 생성");
  expect(apiPost).toHaveBeenCalledTimes(1);
  expect(apiPost).toHaveBeenLastCalledWith("/api/v1/skills/personal-installs/c/operation",{});
  vi.mocked(apiPost).mockRejectedValueOnce(new Error("response lost"));
  await click("이 계획으로 설치 실행");
  const first=vi.mocked(apiPost).mock.calls[1];
  expect(first[1]).toEqual({expected_version:3,approval_id:"a"});
  render();expect(apiPost).toHaveBeenCalledTimes(2);
  vi.mocked(apiPost).mockResolvedValueOnce({});
  await click("이 계획으로 설치 실행");
  expect(vi.mocked(apiPost).mock.calls[2][2]).toEqual(first[2]);
  expect(find(render(),"이 계획으로 설치 실행")).toBeUndefined();
});
it("refreshes status using GET without applying an installation",async()=>{
  vi.mocked(apiGet).mockResolvedValueOnce({id:"c",state:"used",install:{state:"awaiting_inventory",operation_id:"op"}});
  await click("새로고침");
  expect(apiGet).toHaveBeenCalledWith("/api/v1/skills/personal-installs/c");
  expect(apiPost).not.toHaveBeenCalled();
  expect(find(render(),"동의에 따른 설치 계획 생성")?.props.disabled).toBe(true);
});

it("imports the exact pinned archive instead of the repository landing page", async()=>{
  const commit="a".repeat(40);
  driver.cursor=0;
  const tree=PinnedInstallFlow({repo:"owner/repo",commit,path:"skills/example"});
  expect(apiPost).not.toHaveBeenCalled();
  vi.mocked(apiPost).mockResolvedValueOnce({job_id:"job"});
  const button=find(tree,"선택 버전 가져오기 요청")!;
  await (button.props.onClick as ()=>Promise<void>)();
  expect(apiPost).toHaveBeenCalledWith("/api/v1/asset-imports",{
    source_url:`https://github.com/owner/repo/archive/${commit}.zip`,
    ref:commit,skill_path:"skills/example",radar_repo:"owner/repo",
  },expect.objectContaining({idempotencyKey:expect.any(String)}));
});
