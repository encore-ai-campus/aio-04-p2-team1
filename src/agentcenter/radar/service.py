"""skillRadar 오케스트레이션 — collect→dedupe→summarize→verify→rank→persist.

jobMate engine/fn_radar.py의 FunctionContext 패턴을 port하지 않고 plain
함수로 재구현했다. jobMate의 BudgetTracker/pricing/승인 게이트 대신
settings.radar_max_llm_calls 호출 수 상한으로 예산을 단순화하고, 알림
(notifier/web push/주간 digest)은 agentcenter에 해당 채널이 없어 생략한다.

jobs 큐 핸들러 계약: dispatcher의 handlers 맵에
``{RADAR_JOB_KIND: lambda job: handle_radar_job(store, settings, job)}``로
등록한다. job["resource_id"]가 플랫폼("all" 또는 단일 플랫폼)이다.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..llm.client import LLMClient, ModelConfig, OpenAICompatClient
from . import pipeline as pl
from .github import GitHubAPI, load_queries, stars_delta

if TYPE_CHECKING:
    from ..config import Settings
    from ..store.db import Store

logger = logging.getLogger("agentcenter.radar")

RADAR_JOB_KIND = "radar_collect"

_KST = ZoneInfo("Asia/Seoul")


def radar_platforms(settings: Settings, platform: str = "all") -> list[str]:
    """수집 대상 플랫폼 목록 — platform 지정 시 단일, "all"이면 설정값."""
    p = (platform or "all").strip()
    if p and p != "all":
        return [p]
    return [
        s.strip()
        for s in str(getattr(settings, "radar_platforms", "") or "").split(",")
        if s.strip()
    ]


def _model_configs(settings: Settings) -> tuple[ModelConfig, ModelConfig]:
    """(summarize용 모델, classify/verify용 judge 모델) — jobMate의 default/important 티어 대응."""
    base_url = str(getattr(settings, "llm_base_url", "") or "") or "https://api.openai.com/v1"
    api_key = str(getattr(settings, "llm_api_key", "") or "")
    sum_name = str(getattr(settings, "llm_model", "") or "")
    judge_name = str(getattr(settings, "llm_judge_model", "") or "") or sum_name
    return (
        ModelConfig(model=sum_name, base_url=base_url, api_key=api_key),
        ModelConfig(model=judge_name, base_url=base_url, api_key=api_key),
    )


def _llm_enabled(settings: Settings) -> bool:
    return bool(str(getattr(settings, "llm_model", "") or "").strip())


def _translate_enabled(settings: Settings) -> bool:
    return bool(getattr(settings, "mymemory_translate", True))


def _max_llm_calls(settings: Settings) -> int:
    try:
        return max(0, int(getattr(settings, "radar_max_llm_calls", 60) or 0))
    except (TypeError, ValueError):
        return 60


# ---------- stage: collect ----------


def _collect(
    settings: Settings,
    platforms: list[str],
    *,
    github: Any,
) -> dict[str, Any]:
    """GitHub search + README 수집."""
    if github is None:
        return {"status": "no_adapter", "repos": []}
    queries = load_queries()
    per_query = int(getattr(settings, "radar_per_query", 10) or 10)
    repos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for platform in platforms:
        for q in queries.get(platform, []):
            for hit in github.search_repositories(q, per_query) or []:
                name = hit.get("full_name", "")
                if not name or name in seen:
                    continue
                seen.add(name)
                hit["platform"] = platform
                hit["readme"] = github.fetch_readme(name)
                repos.append(hit)
    return {"status": "ok", "repos": repos, "platforms": platforms}


# ---------- stage: dedupe ----------


def _dedupe(settings: Settings, repos: list[dict[str, Any]]) -> dict[str, Any]:
    """archived/fork/중복 제거 + stars 상위 TOP_K개만 유지."""
    before = len(repos)
    best: dict[str, dict[str, Any]] = {}
    for r in repos:
        name = r.get("full_name", "")
        if not name or r.get("archived") or r.get("fork"):
            continue
        prev = best.get(name)
        if prev is None or int(r.get("stars", 0)) > int(prev.get("stars", 0)):
            best[name] = r
    out = sorted(best.values(), key=lambda x: int(x.get("stars", 0)), reverse=True)
    cap = min(int(getattr(settings, "radar_max_repos", 30) or 30), pl.TOP_K)
    out = out[:cap]
    return {"status": "ok", "repos": out, "dropped": before - len(out)}


# ---------- budget guard (radar_max_llm_calls 단순 상한) ----------


def _budget_left(metrics: dict[str, Any], settings: Settings) -> bool:
    """LLM 호출 상한 미도달 여부 — 호출 1회당 metrics.llm_calls +1로 계산."""
    return int(metrics.get("llm_calls", 0)) < _max_llm_calls(settings)


def _skipped_budget_item(r: dict[str, Any], reason: str, *, translate: bool) -> dict[str, Any]:
    """예산 소진으로 LLM 처리를 건너뛴 repo 항목 — fallback 요약 + skipped_budget."""
    item = dict(r)
    name = r.get("full_name", "")
    fb = pl.fallback_summaries_translated(r.get("description"), name, translate=translate)
    item.update(
        {
            "summary_en": "\n".join(fb["en"]),
            "summary_zh": "\n".join(fb["zh"]),
            "summary_ko": "\n".join(fb["ko"]),
            "_summary_en_lines": fb["en"],
            "taxonomy": "other",
            "taxonomy_confidence": 0.0,
            "summary_status": "skipped_budget",
            "summary_source": "skipped_budget",
            "budget_reason": reason,
        }
    )
    return item


# ---------- stage: summarize ----------


def _summarize(
    store: Store,
    settings: Settings,
    repos: list[dict[str, Any]],
    *,
    llm: LLMClient | None,
    platform: str,
    job_id: str = "",
) -> dict[str, Any]:
    """sanitize → classify → 3개 언어 요약. content_hash 캐시 우선."""
    if not repos:
        return {"status": "ok", "repos": []}
    translate = _translate_enabled(settings)
    metrics = pl.new_metrics()
    if llm is None:
        # LLM 미설정 — 전부 fallback 요약으로 채워 스냅샷은 발행 가능하게 한다.
        for r in repos:
            name = r.get("full_name", "")
            sanitized = pl.sanitize_readme(r.get("readme"))
            r["sanitized_readme"] = sanitized
            r["readme_excerpt"] = sanitized[:3000]
            r["content_hash"] = pl.content_hash(r.get("description"), sanitized)
            fb = pl.fallback_summaries_translated(r.get("description"), name, translate=translate)
            r.update(
                {
                    "summary_en": "\n".join(fb["en"]),
                    "summary_zh": "\n".join(fb["zh"]),
                    "summary_ko": "\n".join(fb["ko"]),
                    "_summary_en_lines": fb["en"],
                    "taxonomy": "other",
                    "taxonomy_confidence": 0.0,
                    "summary_status": "failed",
                    "summary_source": "fallback",
                }
            )
            metrics["summary_fallbacks"] += 1
        metrics["repos_processed"] = len(repos)
        return {"status": "no_llm", "repos": repos, "metrics": metrics}

    sum_model, judge_model = _model_configs(settings)
    out_repos: list[dict[str, Any]] = []
    usage = {"tokens_in": 0, "tokens_out": 0}
    for idx, r in enumerate(repos):
        item = dict(r)
        sanitized = pl.sanitize_readme(r.get("readme"))
        item["sanitized_readme"] = sanitized
        item["readme_excerpt"] = sanitized[:3000]
        chash = pl.content_hash(r.get("description"), sanitized)
        item["content_hash"] = chash
        name = r.get("full_name", "")
        cached = store.radar_cached_repo(name, chash)
        if cached:
            item.update(
                {
                    k: cached[k]
                    for k in (
                        "summary_en",
                        "summary_zh",
                        "summary_ko",
                        "taxonomy",
                        "taxonomy_confidence",
                        "summary_status",
                    )
                }
            )
            item["_summary_en_lines"] = (cached.get("summary_en") or "").splitlines()
            item["_cache_verified"] = cached.get("summary_status") == "ok"
            item["summary_source"] = "cache"
            metrics["cache_hits"]["summarize"] += 1
            metrics["cache_hits"]["classify"] += 1
            out_repos.append(item)
            continue
        # 캐시 미스 — LLM 호출 전 예산 검사. 소진 시 나머지는 fallback 처리.
        if not _budget_left(metrics, settings):
            for rest in repos[idx:]:
                out_repos.append(_skipped_budget_item(rest, "max_llm_calls", translate=translate))
            logger.warning(
                "radar summarize budget exhausted job=%s skipped=%d",
                job_id,
                len(repos) - idx,
            )
            metrics["budget_skipped"] = len(repos) - idx
            break
        try:
            cls = pl.classify_repo(
                llm,
                judge_model,
                name=name,
                description=r.get("description"),
                topics=list(r.get("topics") or []),
                readme=sanitized,
                usage_acc=usage,
            )
            metrics["llm_calls"] += 1
            item["taxonomy"] = cls.label
            item["taxonomy_confidence"] = cls.confidence
            summ, status = pl.summarize_repo(
                llm,
                sum_model,
                platform=str(r.get("platform") or platform),
                full_name=name,
                description=r.get("description"),
                readme=sanitized,
                usage_acc=usage,
                translate_ko=translate,
            )
            metrics["llm_calls"] += 1
            if summ is None:
                fb = pl.fallback_summaries_translated(
                    r.get("description"), name, translate=translate
                )
                item["summary_en"] = "\n".join(fb["en"])
                item["summary_zh"] = "\n".join(fb["zh"])
                item["summary_ko"] = "\n".join(fb["ko"])
                item["_summary_en_lines"] = fb["en"]
                item["summary_status"] = "failed"
                metrics["summary_fallbacks"] += 1
            else:
                item["summary_en"] = "\n".join(summ.summary_en)
                item["summary_zh"] = "\n".join(summ.summary_zh)
                item["summary_ko"] = "\n".join(summ.summary_ko)
                item["_summary_en_lines"] = list(summ.summary_en)
                item["summary_status"] = status
            item["summary_source"] = "llm"
        except Exception as e:
            fb = pl.fallback_summaries_translated(r.get("description"), name, translate=translate)
            item.update(
                {
                    "summary_en": "\n".join(fb["en"]),
                    "summary_zh": "\n".join(fb["zh"]),
                    "summary_ko": "\n".join(fb["ko"]),
                    "_summary_en_lines": fb["en"],
                    "taxonomy": "other",
                    "taxonomy_confidence": 0.0,
                    "summary_status": "failed",
                }
            )
            metrics["summary_fallbacks"] += 1
            item["summary_source"] = "fallback"
            logger.warning(
                "radar summarize failed job=%s repo=%s: %s",
                job_id,
                name,
                str(e)[:200],
            )
        out_repos.append(item)
    metrics["repos_processed"] = len(out_repos)
    return {
        "status": "ok",
        "repos": out_repos,
        "metrics": metrics,
        "tokens_in": usage["tokens_in"],
        "tokens_out": usage["tokens_out"],
    }


# ---------- stage: verify ----------


def _verify(
    settings: Settings,
    prev: dict[str, Any],
    *,
    llm: LLMClient | None,
    platform: str,
    job_id: str = "",
) -> dict[str, Any]:
    """요약 충실도 judge 검증. 실패 시 재요약 최대 2회, 초과 시 'unverified'."""
    repos = prev.get("repos", [])
    metrics = prev.get("metrics") or pl.new_metrics()
    if not repos or llm is None:
        return {"status": "ok", "repos": repos, "metrics": metrics}

    translate = _translate_enabled(settings)
    sum_model, judge_model = _model_configs(settings)
    retries: dict[str, int] = {}
    usage = {"tokens_in": 0, "tokens_out": 0}
    skipped = 0

    for idx, item in enumerate(repos):
        name = item.get("full_name", "")
        if item.get("summary_status") != "ok":
            continue
        if item.get("_cache_verified"):
            metrics["cache_hits"]["verify"] += 1
            continue
        # LLM 호출 전 예산 검사 — 소진 시 남은 항목을 조기 skipped 처리.
        if not _budget_left(metrics, settings):
            for rest in repos[idx:]:
                if rest.get("summary_status") == "ok" and not rest.get("_cache_verified"):
                    rest["summary_status"] = "skipped_budget"
                    rest["budget_reason"] = "max_llm_calls"
                    skipped += 1
            metrics["budget_skipped"] = int(metrics.get("budget_skipped", 0)) + skipped
            logger.warning("radar verify budget exhausted job=%s skipped=%d", job_id, skipped)
            break
        readme = item.get("sanitized_readme") or item.get("readme") or ""
        try:
            ok = pl.verify_summary(
                llm,
                judge_model,
                readme=readme,
                summary_lines=item.get("_summary_en_lines") or [],
                usage_acc=usage,
            )
            metrics["llm_calls"] += 1
            metrics["verify_calls"] += 1
            if ok:
                metrics["verify_passed"] += 1
            while (
                not ok
                and retries.get(name, 0) < pl.MAX_VERIFY_RETRIES
                and _budget_left(metrics, settings)
            ):
                retries[name] = retries.get(name, 0) + 1
                summ, status = pl.summarize_repo(
                    llm,
                    sum_model,
                    platform=str(item.get("platform") or platform),
                    full_name=name,
                    description=item.get("description"),
                    readme=readme,
                    usage_acc=usage,
                    translate_ko=translate,
                )
                metrics["llm_calls"] += 1
                if summ is not None:
                    item["summary_en"] = "\n".join(summ.summary_en)
                    item["summary_zh"] = "\n".join(summ.summary_zh)
                    item["summary_ko"] = "\n".join(summ.summary_ko)
                    item["_summary_en_lines"] = list(summ.summary_en)
                    item["summary_status"] = status
                ok = pl.verify_summary(
                    llm,
                    judge_model,
                    readme=readme,
                    summary_lines=item.get("_summary_en_lines") or [],
                    usage_acc=usage,
                )
                metrics["llm_calls"] += 1
                metrics["verify_calls"] += 1
                if ok:
                    metrics["verify_passed"] += 1
            if not ok:
                # 재시도 루프가 예산 소진으로 끊긴 경우 unverified 대신
                # skipped_budget으로 표시해 원인을 구분한다.
                if not _budget_left(metrics, settings):
                    item["summary_status"] = "skipped_budget"
                    item["budget_reason"] = "max_llm_calls"
                    skipped += 1
                else:
                    item["summary_status"] = "unverified"
        except Exception as e:
            logger.warning("radar verify failed job=%s repo=%s: %s", job_id, name, str(e)[:200])
    if skipped:
        metrics["budget_skipped"] = int(metrics.get("budget_skipped", 0)) + skipped
    return {
        "status": "ok",
        "repos": repos,
        "metrics": metrics,
        "tokens_in": usage["tokens_in"],
        "tokens_out": usage["tokens_out"],
    }


# ---------- stage: rank ----------


def _rank(
    store: Store, repos: list[dict[str, Any]], metrics: dict[str, Any] | None
) -> dict[str, Any]:
    """플랫폼별 rank_score 정렬·상위 FINAL_TOP_N."""
    today = datetime.now(_KST).date().isoformat()
    prev_cache: dict[str, dict[str, int]] = {}
    by_platform: dict[str, list[dict[str, Any]]] = {}
    for r in repos:
        p = r.get("platform", "")
        if p not in prev_cache:
            prev_cache[p] = store.radar_prev_stars(p, today)
        prev = prev_cache[p].get(r.get("full_name", ""))
        r["stars_today"] = stars_delta(int(r.get("stars", 0)), prev)
        r["rank_score"] = pl.rank_score(
            int(r.get("stars", 0)),
            r.get("summary_status") == "ok",
            float(r.get("taxonomy_confidence", 0.0)),
        )
        by_platform.setdefault(p, []).append(r)
    ranked: list[dict[str, Any]] = []
    for items in by_platform.values():
        items.sort(key=lambda x: x["rank_score"], reverse=True)
        ranked.extend(items[: pl.FINAL_TOP_N])
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    platforms = sorted(by_platform)
    return {
        "status": "ok",
        "repos": ranked,
        "date": today,
        "platforms": platforms,
        "metrics": metrics,
    }


# ---------- stage: publish ----------


def _publish(
    store: Store,
    rank_out: dict[str, Any],
    *,
    force: bool,
    job_id: str = "",
) -> dict[str, Any]:
    """플랫폼별 snapshot/item 저장 — 기존 당일 스냅샷은 force 시에만 교체."""
    repos = rank_out.get("repos", [])
    date_str = rank_out.get("date") or ""
    by_platform: dict[str, list[dict[str, Any]]] = {}
    for r in repos:
        by_platform.setdefault(r.get("platform", "unknown"), []).append(r)

    snap_metrics: dict[str, Any] = {"count": len(repos)}
    if job_id:
        snap_metrics["job_id"] = job_id
    if rank_out.get("metrics"):
        snap_metrics["radar"] = pl.metrics_dict(rank_out["metrics"])

    written: dict[str, int] = {}
    for platform, items in by_platform.items():
        if store.radar_snapshot_exists(platform, date_str):
            if not force:
                continue
            snap = store.radar_snapshot(platform, date_str)
            if snap:
                store.delete_radar_snapshot(int(snap["id"]))
        items = sorted(items, key=lambda x: x.get("rank_score", 0), reverse=True)
        snap_id = store.save_radar_snapshot(platform, date_str, snap_metrics)
        for i, it in enumerate(items, 1):
            store.add_radar_item(
                snap_id,
                {
                    "rank": i,
                    "repo_full_name": it.get("full_name", ""),
                    "repo_url": it.get("html_url", ""),
                    "description": it.get("description") or "",
                    "stars": it.get("stars", 0),
                    "language": it.get("language") or "",
                    "topics": it.get("topics") or [],
                    "readme_excerpt": it.get("readme_excerpt", ""),
                    "summary_en": it.get("summary_en", ""),
                    "summary_zh": it.get("summary_zh", ""),
                    "summary_ko": it.get("summary_ko", ""),
                    "content_hash": it.get("content_hash", ""),
                    "stars_today": it.get("stars_today"),
                    "license": it.get("license") or "",
                    "taxonomy": it.get("taxonomy", ""),
                    "taxonomy_confidence": it.get("taxonomy_confidence", 0.0),
                    "rank_score": it.get("rank_score", 0.0),
                    "summary_status": it.get("summary_status", ""),
                },
            )
        written[platform] = len(items)
    logger.info("radar published job=%s written=%s date=%s", job_id, written, date_str)
    return {"status": "published", "written": written, "date": date_str}


# ---------- pipeline entry ----------


def run_radar_pipeline(
    store: Store,
    settings: Settings,
    *,
    platform: str = "all",
    llm: LLMClient | None = None,
    github: Any = None,
    force: bool = True,
    job_id: str = "",
) -> dict[str, Any]:
    """radar 파이프라인 1회 실행 — 스냅샷+아이템을 Store에 영속화한다.

    llm/github가 None이면 settings에서 자동 구성한다(llm_model 미설정 시
    LLM 단계는 건너뛰고 fallback 요약으로 발행). 테스트는 fake를 주입한다.
    """
    started = time.monotonic()
    platforms = radar_platforms(settings, platform)
    if llm is None and _llm_enabled(settings):
        llm = OpenAICompatClient()
    if github is None:
        github = GitHubAPI(token=str(getattr(settings, "github_token", "") or ""))

    collect = _collect(settings, platforms, github=github)
    deduped = _dedupe(settings, collect.get("repos", []))
    platform_name = platforms[0] if len(platforms) == 1 else "claude"
    summarized = _summarize(
        store, settings, deduped.get("repos", []), llm=llm, platform=platform_name, job_id=job_id
    )
    verified = _verify(settings, summarized, llm=llm, platform=platform_name, job_id=job_id)
    metrics = verified.get("metrics") or pl.new_metrics()
    metrics["duration_ms"] = int((time.monotonic() - started) * 1000)
    ranked = _rank(store, verified.get("repos", []), metrics)
    published = _publish(store, ranked, force=force, job_id=job_id)
    return {
        "status": published["status"],
        "platforms": platforms,
        "date": published.get("date"),
        "written": published.get("written", {}),
        "metrics": metrics,
        "repos": len(ranked.get("repos", [])),
    }


def handle_radar_job(store: Store, settings: Settings, job: dict[str, Any]) -> dict[str, Any]:
    """jobs 큐 kind='radar_collect' 핸들러 — dispatcher handlers 맵에 등록용.

    resource_id가 플랫폼("all"/단일)이다. 실패 시 예외를 그대로 올려
    dispatcher의 재시도/failed 처리에 맡긴다."""
    platform = str(job.get("resource_id") or "all") or "all"
    job_id = str(job.get("id") or "")
    result = run_radar_pipeline(store, settings, platform=platform, job_id=job_id)
    if result.get("date"):
        from ..services.radar_prepare import enqueue

        # The scheduled job has no organization: prepare for every organization that has a
        # registered machine. A job created for one organization prepares only for it.
        job_org = str(job.get("organization_id") or "")
        orgs = (
            [job_org]
            if job_org
            else [
                str(o["id"])
                for o in store.list_organizations()
                if store.list_machines(str(o["id"]), limit=1)
            ]
        )
        # Highest ranked repositories first (items are rank ordered); duplicates across
        # platforms are prepared once. Queue order decides what the list shows first.
        repos: dict[str, None] = {}
        for source in result.get("platforms", []):
            snapshot = store.radar_snapshot(source, result["date"])
            if snapshot:
                for row in store.radar_items(snapshot["id"]):
                    repos.setdefault(row["repo_full_name"], None)
        for org in orgs:
            for repo in repos:
                enqueue(store, org, repo)
    return result
