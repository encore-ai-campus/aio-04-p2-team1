// 챗 카드 조작 단추 — 클라이언트 게이트만 검증한다(서버 권한은 API 시험이 맡는다).
import { isValidElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AnswerSkillCard } from "./skill-cards";

const ctx = vi.hoisted(() => ({
  account: { loading: false, error: false, status: 200,
             data: null as null | { current_org_id: string; organizations: { id: string; role: string }[] } },
}));

// 요청 시험만 상태를 가로챈다(DOM 없음). 끄면 실제 React 훅을 쓴다.
const driver = vi.hoisted(() => ({ on: false, slot: 0, slots: [] as unknown[] }));
vi.mock("react", async original => {
  const react = await original<typeof import("react")>();
  const slot = (initial: unknown) => {
    const i = driver.slot++;
    if (!(i in driver.slots)) driver.slots[i] = initial;
    return i;
  };
  return {
    ...react,
    useState: ((initial: unknown) => {
      if (!driver.on) return react.useState(initial);
      const i = slot(initial);
      return [driver.slots[i], (next: unknown) => { driver.slots[i] = next; }];
    }) as typeof react.useState,
    useRef: ((initial: unknown) => {
      if (!driver.on) return react.useRef(initial);
      const i = slot({ current: initial });
      return driver.slots[i];
    }) as typeof react.useRef,
  };
});
vi.mock("../../api/hooks", async original => ({
  ...await original<typeof import("../../api/hooks")>(),
  useApi: () => ctx.account,
}));
vi.mock("../../api/client", async original => ({
  ...await original<typeof import("../../api/client")>(),
  apiPost: vi.fn(),
  apiGet: vi.fn(),
}));

const { ChatSkillActions } = await import("./ChatSkillActions");
const { apiGet, apiPost, ApiError } = await import("../../api/client");
const { ensureLang } = await import("../../i18n");

const own: AnswerSkillCard = {
  kind: "own_skill", key: "own", current_state: "present", enabled: false,
  identity: { machine_id: "pc", source_id: "agents", name: "alpha" },
  package: { sha256: "a".repeat(64) }, machine_name: "my-pc",
};

function as(role: string) {
  ctx.account.data = { current_org_id: "o", organizations: [{ id: "o", role }] };
}

describe("ChatSkillActions", () => {
  it("renders nothing for a viewer even on an own card", async () => {
    await ensureLang("ko");
    as("viewer");
    expect(renderToStaticMarkup(<ChatSkillActions card={own} />)).toBe("");
  });

  it("offers enable and delete to an operator without claiming completion", async () => {
    await ensureLang("ko");
    as("operator");
    const html = renderToStaticMarkup(<ChatSkillActions card={own} />);
    expect(html).toContain("활성화");
    expect(html).toContain("삭제");
    expect(html).not.toContain("요청이 접수되었습니다");
  });

  it("refuses actions on a changed card and on an invalid identity", async () => {
    await ensureLang("ko");
    as("operator");
    expect(renderToStaticMarkup(
      <ChatSkillActions card={{ ...own, current_state: "changed" }} />)).toBe("");
    expect(renderToStaticMarkup(
      <ChatSkillActions card={{ ...own, identity: { machine_id: "pc", source_id: "agents", name: "a/b" } }} />)).toBe("");
  });

  it("shows the install entry only for a radar card", async () => {
    await ensureLang("ko");
    as("operator");
    const pinned: AnswerSkillCard = {
      kind: "candidate_comparison", key: "c", repo: "org/demo",
      commit_sha: "b".repeat(40), skill_path: "skills/demo",
    };
    expect(renderToStaticMarkup(<ChatSkillActions card={pinned} />)).toContain("설치 진행");
    const unpinned: AnswerSkillCard = { kind: "radar_repo", key: "r", repo: "org/demo" };
    expect(renderToStaticMarkup(<ChatSkillActions card={unpinned} />)).toContain("설치 진행");
    expect(renderToStaticMarkup(
      <ChatSkillActions card={{ ...unpinned, repo: "not a repo" }} />)).toBe("");
  });
});

