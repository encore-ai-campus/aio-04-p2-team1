import type { EventView, RunView } from "../../api/types";

/** RunsPage 전용 API 경로 빌더와 응답 타입.
 *  useApi/apiPost는 경로 문자열만 받으므로 여기서는 경로만 만든다. */

export interface UsageRow {
  id: string;
  run_id: string;
  event_id: string;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
  estimated_cost: string | null;
  currency: string;
  pricing_version: string;
  evidence: string;
  created_at: string;
}

export interface RunConfiguration {
  snapshot_id?: string | null;
  configuration_hash?: string | null;
  machine_id?: string | null;
  observed_at?: string | null;
}

export interface RunDetail {
  run: RunView;
  session: Record<string, unknown> | null;
  agent: Record<string, unknown> | null;
  configuration: RunConfiguration;
  usage: UsageRow[];
  history: EventView[];
}

export const RUNS_LIMIT = 50;
export const RUNS_POLL_MS = 15000;

export const runsApi = {
  list(params: { status?: string; cursor?: string; limit?: number } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? RUNS_LIMIT) });
    if (params.status) query.set("status", params.status);
    if (params.cursor) query.set("cursor", params.cursor);
    return `/api/v1/runs?${query.toString()}`;
  },
  detail(id: string): string {
    return `/api/v1/runs/${encodeURIComponent(id)}`;
  },
  tasks(id: string): string {
    return `/api/v1/runs/${encodeURIComponent(id)}/tasks`;
  },
};
