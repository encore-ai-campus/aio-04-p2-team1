import { useState } from "react";
import type { Agent } from "../api/metrics";
import { hudApi } from "../features/usage/hud/api";
import { MachineTag } from "../features/infra/MachineDirectory";
import { labelMap, t } from "../i18n";
import { fmtTime } from "./common";

const labels: Record<string, string> = labelMap(
  ["running", "planning", "waiting", "idle", "online", "offline", "stale", "unregistered"] as const,
  "agentStatus",
);

export function runtimeState(agent: Agent): "running" | "stopped" | "unknown" {
  return agent.connection_state === "online" ? agent.runtime_state ?? "unknown" : "unknown";
}

export function runtimeLabel(agent: Agent): string {
  return t(`agent.runtime.${runtimeState(agent)}`);
}

/** 프로바이더 문자열 → HUD 로고 id. 매칭 안 되면 null(모노그램 폴백). */
const LOGO_HINTS: [RegExp, string][] = [
  [/antigravity/i, "antigravity"],
  [/claude|anthropic/i, "claude"],
  [/codex|openai|gpt/i, "codex"],
  [/gemini|google/i, "gemini"],
  [/grok|xai/i, "grok"],
  [/cursor/i, "cursor"],
  [/devin/i, "devin"],
  [/copilot/i, "copilot"],
  [/perplexity/i, "perplexity"],
  [/openrouter/i, "openrouter"],
  [/mistral/i, "mistral"],
  [/deepseek/i, "deepseek"],
  [/kimi|moonshot/i, "kimi"],
  [/opencode/i, "opencode"],
  [/aider/i, "aider"],
  [/cline/i, "cline"],
  [/roo/i, "roo"],
  [/amp/i, "amp"],
  [/zed/i, "zed"],
  [/warp/i, "warp"],
  [/jetbrains/i, "jetbrains"],
  [/lm ?studio/i, "lmstudio"],
  [/minimax/i, "minimax"],
];

export function providerIconId(agent: Agent): string | null {
  // 필드 우선순위로 각각 매칭한다 — 문자열을 합치면 client="opencode",
  // model="claude-…"일 때 클라이언트가 아니라 모델 로고가 잡힌다.
  const candidates = [agent.client_name, agent.provider_family, agent.model_label, agent.response_model];
  for (const value of candidates) {
    if (!value) continue;
    for (const [re, id] of LOGO_HINTS) if (re.test(value)) return id;
  }
  return null;
}

/** 프로바이더 로고 — 서버에 아이콘이 없거나 로드 실패 시 모노그램으로 폴백. */
function AgentAvatar({ agent }: { agent: Agent }) {
  const [failedId, setFailedId] = useState<string | null>(null);
  const id = providerIconId(agent);
  const failed = id != null && failedId === id;
  if (id && !failed) {
    return <img className="agent-avatar hud-logo" src={hudApi.icon(id)} alt="" loading="lazy"
      onError={() => setFailedId(id)} />;
  }
  const letter = (agent.provider_family || agent.client_name || agent.display_name || "?").slice(0, 1).toUpperCase();
  return <span className="agent-avatar" aria-hidden="true">{letter}</span>;
}

/** 프로토타입 키(__proto__/toString)로 인한 객체 렌더 크래시 방지. */
function statusLabel(key: string): string {
  return Object.prototype.hasOwnProperty.call(labels, key) ? labels[key] : String(key);
}

export default function AgentStatus({ agents }: { agents: Agent[] }) {
  return <div className="agent-list">
    {agents.length === 0 && <p className="empty">{t("agent.empty")}</p>}
    {agents.map((agent) => {
      const host = agent.client_name === "local-agent";
      const surface = agent.surface === "cli" || agent.surface?.endsWith("-cli") ? "CLI"
        : ["desktop", "desktop-app", "app"].includes(agent.surface ?? "") ? t("agent.desktop")
        : agent.surface === "conflict" ? t("agent.originConflict")
        : t("agent.surfaceUnknown");
      const name = host ? t("agent.hostCollector")
        : agent.client_name === "claude-conflict" ? `Claude · ${t("agent.originConflict")}`
        : agent.client_name === "claude-unknown" ? `Claude · ${t("agent.originUnknown")}`
        : agent.client_name.startsWith("codex") ? `Codex · ${surface}`
        : agent.display_name || agent.client_name;
      const model = host ? t("agent.noModel")
        : agent.last_observed_model ? t("agent.recentModel", {
          model: agent.last_observed_model, time: fmtTime(agent.model_observed_at),
        }) : agent.response_model || agent.model_label || t("agent.modelUnknown");
      const runtime = runtimeState(agent);
      const status = host ? agent.connection_state
        : runtime === "running" ? "online" : runtime === "stopped" ? "offline" : "stale";
      return <article className="agent-card" key={agent.id}>
        <AgentAvatar agent={agent} />
        <div className="agent-info"><strong title={name}>{name}</strong><span title={model}>{model}</span>
          {agent.machine_id ? <MachineTag id={agent.machine_id} /> : null}</div>
        <div className="agent-state">
          <div><span className={`pill ${status}`}>{host ? t("agent.hostCollector") : runtimeLabel(agent)}</span></div>
          <small>{t("agent.collectorConnection")} · {statusLabel(agent.connection_state)}</small>
        </div>
      </article>;
    })}
  </div>;
}
