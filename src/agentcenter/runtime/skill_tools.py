"""Assistant 스킬레이더 도구 실행 (2026-12-13, 담당: Claude Code 백엔드).

도구 6개(모두 조회 전용, side_effect='read'):
- skill_list_own            본인 소유 기기의 로컬 Skill 목록
- skill_detail_own          본인 기기 Skill 한 건의 상세
- radar_search              레이더 수집분 키워드 일치 + 저장된 Skill 자산 키워드 검색
- skill_compare_own         본인 기기 설치본과 레이더 후보 비교(동일 패키지/같은 이름/판단 불가)
- skill_install_target_own  본인 기기·소스 기준 개인 설치 화면에 넘길 확인 정보(설치 실행 없음)
- skill_install_status_own  본인이 동의한 개인 설치 요청의 읽기 전용 상태

규칙
- 실행 시점마다 actor(로그인 사용자)의 활성 멤버십을 다시 확인한다(authorize_user).
- 소유 기기는 machines.owner_user_id == 본인 user_id 로만 판단한다. 소유자 미지정 기기는
  본인 것으로 보지 않는다. 다른 사람 기기·다른 조직 기기는 "없음"과 같은 응답을 낸다.
- 모델 입력 값(machine_id·source_id 등)은 신뢰하지 않고 서버가 소유 여부를 확인한다.
- 결과에는 SKILL.md 본문·설치 경로 원문을 넣지 않는다(설명 요약만).
- 계약 필드는 docs 없이 이 파일 상단과 보고서에 기록한다(UI 계약 보고 대상).
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

from ..config import get_settings
from ..services import (
    korean_generation,
    personal_install,
    radar_access,
    radar_skill_cards,
    skill_candidates,
    skill_inspection,
)
from ..services.operations.scan_policy import _capability_verified
from ..services.tenancy import role_allows
from . import radar_routing
from .conversation.queries import authorize_user
from .skill_cards import INSTALL_STATE_TEXT, install_display

RADAR_WINDOW_DAYS = 30
MAX_ITEMS = 20
MAX_QUERY = 100
DESC_LIMIT = 300
_TOKEN_SPLIT = re.compile(r"[\s,./:;_\-()\[\]{}]+")


class ToolInputError(ValueError):
    pass


def _text(args: dict[str, Any], key: str, *, required: bool = False, limit: int = 200) -> str:
    value = args.get(key)
    if value is None or value == "":
        if required:
            raise ToolInputError(f"{key} is required")
        return ""
    if not isinstance(value, str):
        raise ToolInputError(f"{key} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise ToolInputError(f"{key} too long")
    if required and not value:
        raise ToolInputError(f"{key} is required")
    return value


def _limit(args: dict[str, Any], default: int = 10) -> int:
    value = args.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolInputError("limit must be an integer")
    return max(1, min(MAX_ITEMS, value))


def _user_id(store: Any, org: str, actor: str) -> str:
    """로그인 사용자 아이디 — 활성 멤버십·사용자 존재를 실행 시점에 다시 확인한다."""
    return authorize_user(store, org, actor, admin=False)


def _owned_machine(store: Any, org: str, machine_id: str, user_id: str) -> dict[str, Any] | None:
    """본인 소유 기기만 돌려준다. 미지정 소유자·다른 사람·다른 조직은 모두 None."""
    if not machine_id or len(machine_id) > 128:
        return None
    machine = store.get_machine(machine_id)
    if not machine or str(machine.get("organization_id") or "") != org:
        return None
    if str(machine.get("owner_user_id") or "") != user_id:
        return None
    return machine


def _resolve_owned_machine(
    store: Any, org: str, user_id: str, value: str
) -> tuple[dict[str, Any] | None, bool]:
    """Resolve an ID or unique own display name without exposing foreign machines."""
    machine = _owned_machine(store, org, value, user_id)
    if machine is not None or store.get_machine(value) is not None:
        return machine, False
    matches = []
    cursor = None
    while True:
        page = store.list_machines(org, limit=1000, cursor=cursor)
        matches.extend(m for m in page if m.get("name") == value
                       and str(m.get("owner_user_id") or "") == user_id)
        if len(matches) > 1:
            return None, True
        if len(page) < 1000:
            break
        last = page[-1]
        cursor = (str(last["created_at"]), str(last["id"]))
    return (matches[0] if matches else None), False


def _short(value: Any, limit: int = DESC_LIMIT) -> str:
    return str(value or "")[:limit]


def _scope(org: str, user_id: str) -> SimpleNamespace:
    return SimpleNamespace(kind="session", user_id=user_id, org_id=org)


# ---- 1단계: 본인 Skill 목록·상세 ----


def _skill_brief(row: dict[str, Any]) -> dict[str, Any]:
    korean = row.get("korean") or {}
    ko = korean.get("description_ko") or None
    inspection = row.get("inspection") or {}
    return {
        "name": str(row.get("name") or ""),
        "machine_id": str(row.get("machine_id") or ""),
        "machine_name": str(row.get("machine_name") or ""),
        "source_id": str(row.get("source_id") or ""),
        "enabled": bool(row.get("enabled")),
        "version": _short(row.get("version"), 80),
        "description": _short(row.get("description")),
        "description_ko": _short(ko) if ko else None,
        # generated | asset_match | original_korean | None(설명 없음) — korean-content-v2 basis
        "description_ko_basis": korean.get("basis") if ko else None,
        "synced_at": row.get("synced_at"),
        "inspection": {
            "state": inspection.get("state"),
            "risk": inspection.get("risk"),
            "completeness": inspection.get("completeness"),
            "finding_count": inspection.get("finding_count"),
            "uninspected_reason": inspection.get("uninspected_reason"),
            "rule_set_version": inspection.get("rule_set_version"),
            "current_rule_set_version": inspection.get("current_rule_set_version"),
            "inspected_at": inspection.get("inspected_at"),
        },
        "package_sha256": str(row.get("package_sha256") or "") or None,
    }


_NAME_FILLER = re.compile(r"스킬|skills?|[^0-9a-z가-힣]+")


def _loose(value: Any) -> str:
    return _NAME_FILLER.sub("", str(value or "").lower())


def _near_names(query: str, rows: list[Any]) -> list[Any]:
    """정확히 말하지 않은 이름 — 띄어쓰기·기호·'스킬'을 빼고 이름과 겹치는 본인 Skill."""
    needle = _loose(query)
    words = [w for w in (_loose(p) for p in re.split(r"[\s_\-./]+", query)) if len(w) >= 2]
    found = []
    for row in rows:
        name = _loose(row["name"])
        if name and (
            (len(needle) >= 2 and (needle in name or name in needle))
            or any(w in name for w in words)
        ):
            found.append(row)
    return found


def skill_list_own(store: Any, org: str, actor: str, args: dict[str, Any]) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    query = _text(args, "query", limit=MAX_QUERY)
    machine_id = _text(args, "machine_id", limit=128)
    if machine_id:
        machine, ambiguous = _resolve_owned_machine(store, org, user_id, machine_id)
        if ambiguous:
            return {"status": "machine_required", "scope": "own_machines",
                    "total": 0, "shown": 0, "items": [],
                    "note": "같은 이름의 본인 기기가 여러 대입니다. 기기 ID를 선택해 주세요."}
        if machine is None:
            return {"scope": "own_machines", "total": 0, "shown": 0,
                    "items": [], "machine_found": False}
        machine_id = str(machine["id"])
    limit = _limit(args)
    # owner_user_id가 비어 있으면 필터가 꺼지므로 user_id는 항상 채워진 값만 쓴다.
    rows = store.list_skills(
        org,
        machine_id=machine_id or None,
        q=query or None,
        owner_user_id=user_id,
        limit=1000,
    )
    approximate = False
    if query and not rows:
        rows = _near_names(query, store.list_skills(
            org, machine_id=machine_id or None, owner_user_id=user_id, limit=1000))
        approximate = bool(rows)
    skill_inspection.attach_inspection(store, org, rows)
    korean_generation.attach_korean(store, org, rows)
    rows = [dict(r) for r in rows]
    items = [_skill_brief(r) for r in rows[:limit]]
    out = {
        "scope": "own_machines",
        "basis": "owner_user_id = requesting user",
        "total": len(rows),
        "shown": len(items),
        "items": items,
        "note": "같은 이름이라도 machine_id·source_id로 구분된다. "
        "설명은 원문 요약이며 검사 결과는 안전 보증이 아니다.",
    }
    if approximate:
        out["name_match"] = "approximate"
        out["note"] += (
            " 말한 이름과 정확히 같은 Skill은 없어 비슷한 이름을 찾았다. 실제 이름을 밝혀 답하고, "
            "여러 개면 어느 것인지 되묻는다."
        )
    return out


def skill_detail_own(store: Any, org: str, actor: str, args: dict[str, Any]) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    machine_id = _text(args, "machine_id", required=True, limit=128)
    source_id = _text(args, "source_id", required=True, limit=256)
    name = _text(args, "name", required=True, limit=128)
    machine, ambiguous = _resolve_owned_machine(store, org, user_id, machine_id)
    if ambiguous:
        return {"status": "machine_required", "found": False, "reason": "machine_required"}
    if machine is None:
        return {"found": False, "reason": "not_found_in_own_machines"}
    machine_id = str(machine["id"])
    row = store.get_local_skill(org, machine_id=machine_id, source_id=source_id, name=name)
    if row is None:
        return {"found": False, "reason": "not_found_in_own_machines"}
    machine = store.get_machine(machine_id) or {}
    item = dict(row)
    item["machine_name"] = machine.get("name") or ""
    skill_inspection.attach_inspection(store, org, [item])
    korean_generation.attach_korean(store, org, [item])
    try:
        allowed = json.loads(str(item.get("allowed_tools_json") or "[]"))
    except ValueError:
        allowed = []
    out = _skill_brief(item)
    out.update(
        found=True,
        relpath=_short(item.get("relpath"), 260),
        has_skill_md=bool(item.get("has_skill_md")),
        parse_error=_short(item.get("parse_error"), 200),
        file_count=int(item.get("file_count") or 0),
        size_bytes=int(item.get("size_bytes") or 0),
        license=_short(item.get("license"), 80),
        allowed_tools=[str(t)[:80] for t in allowed[:20]] if isinstance(allowed, list) else [],
    )
    return out


# ---- 2단계: 레이더 후보 검색·본인 Skill 비교 ----


def _terms(query: str) -> list[str]:
    terms = [t.lower() for t in _TOKEN_SPLIT.split(query) if t]
    return list(dict.fromkeys(terms))[:8]


_ASCII_TERM = re.compile(r"[a-z0-9+#.]+")


def _term_in(term: str, text: str) -> bool:
    """검색어가 본문에 있는가. 영문·숫자 검색어는 단어 단위로만 맞춘다 — 글자 조각으로 맞추면
    "ui"가 build·guide·quick에 걸려 무관한 저장소가 섞였다(2026-12-13 배포 확인). 복수형(s·es)은
    같은 단어로 본다. 한글 등은 조사가 붙으므로 포함 여부로 맞춘다. 대소문자는 구분하지 않는다."""
    term, text = term.casefold(), text.casefold()
    if _ASCII_TERM.fullmatch(term):
        pattern = rf"(?<![a-z0-9]){re.escape(term)}(?:s|es)?(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return term in text


_GITHUB_REPO = re.compile(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:[#?/]|$)", re.I)


def _asset_repo(store: Any, asset_id: Any) -> str | None:
    """owner/name of the GitHub repository a catalog asset was imported from."""
    asset = store.get_asset(str(asset_id or "")) or {}
    source = store.get_source(str(asset.get("source_id") or "")) or {}
    for url in (asset.get("upstream_id"), source.get("source_url")):
        found = _GITHUB_REPO.search(str(url or ""))
        if found:
            return found.group(1)
    return None


def _radar_matches(store: Any, query: str, limit: int) -> list[dict[str, Any]]:
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(days=RADAR_WINDOW_DAYS)).date().isoformat()
    latest: dict[str, dict[str, Any]] = {}
    for row in store.radar_items_since(since):
        repo = str(row.get("repo_full_name") or "")
        if not repo:
            continue
        kept = latest.get(repo)
        if kept is None or str(row.get("collected_date") or "") > str(
            kept.get("collected_date") or ""
        ):
            latest[repo] = row
    terms = _terms(query)
    scored = []
    for repo, row in latest.items():
        topics = json.loads(row.get("topics_json") or "[]")
        fields = {
            "name": repo.lower(),
            "description": str(row.get("description") or "").lower(),
            "topics": " ".join(str(t) for t in topics).lower(),
            "summary": " ".join(
                str(row.get(k) or "") for k in ("summary_ko", "summary_en")
            ).lower(),
        }
        matched = {f for f, text in fields.items() for t in terms if _term_in(t, text)}
        hits = sum(1 for t in terms if any(_term_in(t, text) for text in fields.values()))
        if not hits:
            continue
        scored.append((-hits, -int(row.get("stars") or 0), repo, row, sorted(matched)))
    scored.sort(key=lambda s: (s[0], s[1], s[2]))
    out = []
    for _h, _s, repo, row, matched in scored[:limit]:
        out.append(
            {
                "repo": repo,
                "url": row.get("repo_url"),
                "platform": row.get("platform"),
                "collected_date": row.get("collected_date"),
                "stars": row.get("stars"),
                "license": row.get("license") or None,
                "topics": [str(t)[:40] for t in json.loads(row.get("topics_json") or "[]")][:10],
                "description": _short(row.get("description")),
                "matched_fields": matched,
            }
        )
    return out


def _example_topics(store: Any, limit: int = 3) -> list[str]:
    """결과가 없을 때 예시로 보여 줄, 최근 수집분에서 많이 나온 주제."""
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(days=RADAR_WINDOW_DAYS)).date().isoformat()
    counts: dict[str, int] = {}
    for row in store.radar_items_since(since):
        for topic in set(json.loads(row.get("topics_json") or "[]")):
            if str(topic).lower() not in {"skill", "skills", "agent-skills"}:
                counts[str(topic)[:40]] = counts.get(str(topic)[:40], 0) + 1
    return sorted(counts, key=lambda t: (-counts[t], t))[:limit]


def radar_search(store: Any, org: str, actor: str, args: dict[str, Any]) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    query = _text(args, "query", required=True, limit=MAX_QUERY)
    limit = _limit(args, default=5)
    if not radar_routing.topic_words(query):
        # "스킬"·"*" 같은 말로 전체 목록을 흉내 내지 않는다.
        return {"status": "topic_required", "note": "검색 주제나 용도를 사용자에게 되물으세요."}
    settings = get_settings()
    access = radar_access.safe_evaluate(store, settings, _scope(org, user_id))
    if not access.get("allowed"):
        # 레이더 목록은 조직의 수집기가 연결된 동안만 보여 준다(radar-access-v2).
        # 다른 경로로 우회하지 않는다.
        return {
            "status": "collector_required",
            "reason": access.get("reason"),
            "radar": [],
            "catalog": [],
        }
    radar = _radar_matches(store, query, limit)
    catalog: list[dict[str, Any]] = []
    catalog_status = "completed"
    try:
        found = skill_candidates.search_candidates(
            store, org, query=query, method="keyword", limit=limit
        )
        catalog = [
            {
                "name": c.get("name"),
                "asset_id": c.get("asset_id"),
                "version_id": c.get("version_id"),
                "source_ref": c.get("source_ref"),
                "repo": _asset_repo(store, c.get("asset_id")),
                "keyword_rank": c.get("rank"),
            }
            for c in found.get("items", [])
        ]
    except skill_candidates.CandidateError as error:
        catalog_status = f"unavailable:{error.code}"
    topics = [] if radar or catalog else _example_topics(store)
    return {
        "status": "completed",
        "query": query,
        "example_topics": topics,
        "radar": {
            "source": "radar_items (GitHub 공개 메타데이터)",
            "search_scope": f"최근 {RADAR_WINDOW_DAYS}일 수집분의 저장소별 최신 항목",
            "method": "keyword_contains",
            "items": radar,
        },
        "catalog": {
            "source": "저장된 Skill 자산 메타데이터(조직 범위)",
            "search_scope": "최신 버전 기준 최대 100개 자산",
            "method": "keyword BM25F",
            "status": catalog_status,
            "items": catalog,
        },
        "semantic_search": "not_connected",
        "note": "일치 근거는 키워드 포함 여부다. 같은 기능이라는 뜻이 아니다. "
        "의미 검색은 연결되지 않았다. 본인에게 설치된 Skill을 이름으로 묻는 질문이면 "
        "skill_list_own(query=이름)과 skill_detail_own으로 본다.",
    }


def _classify(item: dict[str, Any]) -> str:
    if not item.get("package_sha256"):
        return "undetermined"
    if item.get("installed"):
        return "same_package"
    if item.get("conflicts"):
        return "possible_similar"
    return "not_installed"


def skill_compare_own(store: Any, org: str, actor: str, args: dict[str, Any]) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    machine_id = _text(args, "machine_id", required=True, limit=128)
    repo = _text(args, "repo", required=True, limit=200)
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise ToolInputError("repo must be owner/name")
    machine, ambiguous = _resolve_owned_machine(store, org, user_id, machine_id)
    if ambiguous:
        return {"status": "machine_required",
                "note": "같은 이름의 본인 기기가 여러 대입니다. 기기 ID를 선택해 주세요."}
    if machine is None:
        return {"status": "machine_not_found"}
    machine_id = str(machine["id"])
    data = radar_skill_cards.candidate_cards(store, org, repo, machine_id)
    discovery = data.get("discovery") or {}
    if discovery.get("status") in (None, "not_requested"):
        return {"status": "candidates_not_requested", "repo": repo}
    if discovery.get("status") != "completed":
        # 조회 실패·진행 중이면 "후보 없음"으로 바꿔 말하지 않는다.
        return {
            "status": "candidates_not_ready",
            "repo": repo,
            "discovery_status": discovery.get("status"),
        }
    candidates = []
    for item in data.get("items", [])[:MAX_ITEMS]:
        candidates.append(
            {
                "skill_path": item.get("skill_path"),
                "folder_name": item.get("folder_name"),
                "classification": _classify(item),
                "matched_local": [
                    {
                        "name": r.get("name"),
                        "source_id": r.get("source_id"),
                        "enabled": bool(r.get("enabled")),
                    }
                    for r in item.get("installed") or []
                ],
                "same_name_different_package": [str(s) for s in item.get("conflicts") or []],
                "package_identity_available": bool(item.get("package_sha256")),
            }
        )
    return {
        "status": "completed",
        "repo": repo,
        "commit_sha": discovery.get("commit_sha"),
        "machine_id": machine_id,
        "basis": {
            "same_package": "패키지 SHA-256이 같은 설치본이 이 기기에 있음",
            "possible_similar": "같은 폴더 이름이지만 패키지 SHA-256이 다름. "
            "기능이 같은지는 검증되지 않음",
            "not_installed": "이 기기에 같은 패키지·같은 이름의 설치본이 없음",
            "undetermined": "패키지 식별값이 없어 판단 불가",
        },
        "candidate_count": len(data.get("items", [])),
        "shown": len(candidates),
        "candidates": candidates,
    }


# ---- 3단계: 기존 개인 설치 화면으로 넘길 확인 정보 (실행 없음) ----


def _blocker(code: str, detail: str = "") -> dict[str, str]:
    return {"code": code, "detail": detail}


def _default_target(
    store: Any, org: str, user_id: str, machine_id: str, source_id: str
) -> tuple[str, str, dict[str, Any] | None]:
    """기기·소스를 말하지 않았을 때 본인 기기가 1대·설치 가능 소스가 1개면 그것을 쓴다.

    여럿이면 고를 수 있는 본인 목록만 돌려준다(2026-12-13 배포 #9: 기기 1대인데 되물음).
    다른 사람·소유자 없는 기기는 후보에 넣지 않는다."""
    if not machine_id:
        own = [
            m for m in store.list_machines(org, limit=1000)
            if str(m.get("owner_user_id") or "") == user_id
        ]  # fmt: skip
        if len(own) != 1:
            return "", "", {
                "status": "machine_required",
                "machines": [{"machine_id": m["id"], "name": m.get("name")} for m in own],
                "note": "본인 기기가 여러 대이거나 없다. 설치할 기기를 사용자에게 물어본다.",
            }
        machine_id = str(own[0]["id"])
    else:
        machine, ambiguous = _resolve_owned_machine(store, org, user_id, machine_id)
        if ambiguous:
            return machine_id, source_id, {"status": "machine_required",
                "note": "같은 이름의 본인 기기가 여러 대입니다. 기기 ID를 선택해 주세요."}
        if machine is None:
            return machine_id, source_id, {"status": "machine_not_found"}
        machine_id = str(machine["id"])
    if not source_id:
        usable = [
            str(s.get("source_id") or "")
            for s in store.list_skill_sources(org, machine_id=machine_id, owner_user_id=user_id)
            if int(s.get("reachable") or 0)
            and s.get("source_id") in personal_install.ALLOWED_SOURCES
        ]  # fmt: skip
        if len(usable) != 1:
            return machine_id, "", {
                "status": "source_required",
                "machine_id": machine_id,
                "sources": usable,
                "note": "설치할 소스가 여럿이거나 없다. 사용자에게 소스를 물어본다.",
            }
        source_id = usable[0]
    return machine_id, source_id, None


def skill_install_target_own(
    store: Any, org: str, actor: str, args: dict[str, Any]
) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    repo = _text(args, "repo", required=True, limit=200)
    skill_path = _text(args, "skill_path", required=True, limit=300)
    machine_id = _text(args, "machine_id", limit=128)
    source_id = _text(args, "source_id", limit=64)
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise ToolInputError("repo must be owner/name")
    machine_id, source_id, pending = _default_target(store, org, user_id, machine_id, source_id)
    if pending is not None:
        return pending
    machine = _owned_machine(store, org, machine_id, user_id)
    if machine is None:
        return {"status": "machine_not_found"}
    settings = get_settings()
    data = radar_skill_cards.candidate_cards(store, org, repo, machine_id)
    item = next((i for i in data.get("items", []) if i.get("skill_path") == skill_path), None)
    if item is None:
        return {"status": "candidate_not_found"}
    handoff = {
        "ui_target": "personal_install",
        "repo": repo,
        "commit_sha": data.get("discovery", {}).get("commit_sha"),
        "skill_path": skill_path,
        "machine_id": machine_id,
        "source_id": source_id,
        "asset_version_id": item.get("version_id"),
        "package_sha256": item.get("package_sha256"),
    }
    checks: dict[str, Any] = {
        "server_feature": "enabled" if personal_install.enabled(settings) else "disabled",
        "install_capability": "verified"
        if _capability_verified(store, org, "install")
        else "not_verified",
        "collector_install_executor": "not_checked_by_server",
        "requires_license_acknowledgment": False,
    }
    blockers: list[dict[str, str]] = []
    # 동의·설치 API는 operator 이상만 호출할 수 있다 — 화면으로 보내기 전에 알린다.
    role = str((store.get_membership(org, user_id) or {}).get("role") or "")
    if not role_allows(role, "operator"):
        blockers.append(_blocker("operator_required", "개인 설치는 operator 권한이 필요함"))
    if checks["server_feature"] != "enabled":
        blockers.append(_blocker("personal_install_disabled", "서버 개인 설치 기능이 꺼져 있음"))
    if checks["install_capability"] != "verified":
        blockers.append(_blocker("unsupported_capability", "설치 능력 검증 기록이 없음"))
    if item.get("version_id") is None:
        blockers.append(_blocker("not_imported", "후보가 아직 가져오기·연결되지 않음"))
        return _install_result("blocked", handoff, checks, blockers, item)
    if source_id not in personal_install.ALLOWED_SOURCES:
        blockers.append(_blocker("source_not_allowed", "허용되지 않은 설치 소스"))
    sources = store.list_skill_sources(org, machine_id=machine_id)
    if not any(s.get("source_id") == source_id and int(s.get("reachable") or 0) for s in sources):
        blockers.append(_blocker("source_unavailable", "이 기기에서 해당 소스에 접근할 수 없음"))
    try:
        state = personal_install.review_state(store, org, str(item["version_id"]))
        handoff["planned_folder_name"] = state["planned_folder_name"]
        handoff["license_state"] = state["license_state"]
        checks["requires_license_acknowledgment"] = state["license_state"] == "unknown"
        report = personal_install._check_scan(state)
        checks["scan"] = {"scan_report_id": report.get("id"), "risk": report.get("risk")}
        if store.find_inventory_skills(org, machine_id, source_id, state["planned_folder_name"]):
            blockers.append(_blocker("target_exists", "같은 이름의 Skill이 이미 설치되어 있음"))
    except personal_install.ConsentError as error:
        blockers.append(_blocker(error.code, str(error)))
    status = "blocked" if blockers else "ready_for_consent_screen"
    return _install_result(status, handoff, checks, blockers, item)


def _install_result(
    status: str,
    handoff: dict[str, Any],
    checks: dict[str, Any],
    blockers: list[dict[str, str]],
    item: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": status,
        "handoff": handoff,
        "checks": checks,
        "blockers": blockers,
        "candidate_classification": _classify(item),
        "note": "이 결과는 설치 실행이 아니다. "
        "동의·설치는 개인 설치 화면에서 사용자가 직접 진행한다. "
        "검사 통과는 안전 보증이 아니다. 수집기 설치 실행기 상태는 서버가 확인하지 못했다.",
    }


# ---- 4단계: 본인 설치 요청의 읽기 전용 상태 ----


def _explained(install: dict[str, Any]) -> dict[str, Any]:
    """원래 상태에 표시 상태와 그 뜻을 붙인다(모델이 작업 상태를 설치 완료로 읽지 않게)."""
    display = install_display(install)
    return {**install, "display": display, "meaning": INSTALL_STATE_TEXT[display]}


def skill_install_status_own(
    store: Any, org: str, actor: str, args: dict[str, Any]
) -> dict[str, Any]:
    user_id = _user_id(store, org, actor)
    consent_id = _text(args, "consent_id", limit=64)
    if not consent_id:
        rows = store.list_personal_install_consents(org, user_id, limit=_limit(args, default=5))
        items = []
        for row in rows:
            entry = personal_install.consent_json(row)
            entry["install"] = _explained(personal_install.install_status(store, row))
            items.append(entry)
        return {"scope": "own_consents", "shown": len(items), "items": items}
    row = store.get_personal_install_consent(consent_id)
    # 같은 조직이어도 동의자 본인이 아니면 존재를 알리지 않는다(단건 API와 달리 여기서 강제).
    if row is None or row.get("organization_id") != org or row.get("user_id") != user_id:
        return {"found": False, "reason": "not_found_for_requester"}
    out = personal_install.consent_json(row)
    out["found"] = True
    out["install"] = _explained(personal_install.install_status(store, row))
    out["read_only"] = True
    return out


# ---- 실행 진입점 ----

_HANDLERS = {
    "skill_list_own": skill_list_own,
    "skill_detail_own": skill_detail_own,
    "radar_search": radar_search,
    "skill_compare_own": skill_compare_own,
    "skill_install_target_own": skill_install_target_own,
    "skill_install_status_own": skill_install_status_own,
}
SKILL_TOOL_EXECUTORS = frozenset(f"builtin:{name}" for name in _HANDLERS)


def run(store: Any, org: str, actor: str, executor: str, args: dict[str, Any]) -> dict[str, Any]:
    """도구 1회 실행. 입력 오류는 ToolInputError, 권한 실패는 PermissionError로 올라간다."""
    name = executor.removeprefix("builtin:")
    handler = _HANDLERS.get(name)
    if handler is None:
        raise ValueError(f"unknown skill executor: {executor}")
    return handler(store, org, actor, args)
