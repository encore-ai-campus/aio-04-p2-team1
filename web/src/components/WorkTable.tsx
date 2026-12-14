import { useCallback, useState } from "react";
import { terminal, type Run } from "../api/metrics";
import { runHref } from "../features/runs/model";
import { cleanSessionTitle } from "../features/sessions/model";
import { labelMap, t } from "../i18n";
import { RUN_STATUS_LABELS, modelWithEffort, runPillClass } from "./common";
import { Icon } from "./icons";

const columnKeys = [
  "work.col.id",
  "work.col.label",
  "work.col.agent",
  "work.col.model",
  "work.col.status",
  "work.col.elapsed",
] as const;

const filterKeys = ["running", "start", "end"] as const;
const filterLabels: Record<string, string> = labelMap(filterKeys, "work.filter");

export interface WorkRow {
  id: string;
  shortId: string;
  label: string;
  agent: string;
  model: string;
  rawStatus: string;
  statusLabel: string;
  pillClass: string;
  status: "start" | "running" | "end";
  progress: number | null;
  elapsed: string;
}

export function elapsed(from: string, to: string | number): string {
  const seconds = Math.floor(((typeof to === "number" ? to : Date.parse(to)) - Date.parse(from)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return "–";
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((part) => String(part).padStart(2, "0")).join(":");
}

function formatClientName(clientName: string | null | undefined): string | null {
  if (!clientName) return null;
  if (clientName === "claude-conflict") return `Claude · ${t("agent.originConflict")}`;
  if (clientName === "claude-unknown") return `Claude · ${t("agent.originUnknown")}`;
  if (clientName === "codex-desktop") return `Codex · ${t("agent.desktop")}`;
  if (clientName === "codex-unknown") return `Codex · ${t("agent.surfaceUnknown")}`;
  if (clientName === "antigravity-desktop") return `Antigravity · ${t("agent.desktop")}`;
  if (clientName === "claude-desktop") return `Claude · ${t("agent.desktop")}`;
  return clientName;
}

export function toWorkRow(run: Run, machine?: string): WorkRow {
  const ended = terminal.has(run.status) || Boolean(run.session_ended_at);
  const working = !ended && (run.status === "running" || run.status === "waiting_approval");
  const client = formatClientName(run.client_name);
  const agent = [client, machine].filter(Boolean).join(" · ") || "–";
  const model = modelWithEffort(run);
  const effectiveStatus = ended && !terminal.has(run.status) ? "completed" : run.status;
  const statusLabel = RUN_STATUS_LABELS[effectiveStatus] ?? t("runStatus.unknown");
  return {
    id: run.id,
    shortId: run.id.length > 8 ? run.id.slice(0, 7) : run.id,
    label: cleanSessionTitle((run as { title?: string | null }).title) || t("sessions.untitled"),
    agent,
    model,
    rawStatus: effectiveStatus,
    statusLabel,
    pillClass: runPillClass(effectiveStatus),
    status: ended ? "end" : working ? "running" : "start",
    progress: run.status === "completed" ? 100 : null,
    elapsed: elapsed(run.created_at, ended ? run.last_observed_at || run.updated_at : Date.now()),
  };
}

export default function WorkTable({ rows, hasMore }: { rows: WorkRow[]; hasMore: boolean }) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<(typeof filterKeys)[number]>("running");
  const matchesFilter = useCallback(
    (row: WorkRow) => filter === row.status,
    [filter],
  );
  const visible = rows.filter((row) => matchesFilter(row) &&
    [row.id, row.label, row.agent, row.model, row.statusLabel].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  const count = (status: WorkRow["status"]) => rows.filter((row) => row.status === status).length;
  const columns = columnKeys.map((key) => t(key));
  const totalText = `${rows.length}${hasMore ? "+" : ""}`;
  const statusFilterLabels = filterKeys.map((key) => ({
    key,
    label: `${filterLabels[key]} ${count(key)}`,
  }));

  return (
    <section className="panel-section work-panel" aria-label={t("work.title")}>
      <div className="panel-section-head">
        <div className="panel-section-title">
          <h2>{t("work.title")}</h2>
          <span className="panel-section-meta">
            {t("work.summary", { total: totalText, start: count("start"), run: count("running"), end: count("end") })}
          </span>
        </div>
        <div className="work-controls" style={{ padding: 0 }}>
          <label className="search">
            <Icon name="search" size={15} />
            <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("work.search")} aria-label={t("work.search")} />
          </label>
          {statusFilterLabels.map(({ key, label }) => (
            <button key={key} type="button" aria-pressed={filter === key} onClick={() => setFilter(key)}>
              {label}
            </button>
          ))}
        </div>
      </div>
      <div className="table-frame work-table-scroll" tabIndex={0}>
        <table aria-label={t("work.tableAria")} role="table">
          <thead>
            <tr>
              {columns.map((heading, idx) => (
                <th key={heading} scope="col" className={idx === 5 ? "text-right" : undefined}>
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {visible.map((row) => (
              <tr key={row.id} role="row">
                <td role="cell" title={row.id} data-label={columns[0]} className="td-id">
                  <a href={runHref(row.id)} style={{ textDecoration: "none" }}>{row.shortId}</a>
                </td>
                <td role="cell" title={row.label} data-label={columns[1]} className="td-mono">{row.label}</td>
                <td role="cell" title={row.agent} data-label={columns[2]}>{row.agent}</td>
                <td role="cell" title={row.model} data-label={columns[3]} className="td-secondary">{row.model}</td>
                <td role="cell" data-label={columns[4]}>
                  <span className={`pill ${row.pillClass}`}>{row.statusLabel}</span>
                </td>
                <td role="cell" data-label={columns[5]} className="td-mono td-muted text-right">{row.elapsed}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {visible.length === 0 && <p className="empty">{t("work.empty")}</p>}
      </div>
    </section>
  );
}
