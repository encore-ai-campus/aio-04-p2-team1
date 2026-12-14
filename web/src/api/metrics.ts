import { useApi, type ApiState } from "./hooks";
import { useEventStream, type ObservabilityEvent } from "../hooks/useEventStream";

/** 목록 응답의 수집 메타 — 서버는 runs/events만 내려준다(다른 목록은 없음). */
export interface PageMeta {
  total: number;
  shown: number;
  limit: number;
  last_observed_at?: string | null;
  last_received_at?: string | null;
}
export interface Page<T> { items: T[]; next_cursor: string | null; meta?: PageMeta }
export interface Agent {
  id: string;
  display_name: string;
  client_name: string;
  /** 프로바이더 계열(anthropic/openai/google…). API는 이미 내려준다. */
  provider_family?: string | null;
  model_label: string | null;
  response_model: string | null;
  surface?: string | null;
  last_observed_model?: string | null;
  model_observed_at?: string | null;
  connection_state: string;
  runtime_state?: "running" | "stopped" | "unknown";
  runtime_observed_at?: string | null;
  reported_work_status: string | null;
  machine_id?: string | null;
}
export interface Run {
  id: string;
  external_run_id: string | null;
  session_id: string | null;
  session_external_id: string | null;
  client_name: string | null;
  agent_id: string | null;
  machine_id?: string | null;
  requested_model?: string | null;
  response_model?: string | null;
  /** 수집기가 관측한 추론 강도(low|medium|high). 미관측이면 null. */
  reasoning_effort?: string | null;
  status: string;
  created_at: string;
  updated_at: string;
  last_observed_at: string | null;
  /** 연결된 세션의 ended_at — run 상태와 별개로 세션 종료 여부를 보여준다. */
  session_ended_at?: string | null;
}

export const terminal = new Set(["completed", "failed", "cancelled"]);
export const active = new Set(["running", "waiting_input", "waiting_approval"]);

export interface SuccessStats {
  /** completed / (completed + failed). 결과 보고가 없으면 null(null≠0). */
  success: number | null;
  reported: number;
  total: number;
  cancelled: number;
  /** 세션은 종료됐지만 run 상태는 terminal이 아닌 건 — 결과 미보고. */
  sessionEndedOpen: number;
}


/** 팀원 필터 — memberMachineIds가 null이면 무필터, 세트(빈 세트 포함)면
 *  machine_id가 그 세트에 든 항목만 통과시킨다. MonitorPage의 filterByUser와
 *  같은 의미론 — 팀원이 머신을 하나도 소유하지 않으면(빈 세트) 데이터는 없다. */
export function filterByMemberMachines<T extends { machine_id?: string | null }>(
  items: T[],
  memberMachineIds: ReadonlySet<string> | null | undefined,
): T[] {
  if (memberMachineIds == null) return items;
  return items.filter((item) => item.machine_id != null && memberMachineIds.has(item.machine_id));
}

/** 성공률은 "결과가 보고된 run"(completed/failed)만 분모로 센다.
 *  cancelled와 세션 종료 후 미보고 run은 성공/실패 데이터가 아니므로
 *  분모에서 빼되 별도 커버리지로 노출한다. complete=false면(페이지가
 *  잘렸으면) 분모가 전체가 아니므로 비율을 내지 않는다. */
export function successStats(runs: Run[], complete: boolean): SuccessStats {
  const reported = runs.filter((run) => run.status === "completed" || run.status === "failed");
  const completed = reported.filter((run) => run.status === "completed").length;
  return {
    success: complete && reported.length > 0 ? completed / reported.length : null,
    reported: reported.length,
    total: runs.length,
    cancelled: runs.filter((run) => run.status === "cancelled").length,
    sessionEndedOpen: runs.filter((run) => run.session_ended_at && !terminal.has(run.status)).length,
  };
}

export function useDashboardMetrics(live: boolean, hours: number, enabled = true, machineId = "", memberMachineIds?: ReadonlySet<string> | null) {
  const poll = live ? 15000 : false;
  // 대시보드가 보이지 않는 뷰에서는 폴링·SSE를 모두 끈다(null path → useApi 비활성).
  const path = (p: string) => (!enabled ? null : p);
  const mid = machineId ? `&machine_id=${encodeURIComponent(machineId)}` : "";
  const agents = useApi<Page<Agent>>(path(`/api/v1/agents?limit=200${mid}`), poll);
  const runs = useApi<Page<Run>>(path(`/api/v1/runs?limit=200${mid}`), poll);
  const history = useApi<Page<ObservabilityEvent>>(path(`/api/v1/events?limit=200${mid}`), poll);
  const streamPath = machineId
    ? `/api/v1/events/stream?machine_id=${encodeURIComponent(machineId)}`
    : undefined;
  const stream = useEventStream(streamPath, {
    // 이력 폴링 한 번 실패했다고 정상 SSE까지 끊지 않는다 — error는 polling이
    // 회복할 때까지 data를 유지한다.
    enabled: enabled && live && Boolean(history.data),
    initialCursor: history.data?.items?.[0]?.receive_cursor ?? 0,
  });
  const cutoff = Date.now() - hours * 3600000;
  const recentRuns = (runs.data?.items ?? []).filter((run) =>
    active.has(run.status) || run.status === "queued" || Date.parse(run.last_observed_at || run.updated_at) >= cutoff,
  );
  const events = history.data ? [...new Map([
    ...(history.data?.items ?? []),
    ...stream.events,
  ].map((event) => [event.receive_cursor, event])).values()]
    .filter((event) => Date.parse(event.occurred_at || event.received_at) >= cutoff)
    .sort((a, b) => b.receive_cursor - a.receive_cursor) : [];

  // 팀원 필터 — machine_id 서버 필터와 별개로 클라이언트에서 소유권 세트로 좁힌다.
  // 서버가 owner 필터를 지원하지 않아서 최근 수집 페이지(각 최대 200건) 안에서의
  // 필터라는 한계는 MonitorPage와 같다.
  const memberActive = memberMachineIds != null;
  const wrapPage = <T extends { machine_id?: string | null }>(state: ApiState<Page<T>>): ApiState<Page<T>> => {
    if (!memberActive || !state.data) return state;
    return { ...state, data: { ...state.data, items: filterByMemberMachines(state.data.items, memberMachineIds) } };
  };
  const filteredAgents = wrapPage(agents);
  const filteredRuns = wrapPage(runs);
  const filteredRecent = filterByMemberMachines(recentRuns, memberMachineIds);
  const filteredEvents = memberActive ? events.filter((e) => {
    const mid = (e as { machine_id?: string | null }).machine_id;
    return mid != null && memberMachineIds.has(mid);
  }) : events;
  // history/stream은 원본 그대로다 — 현재 소비처는 status/error만 읽고 콘텐츠는
  // 필터된 events를 쓴다. data.history.items를 쓰는 새 소비처가 생기면 여기도 필터해야 한다.
  return { agents: filteredAgents, runs: filteredRuns, recentRuns: filteredRecent, events: filteredEvents, history, stream };
}
