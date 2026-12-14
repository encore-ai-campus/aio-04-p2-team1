/** 대화 도우미 순수 로직 — SSE 파싱, 프레임 해석, 근거 줄 분리, 안전한 마크다운 변환,
 *  타자 효과, 오류 문구 선택. DOM·네트워크에 의존하지 않아 vitest로 시험한다. */

import { decodeSkillCards, type SkillCardBundle } from "./skill-cards";
// ---- SSE ----

export interface SseFrame {
  id: string;
  event: string;
  data: string;
}

/** 버퍼에서 완성된 SSE 블록(빈 줄로 끝남)을 모두 꺼내고 남은 조각을 돌려준다. */
export function takeSseFrames(buffer: string): { frames: SseFrame[]; rest: string } {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const parts = normalized.split("\n\n");
  const rest = parts.pop() ?? "";
  const frames: SseFrame[] = [];
  for (const block of parts) {
    let id = "";
    let event = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith(":")) continue; // keep-alive 주석
      if (line.startsWith("id:")) id = line.slice(3).trim();
      else if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
    }
    if (data.length) frames.push({ id, event, data: data.join("\n") });
  }
  return { frames, rest };
}

export type RunStreamEvent =
  | { kind: "progress"; label: string; code: string; cursor: string }
  | { kind: "done"; status: string; answer: string; errorCode: string; cursor: string; skillCards?: SkillCardBundle | null; structuredContracts?: string[] }
  | { kind: "error"; code: string };

/** 프레임 → 화면용 이벤트. 알 수 없는 형식은 무시(null)한다. */
export function decodeFrame(frame: SseFrame): RunStreamEvent | null {
  let data: unknown;
  try {
    data = JSON.parse(frame.data);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object") return null;
  const d = data as Record<string, unknown>;
  const text = (v: unknown) => (typeof v === "string" ? v : "");
  if (frame.event === "progress") {
    return { kind: "progress", label: text(d.label), code: text(d.code), cursor: frame.id };
  }
  if (frame.event === "done") {
    return {
      kind: "done",
      status: text(d.status),
      answer: text(d.answer),
      errorCode: text(d.error_code),
      cursor: frame.id,
      ...(Object.hasOwn(d,"skill_cards") ? {skillCards:decodeSkillCards(d.skill_cards)} : {}),
      ...(Array.isArray(d.structured_contracts) ? {structuredContracts:d.structured_contracts.filter((v):v is string=>typeof v === "string")} : {}),
    };
  }
  if (frame.event === "error") return { kind: "error", code: text(d.code) };
  return null;
}

// ---- 근거 줄 ----

export interface Evidence {
  sessionId: string;
  turn: string;
  at: string;
  owner: string;
  quote: string;
}

const EVIDENCE_RE = /^\s*(?:[-*]\s*)?근거\s*:\s*세션\s+(\S+)\s*·\s*턴\s*(\d+)\s*(.*)$/;

/** 답변에서 「근거: 세션 … · 턴 … · 시각」 줄과 바로 뒤의 인용 줄을 떼어 낸다.
 *  형식이 맞지 않으면 원문을 그대로 본문으로 둔다(근거 목록만 비어 있음). */
export function splitEvidence(answer: string): { body: string; evidence: Evidence[] } {
  const lines = answer.replace(/\r\n/g, "\n").split("\n");
  const first = lines.findIndex((line) => EVIDENCE_RE.test(line));
  if (first < 0) return { body: answer.trim(), evidence: [] };
  const evidence: Evidence[] = [];
  let current: Evidence | null = null;
  for (const line of lines.slice(first)) {
    const m = EVIDENCE_RE.exec(line);
    if (m) {
      const rest = m[3].split("·").map((s) => s.trim()).filter(Boolean);
      const owner = rest.find((s) => s.startsWith("소유자"))?.replace(/^소유자\s*/, "") ?? "";
      const at = rest.find((s) => !s.startsWith("소유자")) ?? "";
      current = { sessionId: m[1], turn: m[2], at, owner, quote: "" };
      evidence.push(current);
      continue;
    }
    const trimmed = line.trim();
    if (!trimmed || !current) continue;
    const quote = trimmed.replace(/^[-*>]\s*/, "").replace(/^["“](.*)["”]$/, "$1");
    current.quote = current.quote ? `${current.quote} ${quote}` : quote;
  }
  return { body: lines.slice(0, first).join("\n").trim(), evidence };
}

// ---- 마크다운(최소, HTML 비해석) ----

export type Inline = { t: "text"; v: string } | { t: "bold"; v: string } | { t: "code"; v: string };
export type Block =
  | { t: "p"; inline: Inline[] }
  | { t: "h"; level: number; inline: Inline[] }
  | { t: "code"; lang: string; text: string }
  | { t: "list"; ordered: boolean; items: Inline[][] }
  | { t: "quote"; inline: Inline[] }
  | { t: "table"; head: Inline[][]; rows: Inline[][][] };

/** 인라인 `코드`와 **굵게**만 해석한다. 나머지(<태그>, 링크 문법)는 글자 그대로 둔다. */
export function parseInline(text: string): Inline[] {
  const out: Inline[] = [];
  const re = /`([^`]+)`|\*\*([^*]+)\*\*/g;
  let last = 0;
  for (let m = re.exec(text); m; m = re.exec(text)) {
    if (m.index > last) out.push({ t: "text", v: text.slice(last, m.index) });
    out.push(m[1] !== undefined ? { t: "code", v: m[1] } : { t: "bold", v: m[2] });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push({ t: "text", v: text.slice(last) });
  return out;
}

function splitRow(line: string): string[] {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
}

const isTableSep = (line: string) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line) && line.includes("-");

/** 줄 단위 최소 마크다운 → 블록 목록. 결과는 데이터일 뿐이라 렌더러가 React 요소로
 *  만들면 HTML 주입이 구조적으로 불가능하다. */
export function parseMarkdown(source: string): Block[] {
  const lines = source.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    const fence = /^\s*```\s*([\w+-]*)\s*$/.exec(line);
    if (fence) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) body.push(lines[i++]);
      i++; // 닫는 펜스(없으면 끝까지)
      blocks.push({ t: "code", lang: fence[1], text: body.join("\n") });
      continue;
    }
    const heading = /^(#{1,4})\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push({ t: "h", level: heading[1].length, inline: parseInline(heading[2]) });
      i++;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const head = splitRow(line).map(parseInline);
      const rows: Inline[][][] = [];
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitRow(lines[i]).map(parseInline));
        i++;
      }
      blocks.push({ t: "table", head, rows });
      continue;
    }
    const bullet = /^\s*([-*]|\d+\.)\s+(.*)$/.exec(line);
    if (bullet) {
      const ordered = /\d/.test(bullet[1]);
      const items: Inline[][] = [];
      while (i < lines.length) {
        const m = /^\s*([-*]|\d+\.)\s+(.*)$/.exec(lines[i]);
        if (!m || /\d/.test(m[1]) !== ordered) break;
        items.push(parseInline(m[2]));
        i++;
      }
      blocks.push({ t: "list", ordered, items });
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      const quoted: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) quoted.push(lines[i++].replace(/^\s*>\s?/, ""));
      blocks.push({ t: "quote", inline: parseInline(quoted.join(" ")) });
      continue;
    }
    const para: string[] = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,4}\s|[-*]\s|\d+\.\s|>)/.test(lines[i])) {
      para.push(lines[i++]);
    }
    if (!para.length) para.push(lines[i++]);
    blocks.push({ t: "p", inline: parseInline(para.join("\n")) });
  }
  return blocks;
}

