/** MonitorPage 전용 API 경로. 세 엔드포인트 모두 limit=200 고정 수집 후
 *  클라이언트 측에서 기간 필터·집계한다(from/to 파라미터가 없음). */

export const MONITOR_POLL_MS = 30000;
export const MONITOR_LIMIT = 200;

export const monitorApi = {
  runs(): string {
    return `/api/v1/runs?limit=${MONITOR_LIMIT}`;
  },
  agents(): string {
    return `/api/v1/agents?limit=${MONITOR_LIMIT}`;
  },
  events(): string {
    return `/api/v1/events?limit=${MONITOR_LIMIT}`;
  },
};
