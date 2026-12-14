import { ApiError, apiErrorInfo } from "../../api/client";
import { labelMap, t } from "../../i18n";
import type { Approval } from "../../api/types";

/** OperationsPage 순수 로직 — 상태/액션 라벨·톤 매핑, 전이 게이트,
 *  승인 필터, 에러 문구 매핑. */

export const OPERATION_STATUSES = [
  "planned",
  "scanning",
  "awaiting_approval",
  "applying",
  "verifying",
  "completed",
  "blocked",
  "failed",
  "rollback_pending",
  "rolled_back",
  "partial",
  "cancelled",
] as const;

export const STATUS_LABELS: Record<string, string> = labelMap(
  OPERATION_STATUSES,
  "ops.status",
);

export const ACTION_LABELS: Record<string, string> = labelMap(
  ["install", "remove", "enable", "disable", "disconnect", "merge_apply"] as const,
  "ops.action",
);

export const ACTIONS = Object.keys(ACTION_LABELS);

/** 상태 → 기존 pill 톤 (RunsPage 규칙 준용: terminal=보라 end, 실패=planning). */
export function statusPillClass(status: string): string {
  switch (status) {
    case "scanning":
    case "applying":
    case "verifying":
      return "running";
    case "awaiting_approval":
    case "rollback_pending":
      return "waiting";
    case "planned":
      return "start";
    case "blocked":
    case "partial":
      return "stale";
    case "failed":
      return "planning";
    case "completed":
    case "rolled_back":
    case "cancelled":
      return "end";
    default:
      return "";
  }
}

export function decisionPillClass(decision: string): string {
  if (decision === "approved") return "online";
  if (decision === "pending") return "waiting";
  return "stale";
}

// OPERATION_TRANSITIONS(services/operations.py)에서 파생한 클라이언트 측
// 게이트 — 서버가 최종 판정하므로 여기서는 '분명히 불가'한 버튼만 숨긴다.
export const CANCELLABLE = new Set([
  "planned",
  "scanning",
  "awaiting_approval",
  "applying",
  "verifying",
]);
export const RETRYABLE = new Set(["failed", "partial", "cancelled", "blocked"]);
export const TERMINAL = new Set(["completed", "rolled_back"]);

export function findApprovedApply(approvals: Approval[]): Approval | undefined {
  return approvals.find(
    (a) => a.purpose === "apply" && a.decision === "approved",
  );
}

export function canApplyOperation(
  status: string,
  approvals: Approval[],
  version: number | null | undefined,
): boolean {
  return (
    status === "awaiting_approval" &&
    findApprovedApply(approvals) != null &&
    version != null
  );
}

const CONFLICT_REASON_KEYS: Record<string, string> = {
  approval_missing: "ops.err.reason.approvalMissing",
  approval_invalid: "ops.err.reason.approvalInvalid",
  approval_expired: "ops.err.reason.approvalExpired",
  approval_decided: "ops.err.reason.approvalDecided",
  plan_hash_mismatch: "ops.err.reason.planHashMismatch",
  configuration_drift: "ops.err.reason.configurationDrift",
  scope_changed: "ops.err.reason.scopeChanged",
  version_conflict: "ops.err.reason.versionConflict",
  invalid_state: "ops.err.reason.invalidState",
  recovery_epoch_mismatch: "ops.err.reason.recoveryEpochMismatch",
  connector_revoked: "ops.err.reason.connectorRevoked",
  unsupported_capability: "ops.err.reason.unsupportedCapability",
  shared_dependency: "ops.err.reason.sharedDependency",
};

export function actionErrorMessage(err: unknown) {
  const info = apiErrorInfo(err, {
    conflict: t("ops.err.conflict"),
    forbidden: t("ops.err.forbidden"),
    auth: t("ops.err.auth"),
    invalid: t("ops.err.invalid"),
    notFound: t("ops.err.notFound"),
    fallback: t("ops.err.fallback"),
  });
  if (err instanceof ApiError && err.status === 409 && err.code) {
    const key = CONFLICT_REASON_KEYS[err.code];
    if (key) return { ...info, text: t(key) };
  }
  return info;
}