// ---- 타자 효과 ----

export const TYPING_CPS = 60;

/** 경과 시간에 보여 줄 글자 수. 서로게이트 쌍 중간에서 끊지 않는다. */
export function typedLength(text: string, elapsedMs: number, cps = TYPING_CPS): number {
  if (elapsedMs <= 0) return 0;
  const n = Math.floor((elapsedMs / 1000) * cps);
  if (n >= text.length) return text.length;
  const code = text.charCodeAt(n - 1);
  return n > 0 && code >= 0xd800 && code <= 0xdbff ? n + 1 : n;
}

// ---- 오류 문구 ----

/** 실행 실패·연결 오류 코드 → i18n 키. 알 수 없는 값은 일반 문구. */
export function errorKey(code: string): string {
  switch (code) {
    case "provider_error":
      return "assistant.err.provider";
    case "budget_exceeded":
    case "step_budget_exceeded":
      return "assistant.err.budget";
    case "stream_timeout":
      return "assistant.err.timeout";
    case "unauthorized":
      return "assistant.err.auth";
    case "forbidden":
      return "assistant.err.forbidden";
    default:
      return "assistant.err.generic";
  }
}

/** 개인 도우미 사용 가능 여부와 선택 가능한 대상 목록. */
export interface ConversationAgents {
  own: { id: string; name: string } | null;
  admin: { id: string; name: string } | null;
  can_prepare: boolean;
  personal_available: boolean;
}

export type Scope = "own" | "admin";

export function agentFor(agents: ConversationAgents, scope: Scope): string {
  return (scope === "admin" ? agents.admin?.id : agents.own?.id) ?? "";
}
