"""스킬 라이선스 실시간 GitHub 조회 — resolver/sweep/캐시/attach 체인 테스트.

GitHubAPI는 실제 네트워크 없이 fake로 대체한다. 커버 범위: repo API license
hit, README 폴백, 음성 캐시, 토큰 없음 스킵, 레이트리밋 미캐시, 캐시 재사용,
/api/v1/skills attach 체인.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.skill_license_lookup import (
    lookup_skill_license,
    scan_readme_license,
    sweep_missing_license_skills,
)
from agentcenter.store.db import Store

SKILLS_URL = "/api/v1/skills"


class FakeGitHub:
    """호출을 기록하는 GitHubAPI fake — 네트워크 없음.

    repo_data는 full_name → repo json(또는 None=조회 실패) 매핑. 키가
    없으면 "*"를 보고 그것도 없으면 빈 dict를 돌려준다."""

    def __init__(self) -> None:
        self.code_results: list[dict] = []
        self.code_error = False
        self.repo_data: dict[str, dict | None] = {}
        self.readme = ""
        self.calls: list[str] = []
        self.closed = False

    def search_code(self, query: str, per_page: int = 10) -> list[dict] | None:
        self.calls.append(f"search:{query}")
        if self.code_error:
            return None
        return list(self.code_results)

    def search_repositories(self, query: str, per_page: int = 30) -> list[dict] | None:
        self.calls.append(f"reposearch:{query}")
        if getattr(self, "repo_search_error", False):
            return None
        return list(self.repo_search_results) if hasattr(self, "repo_search_results") else []

    def get_head_commit(self, full_name: str) -> str | None:
        self.calls.append(f"head:{full_name}")
        return getattr(self, "head_sha", None)

    def get_tree(self, full_name: str, sha: str) -> tuple[list[dict], bool] | None:
        self.calls.append(f"tree:{full_name}")
        return getattr(self, "tree_result", None)

    def get_repo(self, full_name: str) -> dict | None:
        self.calls.append(f"repo:{full_name}")
        if full_name in self.repo_data:
            return self.repo_data[full_name]
        return self.repo_data.get("*", {})

    def fetch_readme(self, full_name: str, max_chars: int = 3000) -> str:
        self.calls.append(f"readme:{full_name}")
        return self.readme

    def close(self) -> None:
        self.closed = True


def _hit(full_name: str, path: str = "") -> dict:
    """code search hit — path를 비우면 `skills/<basename>/SKILL.md` 구조."""
    if not path:
        basename = full_name.rsplit("/", 1)[-1]
        path = f"skills/{basename}/SKILL.md"
    return {"full_name": full_name, "path": path}


def _repo(license_value: str | None = None, stars: int = 0) -> dict:
    return {
        "license": {"spdx_id": license_value} if license_value else None,
        "stargazers_count": stars,
    }


def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    org = store.create_organization("SkillOrg")
    oid = str(org["id"])
    user = store.upsert_oidc_user("https://idp.test", "viewer", display_name="v")
    store.ensure_membership(oid, str(user["id"]), role="viewer")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    return store, app, oid, token


def _sync_skill(store: Store, oid: str, name: str, license_value: str = "") -> None:
    from agentcenter.services.local_skills import normalize_skill_row

    machine = store.create_machine(oid, "mac", os="macos")
    mid = str(machine["id"])
    cred = "conn-" + secrets.token_urlsafe(16)
    conn = store.create_connector(oid, mid, hash_token(cred))
    row = normalize_skill_row(
        {
            "name": name,
            "relpath": name,
            "enabled": True,
            "description": name,
            "license": license_value,
            "package_sha256": "",
            "inspection": None,
        }
    )
    store.replace_source_skills(
        oid,
        machine_id=mid,
        connector_id=str(conn["id"]),
        source_id="agents-" + secrets.token_hex(4),
        path="",
        reachable=True,
        skills_rows=[row],
        synced_at=datetime.now().isoformat(),
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    store, app, oid, token = _env(tmp_path, monkeypatch)
    yield store, app, oid, token
    store.close()


# ---- README 스캔 --------------------------------------------------------


def test_scan_readme_common_licenses() -> None:
    assert scan_readme_license("# proj\n\n## License\n\nMIT License") == "MIT"
    assert scan_readme_license("Licensed under the Apache License, Version 2.0") == "Apache-2.0"
    badge = "[![license](https://img.shields.io/badge/license-MIT-blue)]"
    assert scan_readme_license(badge) == "MIT"
    assert scan_readme_license("GNU General Public License version 3") == "GPL-3.0"
    assert scan_readme_license("released under the ISC license") == "ISC"
    assert scan_readme_license("Mozilla Public License 2.0") == "MPL-2.0"
    assert scan_readme_license("no license info here") == ""
    assert scan_readme_license("") == ""


# ---- resolver ------------------------------------------------------------


def test_repo_api_license_hit_skips_readme() -> None:
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx", "plugins/astryx/skills/astryx/SKILL.md")]
    api.repo_data = {"meta/astryx": _repo("MIT", stars=200)}
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "resolved"
    assert result["license"] == "MIT"
    assert result["repo"] == "meta/astryx"
    assert not any(c.startswith("readme:") for c in api.calls)


def test_readme_fallback_when_repo_license_null() -> None:
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx", "SKILL.md")]
    api.repo_data = {"meta/astryx": _repo(None, stars=5)}
    api.readme = "# astryx\n\n## License\n\nMIT License\n"
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "resolved"
    assert result["license"] == "MIT"
    assert "readme:meta/astryx" in api.calls


def test_structural_path_validation() -> None:
    """부모 디렉터리명이 스킬 이름과 다른 SKILL.md는 채택하지 않는다.

    astryx-design/은 astryx가 아니고, 무관한 레포의 임의 경로도 아니다."""
    api = FakeGitHub()
    api.code_results = [
        _hit("copy/rei-skills", "skills/astryx-design/SKILL.md"),
        _hit("random/docs", "guides/reference/SKILL.md"),
    ]
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "not_found"
    # 구조 검증 실패 후보는 get_repo 조회도 하지 않는다.
    assert not any(c.startswith("repo:") for c in api.calls)


def test_collection_repo_path_matches() -> None:
    """superpowers 계열 컬렉션의 skills/<name>/SKILL.md는 매칭된다."""
    api = FakeGitHub()
    api.code_results = [_hit("obra/superpowers", "skills/brainstorming/SKILL.md")]
    api.repo_data = {"obra/superpowers": _repo("MIT", stars=9000)}
    result = lookup_skill_license(api, "brainstorming")
    assert result["status"] == "resolved"
    assert result["repo"] == "obra/superpowers"
    assert result["license"] == "MIT"


def test_highest_stars_candidate_wins() -> None:
    api = FakeGitHub()
    api.code_results = [
        _hit("small/astryx-copy"),
        _hit("meta/astryx"),
    ]
    api.repo_data = {
        "small/astryx-copy": _repo("GPL-3.0", stars=1),
        "meta/astryx": _repo("MIT", stars=200),
    }
    result = lookup_skill_license(api, "astryx")
    assert result["repo"] == "meta/astryx"
    assert result["license"] == "MIT"


def test_repo_api_error_is_not_definitive() -> None:
    """repo API 실패(레이트리밍 백오프 소진)는 error — none/resolved가 아니다."""
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx")]
    api.repo_data = {"meta/astryx": None}  # GitHubAPI._get_json 재시도 소진 형태
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "error"


def test_search_api_error_is_not_not_found() -> None:
    """code search 자체 실패는 not_found로 음성 캐시하면 안 된다."""
    api = FakeGitHub()
    api.code_error = True
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "error"


def test_unsafe_name_skips_search() -> None:
    """쿼리를 깨는 문자가 있는 이름은 검색하지 않고 not_found."""
    api = FakeGitHub()
    result = lookup_skill_license(api, 'bad"name')
    assert result["status"] == "not_found"
    assert api.calls == []


# ---- sweep + 캐시 ---------------------------------------------------------


def _settings(token: str) -> SimpleNamespace:
    return SimpleNamespace(github_token=token)


def test_sweep_caches_resolved_and_skips_fresh(env) -> None:
    """캐시된 이름은 TTL 내 재조회하지 않는다 — API 중복 호출 없음."""
    store, _app, oid, _token = env
    _sync_skill(store, oid, "astryx")
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx")]
    api.repo_data = {"meta/astryx": _repo("MIT", stars=10)}
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats["resolved"] == 1
    calls_after_first = len(api.calls)
    assert calls_after_first > 0
    row = store.skill_license_lookup_all()["astryx"]
    assert row["license"] == "MIT"
    assert row["repo"] == "meta/astryx"
    # 두 번째 sweep — 캐시가 fresh라 API 호출 증가 없음.
    stats2 = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats2["scanned"] == 0
    assert len(api.calls) == calls_after_first


def test_sweep_negative_caches_not_found(env) -> None:
    store, _app, oid, _token = env
    _sync_skill(store, oid, "nosuchskill")
    api = FakeGitHub()
    api.code_results = []
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats["not_found"] == 1
    row = store.skill_license_lookup_all()["nosuchskill"]
    assert row["status"] == "not_found"
    assert row["license"] == ""
    # 음성 캐시도 fresh — 재검색하지 않는다.
    stats2 = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats2["scanned"] == 0


def test_sweep_no_token_graceful_skip(env) -> None:
    """토큰이 없으면 조용히 건너뛴다 — API 생성조차 하지 않는다."""
    store, _app, oid, _token = env
    _sync_skill(store, oid, "astryx")
    stats = sweep_missing_license_skills(store, _settings(""))
    assert stats["scanned"] == 0
    assert store.skill_license_lookup_all() == {}


def test_sweep_rate_limit_error_not_fresh_and_retried(env) -> None:
    """레이트리밍 등 error는 fresh로 캐시되지 않아 다음 sweep에 재시도된다.

    error 행은 로테이션 마커로만 기록된다 — 다른 이름을 굶기지 않기 위함."""
    store, _app, oid, _token = env
    _sync_skill(store, oid, "astryx")
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx")]
    api.repo_data = {"meta/astryx": None}  # 레이트리밋으로 repo 조회 실패
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats["error"] == 1
    row = store.skill_license_lookup_all().get("astryx")
    assert row is not None and row["status"] == "error" and row["license"] == ""
    assert "astryx" not in store.skill_license_lookup_fresh_names(7 * 24 * 3600)
    # 회복되면 다음 sweep에서 즉시 재시도되어 resolved로 캐시된다.
    api.repo_data = {"meta/astryx": _repo("MIT", stars=10)}
    stats2 = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats2["resolved"] == 1
    assert store.skill_license_lookup_all()["astryx"]["license"] == "MIT"


def test_error_names_do_not_starve_others(env) -> None:
    """영구 실패 이름이 로테이션 뒤로 밀려나 다른 이름도 조회된다."""
    store, _app, oid, _token = env
    _sync_skill(store, oid, "aaa-broken")
    _sync_skill(store, oid, "zzz-works")
    api = FakeGitHub()

    def search_router(query: str, per_page: int = 10) -> list[dict]:
        api.calls.append(f"search:{query}")
        if "aaa-broken" in query:
            return [_hit("x/aaa-broken")]
        return [_hit("z/zzz-works")]

    api.search_code = search_router  # type: ignore[method-assign]
    api.repo_data = {"x/aaa-broken": None, "z/zzz-works": _repo("MIT", stars=3)}
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api, max_names=1)
    assert stats["error"] == 1  # aaa-broken이 알파벳상 먼저라 첫 대상
    # 두 번째 sweep — aaa-broken은 재시도 대상이지만 로테이션상 zzz-works가 먼저.
    stats2 = sweep_missing_license_skills(store, _settings("tok"), api=api, max_names=1)
    assert stats2["resolved"] == 1
    assert store.skill_license_lookup_all()["zzz-works"]["license"] == "MIT"


def test_scan_readme_agpl_lgpl_not_confused_with_gpl() -> None:
    """agplv3 안의 gplv3 부분문자열이 GPL로 오탐되지 않는다."""
    assert scan_readme_license("GNU Affero General Public License v3") == "AGPL-3.0"
    assert scan_readme_license("agplv3 licensed") == "AGPL-3.0"
    assert scan_readme_license("lgplv3 licensed") == "LGPL-3.0"
    assert scan_readme_license("gplv3 licensed") == "GPL-3.0"


def test_sweep_skips_skills_with_frontmatter_license(env) -> None:
    """frontmatter license가 이미 있는 스킬은 조회 대상이 아니다."""
    store, _app, oid, _token = env
    _sync_skill(store, oid, "licensed", license_value="Apache-2.0")
    api = FakeGitHub()
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats["scanned"] == 0
    assert api.calls == []


def test_sweep_max_names_caps_api_usage(env) -> None:
    store, _app, oid, _token = env
    for i in range(8):
        _sync_skill(store, oid, f"skill{i}")
    api = FakeGitHub()
    api.code_results = []
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api, max_names=3)
    assert stats["scanned"] == 3
    # 이름당 repo 검색 + code 검색 2콜 — 매칭이 없으면 repo/readme 호출은 없다.
    assert len(api.calls) == 6
    assert not any(c.startswith(("repo:", "readme:", "tree:")) for c in api.calls)


# ---- exact-basename 전략 ---------------------------------------------------


def test_basename_repo_validated_by_tree() -> None:
    """레포명 exact match + tree에 SKILL.md 있음 — code search에 안 잡혀도 채택."""
    api = FakeGitHub()
    api.repo_search_results = [{"full_name": "JuliusBrussee/caveman"}]
    api.head_sha = "a" * 40
    api.tree_result = ([{"type": "blob", "path": "skills/caveman/SKILL.md"}], False)
    api.code_results = []  # code search는 대형 레포를 인덱싱하지 않는 경우 시뮬레이션
    api.repo_data = {"JuliusBrussee/caveman": _repo("Apache-2.0", stars=126000)}
    result = lookup_skill_license(api, "caveman")
    assert result["status"] == "resolved"
    assert result["repo"] == "JuliusBrussee/caveman"
    assert result["license"] == "Apache-2.0"


def test_basename_repo_without_skill_md_rejected() -> None:
    """동명이지만 SKILL.md가 없는 무관 레포(haskell-game형)는 채택하지 않는다."""
    api = FakeGitHub()
    api.repo_search_results = [{"full_name": "haskell-game/brainstorming"}]
    api.head_sha = "a" * 40
    api.tree_result = ([{"type": "blob", "path": "src/Game.hs"}], False)
    api.code_results = []
    result = lookup_skill_license(api, "brainstorming")
    assert result["status"] == "not_found"
    assert not any(c.startswith("repo:") for c in api.calls)


def test_basename_tree_error_is_not_not_found() -> None:
    """tree 검증 조회 실패는 error — 음성 캐시하면 안 된다."""
    api = FakeGitHub()
    api.repo_search_results = [{"full_name": "x/caveman"}]
    api.head_sha = None  # head 조회 실패
    api.code_results = []
    result = lookup_skill_license(api, "caveman")
    assert result["status"] == "error"


def test_basename_canonical_beats_copy_by_stars() -> None:
    """basename canonical이 code search 복제본보다 star가 많으면 canonical 채택."""
    api = FakeGitHub()
    api.repo_search_results = [{"full_name": "JuliusBrussee/caveman"}]
    api.head_sha = "a" * 40
    api.tree_result = ([{"type": "blob", "path": "skills/caveman/SKILL.md"}], False)
    api.code_results = [_hit("JuliusBrussee/cavekit", "skills/caveman/SKILL.md")]
    api.repo_data = {
        "JuliusBrussee/caveman": _repo("Apache-2.0", stars=126000),
        "JuliusBrussee/cavekit": _repo("MIT", stars=1100),
    }
    result = lookup_skill_license(api, "caveman")
    assert result["repo"] == "JuliusBrussee/caveman"
    assert result["license"] == "Apache-2.0"


def test_repo_search_error_is_not_not_found() -> None:
    """전략 1 검색 API 실패는 error — code search 미인덱싱 canonical을 음성 캐시하지 않는다."""
    api = FakeGitHub()
    api.repo_search_error = True
    api.code_results = []
    result = lookup_skill_license(api, "caveman")
    assert result["status"] == "error"


def test_code_search_candidate_can_outstar_basename() -> None:
    """star가 더 높은 code search 후보는 basename 후보를 이긴다 — 삽입 순서 편향 없음."""
    api = FakeGitHub()
    api.repo_search_results = [{"full_name": "tiny/brainstorming"}]
    api.head_sha = "a" * 40
    api.tree_result = ([{"type": "blob", "path": "SKILL.md"}], False)
    api.code_results = [_hit("obra/superpowers", "skills/brainstorming/SKILL.md")]
    api.repo_data = {
        "tiny/brainstorming": _repo("MIT", stars=5),
        "obra/superpowers": _repo("MIT", stars=9000),
    }
    result = lookup_skill_license(api, "brainstorming")
    assert result["repo"] == "obra/superpowers"


def test_partial_repo_error_still_resolves_other_candidate() -> None:
    """후보 하나의 get_repo가 실패해도 다른 후보로 확정한다 — 단 error는 아니다."""
    api = FakeGitHub()
    api.code_results = [
        _hit("small/astryx-copy"),
        _hit("meta/astryx"),
    ]
    api.repo_data = {"small/astryx-copy": None, "meta/astryx": _repo("MIT", stars=200)}
    result = lookup_skill_license(api, "astryx")
    assert result["status"] == "resolved"
    assert result["repo"] == "meta/astryx"


# ---- attach 체인 통합 ------------------------------------------------------


def test_cached_lookup_surfaces_as_github_license_in_api(env) -> None:
    """캐시된 조회 결과가 radar 폴백과 같은 필드로 내려간다 — 프론트 변경 없음."""
    store, app, oid, token = env
    _sync_skill(store, oid, "astryx")
    store.skill_license_lookup_put("astryx", "meta/astryx", "MIT", "resolved")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "astryx")
    assert item["license"] == ""
    assert item["github_license"] == "MIT"
    assert item["github_repo"] == "meta/astryx"


def test_negative_cache_attaches_nothing(env) -> None:
    store, app, oid, token = env
    _sync_skill(store, oid, "astryx")
    store.skill_license_lookup_put("astryx", "", "", "not_found")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "astryx")
    assert item.get("github_license") is None
    assert item.get("github_repo") is None


def test_malformed_cached_license_is_not_reported(env) -> None:
    """캐시에 비정상 문자열이 들어가 있어도 SPDX 정제를 통과해야만 표시한다."""
    store, app, oid, token = env
    _sync_skill(store, oid, "astryx")
    store.skill_license_lookup_put("astryx", "meta/astryx", "MIT; DROP TABLE", "resolved")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "astryx")
    assert item.get("github_license") is None


def test_cache_not_mixed_with_radar_repo(env) -> None:
    """radar가 repo만 매칭(license 없음)한 스킬에 다른 repo의 캐시 license를 섞지 않는다."""
    from datetime import timedelta as _td

    store, app, oid, token = env
    date = (datetime.now() + _td(seconds=1)).strftime("%Y-%m-%d")
    snap = store.save_radar_snapshot("claude", date, {})
    store.add_radar_item(
        snap,
        {
            "repo_full_name": "someone/astryx",
            "rank": 1,
            "license": "",
            "description": "radar",
            "repo_url": "https://github.com/someone/astryx",
        },
    )
    _sync_skill(store, oid, "astryx")
    store.skill_license_lookup_put("astryx", "meta/astryx", "MIT", "resolved")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "astryx")
    # radar repo(someone/astryx)와 캐시 license(meta/astryx의 MIT)가 섞이지 않는다.
    assert item.get("github_license") is None
    assert item["github_repo"] == "someone/astryx"


def test_ttl_expired_names_are_rechecked(env) -> None:
    """TTL이 지난 캐시는 fresh가 아니라 재조회된다."""
    from datetime import timedelta as _td

    store, _app, oid, _token = env
    _sync_skill(store, oid, "astryx")
    store.skill_license_lookup_put("astryx", "meta/astryx", "MIT", "resolved")
    # 캐시를 과거로 되돌린다 — TTL(기본 7일) 만료 상태.
    old = (datetime.now() - _td(days=8)).isoformat()
    with store.tx() as c:
        c.execute("UPDATE skill_license_lookup SET fetched_at=? WHERE name='astryx'", (old,))
    assert "astryx" not in store.skill_license_lookup_fresh_names(7 * 24 * 3600)
    api = FakeGitHub()
    api.code_results = [_hit("meta/astryx")]
    api.repo_data = {"meta/astryx": _repo("Apache-2.0", stars=10)}
    stats = sweep_missing_license_skills(store, _settings("tok"), api=api)
    assert stats["resolved"] == 1
    assert store.skill_license_lookup_all()["astryx"]["license"] == "Apache-2.0"
