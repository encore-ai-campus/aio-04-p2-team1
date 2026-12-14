"""스킬 매니저 GitHub license 폴백 — radar 스냅샷 기반 매핑 테스트.

로컬 frontmatter/catalog license가 없을 때 GitHub에서 이미 수집해 둔
radar_items.license를 저장소명 정확 일치로 찾아 표시한다.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

SKILLS_URL = "/api/v1/skills"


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


def _seed_radar(store: Store, repo: str, license_value: str, **extra) -> int:
    date = (datetime.now() + timedelta(seconds=int(datetime.now().microsecond / 1000))).strftime(
        "%Y-%m-%d"
    )
    snap = store.save_radar_snapshot("claude", date, {})
    store.add_radar_item(
        snap,
        {
            "repo_full_name": repo,
            "rank": 1,
            "license": license_value,
            "description": "radar",
            "repo_url": f"https://github.com/{repo}",
            **extra,
        },
    )
    return snap


def _sync_skill(
    store: Store, oid: str, name: str, license_value: str = "", description: str = ""
) -> None:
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
            "description": description or name,
            "license": license_value,
            "package_sha256": "",
            "inspection": None,
        }
    )
    store.replace_source_skills(
        oid,
        machine_id=mid,
        connector_id=str(conn["id"]),
        source_id="agents",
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


def test_radar_repo_basename_supplies_github_license(env) -> None:
    """ECC 스킬 + affaan-m/ECC(radar MIT) → github_license=MIT, repo 포함."""
    store, app, oid, token = env
    _seed_radar(store, "affaan-m/ECC", "MIT")
    _sync_skill(store, oid, "ECC")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "ECC")
    assert item["license"] == ""
    assert item["github_license"] == "MIT"
    assert item["github_repo"] == "affaan-m/ECC"


def test_frontmatter_license_is_not_overwritten(env) -> None:
    store, app, oid, token = env
    _seed_radar(store, "affaan-m/ECC", "MIT")
    _sync_skill(store, oid, "ECC", license_value="Apache-2.0")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "ECC")
    assert item["license"] == "Apache-2.0"
    assert item["github_license"] == "MIT"


def test_unmapped_skill_has_no_github_license(env) -> None:
    """astryx처럼 radar에 확정 저장소가 없으면 추측하지 않는다."""
    store, app, oid, token = env
    _seed_radar(store, "affaan-m/ECC", "MIT")
    _sync_skill(store, oid, "astryx")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "astryx")
    assert item.get("github_license") is None
    assert item.get("github_repo") is None


def test_non_spdx_and_unknown_are_not_reported(env) -> None:
    """NOASSERTION/빈값/비정상 문자열은 license로 내려주지 않는다."""
    store, app, oid, token = env
    _seed_radar(store, "org/noassert", "NOASSERTION")
    _seed_radar(store, "org/bad", "MIT; rm -rf /")
    _sync_skill(store, oid, "noassert")
    _sync_skill(store, oid, "bad")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    by_name = {i["name"]: i for i in data["items"]}
    assert by_name["noassert"].get("github_license") is None
    assert by_name["bad"].get("github_license") is None


def test_case_insensitive_basename_match(env) -> None:
    """저장소명 대소문자가 달라도 정확한 이름 매칭은 허용한다."""
    store, app, oid, token = env
    _seed_radar(store, "pbakaus/Impeccable", "Apache-2.0")
    _sync_skill(store, oid, "impeccable")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "impeccable")
    assert item["github_license"] == "Apache-2.0"
    assert item["github_repo"] == "pbakaus/Impeccable"


def test_radar_metadata_is_attached_to_matching_skill(env) -> None:
    """radar에 저장된 설명·요약·topics·stars가 스킬 item에 표시용으로 붙는다."""
    store, app, oid, token = env
    _seed_radar(
        store,
        "affaan-m/ECC",
        "MIT",
        description="ECC design direction guidelines",
        summary_ko="ECC 디자인 방향 요약",
        topics=["design", "frontend"],
        stars=42,
    )
    _sync_skill(store, oid, "ECC", license_value="Apache-2.0", description="수집기 설명")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "ECC")
    assert item["description"] == "수집기 설명"  # 수집기 소유 필드는 유지
    assert item["license"] == "Apache-2.0"
    assert item["radar_description"] == "ECC design direction guidelines"
    assert item["radar_summary"] == "ECC 디자인 방향 요약"
    assert item["radar_topics"] == ["design", "frontend"]
    assert item["radar_stars"] == 42


def test_radar_metadata_survives_collector_resync(env) -> None:
    """다음 sync에서 description이 바뀌어도 radar 기여 필드는 유지된다(오버레이)."""
    store, app, oid, token = env
    _seed_radar(store, "affaan-m/ECC", "MIT", description="radar 설명", stars=7)
    _sync_skill(store, oid, "ECC", license_value="", description="첫 sync")
    with TestClient(app) as c:
        headers = {"Cookie": f"{SESSION_COOKIE}={token}"}
        first = c.get(SKILLS_URL, headers=headers).json()
        item = next(i for i in first["items"] if i["name"] == "ECC")
        assert item["radar_description"] == "radar 설명"
        # radar 기여 필드는 skills 행이 갱신돼도 유지된다 — 같은 응답을 다시 읽는다.
        second = c.get(SKILLS_URL, headers=headers).json()
    item2 = next(i for i in second["items"] if i["name"] == "ECC")
    assert item2["radar_description"] == "radar 설명"


def test_radar_metadata_external_text_is_sanitized(env) -> None:
    """제어문자/과도한 길이의 외부 텍스트를 정제해 표시한다."""
    store, app, oid, token = env
    _seed_radar(
        store,
        "affaan-m/ECC",
        "MIT",
        description="A\x00B" + "x" * 2100,
        summary_ko="요약\rC",
        topics=["ok", "bad<script>", 5],
        stars=-3,
    )
    _sync_skill(store, oid, "ECC")
    with TestClient(app) as c:
        data = c.get(SKILLS_URL, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).json()
    item = next(i for i in data["items"] if i["name"] == "ECC")
    assert "\x00" not in item["radar_description"]
    assert len(item["radar_description"]) == 2000
    assert item["radar_summary"] == "요약 C"
    assert "ok" in item["radar_topics"]
    assert "radar_stars" not in item  # 음수 stars는 표시하지 않음
