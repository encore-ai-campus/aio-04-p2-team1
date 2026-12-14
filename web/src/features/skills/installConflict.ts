import type { SkillItem } from "./api";

export interface LocalSkillTarget { machineId: string; sourceId: string; name: string }
const object = (value: unknown): Record<string, unknown> | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;

/** Read machine codes only. Human-readable error prose is not a stable API contract. */
export function isTargetExists(result: unknown): boolean {
  if (result === "target_exists") return true;
  const row = object(result);
  if (!row) return false;
  if ([row.reason, row.code, row.error_code, row.error].includes("target_exists")) return true;
  const error = object(row.error);
  return error?.code === "target_exists" || (Array.isArray(row.steps) && row.steps.some((step) => {
    const item = object(step);
    return item && [item.reason, item.code, item.error_code, item.detail].includes("target_exists");
  }));
}

export function reportedInstallName(result: unknown): string | undefined {
  const row = object(result);
  if (!row) return undefined;
  // result_refs is emitted by the existing executor; never use Asset display names.
  const refs = Array.isArray(row.result_refs) ? row.result_refs.filter((ref): ref is string => typeof ref === "string" && ref.startsWith("skill:")) : [];
  const names = [...new Set(refs.map((ref) => ref.slice(6)).filter(validName))];
  return names.length === 1 ? names[0] : undefined;
}

function validName(name: string): boolean {
  return !!name && name.length <= 255 && name !== "." && name !== ".." && !/[\\/\u0000-\u001f\u007f]/.test(name);
}
export function sameNameSkills(items: SkillItem[], machineId: string, name: string): SkillItem[] {
  return machineId && validName(name) ? items.filter((item) => item.machine_id === machineId && item.name === name) : [];
}
export function deleteConfirmationHref(target: LocalSkillTarget): string {
  return `#skills?${new URLSearchParams({ delete_machine: target.machineId, delete_source: target.sourceId, delete_name: target.name })}`;
}
export function resolveDeleteTarget(items: SkillItem[], target: LocalSkillTarget): SkillItem | null {
  const matches = sameNameSkills(items, target.machineId, target.name).filter((item) => item.source_id === target.sourceId);
  return matches.length === 1 ? matches[0] : null;
}
export function parseDeleteConfirmation(hash: string): LocalSkillTarget | null {
  if (!hash.startsWith("#skills?")) return null;
  const query = new URLSearchParams(hash.slice(8));
  const machineId = query.get("delete_machine") || "";
  const sourceId = query.get("delete_source") || "";
  const name = query.get("delete_name") || "";
  return machineId && sourceId && machineId.length <= 128 && sourceId.length <= 256 && validName(name)
    ? { machineId, sourceId, name } : null;
}