type Props = { children?: ReactNode; onClick?: () => void };

function button(node: ReactNode, label: string): Props | undefined {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = button(child, label);
      if (found) return found;
    }
    return;
  }
  if (!isValidElement<Props>(node)) return;
  if (node.type === "button" && node.props.children === label) return node.props;
  return button(node.props.children, label);
}

describe("ChatSkillActions requests", () => {
  const render = () => { driver.slot = 0; return ChatSkillActions({ card: own, runId: "run-1" }); };
  async function click(label: string) {
    button(render(), label)!.onClick!();
    await new Promise(resolve => setTimeout(resolve, 0));
  }
  const bundle = (card: AnswerSkillCard) => ({ skill_cards: {
    contract: "assistant-skill-cards-v1", run_id: "run-1", bundle_id: "run-1:skill_cards",
    status: "attached", snapshot: true, cards: [card], notices: [],
  } });
  const sent = (call: number) => vi.mocked(apiPost).mock.calls[call];
  const changed = () => new ApiError(409, "changed", "skill_changed");

  beforeEach(async () => {
    await ensureLang("ko");
    as("operator");
    Object.assign(driver, { on: true, slot: 0, slots: [] });
    vi.clearAllMocks();
  });
  afterEach(() => { driver.on = false; });

  it("sends an Idempotency-Key and reuses it when the same request is retried", async () => {
    vi.mocked(apiPost)
      .mockRejectedValueOnce(new ApiError(409, "busy", "idempotency_in_progress"))
      .mockResolvedValueOnce({ op: { id: "op-1" } });
    // 접수 뒤에는 작업 상태를 확인한다. 실패로 끝내 폴링을 멈춘다.
    vi.mocked(apiGet).mockResolvedValue({ id: "op-1", status: "failed", op: { id: "op-1", status: "failed" } });
    await click("활성화");
    await click("확인");
    await click("활성화");
    await click("확인");
    expect(apiPost).toHaveBeenCalledTimes(2);
    const key = sent(0)[2]?.idempotencyKey;
    expect(key).toBeTruthy();
    expect(sent(1)[2]?.idempotencyKey).toBe(key);
    expect(apiGet).not.toHaveBeenCalledWith("/api/v1/runtime/runs/run-1/skill-cards");
  });

  it("rereads the card after a 409 and posts the new value on the next confirm", async () => {
    vi.mocked(apiPost).mockRejectedValueOnce(changed());
    vi.mocked(apiGet).mockResolvedValueOnce(bundle({ ...own, enabled: true }));
    await click("활성화");
    await click("확인");
    expect(apiPost).toHaveBeenCalledTimes(1);
    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(apiGet).toHaveBeenCalledWith("/api/v1/runtime/runs/run-1/skill-cards");
    vi.mocked(apiPost).mockResolvedValueOnce({ op: { id: "op-2" } });
    await click("비활성화");
    await click("확인");
    expect((sent(1)[1] as { selected: { enabled: boolean } }).selected.enabled).toBe(true);
    expect(sent(1)[2]?.idempotencyKey).not.toBe(sent(0)[2]?.idempotencyKey);
  });

  it.each([
    ["missing", bundle({ ...own, current_state: "missing" })],
    ["gone", { skill_cards: null }],
  ])("hides the actions and asks to reselect when the card is %s", async (_name, data) => {
    vi.mocked(apiPost).mockRejectedValueOnce(changed());
    vi.mocked(apiGet).mockResolvedValueOnce(data);
    await click("활성화");
    await click("확인");
    expect(button(render(), "활성화")).toBeUndefined();
    expect(button(render(), "삭제")).toBeUndefined();
    expect(JSON.stringify(render())).toContain("스킬을 다시 선택해 주세요");
    expect(apiPost).toHaveBeenCalledTimes(1);
    expect(apiGet).toHaveBeenCalledTimes(1);
  });
});
