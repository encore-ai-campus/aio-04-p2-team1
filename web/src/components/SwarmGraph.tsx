import type { Agent, Run } from "../api/metrics";
import { labelMap, t } from "../i18n";
import { Icon } from "./icons";
import { runtimeLabel, runtimeState } from "./AgentStatus";

// [x, y, w, 고유명, 라벨 키, 톤, 아이콘] — 실제 에이전트가 있으면 이 슬롯에
// 이름·상태를 채우고, 없으면 단계 자리로 남긴다(레이아웃 원복).
const nodes = [
  { x: 53, y: 10, w: 116, name: "Planner", detailKey: "swarm.node1", tone: "purple", icon: "search" },
  { x: 247, y: 10, w: 118, name: "Research", detailKey: "swarm.node2", tone: "blue", icon: "search" },
  { x: 375, y: 36, w: 98, name: "Coder", detailKey: "swarm.node3", tone: "amber", icon: "code" },
  { x: 375, y: 119, w: 103, name: "Tester", detailKey: "swarm.node4", tone: "green", icon: "ring" },
  { x: 309, y: 186, w: 119, name: "Security", detailKey: "swarm.node5", tone: "purple", icon: "shield" },
  { x: 162, y: 186, w: 113, name: "Reviewer", detailKey: "swarm.node6", tone: "purple", icon: "check" },
  { x: 12, y: 186, w: 128, name: "Tool / MCP", detailKey: "swarm.node7", tone: "blue", icon: "layers" },
] as const;
// [사용자→중앙, 중앙→슬롯0..6, Coder→Tester] 순서.
const edges = [
  "M105 108H145", "M193 64Q188 43 171 34", "M230 64Q233 44 247 34",
  "M277 96C340 101 319 61 371 56", "M278 113C342 110 328 140 371 139",
  "M266 136Q319 148 326 182", "M213 155V182", "M156 136Q90 145 81 181",
  "M424 80V115",
];

const statusLabels: Record<string, string> = labelMap(
  ["running", "planning", "waiting", "idle", "online", "offline", "stale", "unregistered"] as const,
  "agentStatus",
);

function slotLabel(agent: Agent): string {
  return agent.display_name || agent.client_name || agent.id;
}

/** SVG 텍스트가 노드 폭을 넘지 않도록 말줄임한다.
 *  CJK는 폰트 크기, ASCII는 대략 0.55배로 폭을 추정한다. */
export function ellipsize(text: string, available: number, fontSize: number): string {
  const widthOf = (ch: string) => (ch.charCodeAt(0) > 0x2e80 ? fontSize : fontSize * 0.55);
  let total = 0;
  for (const ch of text) total += widthOf(ch);
  if (total <= available) return text;
  const ellipsis = "…";
  let out = "";
  let used = 0;
  for (const ch of text) {
    if (used + widthOf(ch) + widthOf(ellipsis) > available) break;
    out += ch;
    used += widthOf(ch);
  }
  return `${out}${ellipsis}`;
}

/** 슬롯 배치 순서 — 현재 run의 에이전트, online, 나머지 순으로 id 정렬.
 *  폴링마다 자리가 바뀌지 않고, 7슬롯을 넘길 때 오프라인이 먼저 빠진다. */
export function orderedAgents(agents: Agent[], run?: Run): Agent[] {
  const rank = (a: Agent) =>
    a.id === run?.agent_id ? 0 : a.connection_state === "online" ? 1 : 2;
  return [...agents].sort((a, b) => rank(a) - rank(b) || a.id.localeCompare(b.id));
}

export default function SwarmGraph({ agents, run }: { agents: Agent[]; run?: Run }) {
  const ordered = orderedAgents(agents, run);
  const slots = nodes.map((_, i) => ordered[i]);
  const online = (i: number) => Boolean(slots[i] && runtimeState(slots[i]!) === "running");
  // 연결선은 실제 online 슬롯에만 그린다 — 미관측/오프라인을 연결된 것처럼
  // 보이지 않게 한다. 노드 간 임의 관계선(Coder→Tester)은 근거가 없어 그리지 않는다.
  const visibleEdges = [
    edges[0],
    ...nodes.map((_, i) => (online(i) ? edges[i + 1] : null)),
  ].filter((e): e is string => Boolean(e));
  const visible = slots.filter((a): a is Agent => Boolean(a));
  const onlineVisible = visible.filter((a) => runtimeState(a) === "running").length;
  const overflow = ordered.length - nodes.length;
  const runAgentShown = !run?.agent_id || ordered.some((a) => a.id === run.agent_id);
  return <div className="swarm-wrap">
    <svg className="swarm-svg topology" viewBox="0 0 482 235" role="img"
      aria-label={t("swarm.ariaCount", { online: onlineVisible, total: visible.length })}>
      <defs><marker id="arrowhead" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto-start-reverse">
        <path d="M0 0L6 3 0 6Z" fill="#00d9ed" />
      </marker></defs>
      {visibleEdges.map((edge) => <path key={edge} className="swarm-edge" d={edge} markerEnd="url(#arrowhead)" />)}
      <g className="swarm-node green"><rect x="4" y="90" width="128" height="33" rx="9" /><text x="31" y="111">{ellipsize(t("swarm.userRequest"), 91, 14)}</text>
        <g transform="translate(11 97)"><Icon name="user" size={18} /></g></g>
      {nodes.map((node, index) => {
        const agent = slots[index];
        const tone = agent ? (runtimeState(agent) === "running" ? "green" : "") : node.tone;
        const name = agent ? slotLabel(agent) : node.name;
        // 오프라인/미등록이면 남아 있는 작업 상태 대신 연결 상태를 보여준다.
        const status = !agent ? null
          : agent.connection_state === "online"
            ? (agent.reported_work_status ?? "online")
            : agent.connection_state;
        const detail = agent ? runtimeLabel(agent) : status
          ? Object.prototype.hasOwnProperty.call(statusLabels, status)
            ? statusLabels[status]
            : String(status)
          : t("swarm.unobserved");
        return <g key={node.name} className={`swarm-node ${tone}${agent ? "" : " unobserved"}`} transform={`translate(${node.x} ${node.y})`}>
          <rect width={node.w} height="38" rx="10" />
          <g transform="translate(11 8)"><Icon name={node.icon} size={22} /></g>
          <title>{name}</title>
          <text x="43" y="15">{ellipsize(name, node.w - 49, 14)}</text>
          <text className="node-detail" x="41" y="30">{ellipsize(detail, node.w - 47, 12)}</text>
        </g>;
      })}
      <g className="swarm-center">
        <ellipse cx="211" cy="109" rx="64" ry="45" />
        <g transform="translate(193 73)"><Icon name="robot" size={36} /></g>
        <text x="211" y="119" textAnchor="middle">Main Agent</text><text x="211" y="135" textAnchor="middle">(Orchestrator)</text>
      </g>
    </svg>
    <p className="graph-caption">
      {t("swarm.caption")}{run ? t("swarm.recentRun", { id: run.client_name || run.external_run_id || run.id }) : t("swarm.noRun")}
      {!runAgentShown ? ` · ${t("swarm.runAgentMissing")}` : ""}
      {overflow > 0 ? ` · ${t("swarm.moreAgents", { n: overflow })}` : ""}
    </p>
  </div>;
}
