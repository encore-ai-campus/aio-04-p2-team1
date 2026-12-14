import { describe, expect, it } from "vitest";
import type { Agent, Run } from "../api/metrics";
import { orderedAgents } from "./SwarmGraph";

function agent(id: string, state: string): Agent {
  return {
    id, display_name: id, client_name: id, model_label: null, response_model: null,
    connection_state: state, reported_work_status: null,
  };
}

describe("orderedAgents", () => {
  it("puts the current run's agent first, then online, then offline by id", () => {
    const agents = [agent("b", "offline"), agent("a", "online"), agent("c", "online"), agent("d", "offline")];
    const run = { agent_id: "d" } as Run;
    expect(orderedAgents(agents, run).map((a) => a.id)).toEqual(["d", "a", "c", "b"]);
  });

  it("is stable without a run", () => {
    const agents = [agent("b", "offline"), agent("a", "online")];
    expect(orderedAgents(agents).map((a) => a.id)).toEqual(["a", "b"]);
  });
});

import { ellipsize } from "./SwarmGraph";

describe("ellipsize", () => {
  it("leaves short text untouched", () => {
    expect(ellipsize("Planner", 67, 14)).toBe("Planner");
  });
  it("truncates Korean text with an ellipsis", () => {
    expect(ellipsize("아주긴한글이름입니다", 67, 14)).toBe("아주긴한…");
  });
  it("truncates long ASCII names", () => {
    expect(ellipsize("very-long-agent-name", 67, 14)).toBe("very-lo…");
  });
});
