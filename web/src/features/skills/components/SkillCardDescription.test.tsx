import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it } from "vitest";
import { ensureLang, setLang } from "../../../i18n";
import { SkillCardDescription } from "./SkillCardDescription";
import type { SkillItem } from "../api";
const item:SkillItem={name:"demo",source_id:"agents",description:"Original English text"};
it("shows server-provided generated and exact-match descriptions directly on cards",()=>{
  for(const basis of ["generated","asset_match"] as const){
    const html=renderToStaticMarkup(<SkillCardDescription item={{...item,korean:{basis,state:"partial",description_ko:"저장된 한국어 설명",review_status:"needs_review"}}}/>);
    expect(html).toContain("저장된 한국어 설명");
    expect(html).not.toContain("Original English text");
    expect(html).toContain("검토");
  }
});
it("does not label original Korean as generated translation",()=>{
  const html=renderToStaticMarkup(<SkillCardDescription item={{...item,korean:{basis:"original_korean",state:"original_korean",description_ko:"원래 한국어 설명",review_status:"not_applicable"}}}/>);
  expect(html).toContain("원래 한국어 설명");
  expect(html).not.toContain("Original English text");
  expect(html).not.toContain("검토");
});
it("shows the original fallback and the reason without inventing translation",()=>{
  for(const [reason,label] of [["generation_in_progress","준비 중"],["generation_failed","생성 실패"],["source_changed_since_generation","패키지가 바뀌어"],["package_hash_unavailable","패키지 식별 불가"]]){
    const html=renderToStaticMarkup(<SkillCardDescription item={{...item,korean:{basis:"none",state:"missing",description_ko:null,reason}}}/>);
    expect(html).not.toContain("원문:");
    expect(html).toContain("Original English text");
    expect(html).toContain(label);
  }
});
it("en shows the original description without the translations key",()=>{
  const html=renderToStaticMarkup(<SkillCardDescription item={{...item,korean:{basis:"generated",state:"partial",description_ko:"저장된 한국어 설명"}}} lang="en"/>);
  expect(html).toContain("Original English text");
  expect(html).not.toContain("저장된 한국어 설명");
  expect(html).not.toContain("원문");
});
it("en prefers the server-provided English translation when present",()=>{
  const html=renderToStaticMarkup(<SkillCardDescription item={{...item,translations:{en:{state:"ready",basis:"generated",text:"Cleaned English text"}}}} lang="en"/>);
  expect(html).toContain("Cleaned English text");
  expect(html).not.toContain("Original English text");
});
it("zh shows the server-provided Chinese translation when present",()=>{
  const html=renderToStaticMarkup(<SkillCardDescription item={{...item,translations:{zh:{state:"ready",basis:"generated",text:"中文说明"}}}} lang="zh"/>);
  expect(html).toContain("中文说明");
  expect(html).not.toContain("Original English text");
});
it("zh falls back to the original with an unavailable note when translation is missing",()=>{
  for(const it of [{...item},{...item,translations:{zh:{state:"pending",basis:"generated",text:null}}}]){
    const html=renderToStaticMarkup(<SkillCardDescription item={it} lang="zh"/>);
    expect(html).not.toContain("원문:");
    expect(html).toContain("Original English text");
    expect(html).toContain("중국어 설명 미제공");
  }
});
it("never crashes on empty or missing translation and description fields",()=>{
  for(const lang of ["ko","en","zh"] as const){
    const html=renderToStaticMarkup(<SkillCardDescription item={{name:"demo",source_id:"agents",translations:{en:{state:"ready",text:"  "},zh:{state:"ready",text:""}}}} lang={lang}/>);
    expect(html).not.toContain("undefined");
  }
});

afterEach(()=>setLang("ko"));
it("follows the global locale when no lang prop is given",async()=>{
  const korean={basis:"generated" as const,state:"partial",description_ko:"저장된 한국어 설명"};
  expect(renderToStaticMarkup(<SkillCardDescription item={{...item,korean}}/>)).toContain("저장된 한국어 설명");
  await ensureLang("en");
  setLang("en");
  const html=renderToStaticMarkup(<SkillCardDescription item={{...item,korean}}/>);
  expect(html).toContain("Original English text");
  expect(html).not.toContain("저장된 한국어 설명");
});
