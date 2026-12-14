/** 페이지 컴포넌트가 공유하는 API 응답 타입.
 *
 * Page<T>는 ./metrics의 것을 재사용한다(재정의 금지).
 * 주의: hooks/useEventStream의 ObservabilityEvent는 SSE 스트림 페이로드
 * 형태(필드 non-null, created_at 없음)라 EventView와 모양이 달라 별도 유지.
 */
export type { Page } from "./metrics";

/** GET /api/v1/runs 항목/상세의 run 객체 — RunsPage 정의를 superset으로 채택. */
export interface RunView {
  id: string;
  session_id: string | null;
  session_external_id: string | null;
  session_title?: string | null;
  external_run_id: string | null;
  snapshot_id: string | null;
  project_id: string | null;
  agent_id: string | null;
  machine_id: string | null;
  client_name: string | null;
  requested_model: string | null;
  response_model: string | null;
  reasoning_effort?: string | null;
  model_evidence: string | null;
  status: string;
  /** GET /api/v1/runs 목록 전용 — 투영된 작업 진행. 미수집이면 null, 상세/구 응답에서는 absent. */
  task_progress?: { done: number; total: number } | null;
  last_source_epoch: string | null;
  last_source_sequence: number | null;
  last_observed_at: string | null;
  version: number | null;
  created_at: string;
  updated_at: string;
}

/** GET /api/v1/events 항목 — RunsPage 정의를 superset으로 채택
 *  (MonitorPage는 이 중 일부 필드만 읽는다). */
export interface EventView {
  id: string;
  event_id: string | null;
  connector_id: string | null;
  machine_id?: string | null;
  type: string;
  occurred_at: string | null;
  received_at: string | null;
  receive_cursor: number;
  session_id: string | null;
  run_id: string | null;
  resolved_session_id: string | null;
  resolved_run_id: string | null;
  source_epoch: string | null;
  source_sequence: number | null;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface OperationListItem {
  id: string;
  organization_id?: string;
  action: string;
  asset_version_id?: string;
  merge_proposal_id?: string;
  parent_operation_id?: string;
  plan_hash: string;
  status: string;
  version: number | null;
  created_by?: string;
  created_at: string | null;
  updated_at?: string | null;
  expected_snapshot_id?: string;
  target_count?: number;
}

/** OperationsPage의 풍부한 형태를 superset으로 채택. */
export interface OperationTarget {
  id: string;
  machine_id: string;
  client_id: string;
  project_id: string;
  scope: string;
  expected_snapshot_id?: string;
  expected_configuration_hash?: string;
  status: string;
  before_ref: string;
  after_ref: string;
  result?: unknown;
  created_at?: string | null;
}

export interface ScanBrief {
  id: string;
  status: string;
  risk: string;
  completeness: string;
  rule_version: string;
  created_at: string | null;
}

export interface ScopeSnapshotTarget {
  machine_id?: string;
  client_id?: string;
  project_id?: string;
  scope?: string;
}

export interface ScopeSnapshot {
  action?: string;
  asset_type?: string;
  content_hash?: string;
  plan_hash?: string;
  targets?: ScopeSnapshotTarget[];
}

/** 서버 approval 응답의 superset. */
export interface Approval {
  id: string;
  organization_id?: string;
  operation_id: string;
  purpose: string;
  plan_hash: string;
  expected_version: number | null;
  decision: string;
  requested_by: string;
  decided_by: string;
  expires_at: string;
  decided_at: string | null;
  scope_snapshot: ScopeSnapshot | null;
  created_at: string | null;
  updated_at?: string | null;
}

export interface OperationDetail extends OperationListItem {
  approvals: Approval[];
  targets: OperationTarget[];
  scan: ScanBrief | null;
  recovery: { supported: boolean };
}
