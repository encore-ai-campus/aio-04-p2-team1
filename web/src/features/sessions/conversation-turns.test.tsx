import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ConversationTurnView } from "./api";
import { conversationsApi } from "./api";
import { ConversationThreadView, RecentConversationsView } from "./ConversationTurns";

function turn(overrides: Partial<ConversationTurnView> = {}): ConversationTurnView {
  return {
    id: "t1",
    agent_session_id: "s1",
    turn_no: 1,
    status: "complete",
    occurred_at: "2026-12-09T01:00:00Z",
    updated_at: "2026-12-09T01:00:00Z",
    session_title: "배포 점검",
    client_name: "claude-code",
    machine_id: "m1",
    user_text: "로그 확인해 줘",
    commentary_text: "",
    final_answer_text: "확인했습니다",
    ...overrides,
  };
}

describe("conversation thread", () => {
  it("renders user and assistant bubbles", () => {
    const html = renderToStaticMarkup(
      <ConversationThreadView page={{ items: [turn()], next_cursor: null, restricted: false }} />,
    );
    expect(html).toContain("conv-user");
    expect(html).toContain("로그 확인해 줘");
    expect(html).toContain("conv-assistant");
    expect(html).toContain("확인했습니다");
    expect(html).not.toContain("conv-commentary");
  });

  it("shows an empty state", () => {
    const html = renderToStaticMarkup(
      <ConversationThreadView page={{ items: [], next_cursor: null, restricted: false }} />,
    );
    expect(html).toContain("수집된 대화가 없습니다");
  });

  it("shows the restricted notice instead of content", () => {
    const html = renderToStaticMarkup(
      <ConversationThreadView page={{ items: [], next_cursor: null, restricted: true }} />,
    );
    expect(html).toContain("기기 소유자와 운영자만");
  });

  it("escapes markup in collected text", () => {
    const html = renderToStaticMarkup(
      <ConversationThreadView
        page={{ items: [turn({ user_text: "<img src=x onerror=alert(1)>" })], next_cursor: null, restricted: false }}
      />,
    );
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;img");
  });
});

describe("recent conversations", () => {
  it("lists recent turns with session title", () => {
    const html = renderToStaticMarkup(<RecentConversationsView items={[turn()]} />);
    expect(html).toContain("최근 대화");
    expect(html).toContain("배포 점검");
    expect(html).toContain("claude-code");
  });

  it("shows an empty state", () => {
    const html = renderToStaticMarkup(<RecentConversationsView items={[]} />);
    expect(html).toContain("최근 수집된 대화가 없습니다");
  });
});

describe("conversationsApi", () => {
  it("builds session and recent paths", () => {
    expect(conversationsApi.session("s 1", "c1", 20)).toBe(
      "/api/v1/conversations/turns?session_id=s+1&limit=20&cursor=c1",
    );
    expect(conversationsApi.recent(5)).toBe("/api/v1/conversations/turns?limit=5");
  });
});
