import { describe, expect, it } from "vitest";
import type { Agent } from "../api/metrics";
import { providerIconId, runtimeState } from "./AgentStatus";

function agent(overrides: Partial<Agent>): Agent {
  return {
    id: "a1",
    display_name: "Agent",
    client_name: "unknown",
    model_label: null,
    response_model: null,
    connection_state: "online",
    reported_work_status: null,
    ...overrides,
  };
}

describe("providerIconId", () => {
  it("maps client names to provider logos", () => {
    expect(providerIconId(agent({ client_name: "claude-code" }))).toBe("claude");
    expect(providerIconId(agent({ client_name: "codex" }))).toBe("codex");
    expect(providerIconId(agent({ client_name: "gemini-cli" }))).toBe("gemini");
    expect(providerIconId(agent({ client_name: "antigravity" }))).toBe("antigravity");
  });

  it("falls back to provider_family and model when client name is generic", () => {
    expect(providerIconId(agent({ client_name: "cli", provider_family: "anthropic" }))).toBe("claude");
    expect(providerIconId(agent({ client_name: "cli", model_label: "gpt-5" }))).toBe("codex");
  });

  it("prefers the client over the model when both match", () => {
    expect(providerIconId(agent({ client_name: "opencode", model_label: "claude-sonnet-4" }))).toBe("opencode");
  });

  it("returns null when no provider is recognizable", () => {
    expect(providerIconId(agent({ client_name: "unknown" }))).toBeNull();
  });
});

describe("runtimeState", () => {
  it("does not infer app execution from collector connectivity", () => {
    expect(runtimeState(agent({ connection_state: "online" }))).toBe("unknown");
    expect(runtimeState(agent({ runtime_state: "stopped" }))).toBe("stopped");
    expect(runtimeState(agent({ runtime_state: "running" }))).toBe("running");
  });
  it("does not retain a running claim when collector connectivity expires", () => {
    expect(runtimeState(agent({ connection_state: "stale", runtime_state: "running" }))).toBe("unknown");
  });
});
