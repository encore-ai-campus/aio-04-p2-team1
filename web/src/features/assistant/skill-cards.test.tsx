import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { apiPost } from "../../api/client";
import { decodeFrame } from "./model";
import { AnswerSkillCards, InlineSkillCard } from "./AnswerSkillCards";
import { cardCodeLabel, operationCodeLabel } from "./card-labels";
import { ensureLang, setLang } from "../../i18n";
import { cardInstallDisplay, decodeSkillCards, installRefreshPath, type AnswerSkillCard, type SkillCardBundle } from "./skill-cards";
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
const own:AnswerSkillCard={kind:"own_skill",key:"own",identity:{machine_id:"pc",source_id:"agents",name:"<script>bad</script>"},description:{text:"<img src=x onerror=bad()>"},current_state:"changed",navigation:{target:"skill_manager",machine_id:"pc",source_id:"agents",name:"test"}};
const bundle=(cards:AnswerSkillCard[]=[]):SkillCardBundle=>({contract:"assistant-skill-cards-v1",run_id:"r1",bundle_id:"r1:skill_cards",status:"attached",snapshot:true,cards,notices:[],redacted_count:0,truncated:false});
it("keeps only the name and short Korean description above collapsed details",()=>{
  const html=renderToStaticMarkup(<InlineSkillCard card={{...own,description_ko:{text:"짧은 한국어 설명"},machine_name:"Secret PC"}} snapshot/>);
  const collapsed=html.split("<details")[0];
  expect(collapsed).toContain("짧은 한국어 설명");expect(collapsed).not.toContain("Secret PC");
  expect(html).toContain("Secret PC");expect(html).toContain("상세 펼치기");expect(html).not.toContain("<details open");
});
it("does not invent a Korean description when only an English original exists",()=>{
  const html=renderToStaticMarkup(<InlineSkillCard card={{...own,description:{text:"English original only"}}} snapshot/>);
  expect(html.split("<details")[0]).toContain("한국어 설명이 제공되지 않았습니다.");
  expect(html.split("<details")[0]).not.toContain("English original only");expect(html).toContain("English original only");
});
it("uses current machine names with backward-compatible ID fallback in all new card kinds",()=>{
  for(const kind of ["candidate_comparison","install_target","install_status"] as const){
    const card:AnswerSkillCard={kind,key:kind,machine_id:"device-id",local_target:{machine_id:"device-id"},machine_name:"<Desk>"};
    expect(renderToStaticMarkup(<InlineSkillCard card={card} snapshot/>)).toContain("&lt;Desk&gt;");
    for(const machine_name of [null,undefined])expect(renderToStaticMarkup(<InlineSkillCard card={{...card,machine_name}} snapshot/>)).toContain("device-id");
  }
});
it("localizes known codes in both languages and preserves future values",async()=>{
  try{
    expect(cardCodeLabel("scan_pending")).toBe("검사 대기");
    expect(operationCodeLabel("completed")).toBe("완료");
    expect(cardCodeLabel("future_code")).toBe("future_code");
    await ensureLang("en");setLang("en");
    expect(cardCodeLabel("operator_required")).toBe("Operator permission required");
    expect(cardCodeLabel("keyword_bm25f")).toBe("Keyword relevance");
    expect(operationCodeLabel("future_status")).toBe("future_status");
  }finally{setLang("ko");}
});
it("labels operator-blocked pinned links as review only",()=>{
  const card:AnswerSkillCard={kind:"install_target",key:"target",repo:"org/demo",commit_sha:"a".repeat(40),skill_path:"lint",status:"blocked",blockers:[{code:"operator_required"}],navigation:{target:"radar_install",repo:"org/demo",commit:"a".repeat(40),path:"lint"}};
  const html=renderToStaticMarkup(<InlineSkillCard card={card} snapshot/>);
  expect(html).toContain("운영자 권한 필요");expect(html).toContain("레이더에서 저장소 검토");expect(html).not.toContain("inlineSkill.code.");
});
it("keeps legacy done frames compatible and accepts the confirmed structured contract",()=>{
  expect(decodeFrame({id:"1",event:"done",data:JSON.stringify({status:"completed",answer:"old",error_code:""})})).toEqual({kind:"done",status:"completed",answer:"old",errorCode:"",cursor:"1"});
  const ev=decodeFrame({id:"2",event:"done",data:JSON.stringify({status:"completed",skill_cards:bundle([own]),structured_contracts:["assistant-skill-cards-v1"]})});
  expect(ev?.kind==="done" && ev.skillCards?.cards).toHaveLength(1);
  expect(decodeSkillCards({...bundle(),contract:"future"})).toBeNull();
  expect(decodeSkillCards({...bundle(),bundle_id:"other"})).toBeNull();
});
it("deduplicates keys, drops unknown kinds, and hides withheld or other-run data",()=>{
  expect(decodeSkillCards(bundle([own,own,{kind:"unknown",key:"x"} as unknown as AnswerSkillCard]))?.cards).toHaveLength(1);
  expect(renderToStaticMarkup(<AnswerSkillCards runId="r2" bundle={bundle([own])}/>)).toBe("");
  expect(renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={{...bundle([own]),status:"withheld"}}/>)).toBe("");
  expect(renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={null}/>)).toBe("");
});
it("shows empty notices and redaction without inventing content",()=>{
  const html=renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={{...bundle(),status:"empty",redacted_count:2,truncated:true,notices:[{tool:"radar_search",status:"collector_required",reason:"collector_offline"}]}}/>);
  expect(html).toContain("답변 당시");expect(html).toContain("표시할 결과가 없습니다");expect(html).toContain("일부 결과가 숨겨");expect(html).toContain("수집기가 오프라인입니다");expect(html).not.toContain("collector_offline");
});
it("escapes external text and blocks changed/mismatched local navigation",()=>{
  const html=renderToStaticMarkup(<InlineSkillCard card={own} snapshot/>);
  expect(html).toContain("&lt;script&gt;");expect(html).not.toContain("<script>");expect(html).not.toContain("<img");expect(html).not.toContain("href=");
  expect(renderToStaticMarkup(<InlineSkillCard card={{...own,current_state:"present"}} snapshot/>)).not.toContain("href=");
});
it("distinguishes browse-only repositories from valid pinned install-screen navigation",()=>{
  const repo:AnswerSkillCard={kind:"radar_repo",key:"repo",repo:"org/demo",navigation:{target:"radar",repo:"org/demo"}};
  const html=renderToStaticMarkup(<InlineSkillCard card={repo} snapshot/>);
  expect(html).toContain("#radar?repo=org%2Fdemo");expect(html).not.toContain("commit=");expect(html).not.toContain("<button");
  const compared:AnswerSkillCard={kind:"candidate_comparison",key:"cmp",repo:"org/demo",commit_sha:"a".repeat(40),skill_path:"skills/demo",classification:"possible_similar",navigation:{target:"radar_install",repo:"org/demo",commit:"main",path:"skills/demo"}};
  expect(renderToStaticMarkup(<InlineSkillCard card={compared} snapshot/>)).not.toContain("href=");
  expect(renderToStaticMarkup(<InlineSkillCard card={{...compared,navigation:{target:"radar_install",repo:"org/demo",commit:"a".repeat(40),path:"skills/demo"}}} snapshot/>)).toContain("commit=");
});
it("requires exact own GET refresh and inventory confirmation for completion",()=>{
  const card:AnswerSkillCard={kind:"install_status",key:"s",consent_id:"c",display:"verified_installed",install_state:"completed",refresh:{method:"GET",path:"/api/v1/runtime/skill-cards/install-status/c"}};
  expect(cardInstallDisplay(card)).toBe("unknown");
  expect(cardInstallDisplay({...card,install_state:"verified_installed"})).toBe("verified_installed");
  expect(installRefreshPath(card)).toBe("/api/v1/runtime/skill-cards/install-status/c");
  expect(installRefreshPath({...card,refresh:{method:"POST",path:"/api/v1/skills/personal-installs/c"}})).toBeNull();
  expect(installRefreshPath({...card,refresh:{method:"GET",path:"https://evil.example"}})).toBeNull();
  renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={bundle([card])}/>);
  expect(apiPost).not.toHaveBeenCalled();
});

