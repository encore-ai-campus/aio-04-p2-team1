/** InfraPage 전용 API 경로 빌더와 요청/응답 타입. */

/** spec 009 US3 — 수집기 상태 스냅샷의 소스 1종 상태. */
export interface CollectorSourceStatus {
  state?: string | null;
  sessions?: number | null;
  last_error?: string | null;
}

/** spec 009 US3 — skill_actions 큐 요약. */
export interface CollectorSkillActions {
  pending?: number | null;
  running?: number | null;
  last_error?: string | null;
}

/** GET /api/v1/machines/{id}의 collector_status — staleness는 서버 계산값. */
export interface CollectorStatus {
  agent_version?: string | null;
  reported_at?: string | null;
  sources?: Record<string, CollectorSourceStatus> | null;
  skill_actions?: CollectorSkillActions | null;
  host_label?: string | null;
  staleness?: string | null;
}

export interface Machine {
  id: string;
  organization_id: string;
  name: string;
  os: string;
  os_version: string;
  device_type: string;
  owner_user_id?: string | null;
  project_scope: string[];
  version: number | null;
  created_at: string;
  updated_at: string;
  /** 목록 요약 — 상세 스냅샷은 collector_status(상세 GET에만 존재). */
  collector_status_at?: string | null;
  staleness?: string;
  collector_status?: CollectorStatus | null;
}

export interface Project {
  id: string;
  organization_id: string;
  name: string;
  status: string;
  version: number | null;
  created_at: string;
  updated_at: string;
}

export interface WriteMessage {
  status: number;
  text: string;
}

export interface MachineDraft {
  name: string;
  os: string;
  os_version: string;
  device_type: string;
  project_ids: string[];
}

export const MACHINE_LIMIT = 50;
export const PROJECT_LIMIT = 200;
export const INFRA_POLL_MS = 30000;

export const infraApi = {
  machines(params: { cursor?: string; refresh: number; limit?: number } = { refresh: 0 }): string {
    const query = new URLSearchParams({ limit: String(params.limit ?? MACHINE_LIMIT) });
    if (params.cursor) query.set("cursor", params.cursor);
    query.set("r", String(params.refresh));
    return `/api/v1/machines?${query.toString()}`;
  },
  projects(refresh: number): string {
    const query = new URLSearchParams({ limit: String(PROJECT_LIMIT) });
    query.set("r", String(refresh));
    return `/api/v1/projects?${query.toString()}`;
  },
  machineDetail(id: string): string {
    return `/api/v1/machines/${encodeURIComponent(id)}`;
  },
  machineCreate(): string {
    return "/api/v1/machines";
  },
  projectCreate(): string {
    return "/api/v1/projects";
  },
};
