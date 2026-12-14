import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { apiPost } from "../../api/client";
import { PinnedInstallFlow, InstallExecution, safeApply, scanAllowsConsent } from "./PinnedInstallFlow";
vi.mock("../../api/hooks", () => ({useApi: () => ({loading:false,error:false,data:null})}));
vi.mock("../../api/client", async original => ({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
const version={id:"v1",content_hash:"content"};
const scan={id:"s1",asset_version_id:"v1",content_hash:"content",rule_version:"rules-1",status:"completed",risk:"low",completeness:"complete"};
it("requires a completed version-bound known-risk scan before consent",()=>{
  expect(scanAllowsConsent(scan,version)).toBe(true);
  expect(scanAllowsConsent({...scan,risk:"medium",completeness:"partial"},version)).toBe(true);
  for(const risk of ["high","critical","unknown",""])expect(scanAllowsConsent({...scan,risk},version)).toBe(false);
  for(const status of ["queued","running","failed","timed_out"])expect(scanAllowsConsent({...scan,status},version)).toBe(false);
  expect(scanAllowsConsent({...scan,asset_version_id:"other"},version)).toBe(false);
  expect(scanAllowsConsent({...scan,content_hash:"old"},version)).toBe(false);
  expect(scanAllowsConsent({...scan,rule_version:""},version)).toBe(false);
  expect(scanAllowsConsent({...scan,completeness:"unknown"},version)).toBe(false);
});
it("only accepts the exact local apply route for the returned operation",()=>{
  const plan={consent_id:"c",operation_id:"op1",expected_version:2,approval_id:"a",apply_url:"/api/v1/operations/op1/apply"};
  expect(safeApply(plan)).toBe(true);
  expect(safeApply({...plan,apply_url:"https://example.com/apply"})).toBe(false);
  expect(safeApply({...plan,apply_url:"/api/v1/operations/other/apply"})).toBe(false);
  expect(safeApply({...plan,expected_version:NaN})).toBe(false);
});
it("does not import, scan, consent, plan or apply on render",()=>{
  vi.mocked(apiPost).mockClear();
  const html=renderToStaticMarkup(<PinnedInstallFlow repo="org/demo" commit={"a".repeat(40)} path="skills/demo"/>);
  expect(html).toContain("선택 버전 가져오기 요청");
  expect(html).not.toContain("이 계획으로 설치 실행");
  renderToStaticMarkup(<InstallExecution consentId="c" initial={{id:"c",state:"valid"}}/>);
  expect(apiPost).not.toHaveBeenCalled();
});

