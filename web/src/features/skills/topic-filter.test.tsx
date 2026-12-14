import { SourceSelect } from "./components/SourceSelect";

import { renderToStaticMarkup } from "react-dom/server";
import { isValidElement, type ReactElement, type ReactNode } from "react";
import { t } from "../../i18n";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import { apiPost } from "../../api/client";
import type { SkillItem } from "./api";
import { applyFilters, skillTopicChoices } from "./model";
import SkillManager from "./SkillManager";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn() }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), apiPost: vi.fn() }));
// Node-only hook driver: lets the test change the manager's filter state through
// the rendered control handlers, without pulling in a DOM testing library.
const driver = vi.hoisted(() => ({
  cursor: 0,
  slots: [] as unknown[],
  effects: [] as (() => unknown)[],
  dirty: false,
}));

vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useState: <T,>(initial: T | (() => T)) => {
    const index = driver.cursor++;
    if (!(index in driver.slots)) driver.slots[index] = typeof initial === "function" ? (initial as () => T)() : initial;
    return [driver.slots[index] as T, (next: T | ((value: T) => T)) => {
      const value = typeof next === "function" ? (next as (value: T) => T)(driver.slots[index] as T) : next;
      if (!Object.is(value, driver.slots[index])) { driver.slots[index] = value; driver.dirty = true; }
    }] as const;
  },
  useRef: <T,>(initial: T) => {
    const index = driver.cursor++;
    if (!(index in driver.slots)) driver.slots[index] = { current: initial };
    return driver.slots[index] as { current: T };
  },
  useMemo: <T,>(factory: () => T) => factory(),
  useEffect: (effect: () => unknown, dependencies?: readonly unknown[]) => {
    const index = driver.cursor++;
    const previous = driver.slots[index] as readonly unknown[] | undefined;
    if (!dependencies || !previous || dependencies.length !== previous.length || dependencies.some((value, i) => !Object.is(value, previous[i]))) {
      driver.effects.push(effect);
      driver.slots[index] = dependencies;
    }
  },
}));


const items: SkillItem[] = [
  { name: "security audit", source_id: "claude", machine_id: "one", enabled: true },
  { name: "security review", source_id: "codex", machine_id: "two", enabled: false },
  { name: "react components", source_id: "claude", machine_id: "one", enabled: true },
];
const machines = [
  { id: "one", name: "Machine One", owner_user_id: "u1" },
  { id: "two", name: "Machine Two", owner_user_id: "u2" },
];
const members = [
  { user_id: "u1", display_name: "User One", email: "one@example.com", role: "member" },
  { user_id: "u2", display_name: "User Two", email: "", role: "member" },
  { user_id: "u3", display_name: "No Machine", email: "none@example.com", role: "member" },
];
beforeEach(() => {
  vi.clearAllMocks();
  driver.cursor = 0; driver.slots = []; driver.effects = []; driver.dirty = false;
  vi.stubGlobal("window", {
    location: { hash: "#skills" },
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  });
  vi.mocked(useApi).mockImplementation((path) => ({
    data: path?.startsWith("/api/v1/machines") ? { items: machines }
      : path === "/api/v1/org/members" ? { items: members }
      : { items, sources: [], ops_pending: 0 },
    loading: false,
    error: false,
  }));
});
afterEach(() => vi.unstubAllGlobals());
function settleManager() {
  for (let render = 0; render < 20; render++) {
    driver.cursor = 0; driver.effects = []; driver.dirty = false;
    const tree = SkillManager();
    driver.effects.forEach((effect) => effect());
    if (!driver.dirty) return tree;
  }
  throw new Error("Manager did not settle");
}
type SelectProps = { children?: ReactNode; value?: string; onChange?: (event: { target: { value: string } }) => void; "aria-label"?: string };
function selects(node: ReactNode, ariaLabel: string): ReactElement<SelectProps>[] {
  if (Array.isArray(node)) return node.flatMap((child) => selects(child, ariaLabel));
  if (!isValidElement<SelectProps>(node)) return [];
  return [
    ...(node.type === "select" && node.props["aria-label"] === ariaLabel ? [node] : []),
    ...selects(node.props.children, ariaLabel),
  ];
}
const inventoryPath = () => vi.mocked(useApi).mock.calls
  .filter(([path]) => /^\/api\/v1\/skills(?:\?|$)/.test(path ?? "")).at(-1)?.[0] ?? "";


