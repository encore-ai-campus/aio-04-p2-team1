import { describe, expect, it } from "vitest";
import type { EventView, RunView } from "../../api/types";
import { t } from "../../i18n";
import type { SessionView } from "./api";
import {
  SESSION_STATUS_LABELS,
  agentLabel,
  cleanSessionTitle,
  currentSession,
  fmtSessionTime,
  latestModelBySession,
  latestTitleBySession,
  sessionLabel,
  sessionPillClass,
  sessionTitleParts,
  summarizeSessions,
} from "./model";

function session(overrides: Partial<SessionView>): SessionView {
  return {
    id: "sess-1",
    agent_id: null,
    external_session_id: null,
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

describe("SESSION_STATUS_LABELS", () => {
  it("maps known statuses to Korean labels", () => {
    expect(SESSION_STATUS_LABELS).toEqual({ active: "활성", ended: "종료" });
    expect(SESSION_STATUS_LABELS.active).toBe("활성");
    expect(SESSION_STATUS_LABELS.ended).toBe("종료");
  });
});

describe("sessionPillClass", () => {
  it("maps 'ended' to the end tone", () => {
    expect(sessionPillClass("ended")).toBe("end");
  });

  it("delegates other statuses to runPillClass", () => {
    expect(sessionPillClass("active")).toBe("start");
    expect(sessionPillClass("running")).toBe("running");
    expect(sessionPillClass("waiting_input")).toBe("start");
    expect(sessionPillClass("waiting_approval")).toBe("waiting");
    expect(sessionPillClass("completed")).toBe("end");
    expect(sessionPillClass("unknown")).toBe("end");
    expect(sessionPillClass("failed")).toBe("planning");
    expect(sessionPillClass("queued")).toBe("start");
    expect(sessionPillClass("something-else")).toBe("start");
    expect(sessionPillClass("")).toBe("start");
  });
});

describe("sessionLabel", () => {
  it("prefers external_session_id over id", () => {
    expect(sessionLabel(session({ id: "sess-1", external_session_id: "ext-9" }))).toBe("ext-9");
  });

  it("falls back to id when external_session_id is null or empty", () => {
    expect(sessionLabel(session({ id: "sess-1", external_session_id: null }))).toBe("sess-1");
    expect(sessionLabel(session({ id: "sess-1", external_session_id: "" }))).toBe("sess-1");
  });
});

describe("agentLabel", () => {
  it("distinguishes missing origin from conflicting origin", () => {
    expect(agentLabel(session({ client_name: "claude-conflict" }))).toContain("conflict");
    expect(agentLabel(session({ client_name: "claude-unknown" }))).toContain("unknown");
  });
  it("prefers display_name over client_name for non-cli clients", () => {
    const s = session({ display_name: "Worker A", client_name: "claude-desktop" });
    expect(agentLabel(s)).toBe("Worker A");
  });

  it("maps cli clients to explicit *-cli labels and falls back to client_name", () => {
    expect(agentLabel(session({ display_name: "Claude Code", client_name: "claude-code" }))).toBe("claude-cli");
    expect(agentLabel(session({ display_name: "Codex", client_name: "codex" }))).toBe("codex-cli");
    expect(agentLabel(session({ display_name: "Antigravity", client_name: "antigravity" }))).toBe("antigravity-cli");
    expect(agentLabel(session({ display_name: null, client_name: "claude-desktop" }))).toBe("claude-desktop");
    expect(agentLabel(session({ display_name: "", client_name: "claude-desktop" }))).toBe("claude-desktop");
  });

  it("returns dash when both names are null or empty", () => {
    expect(agentLabel(session({ display_name: null, client_name: null }))).toBe("–");
    expect(agentLabel(session({ display_name: "", client_name: "" }))).toBe("–");
  });
});

describe("currentSession", () => {
  const stale = session({ id: "sess-1", status: "active" });
  const fresh = session({ id: "sess-1", status: "ended" });
  const other = session({ id: "sess-2" });

  it("returns the fresh row from items when the selected session is listed", () => {
    expect(currentSession([other, fresh], stale)).toBe(fresh);
  });

  it("returns the selected snapshot when it is absent from items", () => {
    expect(currentSession([other], stale)).toBe(stale);
    expect(currentSession([], stale)).toBe(stale);
  });

  it("returns null when nothing is selected and items have no match", () => {
    expect(currentSession([other], null)).toBeNull();
    expect(currentSession([], null)).toBeNull();
  });

  it("does not match a different session id", () => {
    const selected = session({ id: "sess-3" });
    expect(currentSession([fresh, other], selected)).toBe(selected);
  });
});

describe("fmtSessionTime", () => {
  it("returns dash for null, empty, or invalid timestamps", () => {
    expect(fmtSessionTime(null)).toBe("–");
    expect(fmtSessionTime("")).toBe("–");
    expect(fmtSessionTime("not-a-date")).toBe("–");
  });

  it("formats valid timestamps as YYYY. MM. DD HH:mm without seconds or timezone", () => {
    const formatted = fmtSessionTime("2026-12-08T06:47:59Z");
    expect(formatted).toMatch(/^\d{4}\. \d{2}\. \d{2} \d{2}:\d{2}$/);
  });
});

describe("sessionTitleParts & summarizeSessions & latestModelBySession", () => {
  it("extracts project title and short session id", () => {
    expect(
      sessionTitleParts(session({ id: "internal-12345", external_session_id: "claude:321c40e7-abcd", project_id: "agentcenter" })),
    ).toEqual({ title: "agentcenter", shortId: "321c40e7" });
    expect(
      sessionTitleParts(session({ id: "abcdef123456", external_session_id: null, project_id: null })),
    ).toEqual({ title: t("sessions.untitled"), shortId: "abcdef12" });
  });

  it("uses the uuid tail as short id for codex rollout keys", () => {
    expect(
      sessionTitleParts(
        session({ id: "x", external_session_id: "rollout-2026-12-11T09-57-05-01a2629a-8e32-7400-803c-19ccc198d7aa" }),
      ).shortId,
    ).toBe("01a2629a");
  });

  it("summarizes total, active, ended, and run counts", () => {
    const items = [
      session({ id: "s1", status: "active", run_count: 3 }),
      session({ id: "s2", status: "ended", run_count: 5 }),
      session({ id: "s3", status: "active", run_count: null }),
    ];
    expect(summarizeSessions(items)).toEqual({ total: 3, active: 2, ended: 1, runs: 8 });
  });

  it("maps latest model per internal and external session id", () => {
    const runs = [
      {
        id: "r1",
        session_id: "s1",
        session_external_id: "ext-1",
        response_model: "claude-sonnet-5-5",
        requested_model: null,
      },
      {
        id: "r2",
        session_id: "s1",
        session_external_id: "ext-1",
        response_model: "older-model",
        requested_model: null,
      },
    ] as RunView[];
    const map = latestModelBySession(runs);
    expect(map.get("s1")).toBe("claude-sonnet-5-5");
    expect(map.get("ext-1")).toBe("claude-sonnet-5-5");
  });

  it("filters polluted system titles and maps clean session titles", () => {
    expect(cleanSessionTitle("# AGENTS.md instructions <INSTRUCTIONS>")).toBeNull();
    expect(cleanSessionTitle("<environment_context>cwd</environment_context>")).toBeNull();
    expect(cleanSessionTitle("The following is the Codex prompt")).toBeNull();
    expect(cleanSessionTitle("DESKTOP-PSRU51G")).toBeNull();
    expect(cleanSessionTitle("[Request interrupted by user]")).toBeNull();
    expect(cleanSessionTitle("Windows demo host", "Windows demo host")).toBeNull();
    expect(cleanSessionTitle("Connector 코드 검증 및 기획 검토")).toBe("Connector 코드 검증 및 기획 검토");

    const events = [
      {
        id: "e1",
        resolved_session_id: "s-codex",
        session_id: "01a25410",
        payload: { title: "# AGENTS.md instructions <INSTRUCTIONS>" },
      },
      {
        id: "e2",
        resolved_session_id: "s-agy",
        session_id: "gemini:6fb6f62b",
        payload: { title: "Connector 코드 검증 및 기획 검토" },
      },
    ] as unknown as EventView[];
    const titleMap = latestTitleBySession(events);
    expect(titleMap.has("s-codex")).toBe(false);
    expect(titleMap.get("s-agy")).toBe("Connector 코드 검증 및 기획 검토");
    expect(titleMap.get("6fb6f62b")).toBe("Connector 코드 검증 및 기획 검토");

    expect(
      sessionTitleParts(
        session({ id: "s-agy", external_session_id: "6fb6f62b-0b63", project_id: "agentcenter" }),
        titleMap.get("s-agy"),
      ),
    ).toEqual({ title: "Connector 코드 검증 및 기획 검토", shortId: "6fb6f62b · agentcenter" });

    // API session.title이 있으면 이벤트 매칭보다 우선하고, 오염된 session.title은 폴백한다
    expect(
      sessionTitleParts(
        session({
          id: "s-api",
          external_session_id: "api-12345678",
          project_id: "agentcenter",
          title: "API 정식 세션 제목",
        }),
        "이벤트 폴백 제목",
      ),
    ).toEqual({ title: "API 정식 세션 제목", shortId: "api-1234 · agentcenter" });

    expect(
      sessionTitleParts(
        session({
          id: "s-polluted",
          external_session_id: "pol-12345678",
          project_id: "agentcenter",
          title: "# AGENTS.md instructions <INSTRUCTIONS>",
        }),
        "이벤트 폴백 제목",
      ),
    ).toEqual({ title: "이벤트 폴백 제목", shortId: "pol-1234 · agentcenter" });
  });
});