it("shows a device selection notice instead of a missing device error",()=>{
  const data={...bundle([own]),notices:[{tool:"skill_compare_own",status:"machine_required"}]};
  const html=renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={data}/>);
  expect(html).toContain("비교할 기기를 선택해 주세요"); expect(html).not.toContain("기기를 찾을 수 없음");
});

it("translates missing-own-machine reason in Korean and English",async()=>{
  const data={...bundle([own]),notices:[{tool:"skill_detail_own",status:"not_found",reason:"not_found_in_own_machines"}]};
  try{
    const ko=renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={data}/>);
    expect(ko).toContain("본인 기기에서 대상을 찾지 못했습니다"); expect(ko).not.toContain("not_found_in_own_machines");
    await ensureLang("en");setLang("en");
    const en=renderToStaticMarkup(<AnswerSkillCards runId="r1" bundle={data}/>);
    expect(en).toContain("Not found on your devices"); expect(en).not.toContain("not_found_in_own_machines");
  }finally{setLang("ko");}
});

it("decodes structured server lines only for non-withheld bundles",()=>{
  const input={...bundle([own]),answer_notices:["서버 안내",123]};
  expect(decodeSkillCards(input)?.answer_notices).toEqual(["서버 안내"]);
  expect(decodeSkillCards({...input,status:"withheld"})?.answer_notices).toEqual([]);
});
