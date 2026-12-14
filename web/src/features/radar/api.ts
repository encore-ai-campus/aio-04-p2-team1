/** SkillRadar 전용 API 경로 빌더와 응답 타입.
 *  agentcenter 백엔드(/api/v1/radar/*) 계약 기준. */

export interface RadarItem {
  rank?: number;
  repo?: string;
  repo_full_name?: string;
  url?: string;
  repo_url?: string;
  appearances?: number;
  description?: string;
  stars?: number;
  stars_today?: number | null;
  language?: string;
  license?: string;
  topics?: string[];
  taxonomy?: string;
  platform?: string;
  summary?: string[];
  summary_status?: string;
  content_hash?: string;
  duplicates?: string[];
  duplicate_basis?: string;
  korean_content_state?: string;
  summary_is_korean?: boolean;
  description_ko?: string | null;
  service_catalog_eligible?: boolean;
  registration_state?: string;
}
export interface RadarRepoDetail extends RadarItem {
  readme_excerpt?: string;
  summaries?: Record<string, string[]>;
  related_topics?: string[];
  collected_date?: string;
  snapshot_platform?: string;
}
export interface Topic { topic: string; count: number }
export interface Related { topic: string; score: number }
export interface ItemList { items?: RadarItem[]; status?: string; date?: string }
export interface TopicsResponse { topics?: Topic[] }
export interface DatesResponse { dates?: string[] }
export interface RelatedResponse { related?: Related[] }
export interface RepoResponse { item?: RadarRepoDetail }
export interface StatusResponse { platforms?: string[] }
export interface KoreanContentResponse {
  content_state?: string;
  summary_ko?: string[];
  description_ko?: string | null;
  usage_ko?: string | null;
  field_states?: Record<string, string>;
  review_status?: string;
}
export interface RunResponse { job_ids?: string[]; platforms?: string[] }

/** GET /api/v1/jobs/{id} — 비동기 작업 상태. state는
 *  queued/running/completed/failed/cancelled(서버 _VISIBLE_STATES). */
export interface RadarJob {
  id: string;
  kind?: string;
  resource_id?: string;
  state?: string;
  attempts?: number | null;
  error_code?: string;
  created_at?: string | null;
  updated_at?: string | null;
}

/** 스킬 액션 — 서버 skill_actions 큐의 행. result는 액션 종류별 상이
 *  (install: installed_to/files, scan: findings/files_scanned). */
export interface SkillTarget {
  machine_id: string;
  connector_id: string;
  name: string;
  os?: string;
  last_seen_at?: string | null;
}
export interface SkillAction {
  id: string;
  repo_full_name: string;
  action: string;
  machine_id: string;
  connector_id?: string;
  /** 커넥터 전달 파라미터 — install의 commit_sha 핀 등. */
  params?: { commit_sha?: string } & Record<string, unknown>;
  status: string;
  error?: string;
  created_at?: string;
  updated_at?: string;
  claimed_at?: string | null;
  finished_at?: string | null;
  result?: Record<string, unknown>;
}
export interface SkillFinding {
  severity?: string;
  rule?: string;
  file?: string;
  line_hint?: number;
}
export interface SkillTargetsResponse { items?: SkillTarget[] }
export interface SkillActionsResponse { items?: SkillAction[] }
export interface SkillActionResponse extends SkillAction {}

export type Period = "daily" | "week" | "month";

const qs = (p: Record<string, string>) => new URLSearchParams(p).toString();

export const radarApi = {
  status(): string {
    return "/api/v1/radar/status";
  },
  dates(platform: string, refreshTick: number): string {
    return `/api/v1/radar/dates?platform=${platform}&_r=${refreshTick}`;
  },
  topics(refreshTick: number): string {
    return `/api/v1/radar/topics?_r=${refreshTick}`;
  },
  trending(params: { platform: string; lang: string; date?: string; refreshTick: number }): string {
    return `/api/v1/radar/trending?${qs({
      platform: params.platform,
      lang: params.lang,
      ...(params.date ? { date: params.date } : {}),
      _r: String(params.refreshTick),
    })}`;
  },
  ranking(params: { period: Exclude<Period, "daily">; platform: string; lang: string; refreshTick: number }): string {
    return `/api/v1/radar/ranking?${qs({
      period: params.period === "week" ? "week" : "month",
      platform: params.platform,
      lang: params.lang,
      _r: String(params.refreshTick),
    })}`;
  },
  topicRepos(params: { topic: string; platform: string; lang: string; refreshTick: number }): string {
    return `/api/v1/radar/topic-repos?${qs({
      topic: params.topic,
      platform: params.platform,
      lang: params.lang,
      limit: "20",
      _r: String(params.refreshTick),
    })}`;
  },
  relatedTopics(topic: string, refreshTick: number): string {
    return `/api/v1/radar/related-topics?${qs({ topic, _r: String(refreshTick) })}`;
  },
  repo(repoName: string, lang: string): string {
    return `/api/v1/radar/repo/${encodeURIComponent(repoName)}?${qs({ lang })}`;
  },
  koreanContent(repo: string): string {
    return `/api/v1/radar/korean-content?${qs({ repo })}`;
  },
  run(): string {
    return "/api/v1/radar/run";
  },
  job(id: string): string {
    return `/api/v1/jobs/${encodeURIComponent(id)}`;
  },
  skillTargets(): string {
    return "/api/v1/radar/skill-targets";
  },
  skillActions(params: { refreshTick: number; repo?: string; machineId?: string }): string {
    return `/api/v1/radar/skill-actions?${qs({ _r: String(params.refreshTick),
      ...(params.repo ? { repo_full_name: params.repo } : {}),
      ...(params.machineId ? { machine_id: params.machineId } : {}), limit: "50" })}`;
  },
  skillAction(id: string, refreshTick: number): string {
    return `/api/v1/radar/skill-actions/${encodeURIComponent(id)}?_r=${refreshTick}`;
  },
  skillActionCreate(repo: string): string {
    return `/api/v1/radar/repos/${encodeURIComponent(repo)}/skill-actions`;
  },
};
