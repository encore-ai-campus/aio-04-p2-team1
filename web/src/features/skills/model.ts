/** SkillManager 순수 로직 — 필터·주제 집계·표시 포맷.
 *  jobMate v2/features/skills의 분류/필터 책임을 agentcenter 계약
 *  (machine_id 포함, 서버측 q/source/enabled 필터)에 맞게 정리했다. */

import { fmtTime } from "../../components/common";
import { getLang, localeTag } from "../../i18n";
import type { SkillItem, SkillSource } from "./api";
import { classifyTopic, groupOf, OTHER_TOPIC, TOPICS, TOPIC_GROUPS } from "./topics";

/** 행/선택 키 — 같은 이름의 스킬이 머신·소스를 달리할 수 있어 복합키. */
export function skillKey(it: SkillItem): string {
  return `${it.machine_id ?? ""}${it.source_id} ${it.name}`;
}

/** 상세 데이터 캐시는 동일 항목을 재조회하는 동안에만 사용한다. */
export function resolveSkillDetail(
  selectedKey: string | null, current: SkillItem | null, cached: SkillItem | null,
  loading: boolean, error: boolean,
): SkillItem | null {
  if (!selectedKey || error) return null;
  if (current) return current;
  return loading && cached && matchesSkillKey(cached, selectedKey) ? cached : null;
}

/* ---------------- 동일 콘텐츠 설치 그룹핑 ---------------- */

/** 그룹 카드 항목 — 2건 이상이 묶인 경우에만 installations/groupSize가 붙는
 *  새 객체다. 단일 설치 카드는 입력 객체를 그대로 반환해 참조 동일성과
 *  하위 memo를 보존한다(이 필드들은 undefined). installations는 primary를
 *  포함한 전체 멤버를 입력 순서로 담는다. */
export interface GroupedSkillItem extends SkillItem {
  installations?: SkillItem[];
  groupSize?: number;
}

/** 같은 머신에서 콘텐츠가 같은(package_sha256 동일) 설치를 한 카드로 묶는다.
 *
 *  배경: 수집기는 소스 디렉터리(~/.agents/skills, ~/.claude/skills, …)마다
 *  별도 source_id로 스캔하고, 심링크 전파로 같은 스킬이 여러 소스에 보이면
 *  소스별로 1행씩 적재된다(UNIQUE(org,machine,source,name)라 같은 소스 내
 *  중복 행은 있을 수 없다). 머신이 다르면 절대 합치지 않고, digest가 없는
 *  행은 묶지 않는다.
 *
 *  primary는 활성 설치를 우선, 없으면 입력 첫 행 — 결정적이다.
 *  op(set_enabled/uninstall 등)은 primary 설치 1건에만 적용된다 — 백엔드
 *  op가 (machine, source, name) 단위이고 수집기도 소스 루트별로하게
 *  적용(<root>/.disabled 이동)하므로. */
export function groupSkillInstallations(items: SkillItem[]): GroupedSkillItem[] {
  const groups = new Map<string, SkillItem[]>();
  const order: string[] = [];
  for (const it of items) {
    const digest = (it.package_sha256 ?? "").trim();
    const key = digest ? `${it.machine_id ?? ""} ${digest}` : `row${skillKey(it)}`;
    let list = groups.get(key);
    if (!list) {
      list = [];
      groups.set(key, list);
      order.push(key);
    }
    list.push(it);
  }
  return order.map((key) => {
    const members = groups.get(key) ?? [];
    if (members.length === 1) return members[0] as GroupedSkillItem;
    const primary = members.find((m) => skillEnabled(m)) ?? members[0];
    return { ...primary, installations: members, groupSize: members.length } as GroupedSkillItem;
  });
}

/** 그룹 카드의 키 매칭 — primary뿐 아니라 그룹 내 어떤 설치 키와도 매칭된다.
 *  삭제 네비게이션처럼 특정 설치를 지목한 키가 primary가 아닐 수 있기 때문. */
