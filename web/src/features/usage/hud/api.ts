/** 토큰 사용량 HUD(spec 011) API 경로 빌더와 응답 타입.
 *  contracts/usage-hud-api.md의 Server→Web 스키마를 그대로 옮겼다 —
 *  백엔드 미구현 상태에서도 타입 계약 기준으로 UI를 먼저 만든다. */
import { apiPut } from "../../../api/client";

// ── 공용 ────────────────────────────────────────────────

export type ProviderState = "loading" | "ok" | "idle" | "unavailable" | "error";

export interface HudProviderInfo {
  id: string;
  name: string;
  monogram: string;
  color_hex: string;
  category?: string | null;
}

export interface HudHealth {
  level: string; // operational | degraded | partialOutage | majorOutage | maintenance
  summary?: string | null;
  page_url?: string | null;
}

// ── providers ───────────────────────────────────────────

export type ForecastKind =
  | "rate"
  | "steady"
  | "measuring"
  | "limitReached"
  | "noSession"
  | string;

export interface HudForecast {
  kind: ForecastKind;
  hits_limit_at?: string | null;
  rate_per_hour?: number | null;
  before_reset?: boolean | null;
  at_reset?: number | null;
  warns_before_reset?: boolean | null;
}

/** Measure = quota | balance(left,total,unit) | meter(used,unit).
 *  계약상 필드는 label/kind/used_percent/resets_at/window_seconds/
 *  active_session/forecast/pace_percent/is_weekly/amount_text/sparkline.
 *  balance/meter 계열은 서버가 used_percent를 계산해 주지만, 원본 필드가
 *  detail/tags로 남을 수 있어 선택 필드로 둔다. */
export interface HudWindow {
  label: string;
  kind: string; // quota | balance | meter
  used_percent: number | null;
  resets_at: string | null;
  window_seconds: number | null;
  active_session: boolean;
  detail?: string | null;
  tags?: string[];
  forecast?: HudForecast | null;
  pace_percent?: number | null;
  is_weekly?: boolean;
  amount_text?: string | null;
  sparkline?: number[];
}

export interface HudProvider {
  instance: string;
  provider: string;
  machine?: string | null;
  info: HudProviderInfo;
  state: ProviderState;
  state_message?: string | null;
  plan?: string | null;
  stale_note?: string | null;
  windows: HudWindow[];
  detected?: string | null;
  enabled: boolean;
  health?: HudHealth | null;
  updated_at?: string | null;
}

export interface HudGroup {
  key: string;
  name: string;
  members: string[];
}

export interface HudMonthlyTotal {
  text: string;
  read: number;
  of: number;
}

export interface HudProvidersResponse {
  providers: HudProvider[];
  groups: HudGroup[];
  monthly_total?: HudMonthlyTotal | null;
  /** 서버가 로고를 보유한 base provider id 목록 — 이 목록에 있는 id만 <img> 표시. */
  icons?: string[];
}

// ── tokens ──────────────────────────────────────────────

export interface HudTokenDay {
  day: string;
  source: string;
  model: string;
  tokens: number;
  cost_usd: string | null;
  unpriced_tokens: number;
}

/** summary의 today/week7/month30 버킷 — 계약은 {...}로 열려 있어
 *  필요한 필드만 선택적으로 둔다. */
export interface HudTokenBucket {
  tokens?: number;
  cost_usd?: string | null;
  unpriced_tokens?: number;
  records?: number;
}

export interface HudTokensResponse {
  daily: HudTokenDay[];
  summary: {
    today?: HudTokenBucket;
    week7?: HudTokenBucket;
    month30?: HudTokenBucket;
  };
  prices_fetched_at?: string | null;
}

// ── accounts ────────────────────────────────────────────

export interface HudCredit {
  title: string;
  amount?: string | null;
  expires?: string | null;
}

export interface HudAccount {
  plan?: string | null;
  monthly_price?: number | null;
  currency?: string | null;
  next_bill?: string | null;
  credits?: HudCredit[];
  source?: string | null;
  from_screen?: string[];
  stale_text?: string | null;
  screen_source?: string | null;
  screen_checked_at?: string | null;
  stale_reasons?: string[];
}

