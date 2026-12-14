/** AuditPage 전용 API 경로 빌더와 응답 타입. */

export interface AuditItem {
  id: string;
  organization_id: string;
  actor_type: string;
  actor_id: string;
  operation_id: string | null;
  action: string;
  decision: string;
  reason: string;
  request_id: string;
  redacted_details: Record<string, unknown> | null;
  recorded_at: string | null;
}

export const AUDIT_LIMIT = 50;
export const AUDIT_POLL_MS = 30000;

export const auditApi = {
  list(params: {
    actorType?: string;
    action?: string;
    decision?: string;
    operationId?: string;
    cursor?: string;
    refreshTick?: number;
    limit?: number;
    /** false면 서버가 heartbeat·이벤트 수집 감사(NOISE_ACTIONS)를 제외한다. */
    includeNoise?: boolean;
  } = {}): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? AUDIT_LIMIT) });
    if (params.includeNoise != null) {
      query.set("include_noise", params.includeNoise ? "1" : "0");
    }
    if (params.actorType) query.set("actor_type", params.actorType);
    if (params.action?.trim()) query.set("action", params.action.trim());
    if (params.decision?.trim()) query.set("decision", params.decision.trim());
    if (params.operationId) query.set("operation_id", params.operationId);
    if (params.cursor) query.set("cursor", params.cursor);
    // 수동 갱신용 더미 파라미터 — 백엔드는 알 수 없는 쿼리 파라미터를 무시한다.
    if (params.refreshTick) query.set("refresh", String(params.refreshTick));
    return `/api/v1/audit-logs?${query.toString()}`;
  },
};
