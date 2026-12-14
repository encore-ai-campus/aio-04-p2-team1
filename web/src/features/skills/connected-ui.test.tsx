import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { KoreanContent } from "./components/KoreanContent";
import { SkillOperationStatus } from "./components/SkillOperationStatus";
import { SkillInspectionTags } from "./components/SkillInspectionTags";
import { SkillHistory } from "./components/SkillHistory";
import { SkillDetail } from "./components/SkillDetail";
import { useApi } from "../../api/hooks";
import { searchRadarItems } from "../radar/model";
import { RepoDetail } from "../radar/SkillRadar";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn(() => ({ data: null, loading: false, error: false })) }));

describe("connected skill UI", () => {
  it("labels inventory delay without claiming completion", () => {
    const html = renderToStaticMarkup(<SkillOperationStatus operation={{ status: "done", completed: false }} />);
    expect(html).toContain("목록 반영 확인 중");
    expect(html).not.toContain("처리 및 목록 반영 완료");
  });
  it("escapes stored Korean content and labels original fallback", () => {
    const html = renderToStaticMarkup(<KoreanContent loading={false} error={false}
      content={{ content_state: "original_fallback", summary_ko: ["<script>bad()</script>"] }} />);
    expect(html).toContain("번역 대신 원문 표시");
    expect(html).toContain("&lt;script&gt;");
    expect(html).not.toContain("<script>");
  });
  it("does not mark missing security or package inspection as passed", () => {
    const html = renderToStaticMarkup(<SkillInspectionTags />);
    expect(html).toContain("보안: 검사 결과 미제공");
    expect(html).toContain("무결성: 원본 불명");
    expect(html).not.toContain("중복:");
  });
  it("searches names and descriptions and Korean summaries", () => {
    const items = [{ repo: "Org/Docs", description: "Documentation", summary: ["문서 정리"] }, { repo: "Org/Code" }];
    expect(searchRadarItems(items, " org/docs ")).toHaveLength(1);
    expect(searchRadarItems(items, "documentation")).toHaveLength(1);
    expect(searchRadarItems(items, "문서")).toHaveLength(1);
    expect(searchRadarItems(items, "absent")).toHaveLength(0);
  });
  it("renders server backup evidence without implying restore is verified", () => {
    vi.mocked(useApi).mockReturnValueOnce({ data: { items: [{ id: "op1", status: "done", completed: true,
      payload: { source_id: "claude", name: "demo" }, result: { backup_id: "backup-record" } }] }, loading: false, error: false });
    const html = renderToStaticMarkup(<SkillHistory sourceId="claude" name="demo" />);
    expect(html).toContain("backup-record");
    expect(html).toContain("수집기 검증이 필요");
  });
  it("retains the four detail tabs and explicit missing Korean state", () => {
    const html = renderToStaticMarkup(<RepoDetail item={{ repo: "org/demo" }} lang="ko" machineId=""
      noMachine onBack={() => {}} onTopic={() => {}} />);
    expect(html.match(/role="tab"/g)).toHaveLength(4);
    expect(html).toContain("한국어 콘텐츠 미제공");
  });
  it("opens the existing delete confirmation without submitting an operation", () => {
    const onOp = vi.fn();
    const html = renderToStaticMarkup(<SkillDetail item={{ source_id: "claude", name: "demo" }}
      initialConfirmDelete disabledReason="offline" onOp={onOp} onNotice={() => {}} onClose={() => {}} />);
    expect(html).toContain("skill-confirm");
    expect(html).toContain("offline");
    expect(html).toMatch(/class="skill-danger" disabled=""/);
    expect(onOp).not.toHaveBeenCalled();
  });
});
