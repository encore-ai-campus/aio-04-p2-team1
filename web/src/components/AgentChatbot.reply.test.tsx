import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { Reply } from "./AgentChatbot";
import { useRunStream, type RunStreamState } from "../features/assistant/useRunStream";
import { apiPost } from "../api/client";
import type { SkillCardBundle } from "../features/assistant/skill-cards";
vi.mock("../features/assistant/useRunStream",()=>({useRunStream:vi.fn()}));
vi.mock("../api/client",async original=>({...await original<typeof import("../api/client")>(),apiPost:vi.fn()}));
const cards:SkillCardBundle={contract:"assistant-skill-cards-v1",run_id:"r",bundle_id:"r:skill_cards",snapshot:true,status:"attached",notices:[],truncated:false,redacted_count:0,cards:[{kind:"own_skill",key:"own",identity:{machine_id:"pc",source_id:"agents",name:"my-helper"},description:{text:"Answer card"},current_state:"present",navigation:{target:"skill_manager",machine_id:"pc",source_id:"agents",name:"my-helper"}}]};
function state(status="completed",skillCards:SkillCardBundle|null=cards):RunStreamState{return {label:"",error:"",done:{status,answer:"Verified answer",errorCode:"",skillCards,structuredContracts:[cards.contract]}};}
beforeEach(()=>{vi.clearAllMocks();vi.mocked(useRunStream).mockReturnValue(state());});
it("puts structured cards inside the actual Reply with its answer and no standalone lookup",()=>{
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).not.toContain("Verified answer");expect(html).toContain("조회한 본인 Skill 목록은 다음과 같습니다:");expect(html).toContain("my-helper");expect(html).toContain("view_machine=pc");
  expect(html).not.toContain("조회 열기");expect(apiPost).not.toHaveBeenCalled();
});
it("does not expose cards for failed answers or another run",()=>{
  vi.mocked(useRunStream).mockReturnValue(state("failed"));
  expect(renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>)).not.toContain("my-helper");
  vi.mocked(useRunStream).mockReturnValue(state());
  expect(renderToStaticMarkup(<Reply runId="other" onSettled={()=>{}}/>)).not.toContain("my-helper");
});
it("keeps ordinary answers working on an older backend without cards",()=>{
  vi.mocked(useRunStream).mockReturnValue(state("completed",null));
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).toContain("Verified answer");expect(html).not.toContain("as-inline-skill-cards");
});
