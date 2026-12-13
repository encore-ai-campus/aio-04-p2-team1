/** 로컬 스킬 매니저 API 경로 빌더·요청/응답 타입.
 *  spec 010 계약 기준 — GET /api/v1/skills(목록),
 *  POST /api/v1/skills/ops(op 큐잉), GET /api/v1/skills/op/{id}(상태 폴링).
 *  op 실행은 수집기가 비동기로 수행하므로 생성 즉시 결과가 아니라
 *  op 상태를 폴링해 확인한다. */

import { apiGet, apiPost } from "../../api/client";

/* ---------------- 응답 타입 ---------------- */

export interface SkillSource {
  id: string;
  path?: string;
  reachable?: boolean;
  skill_count?: number;
  disabled_count?: number;
  machine_id?: string;
  machine_name?: string;
  synced_at?: string;
}

export interface SkillInspection {
  state: "uninspected" | "no_findings" | "partial" | "risk";
  uninspected_reason: "not_reported" | "unavailable" | "stale" | null;
  risk: "low" | "medium" | "high" | "critical" | null;
  completeness: "complete" | "partial" | null;
  finding_count: number | null;
}
export interface SkillDuplicate {
  basis: string; group_id: string; size: number;
  members?: {machine_id:string;source_id:string;name:string;enabled:boolean}[];
  members_truncated?: boolean;
}
export interface SkillReview {
  required: boolean;
  reasons?: string[];
  decision?: { id?: string; decision: "keep" | "dismiss" | (string & {}); decided_by?: string; decided_at?: string } | null;
}
export interface SkillIntegrity {
  state: "matches_catalog" | "matches_upstream" | "diverged_upstream" | "modified" | "no_reference";
  basis: string;
  contract?: string;
}
/** skill-integrity-v2 — 상류 차원 판정(docs/skill-integrity-v2.json).
 *  증거가 없어도 서버는 항상 이 블록을 준다(state=no_evidence). */
export interface SkillUpstream {
  state: "matches" | "diverged" | "no_upstream_skill" | "pending" | "failed" | "unsupported_host" | "no_local_digest" | "no_evidence";
  evidence?: string;
  host?: string;
  repo?: string;
  commit?: string;
  subpath?: string;
  failure?: string;
  verified_at?: string | null;
}
export interface SkillTranslation {
  state?: string;
  basis?: string;
  text?: string | null;
  reason?: string | null;
}
export interface SkillItem {
  inspection?: SkillInspection;
  review?: SkillReview;
  integrity?: SkillIntegrity;
  upstream?: SkillUpstream;
  duplicate?: SkillDuplicate | null;
  translations?: { en?: SkillTranslation | null; zh?: SkillTranslation | null };
  korean?: {
    state: string; basis: "none" | "generated" | "asset_match" | "original_korean";
    description_ko?: string | null; reason?: string | null; review_status?: string;
    generation?: {status: string; request_id?: string} | null;
    match_basis?: string; matched_asset_id?: string;
  };
  id?: string;
  machine_id?: string;
  source_id: string;
  name: string;
  relpath?: string;
  enabled?: boolean;
  description?: string;
  version?: string;
  allowed_tools?: string[];
  frontmatter?: Record<string, unknown> | null;
  file_count?: number;
  size_bytes?: number;
  mtime?: string;
  has_skill_md?: boolean;
  parse_error?: string | null;
  machine_name?: string;
  /** machines.owner_user_id의 읽기 전용 복사 — UI 힌트이며 권한 판정은 서버가 한다. */
  owner_user_id?: string;
  package_sha256?: string;
  license?: string;
  /** GitHub에서 수집된 라이선스 — 표시 전용. 수집기 선언(license)을 덮어쓰지 않는다. */
  github_license?: string | null;
  github_repo?: string | null;
  /** radar 주기 검색에서 수집된 GitHub 정보 — 표시 전용. */
  radar_description?: string | null;
  radar_summary?: string | null;
  radar_topics?: string[];
  radar_stars?: number;
  package_identity?: string;
  asset_match_basis?: string;
  asset_matches?: { asset_id: string; version_id: string; name?: string; source_ref?: string; license_state?: string | null }[];
  asset_matches_truncated?: boolean;
}

export interface SkillsResponse {
  sources?: SkillSource[];
  items?: SkillItem[];
  ops_pending?: number;
}

export type SkillOpStatus = "queued" | "running" | "done" | "failed" | (string & {});

