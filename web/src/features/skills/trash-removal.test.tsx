import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { t } from "../../i18n";
import { apiPost } from "../../api/client";
import SkillManager from "./SkillManager";
import { SkillDetail } from "./components/SkillDetail";
import { SkillHistory } from "./components/SkillHistory";
import type { SkillOpRecord } from "./api";
const fixture=vi.hoisted(()=>({history:[] as unknown[]}));
vi.mock("../../api/hooks",()=>({useApi:(path:string | null)=>({loading:false,error:false,data:path?.includes("/history") ? {items:fixture.history} : {items:[],sources:[]}})}));
vi.mock("../../api/client",async original=>({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
beforeEach(()=>{vi.clearAllMocks();fixture.history=[];});
it("removes the trash entry from Manager and creates no operation on render",()=>{
  const html=renderToStaticMarkup(<SkillManager/>);
  expect(html).not.toContain('aria-label="휴지통"');
  expect(html).not.toContain("skill-trash");
  expect(html).not.toContain("30일");
  expect(apiPost).not.toHaveBeenCalled();
});
it("warns about irreversible deletion in confirmation without promising a backup",()=>{
  const onOp=vi.fn(async()=>null);
  const html=renderToStaticMarkup(<SkillDetail item={{name:"demo",source_id:"agents",machine_id:"pc"}} onOp={onOp}
    onNotice={()=>{}} onClose={()=>{}} initialConfirmDelete/>);
  expect(html).toContain("복구할 수 없을 수 있습니다");
  expect(html).not.toContain("휴지통");
  expect(html).not.toContain("30일");
  expect(html).not.toContain("백업됨");
  expect(html).toContain(t("skills.delete.confirm"));
  expect(onOp).not.toHaveBeenCalled();
  expect(apiPost).not.toHaveBeenCalled();
});
it("offers recovery only when server history provides recovery_status_request",()=>{
  const record:SkillOpRecord={id:"op1",op:"uninstall",status:"done",machine_id:"pc",payload:{source_id:"agents",name:"demo"}};
  fixture.history=[record];
  expect(renderToStaticMarkup(<SkillHistory/>)).not.toContain(`>${t("skillFlow.recovery")}</button>`);
  fixture.history=[{...record,recovery_status_request:{op:"recovery_status",machine_id:"pc",payload:{source_id:"agents",operation_id:"op1"}}}];
  expect(renderToStaticMarkup(<SkillHistory/>)).toContain(`>${t("skillFlow.recovery")}</button>`);
  expect(apiPost).not.toHaveBeenCalled();
});
