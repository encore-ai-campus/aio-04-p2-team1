import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import type { SkillItem } from "./api";
import SkillManager from "./SkillManager";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn() }));

const items: SkillItem[] = [
  { name: "licensed", source_id: "agents", machine_id: "one", enabled: true, description: "demo",
    asset_matches: [{ asset_id: "a", version_id: "v", license_state: "BSD-3-Clause" }] },
  { name: "unlicensed", source_id: "agents", machine_id: "one", enabled: true, description: "demo",
    asset_matches: [{ asset_id: "b", version_id: "v", license_state: "unknown" }] },
  { name: "no-match", source_id: "agents", machine_id: "one", enabled: true, description: "demo" },
];
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(useApi).mockReturnValue({ data: { items, sources: [], ops_pending: 0 }, loading: false, error: false });
});

describe("skill card license pill", () => {
  it("renders a shortened declared license pill before the source chip", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain("BSD-3");
    expect(html).not.toContain("BSD-3-Clause");
    expect(html.indexOf("BSD-3")).toBeLessThan(html.indexOf('pill start'));
    expect(html).toContain("라이선스 검토 통과를 의미하지 않습니다");
  });
  it("prefers the collector-reported frontmatter license over the catalog match", () => {
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "self-licensed", source_id: "agents", machine_id: "one", enabled: true,
            license: "Apache-2.0",
            asset_matches: [{ asset_id: "a", version_id: "v", license_state: "BSD-3-Clause" }] },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain("Apache-2.0");
    expect(html).not.toContain("BSD-3");
  });
  it("renders the frontmatter license for local skills without any catalog match", () => {
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "local-only", source_id: "agents", machine_id: "one", enabled: true, license: "MIT" },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain("MIT");
  });
  it("falls back to a sibling machine's declared license for the same skill", () => {
    // 구버전 수집기는 license를 안 보낸다 — 같은 스킬의 다른 머신 설치가 선언한
    // license를 이름으로 폴백해 "라이선스 없음" 오표시를 막는다.
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "humanizer", machine_id: "windows", source_id: "agents", enabled: true },
          { name: "humanizer", machine_id: "mac", source_id: "agents", enabled: true,
            license: "MIT" },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html.match(/MIT/g)).toHaveLength(2); // 두 머신 카드 모두 MIT
    expect(html).not.toContain("라이선스 없음");
  });
  it("shows the GitHub-collected license with its source when nothing else is declared", () => {
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "ECC", source_id: "agents", machine_id: "one", enabled: true,
            github_license: "MIT", github_repo: "affaan-m/ECC" },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain("MIT");
    expect(html).toContain("GitHub</span>MIT");
    expect(html).not.toContain("라이선스 없음");
    expect(html).toContain("GitHub 저장소 affaan-m/ECC에 선언된 라이선스입니다");
  });
  it("keeps the declared license over the GitHub value", () => {
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "ECC", source_id: "agents", machine_id: "one", enabled: true,
            license: "Apache-2.0", github_license: "MIT", github_repo: "affaan-m/ECC" },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain("Apache-2");
    expect(html).not.toContain("pill-source");
  });
  it("falls back to the catalog license when frontmatter license is unknown", () => {
    vi.mocked(useApi).mockReturnValue({
      data: {
        items: [
          { name: "unknown-declared", source_id: "agents", machine_id: "one", enabled: true,
            license: "unknown",
            asset_matches: [{ asset_id: "a", version_id: "v", license_state: "AGPL-3.0" }] },
        ],
        sources: [],
        ops_pending: 0,
      },
      loading: false,
      error: false,
    });
    const html = renderToStaticMarkup(<SkillManager />);
    // AGPL-3.0은 licenseShort가 "AGPL-3"으로 단축한다 — 배지가 카탈로그 값으로 그려지면 성공.
    expect(html).toContain("AGPL-3");
    expect(html).not.toContain(">unknown</span>");
  });
  it("renders an explicit none pill when no license is declared", () => {
    // license 미선언 스킬도 pill이 항상 보여야 한다 — 없음 상태를 숨기지 않는다.
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html.match(/라이선스 검토 통과를 의미하지 않습니다/g)).toHaveLength(3); // licensed 1 + 미선언 2
    expect(html.match(/라이선스 없음/g)).toHaveLength(1); // no-match만 — 선언 자체가 없는 스킬
    expect(html.match(/라이선스 미확인/g)).toHaveLength(1); // unlicensed — 카탈로그 판정 불가(unknown)
    expect(html).not.toContain(">unknown</span>");
  });
  it("has no manual card description language selector", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).not.toContain('aria-label="카드 설명 언어"');
    expect(html).not.toContain(">中文</option>");
  });
});


it("radar 수집 정보를 표시용 pill로 보여준다", () => {
  vi.mocked(useApi).mockReturnValue({
    data: {
      items: [{ name: "ECC", source_id: "agents", machine_id: "one", enabled: true,
        radar_stars: 42, radar_topics: ["design", "frontend"],
        radar_description: "ECC design direction",
        github_license: "MIT", github_repo: "affaan-m/ECC" }],
      sources: [], ops_pending: 0,
    }, loading: false, error: false,
  } as never);
  const html = renderToStaticMarkup(<SkillManager />);
  expect(html).toContain("★ 42");
  expect(html).toContain("주제: design, frontend");
  expect(html).toContain("ECC design direction");
  expect(html).toContain("MIT");
});


it("falls back to GitHub license even when catalog says unknown", () => {
  vi.mocked(useApi).mockReturnValue({
    data: {
      items: [{ name: "ECC", source_id: "agents", machine_id: "one", enabled: true,
        asset_matches: [{ asset_id: "a", version_id: "v", license_state: "unknown" }],
        github_license: "MIT", github_repo: "affaan-m/ECC" }],
      sources: [], ops_pending: 0,
    }, loading: false, error: false,
  } as never);
  const html = renderToStaticMarkup(<SkillManager />);
  expect(html).toContain("MIT");
  expect(html).toContain("pill-source");
  expect(html).not.toContain("라이선스 미확인");
});
