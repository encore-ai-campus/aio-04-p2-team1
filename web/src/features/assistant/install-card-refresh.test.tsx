import { isValidElement, type ReactElement, type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { apiGet, apiPost, ApiError } from "../../api/client";
import { CurrentInstallCard, InlineSkillCard } from "./AnswerSkillCards";
import type { AnswerSkillCard } from "./skill-cards";
const driver=vi.hoisted(()=>({slot:0,slots:[] as unknown[]}));
vi.mock("react",async original=>({...await original<typeof import("react")>(),
  useState:<T,>(value:T)=>{const i=driver.slot++;if(!(i in driver.slots))driver.slots[i]=value;return [driver.slots[i],(next:T)=>{driver.slots[i]=next;}];},
  useRef:<T,>(value:T)=>{const i=driver.slot++;if(!(i in driver.slots))driver.slots[i]={current:value};return driver.slots[i];},useEffect:()=>{},
}));
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiGet:vi.fn(),apiPost:vi.fn()}));
type Node=ReactElement<Record<string,unknown>&{children?:ReactNode}>;
function find(value:ReactNode,type:unknown):Node|undefined{
  if(Array.isArray(value)){for(const child of value){const result=find(child,type);if(result)return result;}return;}
  if(!isValidElement<Record<string,unknown>&{children?:ReactNode}>(value))return;
  return value.type===type ? value : find(value.props.children,type);
}
const card:AnswerSkillCard={kind:"install_status",key:"install_status:c",consent_id:"c",display:"awaiting_inventory",install_state:"awaiting_inventory",refresh:{method:"GET",path:"/api/v1/runtime/skill-cards/install-status/c"}};
function render(){driver.slot=0;return CurrentInstallCard({card,snapshot:true});}
async function refresh(){await (find(render(),"button")!.props.onClick as ()=>Promise<void>)();}
beforeEach(()=>{driver.slots=[];driver.slot=0;vi.clearAllMocks();});
it("refreshes only by explicit GET and replaces snapshot with current server state",async()=>{
  render();expect(apiGet).not.toHaveBeenCalled();
  const updated={...card,display:"verified_installed",install_state:"verified_installed",machine_name:"Test PC"};
  vi.mocked(apiGet).mockResolvedValueOnce({contract:"assistant-skill-cards-v1",snapshot:false,card:updated});
  await refresh();
  expect(apiGet).toHaveBeenCalledWith("/api/v1/runtime/skill-cards/install-status/c",undefined,expect.any(AbortSignal));
  expect(find(render(),InlineSkillCard)?.props.snapshot).toBe(false);
  expect(find(render(),InlineSkillCard)?.props.card).toEqual(updated);
  expect(find(render(),"footer")?.props.className).toBe("as-inline-skill-footer");
  expect(apiPost).not.toHaveBeenCalled();
});
it.each([401,403,404])("hides old sensitive content after access loss (%s) or wrong-subject refresh",async(status)=>{
  vi.mocked(apiGet).mockRejectedValueOnce(new ApiError(status,"not found"));await refresh();
  expect(find(render(),InlineSkillCard)).toBeUndefined();
  expect(find(render(),"article")).toBeDefined();
  expect(find(render(),"button")?.props["aria-label"]).toContain("(c)");
  vi.mocked(apiGet).mockResolvedValueOnce({contract:"assistant-skill-cards-v1",snapshot:false,card:{...card,consent_id:"someone-else"}});await refresh();
  expect(find(render(),InlineSkillCard)).toBeUndefined();expect(apiPost).not.toHaveBeenCalled();
});
