import { ApiError, apiErrorInfo } from "../../api/client";
import { labelMap, t } from "../../i18n";
import type {
  CollectorSourceStatus,
  CollectorStatus,
  Machine,
  MachineDraft,
  WriteMessage,
} from "./api";

/** InfraPage 순수 로직 — 쓰기 에러 문구, 상태/유형 매핑, 편집 draft 계산. */

export function writeMessage(error: unknown, fallback: string): WriteMessage {
  const info = apiErrorInfo(error, {
    conflict: t("infra.err.conflict"),
    forbidden: t("infra.err.forbidden"),
    auth: t("infra.err.auth"),
    fallback,
  });
  if (info.kind !== "other") return { status: info.status, text: info.text };
  // 이 페이지는 422/404 등 나머지 상태도 상태코드+HTTP 표기로 구분한다.
  const suffix = t("infra.err.network", { fallback });
  return error instanceof ApiError
    ? { status: info.status, text: `${fallback} (HTTP ${info.status})` }
    : { status: 0, text: suffix };
}

/** 06_API §2 — device_type은 자유 문자열(≤128자)이지만 문서상 구분값은 이 셋. */
export const DEVICE_TYPES = ["desktop", "mobile", "server"] as const;

export const PROJECT_STATUS_LABELS: Record<string, string> = labelMap(
  ["active", "suspended", "archived"] as const,
  "infra.projectStatus",
);

/** 프로젝트 상태 → 기존 pill 톤. */
export function projectPillClass(status: string): string {
  if (status === "active") return "running";
  if (status === "suspended") return "waiting";
  if (status === "archived") return "end";
  return "start";
}

// ---- spec 009 US3: 수집기 상태 패널 ----

export const STALENESS_LABELS: Record<string, string> = labelMap(
  ["fresh", "stale", "none"] as const,
  "infra.collector.staleness",
);

export const SOURCE_STATE_LABELS: Record<string, string> = labelMap(
  ["active", "disabled", "error", "unknown"] as const,
  "infra.collector.state",
);

/** 서버 계산 staleness → pill 톤. fresh=정상, stale=지연, none=장기 미보고
 *  (사실상 오프라인 — danger). */
export function stalenessPillClass(staleness: string | null | undefined): string {
  if (staleness === "fresh") return "running";
  if (staleness === "stale") return "stale";
  return "danger";
}

/** 소스 state → pill 톤. */
export function sourceStatePillClass(state: string | null | undefined): string {
  if (state === "active") return "running";
  if (state === "error") return "danger";
  if (state === "disabled") return "end";
  return "start";
}

/** 알려진 소스 표시 순서 — 계약의 5종 순서를 우선하고 나머지는 뒤에 알파벳순. */
const SOURCE_ORDER = ["claude", "codex", "gemini", "devin", "local_agent"] as const;

export interface CollectorSourceRow {
  key: string;
  state: string;
  sessions: number | null;
  lastError: string | null;
}

/** collector_status.sources → 렌더용 행 목록(소스 순서 정렬·결측 필드 정규화). */
export function collectorSourceRows(
  sources: Record<string, CollectorSourceStatus> | null | undefined,
): CollectorSourceRow[] {
  if (!sources) return [];
  const rank = (key: string) => {
    const i = (SOURCE_ORDER as readonly string[]).indexOf(key);
    return i === -1 ? SOURCE_ORDER.length : i;
  };
  return Object.entries(sources)
    .map(([key, v]) => ({
      key,
      state: typeof v?.state === "string" && v.state ? v.state : "unknown",
      sessions: typeof v?.sessions === "number" ? v.sessions : null,
      lastError: typeof v?.last_error === "string" && v.last_error ? v.last_error : null,
    }))
    .sort((a, b) => rank(a.key) - rank(b.key) || a.key.localeCompare(b.key));
}

/** 스냅샷 존재 여부 — collector_status가 null이면 패널은 '미등록' 안내만 표시. */
export function hasCollectorStatus(status: CollectorStatus | null | undefined): boolean {
  return status != null;
}

export function deviceTypeOptions(current: string): string[] {
  return current && !(DEVICE_TYPES as readonly string[]).includes(current)
    ? [...DEVICE_TYPES, current]
    : [...DEVICE_TYPES];
}

export function scopeLabel(
  projectScope: string[],
  projectNames: Map<string, string>,
): string {
  if (!projectScope.length) return "–";
  return projectScope.map((id) => projectNames.get(id) ?? id).join(", ");
}

/** PATCH는 active 프로젝트만 허용(_validate_project_ids) — 비활성은
 *  선택지에서 제외하되 이름 매핑에는 남겨 기존 scope 표시를 유지한다.
 *  activeProjectIds가 null이면 프로젝트 목록 미로드 — 원래 범위를 유지한다. */
export function editDraftFor(
  machine: Machine,
  activeProjectIds: Set<string> | null,
): { draft: MachineDraft; stripped: number } {
  const kept = activeProjectIds
    ? machine.project_scope.filter((id) => activeProjectIds.has(id))
    : [...machine.project_scope];
  const stripped = machine.project_scope.length - kept.length;
  return {
    draft: {
      name: machine.name,
      os: machine.os,
      os_version: machine.os_version,
      device_type: machine.device_type || "desktop",
      project_ids: kept,
    },
    stripped,
  };
}
