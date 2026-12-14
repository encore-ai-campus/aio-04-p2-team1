import { describe, expect, it } from "vitest";
import type { Run } from "../api/metrics";
import { t } from "../i18n";
import { toWorkRow } from "./WorkTable";

function run(overrides: Partial<Run> & { title?: string | null } = {}): Run {
  return {
    id: "run-1234567890",
    external_run_id: "ext-run-id",
    session_id: "sess-1",
    session_external_id: "ext-session-id",
    client_name: "claude-code",
    agent_id: null,
    status: "running",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    last_observed_at: null,
    ...overrides,
  } as Run;
}

describe("toWorkRow label", () => {
  it("shows the session title when present", () => {
    expect(toWorkRow(run({ title: " 로그인 버그 수정 " })).label).toBe("로그인 버그 수정");
  });

  it("never falls back to a raw session or run id", () => {
    expect(toWorkRow(run({ title: "" })).label).toBe(t("sessions.untitled"));
    expect(toWorkRow(run({ title: null })).label).toBe(t("sessions.untitled"));
  });

  it("treats system-injected titles as missing", () => {
    expect(toWorkRow(run({ title: "[Request interrupted by user]" })).label).toBe(
      t("sessions.untitled"),
    );
  });
});
