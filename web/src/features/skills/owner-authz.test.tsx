import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import { t } from "../../i18n";
import SkillManager from "./SkillManager";
import type { SkillItem } from "./api";
import { canManageSkillMachine, effectiveSkillOrgRole } from "./model";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn() }));

const machines = [
  { id: "one", name: "Machine One", owner_user_id: "u1" },
  { id: "two", name: "Machine Two", owner_user_id: "u2" },
];
const items: SkillItem[] = [
  { name: "own", source_id: "claude", machine_id: "one", enabled: true, owner_user_id: "u1" },
  { name: "other", source_id: "claude", machine_id: "two", enabled: true, owner_user_id: "u2" },
];
const sources = [
  { id: "claude", machine_id: "one", reachable: true },
  { id: "claude", machine_id: "two", reachable: true },
];
const viewerAccount = {
  user: { id: "u1", role: "member" },
  current_org_id: "org",
  organizations: [{ id: "org", role: "viewer" }],
};
const operatorAccount = {
  user: { id: "op", role: "member" },
  current_org_id: "org",
  organizations: [{ id: "org", role: "operator" }],
};

function mockApis(account: unknown, { loading = false, error = false } = {}) {
  vi.mocked(useApi).mockImplementation((path) => {
    if (path === "/api/v1/me") return { data: account, loading, error };
    if (path?.startsWith("/api/v1/machines")) return { data: { items: machines }, loading: false, error: false };
    if (path === "/api/v1/org/members") return { data: { items: [] }, loading: false, error: false };
    return { data: { items, sources, ops_pending: 0 }, loading: false, error: false };
  });
}

function card(html: string, name: string): string {
  const found = html.split('<article class="skills-card"').slice(1)
    .find((chunk) => chunk.includes(`>${name}</button>`));
  expect(found, `${name} card`).toBeTruthy();
  return found ?? "";
}
function switchTag(markup: string): string {
  const tag = markup.match(/<button[^>]*role="switch"[^>]*>/)?.[0];
  expect(tag, "switch tag").toBeTruthy();
  return tag ?? "";
}
function deleteTag(markup: string): string {
  const tag = markup.match(/<button[^>]*class="skill-danger"[^>]*>/)?.[0];
  expect(tag, "delete tag").toBeTruthy();
  return tag ?? "";
}

describe("Skill Manager owner authorization UX", () => {
  beforeEach(() => vi.clearAllMocks());

  it("computes the server-equivalent effective role and owner mutation rule", () => {
    expect(effectiveSkillOrgRole(viewerAccount)).toBe("viewer");
    expect(effectiveSkillOrgRole({
      user: { id: "u1", role: "admin" },
      current_org_id: "org",
      organizations: [{ id: "org", role: "viewer" }],
    })).toBe("operator");
    const owners = new Map([["one", "u1"], ["two", "u2"], ["ownerless", ""]]);
    expect(canManageSkillMachine(viewerAccount, "one", owners, "u1")).toBe(true);
    expect(canManageSkillMachine(viewerAccount, "one", new Map([["one", "u2"]]), "u1")).toBe(false);
    expect(canManageSkillMachine(viewerAccount, "two", owners, "u2")).toBe(false);
    expect(canManageSkillMachine(viewerAccount, "ownerless", owners, "")).toBe(false);
    expect(canManageSkillMachine({ ...viewerAccount, organizations: [{ id: "org", role: "approver" }] }, "one", owners, "u1")).toBe(false);
    expect(canManageSkillMachine(operatorAccount, "two", owners, "u2")).toBe(true);
    expect(canManageSkillMachine(undefined, "one", owners, "u1")).toBe(false);
  });

  it("viewer cards enable mutation controls only on machines they own", () => {
    mockApis(viewerAccount);
    const html = renderToStaticMarkup(<SkillManager />);
    const own = card(html, "own");
    const other = card(html, "other");
    expect(switchTag(own)).not.toContain("disabled");
    expect(deleteTag(own)).not.toContain("disabled");
    expect(switchTag(other)).toContain("disabled");
    expect(deleteTag(other)).toContain("disabled");
    expect(html).toContain(t("personalInstall.notOwner"));
  });

  it("operator cards retain fleet-wide mutation controls", () => {
    mockApis(operatorAccount);
    const html = renderToStaticMarkup(<SkillManager />);
    expect(switchTag(card(html, "own"))).not.toContain("disabled");
    expect(switchTag(card(html, "other"))).not.toContain("disabled");
    expect(deleteTag(card(html, "other"))).not.toContain("disabled");
  });

  it("account loading or failure is fail-closed", () => {
    mockApis(viewerAccount, { loading: true });
    let html = renderToStaticMarkup(<SkillManager />);
    expect(switchTag(card(html, "own"))).toContain("disabled");
    mockApis(viewerAccount, { error: true });
    html = renderToStaticMarkup(<SkillManager />);
    expect(switchTag(card(html, "own"))).toContain("disabled");
  });
});
