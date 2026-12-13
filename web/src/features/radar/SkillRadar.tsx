import { parseRadarBrowse, parseRadarSelection, type RadarSelection } from "../assistant/skill-navigation";
import { RadarPersonalInstall } from "./RadarPersonalInstall";
import { RadarAccessGate } from "./RadarAccessGate";
import { RadarSkillList } from "./RadarSkillList";
import type { SkillList } from "./skill-list-flow";
import { KoreanGeneration, type GeneratedContent } from "../skills/components/KoreanGeneration";
import { useEffect, useMemo, useRef, useState } from "react";
import { apiPost, ApiError, newIdempotencyKey } from "../../api/client";
import { useApi } from "../../api/hooks";
import { Modal } from "../../components/common";
import { RadarReviewLinks } from "../skills/components/RadarReviewLinks";
import { KoreanContent } from "../skills/components/KoreanContent";
import {
  radarApi,
  type DatesResponse,
  type ItemList,
  type Period,
  type RadarJob,
  type RadarRepoDetail,
  type RelatedResponse,
  type RepoResponse,
  type RunResponse,
  type SkillTargetsResponse,
  type StatusResponse,
  type TopicsResponse,
  type SkillActionsResponse,
} from "./api";
import { RadarTopics } from "./RadarTopics";
import { RadarActionHistory } from "./RadarActionHistory";
import { t } from "../../i18n";
import {
  FALLBACK_PLATFORMS,
  filterItems,
  searchRadarItems,
  fmtStars,
  licenseShort,
  link,
  name,
  pickListQuery,
  publicationRepos,
  rawItems,
  relatedTopics,
  safeHttp,
  topicCount,
} from "./model";

/** Skill Radar — workmateboard v2/features/radar 포팅.
 *  agentcenter 백엔드(/api/v1/radar/*) 계약 기준: 플랫폼/기간/날짜/언어/분류/최소스타
 *  필터 + 주제 탐색 + 저장소 상세. dev_review 실행은 agentcenter에 해당 API가 없어 제외. */

const TAXONOMIES = ["all", "agents", "mcp", "skills", "plugins", "devtools", "automation", "data", "other"];
const TAXONOMY_VALUES = TAXONOMIES.filter((x) => x !== "all");
function taxLabel(x: string): string {
  return (TAXONOMY_VALUES as readonly string[]).includes(x) ? t(`radar.tax.${x}`) : x;
}
const LANGS = [
  { value: "ko", label: "한국어" },
  { value: "en", label: "English" },
  { value: "zh", label: "中文" },
] as const;
type Lang = (typeof LANGS)[number]["value"];

export default function SkillRadar() {
  return <RadarAccessGate><ConnectedSkillRadar /></RadarAccessGate>;
}

