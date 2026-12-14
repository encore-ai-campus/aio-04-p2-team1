import type { RunView } from "../../api/types";
import type { RuntimeAgent, RuntimeSession } from "./api";

/** RuntimePage 순수 로직 — 런타임 run 식별과 표시용 정규화.
 *
 *  런타임 run은 관제 runs에 origin='runtime'으로 투영되지만
 *  GET /api/v1/runs에 origin 필터가 없다. 대신 런타임 정의 1개당
 *  관제 agents 행 1개가 client_name='runtime:{definition_id}'로
 *  만들어지므로(store/runtime_domain._ensure_runtime_agent_row) 이
 *  접두사로 런타임 실행만 골라낸다. */

export const RUNTIME_AGENT_PREFIX = "runtime:";

export function isRuntimeRun(run: RunView): boolean {
  return (run.client_name ?? "").startsWith(RUNTIME_AGENT_PREFIX);
}

/** agent_definitions.tools는 JSON 텍스트로 저장된다 — 문자열/객체 혼재
 *  목록을 도구 이름 문자열 배열로 정규화한다. */
export function agentToolNames(agent: RuntimeAgent): string[] {
  let raw: unknown = agent.tools;
  if (typeof raw === "string") {
    try {
      raw = JSON.parse(raw);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(raw)) return [];
  return raw
    .map((item) => {
      if (typeof item === "string") return item;
      if (item && typeof item === "object") {
        const name = (item as { name?: unknown }).name;
        return typeof name === "string" ? name : "";
      }
      return "";
    })
    .filter(Boolean);
}

/** enabled는 sqlite 0/1 정수와 bool이 섞일 수 있다. */
export function agentEnabled(agent: RuntimeAgent): boolean {
  return agent.enabled !== 0 && agent.enabled !== false;
}

/** 세션 목록의 agent_id는 agent_definitions.id — 이름 맵으로 표시명을 만든다. */
export function sessionAgentName(
  session: RuntimeSession,
  agentNames: ReadonlyMap<string, string>,
): string {
  return (session.agent_id && agentNames.get(session.agent_id)) || session.agent_id || "–";
}
