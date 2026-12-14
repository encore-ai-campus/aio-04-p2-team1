import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SkillItem } from "./api";
import { resolveSkillDetail, skillKey } from "./model";

const { query } = vi.hoisted(() => ({ query: vi.fn() }));
vi.mock("../../api/hooks", () => ({ useApi: query }));
import SkillManager from "./SkillManager";
// Topic layout is tested after access has been granted.
import { ConnectedSkillRadar as SkillRadar } from "../radar/SkillRadar";

describe("review regressions", () => {
  beforeEach(() => {
    query.mockReset();
    query.mockReturnValue({ data: {
      sources: [], items: [], ops_pending: 0, platforms: ["claude"], dates: [],
      topics: Array.from({ length: 15 }, (_, i) => ({ topic: `topic-${i + 1}`, count: 1 })),
    }, loading: false, error: false });
  });

  it("keeps inventory polling enabled when the operation queue is empty", () => {
    renderToStaticMarkup(<SkillManager />);
    const inventory = query.mock.calls.find(([path]) => /^\/api\/v1\/skills(?:\?|$)/.test(path ?? ""));
    expect(inventory?.[1]).toBe(10_000);
  });

  it("offers only list and 3D graph views", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html.match(/role="tab"/g)).toHaveLength(2);
    expect(html).toContain("스킬 목록");
    expect(html).toContain("3D 그래프");
    expect(html).not.toContain("주제별 차트");
    expect(html).not.toContain("원통 그래프");
  });

  it("renders topic choices beyond the first twelve", () => {
    const html = renderToStaticMarkup(<SkillRadar />);
    expect(html).toContain("# topic-13");
    expect(html).toContain("# topic-15");
    expect(html.match(/class="topic-item/g)).toHaveLength(15);
  });
});

describe("selected skill lifecycle", () => {
  const cached: SkillItem = { source_id: "claude", machine_id: "one", name: "demo", enabled: true };
  const key = skillKey(cached);

  it("preserves the same detail while refreshing, then uses the observed state", () => {
    expect(resolveSkillDetail(key, null, cached, true, false)).toBe(cached);
    const observed = { ...cached, enabled: false };
    expect(resolveSkillDetail(key, observed, cached, false, false)).toBe(observed);
  });

  it("drops a deleted item once the inventory request settles", () => {
    expect(resolveSkillDetail(key, null, cached, false, false)).toBeNull();
  });

  it("drops cached and retained current data on an authentication/request error", () => {
    expect(resolveSkillDetail(key, cached, cached, false, true)).toBeNull();
    expect(resolveSkillDetail(key, null, cached, true, true)).toBeNull();
  });

  it("does not reuse another device's detail or reopen a closed detail", () => {
    const otherDevice = { ...cached, machine_id: "two" };
    expect(resolveSkillDetail(skillKey(otherDevice), null, cached, true, false)).toBeNull();
    expect(resolveSkillDetail(null, null, cached, true, false)).toBeNull();
  });
});
