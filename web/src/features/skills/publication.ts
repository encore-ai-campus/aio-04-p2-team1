import { ApiError } from "../../api/client";
import { t } from "../../i18n";
import type { KoreanContentResponse } from "../radar/api";

export interface SkillVersion { id: string; source_ref?: string; content_hash?: string }
export interface SkillAsset {
  id: string; name: string; asset_type: string; description_ko?: string | null;
  asset_version_id?: string; latest_version?: SkillVersion | null; versions?: SkillVersion[];
  service_catalog_eligible?: boolean; registration_state?: string;
}
export interface ReviewLink {
  id: string; asset_id: string; asset_version_id: string; radar_repo?: string;
  skill_path?: string; commit_sha?: string; package_sha256?: string;
  association_status?: string; radar_snapshot_changed?: boolean;
}
export interface ReviewEvidence {
  id?: string; kind?: string; decision?: string; note?: string; created_by?: string;
  created_at?: string; expires_at?: string; metadata_json?: string;
}
export interface EvidenceState {
  state?: string; record_id?: string; scope?: string; contract?: string; expires_at?: string;
}
export interface SkillCandidate {
  asset_id: string; version_id: string; name?: string; exact_duplicate?: boolean | null;
  functional_duplicate?: string; source_ref?: string;
  channels?: { keyword?: { raw_score?: number } };
}
export interface SkillReview {
  asset_id: string; asset_version_id: string; source_ref?: string; archive_sha256?: string;
  package?: { package_sha256?: string; policy?: string } | null;
  registration_state?: string; service_catalog_eligible?: boolean;
  registration_block_reasons?: string[]; missing_review_conditions?: string[];
  review_readiness?: string; review_evidence?: Record<string, EvidenceState>;
  radar_links?: ReviewLink[]; evidence_history?: ReviewEvidence[];
  scan_history?: { id: string; status?: string; risk?: string; completeness?: string; content_hash?: string }[];
  candidates?: { status?: string; items?: SkillCandidate[]; truncated?: boolean; unavailable_reason?: string };
  korean_content?: KoreanContentResponse;
}
export interface EvidenceResponse {
  asset_version_id: string; policy_version: string; states?: Record<string, EvidenceState>;
  history?: ReviewEvidence[]; registration_state?: string; service_catalog_eligible?: boolean;
}
export interface SkillAssetPage { items?: SkillAsset[]; next_cursor?: string | null; collection_scope?: string }
const query = (params: Record<string, string>) => new URLSearchParams(params).toString();
export const publicationApi = {
  list(catalog: boolean, cursor = "") {
    const params: Record<string, string> = catalog ? { service_catalog: "true" } : { type: "skill", limit: "20" };
    if (!catalog && cursor) params.cursor = cursor;
    return `/api/v1/assets?${query(params)}`;
  },
  asset(id: string) { return `/api/v1/assets/${encodeURIComponent(id)}`; },
  review(id: string, version: string) {
    return `/api/v1/assets/${encodeURIComponent(id)}/review?${query({ version_id: version, method: "keyword", limit: "6" })}`;
  },
  evidence(id: string, version: string) {
    return `/api/v1/assets/${encodeURIComponent(id)}/review-evidence?${query({ version_id: version })}`;
  },
  postEvidence(id: string) { return `/api/v1/assets/${encodeURIComponent(id)}/review-evidence`; },
  links(repo: string) { return `/api/v1/radar/review-assets?${query({ repo })}`; },
};
export const SHA256 = /^[a-f0-9]{64}$/i;
export function skillUiError(error: unknown): string {
  if (!(error instanceof ApiError)) return t("skillFlow.errorNetwork");
  const codes = new Set(["version_evidence_mismatch", "approval_prerequisites_missing", "package_hash_mismatch",
    "skill_registration_blocked", "approval_expired", "approval_invalid", "source_evidence_required", "inspection_required"]);
  return error.code && codes.has(error.code) ? t(`skillFlow.error.${error.code}`)
    : error.status === 401 ? t("skillFlow.error401") : error.status === 403 ? t("skillFlow.error403")
    : error.status === 404 ? t("skillFlow.error404") : error.status === 409 ? t("skillFlow.error409")
    : error.status === 422 ? t("skillFlow.error422") : t("skillFlow.errorNetwork");
}
export function stateLabel(state?: string): string {
  const known = new Set(["blocked", "review_ready", "approved", "rejected", "needs_review", "expired", "stale_binding", "invalid_expiry", "missing"]);
  return t(`skillFlow.state.${known.has(state ?? "") ? state : "missing"}`);
}
export function blockLabel(reason: string): string {
  const known = new Set(["service_approval_unavailable", "security_review_required", "license_review_required",
    "package_integrity_unverified", "full_commit_required", "source_provenance_unverified", "service_publication_disabled",
    "publication_policy_disabled", "approval_scope_invalid", "target_exists", "backup_integrity_unverified", "manual_reconciliation_required"]);
  return known.has(reason) ? t(`skillFlow.block.${reason}`) : `${t("skillFlow.otherReason")}: ${reason}`;
}
