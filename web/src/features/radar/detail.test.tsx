import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiPost } from "../../api/client";
import { useApi } from "../../api/hooks";
import { Modal } from "../../components/common";
import { KoreanContent } from "../skills/components/KoreanContent";
import { RepoDetail } from "./SkillRadar";
import { RadarActionHistory } from "./RadarActionHistory";
import type { KoreanContentResponse, SkillAction } from "./api";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn() }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), apiPost: vi.fn() }));

const content: KoreanContentResponse = { content_state: "partial", description_ko: "저장된 설명",
  summary_ko: ["저장된 요약"], usage_ko: "사용법 <script>literal</script>" };
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(useApi).mockReturnValue({ loading: false, error: false, data: content });
});

describe("separated stored content", () => {
  it("preserves the shared component's default full-content behavior", () => {
    const html = renderToStaticMarkup(<KoreanContent content={content} loading={false} error={false} />);
    expect(html).toContain("저장된 설명");
    expect(html).toContain("저장된 요약");
    expect(html).toContain("사용법 &lt;script&gt;");
    expect(html).not.toContain("<script>");
  });
  it("shows summary without usage or a missing-usage notice in overview mode", () => {
    const html = renderToStaticMarkup(<KoreanContent content={content} loading={false} error={false} section="summary" compactNotice />);
    expect(html).toContain("저장된 요약");
    expect(html).not.toContain("사용법 &lt;script&gt;");
    expect(html).not.toContain("사용법 미제공");
    expect(html).toContain('class="radar-content-note"');
  });
  it("shows usage without repeating summary or description", () => {
    const html = renderToStaticMarkup(<KoreanContent content={content} loading={false} error={false} section="usage" compactNotice />);
    expect(html).toContain("사용법 &lt;script&gt;");
    expect(html).not.toContain("저장된 요약");
    expect(html).not.toContain("저장된 설명");
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("keeps an honest empty usage state instead of substituting summary", () => {
    const html = renderToStaticMarkup(<KoreanContent content={{ ...content, usage_ko: null }} loading={false} error={false} section="usage" compactNotice />);
    expect(html).toContain("저장된 사용 안내가 아직 없습니다");
    expect(html).not.toContain("저장된 요약");
    expect(html).toContain("한국어 콘텐츠 일부 제공");
  });
});

it("keeps one modal repository heading and four tabs, with technical details folded and no automatic mutation", () => {
  const html = renderToStaticMarkup(<Modal title="org/demo" close={() => {}}>
    <RepoDetail item={{ repo: "org/demo", repo_url: "https://github.com/org/demo", description: "Original description",
      content_hash: "full-hash", summaries: { ko: ["Stored source summary"] } }} lang="ko" machineId="pc-1" noMachine={false} onBack={() => {}} onTopic={() => {}} />
  </Modal>);
  expect(html.match(/<h2>org\/demo<\/h2>/g)).toHaveLength(1);
  expect(html.match(/role="tab"/g)).toHaveLength(4);
  expect(html).not.toContain("← 트렌딩으로");
  expect(html).toContain("저장된 요약");
  expect(html).toContain("원문·README·기술 정보");
  expect(html).toContain("full-hash");
  expect(html).toContain('class="radar-detail-sections radar-overview"');
  expect(html).toContain("저장소 정보");
  expect(html).not.toContain("<details open");
  expect(html).not.toContain("사용법 &lt;script&gt;");
  expect(apiPost).not.toHaveBeenCalled();
});

describe("stored Radar action history", () => {
  const items: SkillAction[] = [
    { id: "request-1", repo_full_name: "org/demo", machine_id: "pc-1", action: "scan", status: "queued", created_at: "2026-12-10T00:41:57.178531+00:00" },
    { id: "other-machine", repo_full_name: "org/demo", machine_id: "pc-2", action: "scan", status: "succeeded" },
    { id: "other-repo", repo_full_name: "org/other", machine_id: "pc-1", action: "delete", status: "failed" },
  ];
  it("labels queued state and local time while preserving repository/machine scope", () => {
    const html = renderToStaticMarkup(<RadarActionHistory items={items} repo="org/demo" machineId="pc-1" loading={false} error={false} />);
    expect(html).toContain("대기 중");
    expect(html).toContain("request-1");
    expect(html).not.toContain("other-machine");
    expect(html).not.toContain("other-repo");
    expect(html).not.toContain(`>${items[0].created_at}<`);
    expect(html).toContain("<time");
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("shows empty history and suppresses retained rows on permission errors", () => {
    const empty = renderToStaticMarkup(<RadarActionHistory items={[]} repo="org/demo" machineId="pc-1" loading={false} error={false} />);
    expect(empty).toContain("현재 조회 범위에 저장된 작업 이력이 없습니다");
    const denied = renderToStaticMarkup(<RadarActionHistory items={items} repo="org/demo" machineId="pc-1" loading={false} error status={403} />);
    expect(denied).toContain("권한이 부족");
    expect(denied).not.toContain("request-1");
    expect(apiPost).not.toHaveBeenCalled();
  });
});

it("places the tab toolbar and selected content before the folded checked Skill list",()=>{
 vi.mocked(useApi).mockImplementation(path=>({loading:false,error:false,data:path?.includes("/radar/skill-list?")?{
  repo:"org/demo",discovery:{status:"completed"},inventory_available:false,sources:[],items:[{skill_path:"demo",folder_name:"demo",commit_sha:"a".repeat(40),version_id:"v",package_sha256:"b".repeat(64),scan:{id:"s",status:"completed",current:true,risk:"low",completeness:"complete",finding_count:0},duplicates:{versions:0,basis:"exact-package-sha256"},installed:[],conflicts:[]}]
 }:content}));
 const html=renderToStaticMarkup(<RepoDetail item={{repo:"org/demo"}} lang="ko" machineId="pc" noMachine={false} onBack={()=>{}} onTopic={()=>{}}/>);
 expect(html.indexOf('role="tablist"')).toBeLessThan(html.indexOf('role="tabpanel"'));
 expect(html.indexOf('role="tabpanel"')).toBeLessThan(html.indexOf('class="radar-skill-list"'));
 expect(html).toContain('aria-expanded="false"');
 expect(html).not.toContain('class="radar-skill-row"');
});
