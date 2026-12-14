/** RuntimePage 전용 API 경로 빌더와 응답 타입.
 *  useApi는 경로 문자열만 받으므로 여기서는 경로만 만든다.
 *
 *  런타임 전용 run 목록 엔드포인트는 없다 — create_runtime_run이 관제
 *  runs 테이블에 origin='runtime'으로 투영하므로 목록은 기존
 *  /api/v1/runs를 재사용하고, 클라이언트 측에서 client_name 접두사
 *  'runtime:'로 런타임 행만 골라낸다(model.ts isRuntimeRun). */

export interface RuntimeAgent {
  id: string;
  name: string;
  description: string | null;
  model: string | null;
  /** JSON 텍스트 또는 이미 파싱된 배열 — model.ts agentToolNames가 정규화. */
  tools: unknown;
  step_budget: number | null;
  memory_policy: string | null;
  /** sqlite는 0/1 정수, PG는 bool로 올 수 있다. */
  enabled: number | boolean | null;
  version: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface RuntimeSession {
  id: string;
  agent_id: string | null;
  title: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export const RUNTIME_LIMIT = 50;
export const RUNTIME_POLL_MS = 15000;

export const runtimeApi = {
  agents(params: { cursor?: string; enabled?: string; limit?: number } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? RUNTIME_LIMIT) });
    if (params.cursor) query.set("cursor", params.cursor);
    if (params.enabled) query.set("enabled", params.enabled);
    return `/api/v1/runtime/agents?${query.toString()}`;
  },
  sessions(params: { agentId?: string; cursor?: string; limit?: number } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? RUNTIME_LIMIT) });
    if (params.cursor) query.set("cursor", params.cursor);
    if (params.agentId) query.set("agent_id", params.agentId);
    return `/api/v1/runtime/sessions?${query.toString()}`;
  },
  /** 런타임 전용 runs 목록 — 반환 항목은 RunView. */
  runs(params: { status?: string; sessionId?: string; cursor?: string; limit?: number } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? RUNTIME_LIMIT) });
    if (params.status) query.set("status", params.status);
    if (params.sessionId) query.set("session_id", params.sessionId);
    if (params.cursor) query.set("cursor", params.cursor);
    return `/api/v1/runtime/runs?${query.toString()}`;
  },
  /** run의 step events — llm_call/tool_call/tool_result/approval_request 등. */
  runEvents(runId: string, limit = RUNTIME_LIMIT): string {
    return `/api/v1/runtime/runs/${encodeURIComponent(runId)}/events?limit=${limit}`;
  },
  /** runtime session의 최신 run events. */
  sessionEvents(sessionId: string, limit = RUNTIME_LIMIT): string {
    return `/api/v1/runtime/sessions/${encodeURIComponent(sessionId)}/events?limit=${limit}`;
  },
};
