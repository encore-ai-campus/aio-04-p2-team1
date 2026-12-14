export const SKILL_CARDS_CONTRACT = "assistant-skill-cards-v1";
export const CARD_KINDS = ["own_skill", "radar_repo", "catalog_candidate", "candidate_comparison", "install_target", "install_status"] as const;
export interface AnswerSkillCard extends Record<string, unknown> { kind: typeof CARD_KINDS[number]; key: string }
export interface SkillCardBundle {
  contract: typeof SKILL_CARDS_CONTRACT; run_id: string; bundle_id: string;
  status: "attached" | "empty" | "withheld"; snapshot: boolean; observed_at?: string;
  cards: AnswerSkillCard[]; notices: {tool?: string; status?: string; reason?: string}[];
  redacted_count: number; truncated: boolean; answer_notices?: string[];
}
export const objectValue = (v: unknown): Record<string, unknown> => v && typeof v === "object" && !Array.isArray(v) ? v as Record<string, unknown> : {};
export const textValue = (v: unknown): string => typeof v === "string" ? v : "";
export function decodeSkillCard(v: unknown): AnswerSkillCard | null {
  const c = objectValue(v);
  return CARD_KINDS.includes(c.kind as AnswerSkillCard["kind"]) && typeof c.key === "string" && c.key.length > 0
    ? c as AnswerSkillCard : null;
}
export function decodeSkillCards(v: unknown): SkillCardBundle | null {
  const b = objectValue(v);
  if (b.contract !== SKILL_CARDS_CONTRACT || typeof b.run_id !== "string" || !b.run_id
    || b.bundle_id !== `${b.run_id}:skill_cards` || !["attached","empty","withheld"].includes(String(b.status))
    || typeof b.snapshot !== "boolean" || !Array.isArray(b.cards) || !Array.isArray(b.notices)) return null;
  const keys = new Set<string>();
  const cards = b.cards.slice(0,30).flatMap(value => {
    const card = decodeSkillCard(value);
    if (!card || keys.has(card.key)) return [];
    keys.add(card.key); return [card];
  });
  return {
    contract:SKILL_CARDS_CONTRACT,run_id:b.run_id,bundle_id:b.bundle_id,status:b.status as SkillCardBundle["status"],snapshot:b.snapshot,
    observed_at:textValue(b.observed_at), cards:b.status === "withheld" ? [] : cards,
    notices:b.status === "withheld" ? [] : b.notices.slice(0,12).map(v => {const n=objectValue(v);return {tool:textValue(n.tool),status:textValue(n.status),reason:textValue(n.reason)};}),
    ...(Array.isArray(b.answer_notices) ? {answer_notices:b.status === "withheld" ? [] : b.answer_notices.slice(0,30).filter((n):n is string=>typeof n === "string" && n.length <= 8000)} : {}),
    redacted_count:typeof b.redacted_count === "number" ? Math.max(0,b.redacted_count) : 0,
    truncated:b.truncated === true || b.cards.length > 30,
  };
}
export function installRefreshPath(card: AnswerSkillCard): string | null {
  const id = textValue(card.consent_id), refresh = objectValue(card.refresh);
  const path = `/api/v1/runtime/skill-cards/install-status/${encodeURIComponent(id)}`;
  return card.kind === "install_status" && !!id && id.length <= 64 && refresh.method === "GET" && refresh.path === path ? path : null;
}
export function cardInstallDisplay(card: AnswerSkillCard): string {
  const known = ["not_started","processing","failed","awaiting_inventory","verified_installed","inventory_mismatch","unknown"];
  if (!known.includes(textValue(card.display))) return "unknown";
  if (card.display === "verified_installed" && card.install_state !== "verified_installed") return "unknown";
  return textValue(card.display);
}