export function matchesSkillKey(it: SkillItem, key: string | null): boolean {
  if (!key) return false;
  if (skillKey(it) === key) return true;
  const inst = (it as GroupedSkillItem).installations;
  return Array.isArray(inst) && inst.some((x) => skillKey(x) === key);
}

/** 그룹 카드에서 key가 지목하는 설치 행을 고른다 — key가 비primary 설치를
 *  가리키면(삭제 네비게이션 등) 그 설치를 반환해 op이 정확한 (source,name)에
 *  적용되게 한다. 매칭이 없거나 비그룹이면 카드 그대로(primary). */
export function resolveInstallation(it: SkillItem, key: string | null): SkillItem {
  const inst = (it as GroupedSkillItem).installations;
  if (!key || !Array.isArray(inst)) return it;
  return inst.find((x) => skillKey(x) === key) ?? it;
}

/** 카드 외 추가 설치 수 — 단일 설치(비그룹)는 0. */
export function groupExtraCount(it: SkillItem): number {
  return ((it as GroupedSkillItem).groupSize ?? 1) - 1;
}

/** 그룹 설치의 소스 id 목록(입력 순서) — 비그룹이면 자기 소스만. */
export function groupSourceIds(it: SkillItem): string[] {
  const inst = (it as GroupedSkillItem).installations;
  return Array.isArray(inst) ? inst.map((x) => x.source_id) : [it.source_id];
}

/** enabled는 서버가 생략할 수 있으므로 undefined를 활성으로 본다(jobMate 규약 동일). */
export function skillEnabled(it: SkillItem): boolean {
  return it.enabled !== false;
}

/* ---------------- 소유 머신 관리 권한 힌트 ---------------- */

export interface SkillAccount {
  user?: { id?: string; role?: string };
  current_org_id?: string;
  organizations?: { id: string; role: string }[];
}

const SKILL_ROLE_RANK: Record<string, number> = { viewer: 0, approver: 1, operator: 2 };
const SKILL_USER_ROLE_TO_RBAC: Record<string, string> = { admin: "operator", lead: "approver", member: "viewer" };

/** deps.py의 전역 role 승격 규칙을 UI 힌트로 복제한다.
 *  서버 권한이 최종 판정이며, 멤버십이 없으면 전역 admin이라도 조직 권한이 없다. */
export function effectiveSkillOrgRole(account: SkillAccount | null | undefined): string {
  const membership = account?.organizations?.find((org) => org.id === account?.current_org_id);
  if (!membership) return "";
  let role = membership.role || "viewer";
  const promoted = SKILL_USER_ROLE_TO_RBAC[account?.user?.role || ""];
  if ((SKILL_ROLE_RANK[promoted] ?? -1) > (SKILL_ROLE_RANK[role] ?? -1)) role = promoted;
  return role;
}

/** exact-viewer 소유 머신 또는 operator+만 mutation 버튼을 볼 수 있다는 UI 힌트.
 *  approver는 skill-ops-authz-v1에서 의도적으로 확장하지 않는다. owner_user_id가
 *  없는(또는 아직 로드되지 않은) 머신은 fail-closed로 비활성화한다. */
export function canManageSkillMachine(
  account: SkillAccount | null | undefined,
  machineId: string | undefined,
  ownerByMachine: Map<string, string>,
  itemOwner?: string | null,
): boolean {
  const role = effectiveSkillOrgRole(account);
  if (role === "operator") return true;
  if (role !== "viewer") return false;
  const userId = account?.user?.id || "";
  if (!userId || !machineId) return false;
  // /machines는 소유권의 canonical 디렉터리다. 페이지에 머신이 있으면
  // inventory 행의 owner_user_id보다 우선하고, 페이지 밖 머신만 inventory
  // 값으로 폴백한다(목록의 owner 필드는 UI 힌트일 뿐 증거가 아니다).
  const owner = ownerByMachine.get(machineId) ?? itemOwner ?? "";
  return owner !== "" && owner === userId;
}

export function skillTopic(it: SkillItem): string {
  return classifyTopic(it.name, it.description);
}

