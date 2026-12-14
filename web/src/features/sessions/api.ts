/** SessionsPage 전용 API 경로 빌더와 응답 타입. */

export interface SessionView {
  id: string;
  agent_id: string | null;
  external_session_id: string | null;
  title?: string | null;
  project_id: string | null;
  client_name: string | null;
  display_name: string | null;
  machine_id: string | null;
  status: string;
  run_count: number | null;
  started_at: string | null;
  ended_at: string | null;
  created_at: string;
  updated_at: string;
}

export const SESSIONS_LIMIT = 50;
export const SESSIONS_POLL_MS = 15000;

export const sessionsApi = {
  list(params: { status?: string; clientName?: string; cursor?: string; limit?: number } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? SESSIONS_LIMIT) });
    if (params.status) query.set("status", params.status);
    if (params.clientName) query.set("client_name", params.clientName);
    if (params.cursor) query.set("cursor", params.cursor);
    return `/api/v1/sessions?${query.toString()}`;
  },
  /** runs의 session_id 필터는 외부/내부 id 모두 허용 — 외부 id 우선으로 호출부가 키를 만든다. */
  runsForSession(sessionKey: string, limit = SESSIONS_LIMIT): string {
    const query = new URLSearchParams({ limit: String(limit) });
    if (sessionKey) query.set("session_id", sessionKey);
    return `/api/v1/runs?${query.toString()}`;
  },
};

/** GET /api/v1/conversations/turns 항목 (docs/conversation-read-v1.json). */
export interface ConversationTurnView {
  id: string;
  agent_session_id: string;
  turn_no: number;
  status: string;
  occurred_at: string;
  updated_at: string;
  session_title: string;
  client_name: string;
  machine_id: string;
  user_text: string;
  commentary_text: string;
  final_answer_text: string;
}

export interface ConversationTurnPage {
  items: ConversationTurnView[];
  next_cursor: string | null;
  restricted: boolean;
}

export const conversationsApi = {
  /** 세션 모드 — turn_no 오름차순 본문 전체. sessionId는 내부 agent_session id. */
  session(sessionId: string, cursor?: string, limit = 50): string {
    const query = new URLSearchParams({ session_id: sessionId, limit: String(limit) });
    if (cursor) query.set("cursor", cursor);
    return `/api/v1/conversations/turns?${query.toString()}`;
  },
  /** 최근 모드 — 조직 최근 턴(본문 미리보기). */
  recent(limit = 10): string {
    return `/api/v1/conversations/turns?limit=${limit}`;
  },
};
