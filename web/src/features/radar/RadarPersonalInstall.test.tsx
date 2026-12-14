import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { apiPost } from "../../api/client";
import { InstallPicker, PersonalInstallStatus, validCandidateSelection } from "./RadarPersonalInstall";
vi.mock("../../api/hooks", () => ({useApi: () => ({loading:false,error:false,data:null})}));
vi.mock("../../api/client", async original => ({...await original<typeof import("../../api/client")>(),apiPost:vi.fn()}));
it("requires a completed pinned candidate from the actual list", () => {
  const candidate={status:"completed",commit_sha:"a".repeat(40),candidates:[{skill_path:".",folder_name:"demo"}]};
  expect(validCandidateSelection(candidate,".")).toBe(true);
  expect(validCandidateSelection(candidate,"other")).toBe(false);
  expect(validCandidateSelection({...candidate,status:"running"},".")).toBe(false);
  expect(validCandidateSelection({...candidate,commit_sha:"main"},".")).toBe(false);
});
it("renders candidate steps without generating any job or install operation", () => {
  const html=renderToStaticMarkup(<InstallPicker repo="org/demo" />);
  expect(html).toContain("org/demo");
  expect(html).toContain("설치 후보 조회 요청");
  expect(html).toContain("후보 선택");
  expect(apiPost).not.toHaveBeenCalled();
});
it("does not report operation completion as inventory verified", () => {
  const base={id:"consent",machine_id:"pc",skill_source_id:"codex",planned_folder_name:"demo"};
  const html=renderToStaticMarkup(<PersonalInstallStatus item={{...base,install:{state:"awaiting_inventory",operation_status:"completed"}}} />);
  expect(html).toContain("인벤토리 반영 대기");
  expect(html).not.toContain("설치 완료");
  const verified=renderToStaticMarkup(<PersonalInstallStatus item={{...base,install:{state:"verified_installed"}}} />);
  expect(verified).toContain("설치 완료");
});
it("flags inventory mismatch for manual review without retry controls", () => {
  const html=renderToStaticMarkup(<PersonalInstallStatus item={{id:"c",install:{state:"inventory_mismatch"}}} />);
  expect(html).toContain("수동 검토");
  expect(html).not.toContain("<button");
});
