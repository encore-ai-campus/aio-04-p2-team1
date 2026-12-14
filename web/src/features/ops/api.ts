/** OperationsPage 전용 API 경로 빌더.
 *  타입(OperationListItem/OperationDetail 등)은 api/types.ts 공유본을 사용. */

export const OPS_POLL_MS = 15000;
export const OPS_LIST_LIMIT = 100;

export const opsApi = {
  /** _r은 쓰기 동작 후 즉시 재조회를 위한 더미 파라미터 — 서버는 알 수 없는
   *  쿼리 파라미터를 무시한다. 파라미터 순서(limit→_r→status→action)를 유지한다. */
  list(params: { status?: string; action?: string; limit?: number; tick?: number } = {}): string {
    const query = new URLSearchParams({
      limit: String(params.limit ?? OPS_LIST_LIMIT),
      _r: String(params.tick ?? 0),
    });
    if (params.status) query.set("status", params.status);
    if (params.action) query.set("action", params.action);
    return `/api/v1/operations?${query.toString()}`;
  },
  detail(id: string, tick: number): string {
    return `/api/v1/operations/${encodeURIComponent(id)}?_r=${tick}`;
  },
  scan(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/scan`;
  },
  approvalRequests(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/approval-requests`;
  },
  apply(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/apply`;
  },
  cancel(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/cancel`;
  },
  rollback(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/rollback`;
  },
  retry(id: string): string {
    return `/api/v1/operations/${encodeURIComponent(id)}/retry`;
  },
};
