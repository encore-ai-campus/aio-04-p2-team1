/** HUD(spec 011) 순수 로직 — 카운트다운/예측 문구/정렬/차트 시리즈.
 *  phosphor-hud Forecast·RowOrdering·UsageChart 동작을 계약 필드 기준으로 포팅. */
import { localeTag, t } from "../../../i18n";
import type {
  HudAccount,
  HudPrefs,
  HudProvider,
  HudTokenDay,
  HudWindow,
} from "./api";

// ── 윈도우 바 ───────────────────────────────────────────

export type HudBarTone = "ok" | "warn" | "danger";

/** 쿼터 임계 — phosphor AlertSettings 기본값(warn 70 / critical 90)과 동일. */
export function hudBarTone(usedPercent: number | null | undefined): HudBarTone | null {
  if (usedPercent == null || !Number.isFinite(usedPercent)) return null;
  if (usedPercent >= 90) return "danger";
  if (usedPercent >= 70) return "warn";
  return "ok";
}

/** balance/meter 행은 % 대신 잔량·사용량 텍스트를 표시한다. */
export function windowKind(win: HudWindow): "quota" | "balance" | "meter" | "other" {
  if (win.kind === "quota") return "quota";
  if (win.kind === "balance") return "balance";
  if (win.kind === "meter") return "meter";
  return "other";
}

/** balance/meter 표시 텍스트 — amount_text 우선, 없으면 detail. */
export function windowAmountText(win: HudWindow): string | null {
  return win.amount_text ?? win.detail ?? null;
}

// ── 리셋 카운트다운 ─────────────────────────────────────

/** resets_at까지 남은 시간 — "2d 4h" / "3h 12m" / "45m" / "–".
 *  단위는 로케일 중립 문자(d/h/m)로 통일해 테스트·HUD 밀도에 맞춘다. */
export function fmtCountdown(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return "–";
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return "–";
  const ms = at - now;
  if (ms <= 0) return t("usage.hud.resetNow");
  const mins = Math.floor(ms / 60000);
  const hours = Math.floor(mins / 60);
  const days = Math.floor(hours / 24);
  if (days > 0) return `${days}d ${hours % 24}h`;
  if (hours > 0) return `${hours}h ${mins % 60}m`;
  return `${mins}m`;
}

// ── forecast 문구 ───────────────────────────────────────

/** 윈도우 예측 문구 — kind별 분기(rate/steady/measuring/limitReached/noSession).
 *  phosphor-hud ForecastView의 표시 규칙을 따른다. */
export function forecastText(win: HudWindow): string | null {
  const fc = win.forecast;
  if (!fc) return null;
  const rate = fc.rate_per_hour;
  const at = fc.hits_limit_at ? fmtClockTime(fc.hits_limit_at) : null;
  switch (fc.kind) {
    case "rate": {
      if (rate == null || !at) return null;
      const r = `${rate % 1 === 0 ? rate : rate.toFixed(1)}%/h`;
      if (fc.before_reset === true) {
        return t("usage.hud.fcRateBefore", { rate: r, at });
      }
      if (fc.before_reset === false) {
        return t("usage.hud.fcRateAfter", { rate: r, at });
      }
      return t("usage.hud.fcRate", { rate: r, at });
    }
    case "steady":
      return t("usage.hud.fcSteady");
    case "measuring":
      return t("usage.hud.fcMeasuring");
    case "limitReached":
      return t("usage.hud.fcLimit");
    case "noSession":
      return t("usage.hud.fcNoSession");
    default:
      return null;
  }
}

/** HH:MM 로컬 시각 — forecast "몇 시에 소진" 표기용. */
export function fmtClockTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "–";
  return d.toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit", hour12: false });
}

// ── 정렬·숨김·그룹 (RowOrdering 포팅) ──────────────────

/** React key·중복 제거용 복합 키 — 같은 instance가 머신별로 공존할 수 있다
 *  (계약의 provider.machine 필드). prefs(hidden/row_order)는 instance
 *  단위로 매칭하므로 이 키는 표시 계층에서만 쓴다. */
export function providerKey(p: HudProvider): string {
  return p.machine ? `${p.instance}@${p.machine}` : p.instance;
}

/** 로고 조회용 base id — "claude@work" → "claude". */
export function iconIdFor(id: string): string {
  return id.split("@", 1)[0];
}

/** 기본 표시 프로바이더 — 사용자가 hidden 설정을 저장하지 않았을 때만 적용. */
export const DEFAULT_VISIBLE_PROVIDER_IDS = ["claude", "codex", "antigravity"] as const;
export const SHOW_ALL_HIDDEN_SENTINEL = "__show_all__";

export function isDefaultVisibleProvider(p: HudProvider): boolean {
  const id = (p.provider || p.instance || "").toLowerCase();
  return DEFAULT_VISIBLE_PROVIDER_IDS.some((name) => id === name || id.startsWith(`${name}-`) || id.startsWith(`${name}_`));
}