export function ConnectedSkillRadar() {
  const [platform, setPlatform] = useState("claude");
  const [period, setPeriod] = useState<Period>("daily");
  const [date, setDate] = useState("");
  const [lang, setLang] = useState<Lang>("ko");
  const [taxFilter, setTaxFilter] = useState("all");
  const [minStars, setMinStars] = useState(0);
  const [search, setSearch] = useState("");
  const [topic, setTopic] = useState<string | null>(null);
  const [topicPlatform, setTopicPlatform] = useState("all");
  const [handoff, setHandoff] = useState<RadarSelection | null>(null);
  const [repoName, setRepoName] = useState<string | null>(null);
  useEffect(() => {
    const read = () => {
      const value = parseRadarSelection(window.location.hash);
      setHandoff(value);
      if (value) setRepoName(value.repo);
      else {const repo=parseRadarBrowse(window.location.hash);if(repo)setRepoName(repo);}
    };
    read(); window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);
  const [refreshMsg, setRefreshMsg] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);
  // 최근 수집 run의 job id들 — GET /api/v1/jobs/{id}로 상태를 폴링 표시한다.
  const [jobIds, setJobIds] = useState<string[]>([]);
  // 스킬 액션 대상 머신 — 유효 커넥터가 있는 머신만 선택지에 나온다.
  const [machineId, setMachineId] = useState("");


  const statusQ = useApi<StatusResponse>(radarApi.status(), false);
  const targetsQ = useApi<SkillTargetsResponse>(radarApi.skillTargets(), 30_000);
  const targets = targetsQ.data?.items ?? [];
  // 머신 목록 쿼리가 성공적으로 빈 결과를 반환했을 때만 "머신 없음" 힌트를 표시 —
  // 로딩/에러 중에는 machineId만 비어 있을 뿐이다.
  const noMachine = !targetsQ.loading && !targetsQ.error && targets.length === 0;
  const actionMachineId = !targetsQ.error && targets.some((tg) => tg.machine_id === machineId) ? machineId : "";
  useEffect(() => {
    const items = targetsQ.data?.items ?? [];
    if (items.length && !items.some((tg) => tg.machine_id === machineId)) {
      setMachineId(items[0].machine_id);
    }
  }, [targetsQ.data, machineId]);
  const platforms = statusQ.data?.platforms?.length ? statusQ.data.platforms : FALLBACK_PLATFORMS;
  useEffect(() => {
    if (platforms.length && !platforms.includes(platform)) setPlatform(platforms[0]);
  }, [platforms, platform]);

  const datesQ = useApi<DatesResponse>(radarApi.dates(platform, refreshTick), false);
  const dates = datesQ.data?.dates ?? [];
  useEffect(() => {
    const list = datesQ.data?.dates ?? [];
    if (list.length && (!date || !list.includes(date))) setDate(list[0]);
  }, [datesQ.data, date]);

  const topicsQ = useApi<TopicsResponse>(radarApi.topics(refreshTick), false);
  const allTopics = topicsQ.data?.topics ?? [];

  const inList = !topic;
  const trendingQ = useApi<ItemList>(
    inList && period === "daily"
      ? radarApi.trending({ platform, lang, date, refreshTick })
      : null,
    false,
  );
  const rankingQ = useApi<ItemList>(
    inList && period !== "daily"
      ? radarApi.ranking({ period: period === "week" ? "week" : "month", platform, lang, refreshTick })
      : null,
    false,
  );
  const topicReposQ = useApi<ItemList>(
    topic
      ? radarApi.topicRepos({ topic, platform: topicPlatform, lang, refreshTick })
      : null,
    false,
  );
  const relatedQ = useApi<RelatedResponse>(
    topic ? radarApi.relatedTopics(topic, refreshTick) : null,
    false,
  );
  const repoQ = useApi<RepoResponse>(
    repoName ? radarApi.repo(repoName, lang) : null,
    false,
  );

  const queries = { topicReposQ, trendingQ, rankingQ };
  const listQuery = pickListQuery(topic, period, queries);
  const raw = useMemo(
    () => rawItems(null, topic, period, queries),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 쿼리 data만 의미 있게 변한다
    [repoName, topic, period, topicReposQ.data, trendingQ.data, rankingQ.data],
  );

  const items = useMemo(
    () => searchRadarItems(filterItems(raw, taxFilter, minStars), search),
    [raw, taxFilter, minStars, search],
  );

  const publicationNames=useMemo(()=>publicationRepos(items),[items]);
  const publicationKey=JSON.stringify(publicationNames);
  const publicAccount=useApi<{current_org_id:string;organizations?:{id:string;role:string}[]}>("/api/v1/me",false);
  const publication=useApi<{repos:Record<string,SkillList>;published_count:number;empty_reason?:"no_published_items"|null;progress?:{queued:number;running:number;completed:number;unavailable:number}}>(publicationNames.length?
    `/api/v1/radar/published-skills?${new URLSearchParams({repos:publicationNames.join(","),machine_id:actionMachineId})}`:null,5000);
  const requestedPublication=useRef(new Set<string>());
  const [publicationError,setPublicationError]=useState(false);
  useEffect(()=>{
    if(!publicAccount.data?.organizations?.some(org=>org.id===publicAccount.data?.current_org_id && org.role==="operator"))return;
    const pending=publicationNames.filter(repo=>!requestedPublication.current.has(repo));
    if(!pending.length)return;
    pending.forEach(repo=>requestedPublication.current.add(repo));
    void apiPost("/api/v1/radar/prepare",{repos:pending},{idempotencyKey:newIdempotencyKey()})
      .catch(()=>setPublicationError(true));
  },[publicationKey,publicAccount.data]);
  const publishedRepos=publication.error?{}:publication.data?.repos??{};
  const visibleItems=items.filter(item=>publishedRepos[name(item)]?.items?.length);

  const listLoading = listQuery.loading;
  const listError = listQuery.error;
  const topicTotal = topicCount(allTopics, topic);
  const related = relatedTopics(relatedQ.data?.related ?? [], topic);

  const selectTopic = (tp: string) => { setTopic(tp); setTopicPlatform("all"); setRepoName(null); };
  const clearTopic = () => { setTopic(null); setRepoName(null); };

  const refresh = async () => {
    setRefreshing(true);
    setRefreshMsg(t("radar.collecting"));
    try {
      const r = await apiPost<RunResponse>(
        radarApi.run(),
        { platforms },
        { idempotencyKey: newIdempotencyKey() },
      );
      setRefreshMsg(t("radar.runRegistered", { jobs: (r.job_ids ?? []).join(", ") || "-" }));
      setJobIds(r.job_ids ?? []);
      setRefreshTick((t) => t + 1);
    } catch (e) {
      setRefreshMsg(e instanceof ApiError ? t("radar.collectFailHttp", { status: e.status }) : t("radar.collectFail"));
    } finally {
      setRefreshing(false);
    }
  };

  const authNeeded = [statusQ, topicsQ, datesQ, trendingQ, rankingQ, topicReposQ, relatedQ, repoQ]
    .some((q) => q.status === 401 || q.status === 403);

  return (
    <div className="skill-ui">
      <div className="page-head">
        <h1>{t("nav.radar")}</h1>
        <p>{t("radar.desc")}</p>
      </div>
      {refreshMsg && <p className="notice" role="status">{refreshMsg}</p>}
      {jobIds.length > 0 && (
        <p className="panel-sub" role="status">
          {t("radar.jobsLabel")}{" "}
          {jobIds.map((id, i) => (
            <span key={id}>
              {i > 0 && " · "}
              <JobStatus jobId={id} onSettled={() => setRefreshTick((t) => t + 1)} />
            </span>
          ))}
        </p>
      )}
      {authNeeded ? (
        <section className="panel"><div className="panel-body">
          <p className="notice"><a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("radar.loginPost")}</p>
        </div></section>
      ) : (
        <>
          <div className="radar-target-status">
            <p className="panel-sub" role="status">{targetsQ.loading ? t("common.loading") : targetsQ.error
              ? t("skills.connectionUnknown") : noMachine ? t("radar.noMachine") : t("skills.targetAvailable")}</p>
            {actionMachineId && <p className="radar-selected-machine">{t("radarUi.selectedDevice")}: <strong>
              {targets.find((target) => target.machine_id === actionMachineId)?.name || actionMachineId}</strong> · <code>{actionMachineId}</code></p>}
            <p className="panel-sub">{t("radarUi.targetScope")}</p>
          </div>
          <section className="radar-filters" aria-label={t("radarUi.filters")}>
            <label className="radar-field radar-field-search"><span>{t("skills.searchBtn")}</span>
              <input type="search" value={search} onChange={(e) => setSearch(e.target.value)}
                placeholder={t("skills.searchPh")} aria-label={t("skills.searchPh")} />
            </label>
            <label className="radar-field">
              <span>{t("radar.platform")}</span>
              <select value={platform} onChange={(e) => setPlatform(e.target.value)}>
                {platforms.map((p) => <option key={p} value={p}>{p}</option>)}
              </select>
            </label>
            <label className="radar-field">
              <span>{t("radar.period")}</span>
              <select value={period} onChange={(e) => setPeriod(e.target.value as Period)}>
                <option value="daily">{t("radar.daily")}</option>
                <option value="week">{t("radar.weekly")}</option>
                <option value="month">{t("radar.monthly")}</option>
              </select>
            </label>
            {period === "daily" && (
              <label className="radar-field">
                <span>{t("radar.date")}</span>
                <select value={date} onChange={(e) => setDate(e.target.value)} aria-label={t("radar.dateAria")}>
                  {!dates.length && <option value="">—</option>}
                  {dates.map((d) => <option key={d} value={d}>{d}</option>)}
                </select>
              </label>
            )}
            <label className="radar-field">
              <span>{t("radar.lang")}</span>
              <select value={lang} onChange={(e) => setLang(e.target.value as Lang)} aria-label={t("radar.langAria")}>
                {LANGS.map((l) => <option key={l.value} value={l.value}>{l.label}</option>)}
              </select>
            </label>
            <label className="radar-field">
              <span>{t("radar.taxonomy")}</span>
              <select value={taxFilter} onChange={(e) => setTaxFilter(e.target.value)} aria-label={t("radar.taxonomyAria")}>
                {TAXONOMIES.map((x) => <option key={x} value={x}>{x === "all" ? t("common.all") : taxLabel(x)}</option>)}
              </select>
            </label>
            {targets.length > 0 && (
              <label className="radar-field radar-field-machine">
                <span>{t("radar.machine")}</span>
                <select value={machineId} onChange={(e) => setMachineId(e.target.value)} aria-label={t("radar.machineAria")}>
                  {targets.map((tg) => (
                    <option key={tg.machine_id} value={tg.machine_id}>
                      {tg.name || tg.machine_id}{tg.os ? ` (${tg.os})` : ""}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <label className="radar-field radar-field-stars">
              <span>{t("radar.minStars")} · {fmtStars(minStars)}</span>
              <input type="range" min={0} max={50000} step={500} value={minStars}
                onChange={(e) => setMinStars(Number(e.target.value))} aria-label={t("radar.minStarsAria")} />
            </label>
            <div className="radar-field radar-field-action">
              <span>GitHub Search</span>
              <button onClick={refresh} disabled={refreshing}>{refreshing ? t("radar.collecting") : t("radar.collect")}</button>
            </div>
          </section>

          <div className="radar-layout">
            <div className="radar-main">
              <RadarTopics topics={allTopics} selected={topic} loading={topicsQ.loading} error={topicsQ.error} onSelect={selectTopic}
                note={t("radarUi.topicOrderScope", { n: allTopics.length })} />
              {topic && !repoName && (
                <div className="work-controls">
                  <button onClick={clearTopic}>{t("radar.backToTrending")}</button>
                  <strong>#{topic}</strong>
                  <span className="panel-sub">{t("radar.topicReposSub", { n: topicTotal })}</span>
                  <div className="work-controls">
                    {["all", ...platforms].map((p) => (
                      <button key={p} aria-pressed={topicPlatform === p} onClick={() => setTopicPlatform(p)}>{p}</button>
                    ))}
                  </div>
                </div>
              )}
              {related.length > 0 && topic && !repoName && (
                <div className="work-controls">
                  <span className="panel-sub">{t("radar.relatedTopics")}</span>
                  {related.map((r) => (
                    <button key={r.topic} className="topic-chip" onClick={() => selectTopic(r.topic)}>#{r.topic}</button>
                  ))}
                </div>
              )}

              {repoName && <Modal title={repoName} close={() => setRepoName(null)} className="radar-detail-modal">
              {
                repoQ.loading ? <div className="radar-detail-state"><p role="status">{t("radar.loading")}</p></div>
                  : repoQ.error ? (
                    <div className="radar-detail-state">
                      <p className="empty">{t("radar.repoFail")}</p>
                      <button onClick={() => setRepoName(null)}>{t("radar.backToTrending")}</button>
                    </div>
                  ) : !repoQ.data?.item ? (
                    <div className="radar-detail-state">
                      <p className="empty">{t("radar.repoNotCollected")}</p>
                      <button onClick={() => setRepoName(null)}>{t("radar.backToTrending")}</button>
                    </div>
                  ) : (
                    <RepoDetail key={`${repoName}:${lang}`} item={repoQ.data.item} lang={lang} selection={handoff?.repo === repoName ? handoff : undefined}
                      machineId={actionMachineId} noMachine={noMachine}
                      onBack={() => setRepoName(null)} onTopic={selectTopic} />
                  )
              }</Modal>}
              {listLoading ? (
                <section className="panel"><div className="panel-body"><p className="empty">{t("radar.loading")}</p></div></section>
              ) : listError ? (
                <section className="panel"><div className="panel-body"><p className="empty">{t("radar.listFail")}</p></div></section>
              ) : publication.data?.empty_reason === "no_published_items" ? (
                <section className="panel"><div className="panel-body"><p className="empty">{t("radarAccess.noPublished")}</p></div></section>
              ) : raw.length === 0 || items.length === 0 ? (
                <section className="panel"><div className="panel-body">
                  <p className="empty">
                    {raw.length > 0
                      ? t("radar.emptyFiltered")
                      : topic
                        ? t("radar.emptyTopic")
                        : t("radar.emptyNone")}
                  </p>
                </div></section>
              ) : (
                <div>
                <p className="panel-sub" role="status">{t("radarList.publicationPolicy")}</p>
                {publication.data?.progress && <div className="radar-publication-status" role="status">
                  <strong>{t("radarList.readyCount",{n:publication.data.published_count})}</strong>
                  <span>{t("radarList.pendingCount",{n:publication.data.progress.queued})}</span>
                  <span>{t("radarList.runningCount",{n:publication.data.progress.running})}</span>
                  {!!publication.data.progress.unavailable && <span>{t("radarList.unavailableCount",{n:publication.data.progress.unavailable})}</span>}
                </div>}
                {(publicationError || publication.error) && <p role="alert">{t("radarList.publicationError")}</p>}
                {!visibleItems.length && <p className="empty">{t("radarList.waitingPublication")}</p>}
                <div className="radar-cards">
                  {visibleItems.map((it, i) => {
                    const n = name(it);
                    const u = safeHttp(link(it));
                    return (
                      <article className="panel radar-card" key={`${n}:${i}`}>
                        <header className="radar-card-head">
                          <span className="radar-rank num">{it.rank ?? ""}</span>
                          <h2 className="radar-repo-name">
                            <button className="radar-repo" onClick={() => n && setRepoName(n)}>{n || t("common.unknown")}</button>
                          </h2>
                          <span className="radar-stars num">★ {fmtStars(it.stars)}</span>
                        </header>
                        <div className="radar-meta-row">
                          {it.platform && <span className="pill online">{it.platform}</span>}
                          {it.taxonomy && <span className="pill">{taxLabel(it.taxonomy)}</span>}
                          {it.language && <span className="pill">{it.language}</span>}
                          {it.license
                            ? <span className="pill" title={t("radarUi.licenseScope")}>{licenseShort(it.license)}</span>
                            : <span className="pill">{t("radar.noLicense")}</span>}
                          {(it.appearances ?? 1) > 1 && <span className="pill stale">{t("radar.appearances", { n: it.appearances ?? 0 })}</span>}
                        </div>
                        {(() => {
                          const summary = (it.summary ?? []).filter((line) => line.trim()).slice(0, 2).join(" ");
                          // The stored summary can be an untranslated fallback: prefer the generated Korean description.
                          const original = lang === "ko" && it.summary_is_korean !== true;
                          const text = lang === "ko" ? (it.description_ko?.trim() || summary) : summary;
                          return <>
                            <p className="radar-card-excerpt">{text || it.description || t("radarUi.descriptionMissing")}</p>
                            {original && !it.description_ko && <span className="panel-sub">{t("skills.korean.original_fallback")}</span>}
                          </>;
                        })()}
                        {(it.topics ?? []).length > 0 && (
                          <div className="radar-card-topics">
                            {(it.topics ?? []).slice(0, 4).map((tp) => (
                              <button key={tp} className="topic-chip" onClick={() => selectTopic(tp)}>#{tp}</button>
                            ))}
                          </div>
                        )}
                        {n && <RadarSkillList key={`${n}:${actionMachineId}`} repo={n} machineId={actionMachineId} published={publishedRepos[n]} />}
                        <footer className="radar-card-foot">
                          <button className="radar-detail-btn" onClick={() => n && setRepoName(n)}>{t("radar.detail")}</button>
                          <div className="radar-card-actions">
                            {u &&<a className="panel-link" href={u} target="_blank" rel="noopener noreferrer">GitHub ↗</a>}
                          </div>
                        </footer>
                      </article>
                    );
                  })}
                </div>
                </div>
              )}
            </div>
          </div>
        </>
      )}
    </div>
  );
}

const JOB_POLL_MS = 5000;
const JOB_TERMINAL = new Set(["completed", "failed", "cancelled"]);
const JOB_STATES = ["queued", "running", "completed", "failed", "cancelled", "unknown"] as const;

/** 수집 job 1건의 상태 — 종료 상태를 볼 때까지 폴링하고 이후 중지한다.
 *  job state 어휘는 runStatus.* 라벨 집합의 부분집합이라 그대로 재사용한다. */
function JobStatus({ jobId, onSettled }: { jobId: string; onSettled?: () => void }) {
  const [settled, setSettled] = useState(false);
  const settledRef = useRef(false);
  const q = useApi<RadarJob>(radarApi.job(jobId), settled ? false : JOB_POLL_MS);
  useEffect(() => {
    if (!settledRef.current && q.data?.state && JOB_TERMINAL.has(q.data.state)) {
      settledRef.current = true;
      setSettled(true);
      onSettled?.();
    }
  }, [q.data, onSettled]);
  const state = q.data?.state;
  const label = state && (JOB_STATES as readonly string[]).includes(state)
    ? t(`runStatus.${state}`)
    : state || "–";
  return (
    <span>
      {jobId.slice(0, 8)}… {q.error && !q.data ? t("radar.jobError") : label}
      {q.data?.error_code ? ` (${q.data.error_code})` : ""}
    </span>
  );
}

export function RepoDetail({ item, lang, machineId, onTopic, selection }: {
  item: RadarRepoDetail; lang: Lang; machineId: string; noMachine: boolean; selection?: RadarSelection;
  onBack: () => void; onTopic: (tp: string) => void;
}) {
  const summaries = item.summaries ?? {};
  const langs = Object.keys(summaries);
  const [pane, setPane] = useState<Lang>(langs.includes(lang) ? lang : (langs[0] as Lang) || "ko");
  const lines = summaries[pane] ?? [];
  const repoName_ = name(item);
  const repoUrl = safeHttp(link(item));
  const [tab, setTab] = useState("overview");
  const [koreanTick, setKoreanTick] = useState(0);
  const korean = useApi<GeneratedContent>(`${radarApi.koreanContent(repoName_)}&_r=${koreanTick}`, false);
  const history = useApi<SkillActionsResponse>(tab === "history" ? radarApi.skillActions({ refreshTick: 0,
    repo: repoName_, machineId }) : null, 10_000);
  return (
    <section className="radar-repo-detail" aria-label={repoName_}>
      {selection && <RadarPersonalInstall key={JSON.stringify(selection)} repo={repoName_} selection={selection} />}
      <div className="radar-detail-toolbar">
      <div className="skill-tabs" role="tablist" aria-label={t("skills.detail.title")}>
        {["overview", "inspection", "history", "usage"].map((key) => <button key={key} type="button" role="tab"
          aria-selected={tab === key} aria-controls={`radar-pane-${key}`} id={`radar-tab-${key}`}
          onClick={() => setTab(key)}>{t(`radarDetail.tab.${key}`)}</button>)}
      </div>
        {repoUrl && <a className="panel-link" href={repoUrl} target="_blank" rel="noopener noreferrer">GitHub ↗</a>}
      </div>
      <div className="radar-detail-scroll">
      <div className="radar-detail-pane" role="tabpanel" id={`radar-pane-${tab}`} aria-labelledby={`radar-tab-${tab}`} tabIndex={0}>
      {tab === "inspection" && <div className="radar-detail-sections">
        <RadarReviewLinks repo={repoName_} />
        <section className="radar-detail-section">
          <h3>{t("radarDetail.machineInspection")}</h3>
          <p className="panel-sub">{t("radarDetail.inspectionScope")}</p>

        </section>
      </div>}
      {tab === "history" && <RadarActionHistory items={history.data?.items ?? []} repo={repoName_} machineId={machineId}
        loading={history.loading} error={history.error} status={history.status} />}
      {tab === "usage" && <section className="radar-detail-section">
        <h3>{t("radarDetail.tab.usage")}</h3>
        <KoreanContent content={korean.data} loading={korean.loading} error={korean.error} section="usage" compactNotice />
      </section>}
      {tab === "overview" && <div className="radar-detail-sections radar-overview">
      <KoreanGeneration key={repoName_} repo={repoName_} content={korean.error ? null : korean.data} onRefresh={() => setKoreanTick(n => n + 1)} />
        <section className="radar-detail-section">
          <h3>{t("radar.summaryTitle")}</h3>
          {langs.length > 1 && <div className="radar-summary-languages" role="group" aria-label={t("radar.lang")}>
            {langs.map((lg) => <button type="button" key={lg} aria-pressed={pane === lg} onClick={() => setPane(lg as Lang)}>
              {LANGS.find((option) => option.value === lg)?.label || lg}</button>)}
          </div>}
          {pane === "ko" ? <KoreanContent content={korean.data} loading={korean.loading} error={korean.error} section="summary" compactNotice />
            : lines.length ? <ul className="radar-summary">{lines.map((line, index) => <li key={index}>{line}</li>)}</ul>
              : <p className="radar-content-empty">{t("radarUi.descriptionMissing")}</p>}
        </section>
        <section className="radar-detail-section">
        <h3>{t("radarDetail.repositoryInfo")}</h3>
        <div className="radar-meta-row">
          {item.snapshot_platform && <span className="pill online">{item.snapshot_platform}</span>}
          {item.collected_date && <span className="panel-sub">{t("radar.collectedDate", { date: item.collected_date })}</span>}
          {item.taxonomy && <span className="pill">{taxLabel(item.taxonomy)}</span>}
          {item.language && <span className="pill">{item.language}</span>}
          <span className="num">★ {fmtStars(item.stars)}</span>
          {item.license
            ? <span className="pill" title={t("radarUi.licenseScope")}>{t("radarUi.declaredLicense", { license: licenseShort(item.license) })}</span>
            : <span className="pill">{t("radar.noLicense")}</span>}
        </div>
        </section>
        <details className="radar-detail-disclosure">
          <summary>{t("radarDetail.sourceDetails")}</summary>
          {item.description && <p>{item.description}</p>}
          {item.readme_excerpt && <pre className="skill-md-view">{item.readme_excerpt}</pre>}
          {item.content_hash && <p className="panel-sub">{t("radar.contentHash")}: <code>{item.content_hash}</code></p>}
          {item.summary_status && <p className="panel-sub">{t("radar.summaryStatus")}: <code>{item.summary_status}</code></p>}
          {(item.appearances ?? 1) > 1 && <p>{t("radar.appearances", { n: item.appearances ?? 0 })}</p>}
          {!!item.duplicates?.length && <>
            <p>{t("radar.duplicates", { n: item.duplicates.length })}</p>
            <ul>{item.duplicates.map((repo) => <li key={repo}><code>{repo}</code></li>)}</ul>
            {item.duplicate_basis && <p className="panel-sub"><code>{item.duplicate_basis}</code></p>}
            {item.duplicate_basis === "summary-cache-sha256" && <p className="panel-sub">{t("skills.duplicateBasis")}</p>}
          </>}
        </details>
        {(item.related_topics ?? []).length > 0 && <details className="radar-detail-disclosure">
            <summary>{t("radar.relatedTopics")}</summary>
            <div className="radar-card-topics">
              {(item.related_topics ?? []).map((tp) => (
                <button key={tp} className="topic-chip" onClick={() => onTopic(tp)}>#{tp}</button>
              ))}
            </div>
          </details>}
      </div>}
      </div>
      <RadarSkillList key={`${repoName_}:${machineId}`} repo={repoName_} machineId={machineId} />
      </div>
    </section>
  );
}