export interface SkillOpRecord {
  id?: number | string;
  op?: string;
  status?: SkillOpStatus;
  result?: { content?: string } & Record<string, unknown> | null;
  error?: string | null;
  machine_id?: string;
  payload?: Record<string, unknown>;
  created_at?: string;
  completed?: boolean;
  completion_state?: string;
  inventory_state?: string;
  recovery_status_request?: { op: string; machine_id: string; payload: { source_id: string; operation_id?: string | number; backup_id?: string } };
}

export interface SkillHistoryResponse {
  items?: SkillOpRecord[];
  next_cursor?: string | null;
}

export interface SkillsListParams {
  machineId?: string;
  q?: string;
  source?: string;
  /** 서버가 machines.owner_user_id로 필터한다. UI는 user_id를 보낸다. */
  userId?: string;
  /** user_id와 함께 쓰일 수 있는 대체 식별자 — user_id가 우선한다. */
  email?: string;
  /** all | true | false — "all"이면 파라미터 생략. */
  enabled?: string;
  /** 캐시 버스터 — ops_pending 폴링 틱. */
  refreshTick?: number;
}

/* ---------------- op 종류 ---------------- */

export type SkillOpType =
  | "set_enabled"
  | "read_file"
  | "write_file"
  | "install_git"
  | "upload"
  | "uninstall"
  | "recovery_status"
  | "restore";

export type SkillOpPayload = Record<string, unknown>;

export const skillsApi = {
  list(params: SkillsListParams = {}): string {
    const query = new URLSearchParams();
    if (params.q?.trim()) query.set("q", params.q.trim());
    if (params.source) query.set("source", params.source);
    if (params.machineId) query.set("machine_id", params.machineId);
    if (params.userId?.trim()) query.set("user_id", params.userId.trim());
    if (params.email?.trim()) query.set("email", params.email.trim());
    if (params.enabled && params.enabled !== "all") query.set("enabled", params.enabled);
    if (params.refreshTick) query.set("_r", String(params.refreshTick));
    const qs = query.toString();
    return `/api/v1/skills${qs ? `?${qs}` : ""}`;
  },
  /** POST 경로 — 본문은 {op, payload}. */
  opsPath(): string {
    return "/api/v1/skills/ops";
  },
  op(opId: number | string): string {
    return `/api/v1/skills/op/${encodeURIComponent(String(opId))}`;
  },
  history(machineId = "", cursor = ""): string {
    const query = new URLSearchParams({ limit: "20" });
    if (machineId) query.set("machine_id", machineId);
    if (cursor) query.set("cursor", cursor);
    return `/api/v1/skills/history?${query}`;
  },
};

export function skillOpSettled(op: SkillOpRecord): boolean {
  return op.status === "failed" || op.completed === true;
}

/** 로컬 실행 성공과 인벤토리 관측 완료를 구분한다. */
export async function waitSkillOp(
  id: number | string, signal: AbortSignal, onUpdate?: (op: SkillOpRecord) => void,
): Promise<SkillOpRecord> {
  for (;;) {
    signal.throwIfAborted();
    try {
      const op = await getSkillOp(id, signal);
      onUpdate?.(op);
      if (skillOpSettled(op)) return op;
    } catch (error) {
      signal.throwIfAborted();
      // 일시적인 통신 실패는 실행 실패가 아니다. 변경 요청 없이 상태 조회만 재시도한다.
      if (error instanceof Error && "status" in error && typeof error.status === "number"
        && error.status >= 400 && error.status < 500) throw error;
    }
    await new Promise<void>((resolve, reject) => {
      const abort = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
      const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, 3000);
      signal.addEventListener("abort", abort, { once: true });
      if (signal.aborted) abort();
    });
  }
}

/** op 큐잉 — payload.machine_id는 실행 대상 머신으로 서버 최상위
 *  필드(machine_id)로 분리해 보낸다(페이로드 검증 스키마와 분리). */
export async function createSkillOp(
  op: SkillOpType,
  payload: SkillOpPayload,
): Promise<SkillOpRecord> {
  const { machine_id, ...rest } = payload as Record<string, unknown>;
  const res = await apiPost<{ op?: SkillOpRecord } & SkillOpRecord>(
    skillsApi.opsPath(),
    { op, machine_id: machine_id ?? "", payload: rest },
  );
  return res.op ?? res;
}

/** op 상태 1회 조회 — 폴링 루프는 waitSkillOp가 담당.
 *  signal은 언마운트/취소 시 진행 중 요청을 끊는 데 쓴다. */
export async function getSkillOp(opId: number | string, signal?: AbortSignal): Promise<SkillOpRecord> {
  const res = await apiGet<{ op?: SkillOpRecord } & SkillOpRecord>(skillsApi.op(opId), undefined, signal);
  return res.op ?? res;
}



