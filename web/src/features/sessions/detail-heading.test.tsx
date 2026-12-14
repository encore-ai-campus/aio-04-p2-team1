import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { SessionView } from "./api";
import { SessionDetailHeading } from "./SessionsPage";

function session(overrides: Partial<SessionView>): SessionView {
  return {
    id: "sess-1",
    agent_id: null,
    external_session_id: null,
    title: null,
    project_id: null,
    client_name: null,
    display_name: null,
    machine_id: null,
    status: "active",
    run_count: null,
    started_at: null,
    ended_at: null,
    created_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("session detail heading", () => {
  it("shows the stored session title instead of the session id", () => {
    const html = renderToStaticMarkup(
      <SessionDetailHeading
        session={session({ external_session_id: "12345678-abcd", title: "배포 점검" })}
        titleMap={new Map()}
      />,
    );
    expect(html).toContain("배포 점검");
    expect(html).not.toContain("12345678");
  });

  it("falls back to a clean event title when the stored title is polluted", () => {
    const html = renderToStaticMarkup(
      <SessionDetailHeading
        session={session({
          id: "sess-2",
          external_session_id: "abcd1234-5678",
          title: "# AGENTS.md instructions <INSTRUCTIONS>",
        })}
        titleMap={new Map([["sess-2", "연결기 검증"]])}
      />,
    );
    expect(html).toContain("연결기 검증");
    expect(html).not.toContain("abcd1234");
  });

  it("keeps the session id when there is no title or project", () => {
    const html = renderToStaticMarkup(
      <SessionDetailHeading
        session={session({ external_session_id: "12345678-abcd" })}
        titleMap={new Map()}
      />,
    );
    expect(html).toContain("12345678-abcd");
  });

  it("keeps the session id when only a project name exists", () => {
    const html = renderToStaticMarkup(
      <SessionDetailHeading
        session={session({ external_session_id: "12345678-abcd", project_id: "agentcenter" })}
        titleMap={new Map()}
      />,
    );
    expect(html).toContain("12345678-abcd");
  });

  it("keeps a literal untitled string when it is the real title", () => {
    const html = renderToStaticMarkup(
      <SessionDetailHeading
        session={session({ external_session_id: "12345678-abcd", title: "(제목 없음)" })}
        titleMap={new Map()}
      />,
    );
    expect(html).toContain("(제목 없음)");
    expect(html).not.toContain("12345678");
  });

});
