import { dash } from "../../components/common";
import type { AuditItem } from "./api";

/** AuditPage 순수 로직 — 결정 pill 톤, 상세 JSON, 페이지 내 검색 필터. */

const ALLOW_DECISIONS = new Set(["approved", "allowed", "applied", "permit", "accepted"]);
const DENY_DECISIONS = new Set(["denied", "rejected", "deny", "invalidated", "voided"]);

export function pillClass(decision: string): string {
  const d = decision.toLowerCase();
  if (ALLOW_DECISIONS.has(d)) return "running";
  if (DENY_DECISIONS.has(d)) return "waiting";
  return "start";
}

export function detailsJson(item: AuditItem): string {
  if (item.redacted_details == null) return "";
  try {
    return JSON.stringify(item.redacted_details, null, 2);
  } catch {
    return String(item.redacted_details);
  }
}

export function truncate(value: string | null | undefined, max = 24): string {
  const text = dash(value);
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/** 클라이언트측 필터 — 현재 페이지에 로드된 항목만 대상으로 한다.
 *  서버 equality 필터가 아니므로 "로드된 페이지 내 검색"으로 표기한다. */
export function filterAuditItems(items: AuditItem[], search: string): AuditItem[] {
  const needle = search.trim().toLowerCase();
  if (!needle) return items;
  return items.filter((item) =>
    [item.action, item.actor_id, item.request_id, item.operation_id, item.reason, item.id]
      .some((field) => (field ?? "").toLowerCase().includes(needle)),
  );
}