/* ---------------- 주제 집계 (barchart/테스트 공용) ---------------- */

export interface TopicStat {
  key: string;
  total: number;
  enabled: number;
  disabled: number;
  bySource: Map<string, number>;
}

/** 그룹별 통계 — 총계 내림차순, "기타"는 항상 마지막. */
export function groupStats(items: SkillItem[]): TopicStat[] {
  const byGroup = new Map<string, TopicStat>();
  for (const it of items) {
    const g = groupOf(skillTopic(it));
    let row = byGroup.get(g);
    if (!row) {
      row = { key: g, total: 0, enabled: 0, disabled: 0, bySource: new Map() };
      byGroup.set(g, row);
    }
    row.total += 1;
    if (skillEnabled(it)) row.enabled += 1;
    else row.disabled += 1;
    row.bySource.set(it.source_id, (row.bySource.get(it.source_id) ?? 0) + 1);
  }
  return [...byGroup.values()].sort((a, b) =>
    a.key === "other" ? 1 : b.key === "other" ? -1 : b.total - a.total,
  );
}

/* ---------------- 4×3 그룹 아틀라스 (12개 주제 그룹) ---------------- */

export const GROUP_ATLAS_COLS = 4;
export const GROUP_ATLAS_ROWS = 3;
export const GROUP_ATLAS_CELLS = GROUP_ATLAS_COLS * GROUP_ATLAS_ROWS;

/** 그룹 키 → GROUP_HEX 색상 — TOPIC_GROUPS 순서 인덱스, 미등록은 기타 색. */
export function groupHex(key: string): string {
  const i = TOPIC_GROUPS.findIndex((g) => g.key === key);
  return GROUP_HEX[i < 0 ? TOPIC_GROUPS.length - 1 : i % GROUP_HEX.length];
}

/** 아틀라스 슬롯 — TOPIC_GROUPS 고정 순서 12칸을 채운다. 데이터가 없는
 *  그룹도 0으로 포함해 격자가 항상 4×3이다. */
export function groupAtlasCells(items: SkillItem[]): TopicStat[] {
  const stats = new Map(groupStats(items).map((row) => [row.key, row]));
  return TOPIC_GROUPS.map(
    (g) =>
      stats.get(g.key) ?? {
        key: g.key,
        total: 0,
        enabled: 0,
        disabled: 0,
        bySource: new Map(),
      },
  );
}

const TOPIC_LABEL: Record<string, { ko: string; en: string }> = {
  ...Object.fromEntries(TOPICS.map((tp) => [tp.key, { ko: tp.ko, en: tp.en }])),
  [OTHER_TOPIC]: { ko: "기타", en: "Other" },
};

/** 주제 키 → 표시 라벨 — 현재 언어(getLang)에 따라 TOPICS 정의를 선택. */
export function topicLabel(key: string): string {
  const l = TOPIC_LABEL[key] ?? TOPIC_LABEL[OTHER_TOPIC];
  return getLang() === "en" ? l.en : l.ko;
}

const GROUP_LABEL: Record<string, { ko: string; en: string }> = Object.fromEntries(
  TOPIC_GROUPS.map((g) => [g.key, { ko: g.ko, en: g.en }]),
);

/** 12개 그룹 키 → 표시 라벨 — 현재 언어(getLang)에 따라 선택. */
export function groupLabel(key: string): string {
  const l = GROUP_LABEL[key] ?? GROUP_LABEL.other;
  return getLang() === "en" ? l.en : l.ko;
}

/* ---------------- 필터 ---------------- */

export interface SkillFilters {
  topic?: string;
  q?: string;
  source?: string;
  /** "all" | "true" | "false" */
  enabled?: string;
}

/** 서버 필터와 동일 규칙의 클라이언트측 재적용 — 방어적 이중 필터.
 *  q는 name/description/relpath 소문자 부분일치. 그룹 카드 등 SkillItem
 *  확장 타입은 제네릭으로 보존한다(filter는 객체를 복사하지 않는다). */
