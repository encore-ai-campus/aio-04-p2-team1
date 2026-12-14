import type { ObservabilityEvent } from "../hooks/useEventStream";
import { fmtClock, fmtTime } from "./common";
import { t } from "../i18n";

export interface EventRow {
  id: string;
  time: string;
  at?: string;
  level: string;
  agent: string;
  message: string;
}

export function toEventRow(event: ObservabilityEvent): EventRow {
  const actor = event.payload?.client_name;
  const level = event.type === "run_failed" ? "ERROR"
    : event.type === "run_cancelled" || event.payload?.level === "WARN" ? "WARN"
    : event.type === "run_completed" ? "OK"
    : event.type.startsWith("usage_") ? "LLM" : "INFO";
  const at = event.occurred_at || event.received_at;
  return {
    id: event.id,
    time: fmtClock(at),
    at,
    level,
    agent: typeof actor === "string" ? actor : event.run_id || event.session_id || "–",
    message: typeof event.payload?.status === "string" ? `${event.type} · ${event.payload.status}` : event.type,
  };
}

export default function EventStream({ events }: { events: EventRow[] }) {
  return <div className="stream-list" role="log" aria-label={t("stream.aria")}>
    {events.length === 0 && <p className="empty">{t("stream.empty")}</p>}
    {events.map((event) => <div key={event.id} className={`stream-row ${event.level.toLowerCase()}`}>
      <time dateTime={event.at} title={event.at ? fmtTime(event.at) : undefined}>{event.time}</time><span className="stream-level">{event.level}</span>
      <span title={event.agent}>{event.agent}</span><span title={event.message}>{event.message}</span>
    </div>)}
  </div>;
}
