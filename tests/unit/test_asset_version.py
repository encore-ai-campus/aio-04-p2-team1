"""US1 단위 테스트 — AssetVersion 불변성·dedup·목록 필터 (T015, UT-004 부분).

검증 범위:
- UNIQUE(asset_id,source_ref,content_hash) — 동일 키 중복 INSERT 거부.
- 동일 이름·다른 출처/해시 → 별개 버전 (spec AC1-4).
- 원본 내용 변경 → 새 버전, 기존 버전 행은 불변 보존 (AC1-5).
- search_assets는 조직+공개 카탈로그를 보고 list_assets는 조직만 본다.
- latest_asset_versions가 자산별 최신 버전을 정확히 고른다.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "assets.db")
    yield s
    s.close()


def _asset(store: Store, *, org: str = "org1", source_id: str = "src1", name: str = "demo"):
    return store.create_asset(
        organization_id=org,
        source_id=source_id,
        asset_type="skill",
        name=name,
        provider="acme",
    )


def test_version_unique_key_rejects_duplicate(store: Store) -> None:
    """동일 (asset_id,source_ref,content_hash) 재INSERT는 무결성 오류."""
    asset = _asset(store)
    v1 = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="commit-abc",
        content_hash="h" * 64,
    )
    assert v1["id"]
    with pytest.raises(sqlite3.IntegrityError):
        store.create_asset_version(
            asset_id=str(asset["id"]),
            source_ref="commit-abc",
            content_hash="h" * 64,
        )
    # 조회는 기존 행을 돌려준다 — 재사용 경로.
    got = store.get_asset_version_by_key(str(asset["id"]), "commit-abc", "h" * 64)
    assert got is not None and got["id"] == v1["id"]


def test_same_name_different_source_or_hash_is_separate_version(store: Store) -> None:
    """동일 이름이라도 출처(source_id)·해시가 다르면 별개 자산·버전."""
    a1 = _asset(store, source_id="src-a", name="same-name")
    a2 = _asset(store, source_id="src-b", name="same-name")
    assert a1["id"] != a2["id"]

    v1 = store.create_asset_version(asset_id=str(a1["id"]), source_ref="r1", content_hash="h1")
    v2 = store.create_asset_version(asset_id=str(a2["id"]), source_ref="r1", content_hash="h1")
    v3 = store.create_asset_version(asset_id=str(a1["id"]), source_ref="r1", content_hash="h2")
    assert len({v1["id"], v2["id"], v3["id"]}) == 3
    # 같은 자산·같은 ref라도 해시가 다르면 별개 버전 — 이전 버전 보존.
    versions = store.list_asset_versions(str(a1["id"]))
    assert {v["content_hash"] for v in versions} == {"h1", "h2"}


def test_content_change_new_version_old_row_immutable(store: Store) -> None:
    """재import로 내용이 바뀌면 새 버전 — 기존 행은 그대로 남는다."""
    asset = _asset(store)
    v1 = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash="old-hash",
        manifest={"version": "1.0.0"},
    )
    v2 = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash="new-hash",
        manifest={"version": "1.0.1"},
    )
    assert v1["id"] != v2["id"]
    # 기존 행 재조회 — 내용이 변하지 않았다(불변).
    again = store.get_asset_version(str(v1["id"]))
    assert again is not None
    assert again["content_hash"] == "old-hash"
    assert "1.0.0" in str(again["manifest"])


def test_search_assets_includes_public_catalog(store: Store) -> None:
    """GET /assets는 조직 자산 + 공개 카탈로그(org='')를 함께 반환."""
    mine = _asset(store, org="org1", name="org-asset")
    public = store.create_asset(
        organization_id="",
        source_id="src-pub",
        name="public-asset",
        provider="pub",
    )
    other = _asset(store, org="org2", name="other-org-asset")

    rows = store.search_assets("org1")
    ids = {r["id"] for r in rows}
    assert {mine["id"], public["id"]} <= ids
    assert other["id"] not in ids

    # list_assets(기존 메서드)는 조직 전용 — 공개 행을 포함하지 않는다.
    org_only = {r["id"] for r in store.list_assets("org1")}
    assert mine["id"] in org_only
    assert public["id"] not in org_only


def test_search_assets_filters_and_cursor(store: Store) -> None:
    for i in range(3):
        store.create_asset(
            organization_id="org1",
            name=f"pkg-{i}",
            asset_type="skill" if i % 2 == 0 else "plugin",
            provider="acme" if i else "other",
        )
    rows = store.search_assets("org1", asset_type="skill")
    assert len(rows) == 2
    rows = store.search_assets("org1", provider="acme")
    assert len(rows) == 2
    rows = store.search_assets("org1", query="pkg-1")
    assert [r["name"] for r in rows] == ["pkg-1"]

    # keyset 커서 — 첫 페이지 후 다음 페이지에 중복 없음.
    page1 = store.search_assets("org1", limit=2)
    assert len(page1) == 2
    last = page1[-1]
    page2 = store.search_assets("org1", limit=2, cursor=(str(last["created_at"]), str(last["id"])))
    assert {r["id"] for r in page2}.isdisjoint({r["id"] for r in page1})


@pytest.mark.parametrize("clock_offset", [0, -5])
def test_latest_asset_versions_picks_newest(store: Store, monkeypatch, clock_offset) -> None:
    from agentcenter.store.catalog_domain import assets

    a1 = _asset(store, name="a1")
    a2 = _asset(store, name="a2")
    clock = datetime(2026, 12, 9, tzinfo=UTC)
    monkeypatch.setattr(assets, "_now", lambda: clock)
    ids = iter(["f" * 32, "0" * 32])
    monkeypatch.setattr(assets, "_new_id", lambda: next(ids))
    store.create_asset_version(asset_id=str(a1["id"]), source_ref="r", content_hash="h1")
    clock += timedelta(seconds=clock_offset)
    v2 = store.create_asset_version(asset_id=str(a1["id"]), source_ref="r", content_hash="h2")
    latest = store.latest_asset_versions([str(a1["id"]), str(a2["id"])])
    assert latest[str(a1["id"])]["id"] == v2["id"]
    assert str(a2["id"]) not in latest
    versions = store.list_asset_versions(str(a1["id"]), limit=1)
    next_page = store.list_asset_versions(
        str(a1["id"]), cursor=(versions[0]["created_at"], versions[0]["id"])
    )
    assert [v["id"] for v in next_page] == [v2["id"]]


def test_asset_version_order_survives_concurrent_store_writers(tmp_path, monkeypatch) -> None:
    from agentcenter.store.catalog_domain import assets

    path = tmp_path / "concurrent-assets.db"
    first, second = Store(path), Store(path)
    try:
        asset = _asset(first)
        monkeypatch.setattr(assets, "_now", lambda: datetime(2026, 12, 9, tzinfo=UTC))

        def create(i):
            writer = first if i % 2 else second
            return writer.create_asset_version(
                asset_id=asset["id"], source_ref="r", content_hash=f"h{i}"
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            created = list(pool.map(create, range(8)))
        assert len({v["created_at"] for v in created}) == 8
    finally:
        first.close()
        second.close()

    reopened = Store(path)
    try:
        versions = reopened.list_asset_versions(asset["id"])
        assert len(versions) == 8
        latest = reopened.latest_asset_versions([asset["id"]])
        assert latest[asset["id"]]["id"] == versions[-1]["id"]
        assert {v["id"] for v in versions} == {v["id"] for v in created}
    finally:
        reopened.close()