export function applyFilters<T extends SkillItem>(items: T[], f: SkillFilters): T[] {
  const needle = (f.q ?? "").trim().toLowerCase();
  return items.filter((it) => {
    if (f.topic && skillTopic(it) !== f.topic) return false;
    if (f.source && it.source_id !== f.source) return false;
    if (f.enabled === "true" && !skillEnabled(it)) return false;
    if (f.enabled === "false" && skillEnabled(it)) return false;
    if (needle) {
      const hay = `${it.name} ${it.description ?? ""} ${it.relpath ?? ""}`.toLowerCase();
      if (!hay.includes(needle)) return false;
    }
    return true;
  });
}

/* ---------------- KPI ---------------- */

/** Topic chips count the currently reported, otherwise-filtered inventory; selection is applied afterwards. */
export function skillTopicChoices(items: SkillItem[]): { topic: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const item of items) {
    const topic = skillTopic(item);
    counts.set(topic, (counts.get(topic) ?? 0) + 1);
  }
  return [...counts].map(([topic, count]) => ({ topic, count }))
    .sort((a, b) => b.count - a.count || a.topic.localeCompare(b.topic));
}

export interface SkillKpis {
  total: number;
  enabled: number;
  disabled: number;
  sources: number;
  opsPending: number;
}

export function skillKpis(items: SkillItem[], sources: SkillSource[], opsPending: number): SkillKpis {
  let enabled = 0;
  for (const it of items) if (skillEnabled(it)) enabled += 1;
  return {
    total: items.length,
    enabled,
    disabled: items.length - enabled,
    sources: sources.length,
    opsPending,
  };
}

/* ---------------- 포맷 ---------------- */

export function fmtSize(bytes: number | null | undefined): string {
  const n = Number(bytes);
  if (!isFinite(n) || n < 0) return "–";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** mtime — jobMate와 동일하게 파싱 불가/없음은 "–", 유효하면 공통 fmtTime. */
export function fmtMtime(iso: string | null | undefined): string {
  if (!iso || Number.isNaN(Date.parse(iso))) return "–";
  return fmtTime(iso);
}

/** 테이블 셀용 축약 형식 — 초/타임존 생략해 한 줄로 들어가게 한다. */
export function fmtMtimeShort(iso: string | null | undefined): string {
  if (!iso || Number.isNaN(Date.parse(iso))) return "–";
  return new Date(iso).toLocaleString(localeTag(), {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/** 소스 라벨 — machine_name이 있으면 "name (id)" 형태, 아니면 id. */
export function sourceLabel(src: SkillSource): string {
  if (src.machine_name && src.machine_name !== src.id) {
    return `${src.id} · ${src.machine_name}`;
  }
  return src.id;
}

/* ---------------- 그룹/소스 색상 (barchart/graph3d 공용) ---------------- */

/** 그룹별 고정 팔레트 — TOPIC_GROUPS 순서의 12색. */
export const GROUP_HEX = [
  "#2563eb", "#7c3aed", "#059669", "#d97706", "#dc2626", "#0891b2",
  "#db2777", "#4f46e5", "#ca8a04", "#0d9488", "#ea580c", "#64748b",
];

/** 소스별 고정 팔레트 — 어두운 대시보드 배경에서 구분되는 채도 있는 색.
 *  jobMate는 CSS var 기반이었으나 agentcenter는 고정 색 체계라 hex로 통일. */
export const SOURCE_HEX = [
  "#4f8ff7", "#8b5cf6", "#22c55e", "#f59e0b", "#ef4444", "#06b6d4",
  "#ec4899", "#84cc16", "#f97316", "#a78bfa", "#34d399", "#facc15",
];

/** 소스 id → 색상 hex. id 정렬 후 순환 배정 — 같은 소스 집합은 항상 같은 색. */
export function assignSourceColors(sourceIds: string[]): Map<string, string> {
  const map = new Map<string, string>();
  [...sourceIds].sort().forEach((id, i) => {
    map.set(id, SOURCE_HEX[i % SOURCE_HEX.length]);
  });
  return map;
}