describe("Manager topic chips", () => {
  it("counts the current inventory scope before applying the selected topic", () => {
    expect(skillTopicChoices(items)).toEqual([{ topic: "security", count: 2 }, { topic: "frontend", count: 1 }]);
    const base = applyFilters(items, { source: "claude", enabled: "true" }).filter((item) => item.machine_id === "one");
    expect(skillTopicChoices(base)).toHaveLength(2);
    expect(applyFilters(base, { topic: "security" })).toEqual([items[0]]);
    expect(skillTopicChoices(base)).toHaveLength(2);
  });
  it("combines topic selection with search/source/enabled filters and clears only topic selection", () => {
    expect(applyFilters(items, { topic: "security", source: "claude", enabled: "true", q: "audit" })).toEqual([items[0]]);
    expect(applyFilters(items, { topic: "frontend", q: "security" })).toEqual([]);
    expect(applyFilters(items, { topic: undefined })).toEqual(items);
    expect(skillTopicChoices([])).toEqual([]);
  });
  it("places the shared chip panel below search and removes the topic-chart tab without posting", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).not.toContain("주제별 차트");
    expect(html).toContain("3D 그래프");
    expect(html).toContain('class="radar-topics-bar"');
    expect(html).toContain('aria-label="주제별 필터"');
    expect(html.indexOf('aria-label="주제별 필터"')).toBeGreaterThan(html.indexOf("</form>"));
    expect(html).toContain("# 보안");
    expect(html).toContain("# 프런트엔드");
    const chipRow = html.match(/<div class="radar-topics-preview">([\s\S]*?)<\/div>/)?.[1] || "";
    expect(chipRow).toContain(">전체</button>");
    expect(chipRow).toContain("# 보안");
    expect(chipRow).toContain("# 프런트엔드");
    expect(apiPost).not.toHaveBeenCalled();
  });

  it("offers a user filter only for members who own machines", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain('aria-label="사용자 필터"');
    expect(html).toContain('style="min-width:240px"');
    expect(html).toContain(">전체</option>");
    expect(html).toContain(">one@example.com</option>");
    expect(html).toContain(">User Two</option>");
    expect(html).not.toContain("none@example.com");
  });
  it("carries the selected user and machine filters into the inventory request", () => {
    settleManager();
    expect(inventoryPath()).toBe("/api/v1/skills");
    selects(settleManager(), t("skills.userFilterAria"))[0].props.onChange?.({ target: { value: "u2" } });
    settleManager();
    expect(new URL(inventoryPath(), "http://localhost").searchParams.get("user_id")).toBe("u2");
    selects(settleManager(), t("radar.machine"))[0].props.onChange?.({ target: { value: "two" } });
    settleManager();
    const params = new URL(inventoryPath(), "http://localhost").searchParams;
    expect(params.get("user_id")).toBe("u2");
    expect(params.get("machine_id")).toBe("two");
  });
  it("lists machine options by name from the machines API instead of inventory sources", () => {
    const html = renderToStaticMarkup(<SkillManager />);
    expect(html).toContain(">Machine One</option>");
    expect(html).toContain(">Machine Two</option>");
  });
  it("resets the source filter when the machine filter changes", () => {
    const findSourceSelect = (node: ReactNode): ReactElement<{ onChange?: (v: string) => void }>[] => {
      if (Array.isArray(node)) return node.flatMap(findSourceSelect);
      if (!isValidElement<{ children?: ReactNode }>(node)) return [];
      // type === SourceSelect 확인으로 좁힌 뒤 캐스트 — 컴포넌트 경계 props 형태는 고정.
      const matched = node.type === SourceSelect ? [node as ReactElement<{ onChange?: (v: string) => void }>] : [];
      return [...matched, ...findSourceSelect(node.props.children)];
    };
    // SourceSelect는 onChange로 정제된 값(이벤트 아님)을 넘기는 경계 컴포넌트 —
    // 내부 <select>는 renderToStaticMarkup 트리에 펼쳐지지 않으므로 경계를 직접 호출한다.
    findSourceSelect(settleManager())[0].props.onChange?.("claude");
    settleManager();
    expect(new URL(inventoryPath(), "http://localhost").searchParams.get("source")).toBe("claude");
    selects(settleManager(), t("radar.machine"))[0].props.onChange?.({ target: { value: "two" } });
    settleManager();
    const params = new URL(inventoryPath(), "http://localhost").searchParams;
    expect(params.get("machine_id")).toBe("two");
    expect(params.get("source")).toBeNull();
  });


});