export function isShowAllHidden(hidden: string[] | undefined): boolean {
  return (hidden ?? []).includes(SHOW_ALL_HIDDEN_SENTINEL);
}

export type HudRow =
  | { type: "provider"; provider: HudProvider }
  | { type: "group"; key: string; name: string; members: HudProvider[] };

function orderIndex(order: string[] | undefined, key: string): number {
  if (!order?.length) return Number.MAX_SAFE_INTEGER;
  const i = order.indexOf(key);
  return i === -1 ? Number.MAX_SAFE_INTEGER : i;
}

function byOrderThenName<T>(items: T[], order: string[] | undefined, keyOf: (item: T) => string, nameOf: (item: T) => string): T[] {
  // 커스텀 순서가 없으면 서버가 보낸 순서를 그대로 유지한다(기본 > 이름 순).
  if (!order?.length) return items;
  return [...items].sort((a, b) => {
    const d = orderIndex(order, keyOf(a)) - orderIndex(order, keyOf(b));
    if (d !== 0) return d;
    return nameOf(a).localeCompare(nameOf(b));
  });
}

/** prefs(row_order/hidden/collapsed_groups)를 providers 응답에 적용해
 *  렌더 행 목록을 만든다. 숨김은 instance/provider 양쪽 키를 허용한다.
 *  hidden이 비어 있으면(미설정/서버 기본값 []) 기본 표시 세트만 노출. */
export function hudRows(
  providers: HudProvider[],
  groups: { key: string; name: string; members: string[] }[] | undefined,
  prefs: HudPrefs | null | undefined,
): HudRow[] {
  const hiddenList = prefs?.hidden ?? [];
  const showAll = isShowAllHidden(hiddenList);
  const useDefault = hiddenList.length === 0;
  const hidden = new Set(hiddenList);
  const isHidden = (p: HudProvider) => {
    if (showAll) return false;
    if (useDefault) return !isDefaultVisibleProvider(p);
    return hidden.has(p.instance) || hidden.has(p.provider);
  };
  const visible = providers.filter((p) => !isHidden(p));
  const byInstance = new Map(visible.map((p) => [p.instance, p]));
  const byProvider = new Map(visible.map((p) => [p.provider, p]));
  const find = (key: string) => byInstance.get(key) ?? byProvider.get(key);

  const grouped = new Set<string>();
  const rows: HudRow[] = [];
  const order = prefs?.row_order;

  const groupDefs = (groups ?? [])
    .map((g) => ({
      key: g.key,
      name: g.name,
      members: g.members.map(find).filter((p): p is HudProvider => p != null),
    }))
    .filter((g) => g.members.length > 0);

  // 그룹 행 — 멤버는 row_order/name 순.
  for (const g of byOrderThenName(groupDefs, order, (g) => g.key, (g) => g.name)) {
    for (const m of g.members) grouped.add(providerKey(m));
    rows.push({
      type: "group",
      key: g.key,
      name: g.name,
      members: byOrderThenName(g.members, order, (p) => p.instance, (p) => p.info.name),
    });
  }

  // 그룹에 속하지 않은 프로바이더.
  const singles = visible.filter((p) => !grouped.has(providerKey(p)));
  for (const p of singles) {
    rows.push({ type: "provider", provider: p });
  }
  // row_order는 그룹 키("group:google")와 인스턴스 키를 함께 다룬다 —
  // 그룹/단독 행을 하나의 순서 공간에서 정렬한다.
  return byOrderThenName(
    rows,
    order,
    (r) => (r.type === "group" ? r.key : r.provider.instance),
    (r) => (r.type === "group" ? r.name : r.provider.info.name),
  );
}

/** 그룹 키가 접혀 있는지 — collapsed_groups에 "group:key" 또는 key 형태 모두 허용. */
export function isGroupCollapsed(prefs: HudPrefs | null | undefined, groupKey: string): boolean {
  const list = prefs?.collapsed_groups ?? [];
  return list.includes(groupKey) || list.includes(groupKey.replace(/^group:/, ""));
}

// ── 토큰 차트 ───────────────────────────────────────────

export interface HudChartDay {
  day: string;
  tokens: number;
  cost: number;
}

/** daily 행을 day별로 합산 — tokens/cost 토글의 공통 입력. */
export function hudDailyTotals(daily: HudTokenDay[]): HudChartDay[] {
  const map = new Map<string, HudChartDay>();
  for (const d of daily) {
    const cur = map.get(d.day) ?? { day: d.day, tokens: 0, cost: 0 };
    cur.tokens += d.tokens ?? 0;
    cur.cost += d.cost_usd != null ? Number(d.cost_usd) || 0 : 0;
    map.set(d.day, cur);
  }
  return [...map.values()].sort((a, b) => a.day.localeCompare(b.day));
}

