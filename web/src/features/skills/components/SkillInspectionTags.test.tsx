import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { SkillInspectionTags } from "./SkillInspectionTags";
import type { SkillInspection } from "../api";

const inspection: SkillInspection = { state: "no_findings", uninspected_reason: null, risk: "low", completeness: "complete", finding_count: 0 };

it("uses local inspection even when no catalog reference exists", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    inspection={{ ...inspection, state: "risk", risk: "high", finding_count: 23 }}
    integrity={{ state: "no_reference", basis: "none" }}
  />);
  expect(html).toContain("발견 23건");
  expect(html).toContain("pill danger");
  expect(html).toContain("무결성: 원본 불명");
  expect(html).not.toContain("보안: 검사 결과 미제공");
});

it.each(["stale", "unavailable"] as const)("never turns %s into zero findings", (reason) => {
  const html = renderToStaticMarkup(<SkillInspectionTags inspection={{ ...inspection, state: "uninspected", uninspected_reason: reason }} />);
  expect(html).not.toContain("발견 0건");
});

it("keeps partial inspection from appearing complete", () => {
  const partial = renderToStaticMarkup(<SkillInspectionTags inspection={{ ...inspection, state: "partial", completeness: "partial" }} />);
  expect(partial).toContain("부분 검사");
  expect(partial).not.toContain("발견 0건");
});

it.each([
  ["matches_catalog", "무결성: 원본 일치", "pill online"],
  ["matches_upstream", "무결성: 상류 원본 일치", "pill online"],
  ["diverged_upstream", "무결성: 상류와 다름", "pill danger"],
  ["modified", "무결성: 변형됨", "pill danger"],
  ["no_reference", "무결성: 원본 불명", "pill"],
] as const)("renders %s integrity from server data", (state, label, className) => {
  const html = renderToStaticMarkup(<SkillInspectionTags neutral integrity={{ state, basis: "test" }} />);
  expect(html).toContain(label);
  expect(html).toContain(`class="${className}"`);
});

it("surfaces upstream origin in the chip tooltip when evidence exists", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    integrity={{ state: "matches_upstream", basis: "upstream-git-pin-v1" }}
    upstream={{
      state: "matches",
      evidence: "git-metadata-v1",
      repo: "anthropics/skills",
      commit: "6e83444ffacecd38b93d1be8381967de84a427f6",
      subpath: "skills/claude-api",
    }}
  />);
  expect(html).toContain("anthropics/skills@6e83444ffac");
  expect(html).toContain("무결성: 상류 원본 일치");
});

it("shows pending verification context even when integrity falls back to no_reference", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    integrity={{ state: "no_reference", basis: "none" }}
    upstream={{ state: "pending", evidence: "git-metadata-v1", repo: "owner/demo", commit: "ab".repeat(20), subpath: "." }}
  />);
  expect(html).toContain("owner/demo@abababababab · pending");
  expect(html).toContain("무결성: 원본 불명");
});

it("renders no upstream tooltip without evidence", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    integrity={{ state: "no_reference", basis: "none" }}
    upstream={{ state: "no_evidence" }}
  />);
  expect(html).not.toContain("title=");
});

it("renders only security and integrity chips", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags inspection={inspection} integrity={{ state: "matches_catalog", basis: "skill-package-content-v1-exact" }} />);
  expect(html.match(/<span/g)).toHaveLength(2);
  expect(html).not.toContain("중복:");
});

it("dismiss 결정은 위험 경고 대신 검토 완료로 표시한다", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    inspection={{ ...inspection, state: "risk", risk: "high", finding_count: 19 }}
    review={{ required: false, decision: { decision: "dismiss" } }}
  />);
  expect(html).toContain("검토 완료");
  expect(html).toContain("발견 19건");
  expect(html).not.toContain("pill danger");
  expect(html).not.toContain("위험도");
});

it("keep 결정은 기존 위험 표시를 유지한다", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    inspection={{ ...inspection, state: "risk", risk: "high", finding_count: 19 }}
    review={{ required: false, decision: { decision: "keep" } }}
  />);
  expect(html).toContain("pill danger");
  expect(html).toContain("위험도");
});

it("stale은 dismiss보다 우선한다 — 만료 경고를 숨기지 않는다", () => {
  const html = renderToStaticMarkup(<SkillInspectionTags
    neutral
    inspection={{ state: "uninspected", uninspected_reason: "stale", risk: null, completeness: null, finding_count: null }}
    review={{ required: false, decision: { decision: "dismiss" } }}
  />);
  expect(html).toContain("만료");
  expect(html).not.toContain("검토 완료");
});
