import { isValidElement, type ReactElement, type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { RadarPersonalInstall, InstallPicker } from "./RadarPersonalInstall";
import { apiPost } from "../../api/client";
const state=vi.hoisted(()=>({open:false,account:{loading:false,error:false,data:{current_org_id:"org",organizations:[{id:"org",role:"viewer"}]}}}));
vi.mock("react",async original=>({...await original<typeof import("react")>(),useState:()=>[state.open,(value:boolean)=>{state.open=value;}]}));
vi.mock("../../api/hooks",()=>({useApi:()=>state.account}));
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
type Node=ReactElement<{children?:ReactNode;onClick?:()=>void;selection?:unknown}>;
function find(value:ReactNode,type:unknown):Node|undefined{
  if(Array.isArray(value)){for(const child of value){const result=find(child,type);if(result)return result;}return;}
  if(!isValidElement<Node["props"]>(value))return;
  return value.type===type ? value : find(value.props.children,type);
}
beforeEach(()=>{state.open=false;state.account={loading:false,error:false,data:{current_org_id:"org",organizations:[{id:"org",role:"viewer"}]}};vi.clearAllMocks();});
it("distinguishes viewer permission from permission lookup failure",()=>{
  expect(renderToStaticMarkup(RadarPersonalInstall({repo:"org/repo"}))).toContain("운영자 권한 필요");
  state.account.error=true;
  const html=renderToStaticMarkup(RadarPersonalInstall({repo:"org/repo"}));
  expect(html).toContain("권한을 확인하지 못했습니다");expect(html).not.toContain("운영자 권한 필요");
});
it("opens only explicitly and preserves pinned operator selection without writes",()=>{
  state.account.data.organizations[0].role="operator";
  const selection={repo:"org/repo",commit:"a".repeat(40),path:"skills/lint"};
  const render=()=>RadarPersonalInstall({repo:selection.repo,selection});
  expect(find(render(),InstallPicker)).toBeUndefined();
  find(render(),"button")!.props.onClick!();
  expect(find(render(),InstallPicker)?.props.selection).toEqual(selection);
  expect(apiPost).not.toHaveBeenCalled();
});