/** 14일 스택 시리즈 — source(프로바이더)별 스택.
 *  cost 모드면 values를 USD로 바꾸고 unpriced 토큰은 제외 표시한다. */
export function hudChartSeries(
  daily: HudTokenDay[],
  mode: "tokens" | "cost",
  colorOf?: (source: string) => string | undefined,
): { labels: string[]; series: { id: string; name: string; color: string; values: number[] }[] } {
  const totals = hudDailyTotals(daily);
  const labels = totals.map((d) => d.day.slice(5).replace("-", "/"));
  const sources = [...new Set(daily.map((d) => d.source || "unknown"))].sort();
  const dayIndex = new Map(totals.map((d, i) => [d.day, i]));
  const series = sources.map((src) => ({
    id: src,
    name: src,
    color: colorOf?.(src) ?? "#5a7184",
    values: totals.map(() => 0),
  }));
  const bySource = new Map(series.map((s) => [s.id, s]));
  for (const d of daily) {
    const i = dayIndex.get(d.day);
    const s = bySource.get(d.source || "unknown");
    if (i == null || !s) continue;
    s.values[i] += mode === "cost" ? (d.cost_usd != null ? Number(d.cost_usd) || 0 : 0) : (d.tokens ?? 0);
  }
  return { labels, series: series.filter((s) => s.values.some((v) => v !== 0)) };
}

/** 모델별 브레이크다운 — 토큰 합계 내림차순. */
export function hudModelBreakdown(daily: HudTokenDay[]): {
  model: string;
  tokens: number;
  cost: number;
  unpriced: number;
}[] {
  const map = new Map<string, { model: string; tokens: number; cost: number; unpriced: number }>();
  for (const d of daily) {
    const key = d.model || "unknown";
    const cur = map.get(key) ?? { model: key, tokens: 0, cost: 0, unpriced: 0 };
    cur.tokens += d.tokens ?? 0;
    cur.cost += d.cost_usd != null ? Number(d.cost_usd) || 0 : 0;
    cur.unpriced += d.unpriced_tokens ?? 0;
    map.set(key, cur);
  }
  return [...map.values()].sort((a, b) => b.tokens - a.tokens);
}

// ── 포맷 ────────────────────────────────────────────────

/** USD 문자열/숫자 → "$1.23". 값 없으면 "–". */
export function fmtUsd(v: string | number | null | undefined): string {
  if (v == null || v === "") return "–";
  const n = typeof v === "string" ? Number(v) : v;
  if (!Number.isFinite(n)) return "–";
  return `$${n.toFixed(2)}`;
}

/** 계정 월 가격 — "US$100" / "₩290,000" 형태. */
export function fmtAccountPrice(account: HudAccount): string | null {
  if (account.monthly_price == null) return null;
  // 통화는 대소문자 혼용("usd")이 올 수 있어 정규화한다.
  const cur = (account.currency ?? "").toUpperCase();
  const n = account.monthly_price;
  const amount = Number.isInteger(n) ? String(n) : n.toFixed(2);
  if (cur === "KRW") return `₩${Number(n).toLocaleString("ko-KR")}`;
  if (cur === "USD") return `$${amount}`;
  return `${cur} ${amount}`.trim();
}

/** 표시 계정의 월 가격을 통화별로 합산 — 통화 키를 정규화해
 *  "usd"/"USD"가 별도 합계로 갈라지지 않게 한다. 금액이 없으면 undefined. */
export function sumMonthlyPrices(accounts: HudAccount[]): Record<string, number> | undefined {
  const sums: Record<string, number> = {};
  for (const acc of accounts) {
    if (acc.monthly_price == null) continue;
    const cur = (acc.currency || "USD").toUpperCase();
    sums[cur] = (sums[cur] ?? 0) + Number(acc.monthly_price);
  }
  return Object.keys(sums).length ? sums : undefined;
}

/** 월 구독 합계 — 통화별 합산을 "USD 320 / KRW 290,000" 형태로. */
export function fmtMonthlySums(sums: Record<string, number> | undefined): string {
  const entries = Object.entries(sums ?? {}).filter(([, v]) => v);
  if (!entries.length) return "–";
  return entries
    .map(([cur, v]) =>
      cur === "KRW" ? `₩${Math.round(v).toLocaleString("ko-KR")}` : `${cur} ${v}`,
    )
    .join(" / ");
}

/** health 레벨 → CSS 톤 클래스. */
export function healthTone(level: string | null | undefined): string {
  switch (level) {
    case "operational": return "ok";
    case "degraded": return "warn";
    case "partialOutage": return "warn";
    case "majorOutage": return "danger";
    case "maintenance": return "idle";
    default: return "idle";
  }
}
