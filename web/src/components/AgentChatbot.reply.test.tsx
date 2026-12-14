import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { Reply } from "./AgentChatbot";
import { useRunStream, type RunStreamState } from "../features/assistant/useRunStream";
import { apiPost } from "../api/client";
import type { SkillCardBundle } from "../features/assistant/skill-cards";
vi.mock("../features/assistant/useRunStream",()=>({useRunStream:vi.fn()}));
vi.mock("../api/client",async original=>({...await original<typeof import("../api/client")>(),apiPost:vi.fn()}));
const cards:SkillCardBundle={contract:"assistant-skill-cards-v1",run_id:"r",bundle_id:"r:skill_cards",snapshot:true,status:"attached",notices:[],truncated:false,redacted_count:0,cards:[{kind:"own_skill",key:"own",identity:{machine_id:"pc",source_id:"agents",name:"my-helper"},description:{text:"Answer card"},current_state:"present",navigation:{target:"skill_manager",machine_id:"pc",source_id:"agents",name:"my-helper"}}]};
function state(status="completed",skillCards:SkillCardBundle|null=cards):RunStreamState{return {label:"",error:"",done:{status,answer:"- Verified answer\n- second item\n- third item",errorCode:"",skillCards,structuredContracts:[cards.contract]}};}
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

it("shows a short count and its evidence alongside cards",()=>{
  const result=state(); result.done!.answer="현재 설치된 스킬은 1개입니다.\n\n근거\n- 조회: skill_list";
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).toContain("현재 설치된 스킬은 1개입니다."); expect(html).toContain("my-helper");
  expect(html).not.toContain("조회한 본인 Skill 목록은 다음과 같습니다:"); expect(html).toContain("skill_list");
});
it("hides a long list while retaining its cards",()=>{
  const result=state(); result.done!.answer="- alpha list item\n- beta list item\n- gamma list item";
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).toContain("조회한 본인 Skill 목록은 다음과 같습니다:"); expect(html).toContain("my-helper");
  expect(html).not.toContain("alpha list item"); expect(html).not.toContain("beta list item"); expect(html).not.toContain("gamma list item");
});
it("preserves server notices even in a long card answer",()=>{
  const notice="검토할 Skill 후보 목록입니다. 설치 가능 여부가 확인된 목록은 아닙니다.";
  const radar:SkillCardBundle={...cards,cards:[{kind:"radar_repo",key:"repo",repo:"org/demo"}]};
  const result=state("completed",radar); result.done!.answer=`${notice}\n- alpha\n- beta\n- gamma`;
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).toContain(notice); expect(html).toContain("org/demo"); expect(html).not.toContain("alpha");
});
it("shows the original answer without cards for another run",()=>{
  const result=state(); result.done!.answer="현재 설치된 스킬은 1개입니다.";
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="other" onSettled={()=>{}}/>);
  expect(html).toContain("현재 설치된 스킬은 1개입니다."); expect(html).not.toContain("my-helper");
});

it("keeps the partial-result server notice beside mixed cards",()=>{
  const notice="확인된 검색과 비교 결과만 표시합니다. 다른 요청은 별도로 확인해 주세요.";
  const result=state(); result.done!.answer=`${notice}\n- one\n- two\n- three`;
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).toContain(notice); expect(html).toContain("my-helper"); expect(html).not.toContain("three");
});

it("retains fixed server notices in long card answers in both UI languages",async()=>{
  const {ensureLang,setLang}=await import("../i18n");
  const notices=["검색은 키워드 일치이며 의미 검색은 아닙니다.","함께 조회한 다른 결과도 아래 카드에 있습니다.","함께 물으신 다른 내용은 따로 다시 질문해 주세요."];
  const result=state(); result.done!.answer=["- alpha",...notices].join("\n");
  vi.mocked(useRunStream).mockReturnValue(result);
  try{
    for(const lang of ["ko","en"] as const){
      await ensureLang(lang);setLang(lang);
      const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
      for(const notice of notices) expect(html).toContain(notice);
      expect(html).not.toContain("alpha");
    }
  }finally{setLang("ko");}
});

it("shows all structured server lines including future and dynamic notices",async()=>{
  const {ensureLang,setLang}=await import("../i18n");
  const notices=["조회한 최근 요청 2건 중 설치 완료가 확인된 요청은 1건입니다.",
    "동의·검사·라이선스 정보는 아래 카드를 확인하세요. 상태는 이후 달라질 수 있어 카드의 '현재 설치 상태 다시 조회'로 확인할 수 있습니다.",
    "지금은 레이더를 조회할 수 없습니다. 잠시 후 다시 시도해 주세요.","새로 추가된 서버 안내 문장입니다."];
  const result=state("completed",{...cards,answer_notices:notices});
  result.done!.answer=[...notices,"- 숨겨진 목록"].join("\n");
  vi.mocked(useRunStream).mockReturnValue(result);
  try{for(const lang of ["ko","en"] as const){await ensureLang(lang);setLang(lang);
    const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
    for(const notice of notices)expect(html).toContain(notice.replaceAll("'", "&#x27;"));
    expect(html).not.toContain("숨겨진 목록");
  }}finally{setLang("ko");}
});

it("ignores structured lines absent from the current answer",()=>{
  const result=state("completed",{...cards,answer_notices:["서버가 보내지 않은 문장"]});
  result.done!.answer="- 첫 목록\n- 둘째 목록\n- 셋째 목록";
  vi.mocked(useRunStream).mockReturnValue(result);
  const html=renderToStaticMarkup(<Reply runId="r" onSettled={()=>{}}/>);
  expect(html).not.toContain("서버가 보내지 않은 문장");
});
