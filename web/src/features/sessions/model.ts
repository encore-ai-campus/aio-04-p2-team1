import type { EventView, RunView } from "../../api/types";
import { modelOf, runPillClass } from "../../components/common";
import { labelMap, t } from "../../i18n";
import type { SessionView } from "./api";

/** SessionsPage 순수 로직 — 상태 라벨/톤 매핑과 표시명 결정. */

export const SESSION_STATUS_LABELS: Record<string, string> = labelMap(
  ["active", "ended"] as const,
  "sessions.status",
);

/** 세션 상태 → pill 톤. 'ended'는 run 상태에 없는 세션 전용 값이라
 *  runPillClass에 위임하되 여기서만 end로 매핑한다. */
export function sessionPillClass(status: string): string {
  return status === "ended" ? "end" : runPillClass(status);
}

export function sessionLabel(session: SessionView): string {
  return session.external_session_id || session.id;
}

export function agentLabel(session: SessionView): string {
  if (session.client_name === "claude-conflict") return `Claude · ${t("agent.originConflict")}`;
  if (session.client_name === "claude-unknown") return `Claude · ${t("agent.originUnknown")}`;
  if (session.client_name === "claude-code") return "claude-cli";
  if (session.client_name === "codex") return "codex-cli";
  if (session.client_name === "antigravity") return "antigravity-cli";
  return session.display_name || session.client_name || "–";
}

/** 선택 시점의 스냅샷은 오래될 수 있다 — 최신 목록의 행으로 갱신하되
 *  목록에서 사라진 경우(다른 페이지/필터)는 마지막 스냅샷을 유지한다. */
export function currentSession(
  items: SessionView[],
  selected: SessionView | null,
): SessionView | null {
  return items.find((s) => s.id === selected?.id) ?? selected;
}

/** 초·타임존 약칭(GMT+9) 없이 YYYY. MM. DD HH:mm 형식으로 로컬 시각을 표기한다. */
export function fmtSessionTime(iso: string | null | undefined): string {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "–";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}. ${pad(d.getMonth() + 1)}. ${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const NOISE_TITLE_PATTERNS = [
  /AGENTS\.md/i,
  /<INSTRUCTIONS>/i,
  /<environment_context>/i,
  /<user_instructions>/i,
  /<SYSTEM_MESSAGE>/i,
  /^The following is the /i,
  /^AgentCenter demo health check\./i,
  /^DESKTOP-[A-Z0-9_-]+$/i,
  /^host:/i,
  /^\[Request interrupted/i,
];

/** 수집기가 보낸 원시 title에서 시스템 주입 문구·호스트명·점검 프롬프트를 걸러낸다. */
export function cleanSessionTitle(
  raw: string | null | undefined,
  hostName?: string | null,
): string | null {
  if (!raw) return null;
  const text = raw.replace(/\s+/g, " ").trim();
  if (!text || text.startsWith("<")) return null;
  if (hostName && text.toLowerCase() === hostName.trim().toLowerCase()) return null;
  for (const pat of NOISE_TITLE_PATTERNS) {
    if (pat.test(text)) return null;
  }
  return text;
}

/** 이벤트 목록(최신순)에서 세션별(내부 id·외부 session_id·도구 접두 제거 키) 정상 타이틀을 매핑한다. */
export function latestTitleBySession(events: EventView[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const ev of events) {
    const rawTitle = typeof ev.payload?.title === "string" ? ev.payload.title : null;
    const cleaned = cleanSessionTitle(rawTitle);
    if (!cleaned) continue;
    const keys: string[] = [];
    if (ev.resolved_session_id) keys.push(ev.resolved_session_id);
    if (ev.session_id) {
      keys.push(ev.session_id);
      if (ev.session_id.includes(":")) {
        keys.push(ev.session_id.slice(ev.session_id.indexOf(":") + 1));
      }
    }
    for (const k of keys) {
      if (k && !map.has(k)) map.set(k, cleaned);
    }
  }
  return map;
}

/** 세션 타이틀 셀용 2줄 표시(상단: 검증된 세션 타이틀 → 폴더명 → 세션 식별자, 하단: 짧은 ID). */
export function sessionTitleParts(
  session: SessionView,
  matchedTitle?: string | null,
  hostName?: string | null,
): { title: string; shortId: string } {
  const rawId = sessionLabel(session);
  const cleanId = (rawId.includes(":") ? rawId.split(":").pop() || rawId : rawId).replace(
    /^rollout-\d{4}-\d{2}-\d{2}T[\d-]+-/,
    "",
  );
  const shortId = cleanId.length > 8 ? cleanId.slice(0, 8) : cleanId;
  const validTitle =
    cleanSessionTitle(session.title, hostName) ||
    cleanSessionTitle(matchedTitle, hostName);
  const project = session.project_id?.trim() || "";
  return {
    title: validTitle || project || t("sessions.untitled"),
    shortId: validTitle && project ? `${shortId} · ${project}` : shortId,
  };
}

/** 현재 조회된 세션 목록의 요약 지표(전체·활성·종료·누적 실행 수). */
export function summarizeSessions(items: SessionView[]): {
  total: number;
  active: number;
  ended: number;
  runs: number;
} {
  let activeCount = 0;
  let endedCount = 0;
  let runSum = 0;
  for (const item of items) {
    if (item.status === "active") activeCount += 1;
    else endedCount += 1;
    runSum += item.run_count ?? 0;
  }
  return {
    total: items.length,
    active: activeCount,
    ended: endedCount,
    runs: runSum,
  };
}

/** 최근 Run 목록에서 세션별(내부 id 및 외부 session_id) 최신 관측 모델을 매핑한다. */
export function latestModelBySession(runs: RunView[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const run of runs) {
    const model = modelOf(run, "");
    if (!model) continue;
    if (run.session_id && !map.has(run.session_id)) {
      map.set(run.session_id, model);
    }
    if (run.session_external_id && !map.has(run.session_external_id)) {
      map.set(run.session_external_id, model);
    }
  }
  return map;
}
