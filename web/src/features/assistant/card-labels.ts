import { t } from "../../i18n";
const codes = new Set([
  "skill_frontmatter","generated","asset_match","original_korean","uninspected","no_findings","risk","partial",
  "not_reported","unavailable","stale","low","medium","high","critical","unknown","complete",
  "keyword_contains","keyword_bm25f","blocked","ready_for_consent_screen","enabled","disabled","verified","not_verified",
  "operator_required","personal_install_disabled","unsupported_capability","not_imported","source_not_allowed","source_unavailable",
  "target_exists","scan_required","scan_pending","scan_failed","scan_stale","risk_blocked","not_found","not_a_skill",
  "package_unavailable","invalid_skill_name","valid","used","expired","collector_required","machine_not_found","machine_required",
  "not_found_in_own_machines","not_found_for_requester","unparsable_result",
  "collector_offline","connection_expired","machine_not_registered","permission_denied","lookup_failed",
  "candidates_not_requested","candidates_not_ready","candidate_not_found","empty","truncated","error",
]);
export function cardCodeLabel(value: unknown): unknown {
  return typeof value === "string" && codes.has(value) ? t(`inlineSkill.code.${value}`) : value;
}
export function operationCodeLabel(value: unknown): unknown {
  if(typeof value !== "string")return value;
  const key=`ops.status.${value}`,label=t(key);
  return label === key ? value : label;
}