export interface HudAccountsResponse {
  accounts: Record<string, HudAccount>;
  monthly_sums?: Record<string, number>;
}

// ── alerts ──────────────────────────────────────────────

export interface HudAlert {
  id: string;
  kind: string; // warning | critical | reset | bill | creditExpiry ...
  provider?: string | null;
  window?: string | null;
  title?: string | null;
  body?: string | null;
  fired_at?: string | null;
}

export interface HudActivity {
  kind: string; // info | heal | warn | danger
  text: string;
  at?: string | null;
}

export interface HudAlertsResponse {
  alerts: HudAlert[];
  activity?: HudActivity[];
}

// ── devstats ────────────────────────────────────────────

export interface HudPlacement {
  tier?: string | null;
  top_percent?: number | null;
  label?: string | null;
}

export interface HudEfficiency {
  days?: number;
  api_value_usd?: number | null;
  tokens?: number | null;
  merged?: number | null;
  spend_usd?: number | null;
  roi?: number | null;
  cost_per_pr?: number | null;
  tokens_per_pr?: number | null;
  value_per_pr?: number | null;
}

export interface HudDevStats {
  login?: string | null;
  merged_today?: number;
  merged_7?: number;
  merged_30?: number;
  opened_today?: number;
  opened_7?: number;
  opened_30?: number;
  commits_today?: number;
  commits_7?: number;
  commits_30?: number;
  local_commits_7?: number | null;
  local_commits_30?: number | null;
  local_repos?: number | null;
  prs_per_week?: number | null;
  placement?: HudPlacement | null;
  efficiency?: HudEfficiency | null;
}

export interface HudDevStatsResponse {
  devstats?: HudDevStats | null;
  problem?: string | null;
}

// ── status ──────────────────────────────────────────────

/** GET /usage/hud/status — 프로바이더별 health + 상태피드 checked_at.
 *  계약이 요약만 명시하므로 두 필드 모두 선택으로 둔다. */
export interface HudStatusResponse {
  providers?: Record<string, HudHealth>;
  feeds?: Record<string, { checked_at?: string | null; error?: string | null }>;
}

// ── prefs ───────────────────────────────────────────────

export interface HudAlertSettings {
  warn_at?: number | null;
  critical_at?: number | null;
  reset_from?: number | null;
  bill_days?: number | null;
  credit_days?: number | null;
}

/** GET/PUT /usage/hud/prefs — usage_prefs 테이블 컬럼과 1:1. */
export interface HudPrefs {
  row_order?: string[];
  hidden?: string[];
  collapsed_groups?: string[];
  provider_overrides?: Record<string, boolean>;
  alert_settings?: HudAlertSettings;
  show_unavailable?: boolean;
  show_devstats?: boolean;
  chart_cost?: boolean;
  claude_reset_credits?: boolean;
}

// ── 경로 빌더 ───────────────────────────────────────────

const BASE = "/api/v1/usage/hud";

export const HUD_POLL_MS = 60000;
export const HUD_SLOW_POLL_MS = 120000;

export const hudApi = {
  providers(): string {
    return `${BASE}/providers`;
  },
  tokens(days: number): string {
    return `${BASE}/tokens?days=${days}`;
  },
  accounts(): string {
    return `${BASE}/accounts`;
  },
  alerts(limit = 50): string {
    return `${BASE}/alerts?limit=${limit}`;
  },
  devstats(): string {
    return `${BASE}/devstats`;
  },
  status(): string {
    return `${BASE}/status`;
  },
  prefs(): string {
    return `${BASE}/prefs`;
  },
  eventsExport(): string {
    return `${BASE}/events-export`;
  },
  icon(providerId: string): string {
    return `${BASE}/icons/${encodeURIComponent(providerId)}`;
  },
};

/** prefs 전체 교체 PUT — 호출부가 현재 prefs를 머지해 보낸다. */
export async function putHudPrefs(prefs: HudPrefs): Promise<HudPrefs> {
  return apiPut<HudPrefs>(hudApi.prefs(), prefs);
}
