"""skillRadar 라우터 — trending/topics/ranking/repo 조회 + 수집 job 등록.

jobMate api/routers/radar.py 포팅. 차이점:
- 모든 엔드포인트가 require_org 조직 스코어를 요구한다(radar 데이터 자체는
  전역 큐레이션 데이터 — 조직별로 나누지 않는다).
- 수집 트리거는 run 생성이 아니라 jobs 큐 kind='radar_collect' 등록 —
  202 + job_id 계약(06_API §1). 핸들러는 radar.service.handle_radar_job.
- 알림(푸시/주간 digest) 엔드포인트는 agentcenter에 채널이 없어 생략.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...radar.service import RADAR_JOB_KIND, radar_platforms
from ...services import korean_content, korean_generation, radar_access, radar_install
from ...services.skill_registration import registration_status
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard

_KST = ZoneInfo("Asia/Seoul")
_RADAR_TOPIC_WINDOW_DAYS = 30
_RADAR_TOPIC_MAX = 50
_RADAR_RANKING_PERIODS = {"week": 7, "month": 30}
_RADAR_LANGS = ("ko", "en", "zh")
# 수동 수집은 플랫폼당 GitHub+LLM 비용을 만들므로 조직당 몇 회/시간으로 제한한다.
_RADAR_RUN_PER_HOUR = 5
# read path 번역 예산 — 프론트 8s 타임아웃 안에서 끝나도록 요청당 총 예산을 둔다.
_READ_TRANSLATE_BUDGET = 2.5


def _read_deadline() -> float:
    return time.monotonic() + _READ_TRANSLATE_BUDGET


def _radar_since(days: int) -> str:
    return (datetime.now(_KST).date() - timedelta(days=days)).isoformat()


def _summary_lines(
    row: dict[str, Any], lang: str, *, translate: bool = True, deadline: float | None = None
) -> list[str]:
    del translate, deadline  # Reads never invoke a translator; generation remains an explicit job.
    lang_key = {"ko": "summary_ko", "en": "summary_en", "zh": "summary_zh"}.get(lang, "summary_ko")
    raw = row.get(lang_key) or ""
    lines = raw.splitlines() if raw else []
    # 기존 동작 유지: 요청 언어 요약이 비어 있으면 ko로 폴백.
    if not lines and lang != "ko":
        lines = (row.get("summary_ko") or "").splitlines()
    return lines


def _radar_item_json(
    row: dict[str, Any],
    lang: str,
    *,
    translate: bool = True,
    deadline: float | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content = korean_content.get_radar_content(row, detail)
    summary_state = (content.get("field_states") or {}).get("summary")
    return {
        **registration_status(),
        "duplicate_basis": "summary-cache-sha256",
        "rank": row.get("rank"),
        "repo": row.get("repo_full_name"),
        "repo_full_name": row.get("repo_full_name"),
        "url": row.get("repo_url"),
        "repo_url": row.get("repo_url"),
        "appearances": row.get("appearances") or 1,
        "description": row.get("description"),
        "stars": row.get("stars"),
        "stars_today": row.get("stars_today"),
        "language": row.get("language"),
        "license": row.get("license"),
        "topics": json.loads(row.get("topics_json") or "[]"),
        "taxonomy": row.get("taxonomy"),
        "rank_score": row.get("rank_score"),
        "summary_status": row.get("summary_status"),
        "korean_content_state": content["content_state"],
        # The stored summary can be an untranslated fallback; tell the card whether it is Korean
        # and offer the generated Korean description (if any) instead of silently showing English.
        "summary_is_korean": summary_state in {"korean_present", "original_korean"},
        "description_ko": content.get("description_ko") or None,
        "platform": row.get("platform"),
        "summary": _summary_lines(row, lang, translate=translate, deadline=deadline),
    }


def _radar_item_for(
    store: Any, row: dict[str, Any], lang: str, *, translate: bool, deadline: float | None
) -> dict[str, Any]:
    detail = store.latest_radar_korean_detail(
        str(row.get("repo_full_name") or ""), korean_generation.CONFIG_VERSION
    )
    return _radar_item_json(row, lang, translate=translate, deadline=deadline, detail=detail)


def _check_lang(lang: str, request: Request, ctx: Any) -> JSONResponse | None:
    if lang not in _RADAR_LANGS:
        return ctx.err(400, "validation", "lang은 ko|en|zh 중 하나여야 합니다", request)
    return None


def register(app: FastAPI, ctx: Any) -> None:
    def _gated_org(request: Request, store: Any) -> tuple[Any, JSONResponse | None]:
        """require_org(viewer) plus the collector-connection gate (radar-access-v2).

        Every Radar list/detail read goes through this; a missing connection returns no data."""
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return scope, denied
        access = radar_access.safe_evaluate(store, request.app.state.settings, scope)
        if access["allowed"]:
            return scope, None
        status = 503 if access["reason"] == "lookup_failed" else 403
        return None, ctx.err(
            status,
            "radar_collector_required",
            "Radar lists are served only while the organization has a connected collector",
            request,
            details={"access": access},
        )

    @app.get("/api/v1/radar/access")
    def radar_access_state(request: Request) -> Any:
        """Current collector-connection state for the caller (always 200 when authenticated)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        return radar_access.safe_evaluate(store, request.app.state.settings, scope)

    @app.get("/api/v1/radar/korean-content")
    def get_radar_korean_content(request: Request, repo: str = "") -> Any:
        store = request.app.state.store
        _scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        if not repo or len(repo) > 200 or len(repo.split("/")) != 2:
            return ctx.err(422, "validation_failed", "repo must be owner/name", request)
        row = store.radar_repo_latest(repo)
        if row is None:
            return ctx.err(404, "not_found", "repo not found", request)
        detail = store.latest_radar_korean_detail(repo, korean_generation.CONFIG_VERSION)
        return korean_content.get_radar_content(row, detail)

    @app.post("/api/v1/radar/korean-content/generate")
    async def post_radar_korean_generate(request: Request) -> Any:
        """한국어 설명·사용법 생성 요청(korean-content-v2, 버튼 요청 전용).

        operator+. 같은 저장소의 진행 중 요청이나 7일 내 결과가 있으면 그 행을
        200으로 돌려준다(새 모델 호출 없음). 새 요청은 202 + job."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > 4096:
            return ctx.err(413, "payload_too_large", "request exceeds 4KB", request)
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            return ctx.err(422, "validation_failed", "expected JSON object", request)
        repo = payload.get("repo") if isinstance(payload, dict) else None
        if not isinstance(repo, str) or len(repo) > 200 or len(repo.split("/")) != 2:
            return ctx.err(
                422,
                "validation_failed",
                "repo must be owner/name",
                request,
                details={"field": "repo"},
            )
        try:
            row, created = korean_generation.enqueue_radar(
                store,
                settings,
                organization_id=scope.org_id,
                repo=repo,
                requested_by=principal_id(scope),
            )
        except korean_generation.GenerationError as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details)
        out = {
            "repo": repo,
            "created": created,
            "request": korean_content._details_json(row),
            "status_url": f"/api/v1/radar/korean-content?repo={repo}",
        }
        if created:
            ctx._audit(
                request,
                "radar_korean_generation_requested",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                details={"request_id": row.get("id"), "repo": repo, "job_id": row.get("job_id")},
            )
            return JSONResponse(status_code=202, content=out)
        return out

    def _repo_param(value: Any) -> str | None:
        if not isinstance(value, str) or len(value) > 200:
            return None
        parts = value.split("/")
        return value if len(parts) == 2 and all(parts) else None

    @app.post("/api/v1/radar/install-candidates")
    async def post_radar_install_candidates(request: Request) -> Any:
        """설치 후보 폴더 조회 요청(radar-install-v1 stage 1, operator+).

        기본 브랜치 HEAD commit에 고정된 SKILL.md 폴더 목록을 job으로 읽는다. 진행 중
        요청이나 10분 내 완료 결과가 있으면 그 행을 200으로 돌려준다. 새 요청은 202."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > 4096:
            return ctx.err(413, "payload_too_large", "request exceeds 4KB", request)
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            return ctx.err(422, "validation_failed", "expected JSON object", request)
        repo = _repo_param(payload.get("repo") if isinstance(payload, dict) else None)
        if repo is None:
            return ctx.err(
                422,
                "validation_failed",
                "repo must be owner/name",
                request,
                details={"field": "repo"},
            )
        try:
            row, created = radar_install.enqueue_candidates(
                store, organization_id=scope.org_id, repo=repo, requested_by=principal_id(scope)
            )
        except radar_install.CandidatesError as e:
            return ctx.err(e.status, e.code, str(e), request)
        out = {
            "created": created,
            "request": radar_install.candidates_json(row),
            "status_url": f"/api/v1/radar/install-candidates?repo={repo}",
        }
        if created:
            ctx._audit(
                request,
                "radar_install_candidates_requested",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                details={"request_id": row.get("id"), "repo": repo, "job_id": row.get("job_id")},
            )
            return JSONResponse(status_code=202, content=out)
        return out

    @app.get("/api/v1/radar/install-candidates")
    def get_radar_install_candidates(request: Request, repo: str = "") -> Any:
        """최근 설치 후보 요청 상태/결과(viewer+, 읽기 전용 — GitHub 호출·job 생성 없음)."""
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        name = _repo_param(repo)
        if name is None:
            return ctx.err(
                422,
                "validation_failed",
                "repo must be owner/name",
                request,
                details={"field": "repo"},
            )
        row = store.latest_radar_install_candidates(name)
        if row is None:
            return ctx.err(404, "not_found", "no install candidates request", request)
        return radar_install.candidates_json(row)

    @app.get("/api/v1/radar/published-skills")
    def radar_published_skills(request: Request, repos: str = "", machine_id: str = "") -> Any:
        from ...services.radar_skill_cards import published_lists

        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        names = repos.split(",") if repos else []
        if len(names) > 40 or any(_repo_param(name) is None for name in names):
            return ctx.err(422, "validation_failed", "invalid repository list", request)
        if machine_id:
            machine = store.get_machine(machine_id)
            if not machine or machine.get("organization_id") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)
        data = published_lists(store, scope.org_id, names, machine_id)
        data["access"] = radar_access.safe_evaluate(store, request.app.state.settings, scope)
        data["empty_reason"] = None if data["repos"] else radar_access.EMPTY_REASON
        return data

    @app.post("/api/v1/radar/prepare", status_code=202)
    async def radar_prepare(request: Request) -> Any:
        from ...services.radar_prepare import enqueue

        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            body = await request.json()
            names = body.get("repos")
        except (ValueError, AttributeError):
            names = None
        if (
            not isinstance(names, list)
            or not 1 <= len(names) <= 40
            or any(_repo_param(name) is None for name in names)
        ):
            return ctx.err(422, "validation_failed", "repos must be a repository list", request)
        if any(store.radar_repo_latest(name) is None for name in names):
            return ctx.err(404, "not_found", "repository not found", request)
        repos = sorted(set(names))
        jobs = [enqueue(store, scope.org_id, name) for name in repos]
        ctx._audit(
            request,
            "radar_publish_prepare_requested",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"repos": repos, "job_ids": [job["id"] for job in jobs]},
        )
        return {"job_ids": [job["id"] for job in jobs]}

    @app.get("/api/v1/radar/skill-list")
    def radar_skill_list(request: Request, repo: str = "", machine_id: str = "") -> Any:
        from ...services.radar_skill_cards import skill_cards

        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        name = _repo_param(repo)
        if name is None:
            return ctx.err(422, "validation_failed", "repo must be owner/name", request)
        if store.radar_repo_latest(name) is None:
            return ctx.err(404, "not_found", "repo not found", request)
        if machine_id:
            machine = store.get_machine(machine_id)
            if not machine or machine.get("organization_id") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)
        data = skill_cards(store, scope.org_id, name, machine_id)
        data["access"] = radar_access.safe_evaluate(store, request.app.state.settings, scope)
        data["empty_reason"] = None if data["items"] else radar_access.EMPTY_REASON
        return data

    @app.get("/api/v1/radar/status")
    def radar_status(request: Request) -> Any:
        """radar 설정/수집 상태 요약 — 토큰 원문은 절대 반환하지 않는다."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        platforms = radar_platforms(settings)
        return {
            "llm_configured": bool(str(getattr(settings, "llm_model", "") or "").strip()),
            "github_token_configured": bool(
                str(getattr(settings, "github_token", "") or "").strip()
            ),
            "platforms": platforms,
            "latest_dates": {p: store.radar_dates(p)[:3] for p in platforms},
        }

    @app.get("/api/v1/radar/trending")
    def radar_trending(
        request: Request, platform: str = "claude", date: str | None = None, lang: str = "ko"
    ) -> JSONResponse:
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        bad = _check_lang(lang, request, ctx)
        if bad is not None:
            return bad
        date_str = date or datetime.now(_KST).date().isoformat()
        snap = store.radar_snapshot(platform, date_str)
        if snap is None:
            # 최신 스냅샷으로 폴백
            dates = store.radar_dates(platform)
            if not dates:
                return JSONResponse(
                    content={
                        "platform": platform,
                        "date": date_str,
                        "lang": lang,
                        "status": "no_snapshot",
                        "items": [],
                    }
                )
            date_str = dates[0]
            snap = store.radar_snapshot(platform, date_str)
        if snap is None:
            return JSONResponse(content={"items": [], "date": date_str})
        items = store.radar_items(int(snap["id"]))
        translate = bool(getattr(request.app.state.settings, "mymemory_translate", True))
        deadline = _read_deadline()
        return JSONResponse(
            content={
                "platform": platform,
                "date": date_str,
                "lang": lang,
                "items": [
                    {
                        "rank": i["rank"],
                        "repo": i["repo_full_name"],
                        "url": i["repo_url"],
                        "description": i["description"],
                        "stars": i["stars"],
                        "stars_today": i["stars_today"],
                        "language": i["language"],
                        "license": i["license"],
                        "topics": json.loads(i.get("topics_json") or "[]"),
                        "taxonomy": i["taxonomy"],
                        "platform": i.get("platform") or platform,
                        "korean_content_state": korean_content.get_radar_content(i)[
                            "content_state"
                        ],
                        **registration_status(),
                        "summary": _summary_lines(i, lang, translate=translate, deadline=deadline),
                    }
                    for i in items
                ],
            }
        )

    @app.get("/api/v1/radar/dates")
    def radar_dates(request: Request, platform: str = "claude") -> Any:
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        return {"platform": platform, "dates": store.radar_dates(platform)}

    @app.get("/api/v1/radar/topics")
    def radar_topics(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        counts: dict[str, int] = {}
        for row in store.radar_items_since(_radar_since(_RADAR_TOPIC_WINDOW_DAYS)):
            for t in set(json.loads(row.get("topics_json") or "[]")):
                counts[t] = counts.get(t, 0) + 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:_RADAR_TOPIC_MAX]
        return {"topics": [{"topic": t, "count": c} for t, c in top]}

    @app.get("/api/v1/radar/topic-repos")
    def radar_topic_repos(
        request: Request,
        topic: str,
        platform: str = "all",
        lang: str = "ko",
        limit: int = 10,
    ) -> JSONResponse:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        if not topic or len(topic) > 100:
            return ctx.err(400, "validation", "topic 파라미터를 지정해야 합니다", request)
        allowed = set(radar_platforms(settings))
        if platform != "all" and platform not in allowed:
            return ctx.err(
                400,
                "validation",
                "platform은 all 또는 radar_platforms 중 하나여야 합니다",
                request,
            )
        bad = _check_lang(lang, request, ctx)
        if bad is not None:
            return bad
        limit = max(1, min(limit, 50))
        best: dict[str, dict[str, Any]] = {}
        for row in store.radar_items_since(_radar_since(_RADAR_TOPIC_WINDOW_DAYS)):
            if topic not in json.loads(row.get("topics_json") or "[]"):
                continue
            if platform != "all" and row.get("platform") != platform:
                continue
            prev = best.get(row["repo_full_name"])
            if prev is None or (row.get("stars") or 0) > (prev.get("stars") or 0):
                best[row["repo_full_name"]] = row
        ranked = sorted(
            best.values(),
            key=lambda r: (
                r.get("rank_score") if r.get("rank_score") is not None else float("-inf"),
                r.get("stars") or 0,
            ),
            reverse=True,
        )[:limit]
        translate = bool(getattr(settings, "mymemory_translate", True))
        deadline = _read_deadline()
        return JSONResponse(
            content={
                "platform": platform,
                "date": datetime.now(_KST).date().isoformat(),
                "lang": lang,
                "items": [
                    _radar_item_for(store, r, lang, translate=translate, deadline=deadline)
                    for r in ranked
                ],
            }
        )

    @app.get("/api/v1/radar/related-topics")
    def radar_related_topics(request: Request, topic: str) -> JSONResponse:
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        if not topic or len(topic) > 100:
            return ctx.err(400, "validation", "topic 파라미터를 지정해야 합니다", request)
        co: dict[str, int] = {}
        for row in store.radar_items_since(_radar_since(_RADAR_TOPIC_WINDOW_DAYS)):
            topics = set(json.loads(row.get("topics_json") or "[]"))
            if topic not in topics:
                continue
            for other in topics - {topic}:
                co[other] = co.get(other, 0) + 1
        top = sorted(co.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        return JSONResponse(
            content={"topic": topic, "related": [{"topic": t, "score": c} for t, c in top]}
        )

    @app.get("/api/v1/radar/ranking")
    def radar_ranking(
        request: Request, period: str = "week", platform: str = "all", lang: str = "ko"
    ) -> JSONResponse:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        days = _RADAR_RANKING_PERIODS.get(period)
        if days is None:
            return ctx.err(400, "validation", "period은 week|month 중 하나여야 합니다", request)
        allowed = set(radar_platforms(settings))
        if platform != "all" and platform not in allowed:
            return ctx.err(
                400,
                "validation",
                "platform은 all 또는 radar_platforms 중 하나여야 합니다",
                request,
            )
        bad = _check_lang(lang, request, ctx)
        if bad is not None:
            return bad
        agg: dict[str, dict[str, Any]] = {}
        for row in store.radar_items_since(_radar_since(days)):
            if platform != "all" and row.get("platform") != platform:
                continue
            key = row["repo_full_name"]
            cur = agg.get(key)
            if cur is None:
                agg[key] = {
                    "row": row,
                    "appearances": 1,
                    "gain": int(row.get("stars_today") or 0),
                }
                continue
            cur["appearances"] += 1
            cur["gain"] += int(row.get("stars_today") or 0)
            if (row.get("collected_date") or "") > (cur["row"].get("collected_date") or ""):
                cur["row"] = row
        ranked = sorted(
            agg.values(),
            key=lambda a: (a["gain"], a["appearances"], a["row"].get("stars") or 0),
            reverse=True,
        )[:30]
        translate = bool(getattr(settings, "mymemory_translate", True))
        deadline = _read_deadline()
        items = []
        for idx, a in enumerate(ranked, 1):
            payload = _radar_item_for(
                store, a["row"], lang, translate=translate, deadline=deadline
            )
            payload["rank"] = idx
            payload["appearances"] = a["appearances"]
            items.append(payload)
        return JSONResponse(
            content={
                "platform": platform,
                "date": datetime.now(_KST).date().isoformat(),
                "lang": lang,
                "items": items,
            }
        )

    @app.get("/api/v1/radar/repo/{full_name:path}")
    def radar_repo_detail(request: Request, full_name: str, lang: str = "ko") -> JSONResponse:
        store = request.app.state.store
        scope, denied = _gated_org(request, store)
        if denied is not None:
            return denied
        assert scope is not None
        bad = _check_lang(lang, request, ctx)
        if bad is not None:
            return bad
        row = store.radar_repo_latest(full_name)
        if row is None:
            return ctx.err(404, "not_found", "수집된 저장소가 없습니다", request)
        topics = set(json.loads(row.get("topics_json") or "[]"))
        co: dict[str, int] = {}
        for other_row in store.radar_items_since(_radar_since(_RADAR_TOPIC_WINDOW_DAYS)):
            other_topics = set(json.loads(other_row.get("topics_json") or "[]"))
            if not (topics & other_topics):
                continue
            for t in other_topics - topics:
                co[t] = co.get(t, 0) + 1
        related = [t for t, _c in sorted(co.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
        translate = bool(getattr(request.app.state.settings, "mymemory_translate", True))
        deadline = _read_deadline()
        payload = _radar_item_for(store, row, lang, translate=translate, deadline=deadline)
        en_lines = payload["summary"]
        if lang != "en":
            en_lines = _summary_lines(row, "en", translate=translate, deadline=deadline)
        payload.update(
            {
                "readme_excerpt": row.get("readme_excerpt") or "",
                "summaries": {
                    "en": en_lines,
                    "zh": (row.get("summary_zh") or "").splitlines(),
                    "ko": (row.get("summary_ko") or "").splitlines(),
                },
                "related_topics": related,
                "collected_date": row.get("collected_date"),
                "snapshot_platform": row.get("platform"),
                "content_hash": row.get("content_hash"),
                "duplicates": store.radar_same_content(row.get("content_hash") or "", full_name),
            }
        )
        return JSONResponse(content={"item": payload})

    @app.post("/api/v1/radar/run", status_code=202)
    async def radar_run(request: Request) -> JSONResponse:
        """수집 job 등록 — operator+. GitHub/LLM 호출을 유발하므로 비동기 큐잉.

        body.platforms는 선택 — 생략 시 설정 전체. 각 플랫폼마다
        kind='radar_collect' job 1건을 만들고 {job_ids, platforms}를 반환한다.
        Idempotency-Key 필수(06_API §1.2)."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = IdempotencyGuard.begin(
            request,
            store,
            principal_id=principal_id(scope),
            route=f"{request.method} {request.url.path}",
            body=body,
        )
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        allowed = radar_platforms(settings)
        raw_platforms = payload.get("platforms")
        if raw_platforms is None:
            platforms = list(allowed)
        else:
            if not isinstance(raw_platforms, list):
                guard.release()
                return ctx.err(422, "validation", "platforms must be a list", request)
            if len(raw_platforms) > len(allowed):
                guard.release()
                return ctx.err(
                    422,
                    "validation",
                    f"platforms must have at most {len(allowed)} items",
                    request,
                )
            bad = [p for p in raw_platforms if p not in allowed]
            if bad:
                guard.release()
                return ctx.err(
                    422,
                    "validation",
                    f"unknown platforms: {bad} (allowed: {allowed})",
                    request,
                )
            platforms = [str(p) for p in raw_platforms]
        if ctx._rate_hit("radar_run", f"org:{scope.org_id}", 3600.0, _RADAR_RUN_PER_HOUR):
            return guard.error(
                request,
                ctx,
                429,
                "too_many_attempts",
                "radar run rate limit exceeded",
            )
        job_ids: list[str] = []
        for p in platforms:
            job = store.create_job(
                RADAR_JOB_KIND,
                organization_id=scope.org_id,
                resource_id=p,
            )
            job_ids.append(str(job["id"]))
        ctx._audit(
            request,
            "radar_collect_enqueued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"job_ids": job_ids, "platforms": platforms},
        )
        resp = {"job_ids": job_ids, "platforms": platforms}
        guard.store_response(status=202, payload=resp)
        return JSONResponse(status_code=202, content=resp)
