import type { SkillItem } from "../skills/api";

export interface SkillSelection { machineId: string; sourceId: string; name: string; packageHash?: string }
export interface RadarSelection { repo: string; commit: string; path: string }
const id = (value: string) => !!value && value.length <= 256 && value.trim() === value && !/[\u0000-\u001f\u007f]/.test(value);
const hash = /^[a-f0-9]{64}$/i;
export function validSkillSelection(value: SkillSelection): boolean {
  return id(value.machineId) && value.machineId.length <= 128 && id(value.sourceId) && id(value.name) && value.name.length <= 128
    && !/[\\/]/.test(value.name) && ![".", ".."].includes(value.name)
    && (!value.packageHash || hash.test(value.packageHash));
}
export function skillDetailHref(value: SkillSelection): string | null {
  if (!validSkillSelection(value)) return null;
  return `#skills?${new URLSearchParams({view_machine:value.machineId, view_source:value.sourceId, view_name:value.name,
    ...(value.packageHash ? {view_hash:value.packageHash} : {})})}`;
}
export function parseSkillSelection(fragment: string): SkillSelection | null {
  if (!fragment.startsWith("#skills?")) return null;
  const p = new URLSearchParams(fragment.slice(8));
  const value = {machineId:p.get("view_machine") ?? "", sourceId:p.get("view_source") ?? "", name:p.get("view_name") ?? "", packageHash:p.get("view_hash") || undefined};
  return validSkillSelection(value) ? value : null;
}
export function resolveSkillSelection(items: SkillItem[], value: SkillSelection): SkillItem | null {
  const matches = items.filter(item => item.machine_id === value.machineId && item.source_id === value.sourceId && item.name === value.name);
  if (matches.length !== 1 || (value.packageHash && matches[0].package_sha256 !== value.packageHash)) return null;
  return matches[0];
}
export function validRadarSelection(value: RadarSelection): boolean {
  return /^[\w.-]+\/[\w.-]+$/.test(value.repo) && value.repo.split("/").every(part => part !== "." && part !== "..") && /^[a-f0-9]{40}$/i.test(value.commit)
    && id(value.path) && !value.path.includes("\\") && (value.path === "." || value.path.split("/").every(part => !!part && part !== "." && part !== ".." && !part.includes(":")));
}
export function radarSelectionHref(value: RadarSelection): string | null {
  return validRadarSelection(value) ? `#radar?${new URLSearchParams(value as unknown as Record<string,string>)}` : null;
}
export function parseRadarSelection(fragment: string): RadarSelection | null {
  if (!fragment.startsWith("#radar?")) return null;
  const p = new URLSearchParams(fragment.slice(7));
  const value = {repo:p.get("repo") ?? "", commit:p.get("commit") ?? "", path:p.get("path") ?? ""};
  return validRadarSelection(value) ? value : null;
}
/** Unpinned repository navigation is browse-only, never an install selection. */
export function parseRadarBrowse(fragment: string): string | null {
  if (!fragment.startsWith("#radar?")) return null;
  const p = new URLSearchParams(fragment.slice(7));
  const repo = p.get("repo") ?? "";
  return !p.has("commit") && !p.has("path") && /^[\w.-]+\/[\w.-]+$/.test(repo)
    && repo.split("/").every(part => part !== "." && part !== "..") ? repo : null;
}
export function comparisonKind(packageHash: string | undefined, own: SkillItem[], keywordScore?: number): "same" | "similar" | "unknown" {
  if (packageHash && hash.test(packageHash) && own.some(item => item.package_identity === "computed" && item.package_sha256?.toLowerCase() === packageHash.toLowerCase())) return "same";
  return typeof keywordScore === "number" && keywordScore > 0 ? "similar" : "unknown";
}
