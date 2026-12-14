"""US2 단위 테스트 — 자산 검색·추천 매핑 (T023/T026, catalog.py + store).

검증:
- search_assets: query(원문 이름)/type/provider 필터, 커서 페이지네이션.
- asset_extras: description_ko(완료 분석만), recommendation 필드
  (reasons·required_permissions·alternatives·support_status),
  인기 지표 없이 안전 판정하지 않음.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.services.catalog import asset_extras
from agentcenter.store.db import Store

ORG = "org1"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "search.db")
    yield s
    s.close()


def _mk_asset(
    store: Store,
    *,
    org: str = ORG,
    name: str,
    asset_type: str = "skill",
    provider: str = "acme",
    license_: str = "MIT",
):
    return store.create_asset(
        organization_id=org,
        name=name,
        asset_type=asset_type,
        provider=provider,
        license=license_,
    )


def _mk_version(store: Store, asset: dict, *, hash_: str, ref: str = "v1"):
    return store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref=ref,
        content_hash=hash_,
        permissions=["network"],
        dependencies=["dep-x"],
    )


def test_search_assets_filters_and_pagination(store: Store) -> None:
    a1 = _mk_asset(store, name="alpha-skill", asset_type="skill", provider="acme")
    a2 = _mk_asset(store, name="beta-plugin", asset_type="plugin", provider="globex")
    _mk_asset(store, name="gamma-mcp", asset_type="mcp", provider="acme", org="org2")
    _mk_version(store, a1, hash_="h1")
    _mk_version(store, a2, hash_="h2")

    # query — 이름 부분 일치(대소문자 무시).
    rows = store.search_assets(ORG, query="ALPHA")
    assert [r["id"] for r in rows] == [str(a1["id"])]
    # type/provider 필터.
    rows = store.search_assets(ORG, asset_type="plugin")
    assert [r["id"] for r in rows] == [str(a2["id"])]
    rows = store.search_assets(ORG, provider="globex")
    assert [r["id"] for r in rows] == [str(a2["id"])]
    # 조직 자산 + 공개 카탈로그만 — org2 자산은 안 보인다.
    rows = store.search_assets(ORG)
    assert {r["id"] for r in rows} == {str(a1["id"]), str(a2["id"])}

    # 커서 페이지네이션 — limit=1로 두 페이지, 중복·누락 없음.
    page1 = store.search_assets(ORG, limit=1)
    assert len(page1) == 1
    cursor = (str(page1[0]["created_at"]), str(page1[0]["id"]))
    page2 = store.search_assets(ORG, limit=1, cursor=cursor)
    assert len(page2) == 1
    assert page2[0]["id"] != page1[0]["id"]
    assert {page1[0]["id"], page2[0]["id"]} == {str(a1["id"]), str(a2["id"])}


def test_search_assets_escapes_like_wildcards(store: Store) -> None:
    """C13 — query의 %·_는 와일드카드가 아니라 리터럴로 매칭된다."""
    a = _mk_asset(store, name="100%_real")
    _mk_asset(store, name="anything")
    # 이스케이프가 없으면 '%' 하나가 모든 행에 매칭된다 —
    # 리터럴 '%'를 포함한 '100%_real'만 매칭돼야 한다.
    rows = store.search_assets(ORG, query="%")
    assert [r["id"] for r in rows] == [str(a["id"])]
    rows = store.search_assets(ORG, query="100%_real")
    assert [r["id"] for r in rows] == [str(a["id"])]
    # '_'도 리터럴 — 'x_y' 패턴이 'xay'를 매칭하지 않는다.
    b = _mk_asset(store, name="x_y")
    _mk_asset(store, name="xay")
    rows = store.search_assets(ORG, query="x_y")
    assert {r["id"] for r in rows} == {str(b["id"])}


def test_search_assets_matches_completed_analysis_summary(store: Store) -> None:
    """M6 — query는 완료된 readme_analyses.summary도 매칭한다(한국어 요약 검색)."""
    asset = _mk_asset(store, name="plain-name")
    version = _mk_version(store, asset, hash_="h-sum")
    store.create_readme_analysis(
        organization_id=ORG,
        asset_version_id=str(version["id"]),
        language="ko",
        status="completed",
        summary=json.dumps({"text": "파일 정리 유틸리티 요약"}, ensure_ascii=False),
    )
    # 이름에는 없는 한국어 검색어가 요약 매칭으로 걸린다.
    rows = store.search_assets(ORG, query="파일 정리")
    assert [r["id"] for r in rows] == [str(asset["id"])]
    # queued 분석의 summary는 근거가 아니다.
    asset2 = _mk_asset(store, name="other")
    v2 = _mk_version(store, asset2, hash_="h-q")
    store.create_readme_analysis(
        organization_id=ORG,
        asset_version_id=str(v2["id"]),
        language="ko",
        status="queued",
        summary=json.dumps({"text": "파일 정리 대기중"}, ensure_ascii=False),
    )
    rows = store.search_assets(ORG, query="파일 정리")
    assert {r["id"] for r in rows} == {str(asset["id"])}


def test_asset_extras_recommendation_fields(store: Store, monkeypatch) -> None:
    asset = _mk_asset(store, name="demo-skill", license_="Apache-2.0")
    # 실제 시계의 해상도와 무관하게 두 버전의 생성 순서를 정한다.
    first = datetime(2026, 12, 8, tzinfo=UTC)
    with monkeypatch.context() as clock:
        clock.setattr("agentcenter.store.catalog_domain.assets._now", lambda: first)
        v1 = _mk_version(store, asset, hash_="h-old", ref="v0.9")
        clock.setattr(
            "agentcenter.store.catalog_domain.assets._now", lambda: first + timedelta(seconds=1)
        )
        v2 = _mk_version(store, asset, hash_="h-new", ref="v1.0")
    latest = store.latest_asset_versions([str(asset["id"])])[str(asset["id"])]
    assert latest["id"] == str(v2["id"])

    # 완료된 한국어 분석 + 완료 스캔 + 설치 이력을 만든다.
    store.create_readme_analysis(
        organization_id=ORG,
        asset_version_id=str(v2["id"]),
        language="ko",
        status="completed",
        summary=json.dumps({"text": "데모 스킬 한국어 요약"}, ensure_ascii=False),
    )
    # queued 분석은 description_ko 근거가 아니다 — completed만 사용.
    store.create_readme_analysis(
        organization_id=ORG,
        asset_version_id=str(v2["id"]),
        language="ko",
        status="queued",
        summary=json.dumps({"text": "미완료"}, ensure_ascii=False),
    )
    store.create_scan_report(
        organization_id=ORG,
        asset_version_id=str(v2["id"]),
        content_hash="h-new",
        rule_version="rules-1",
        status="completed",
        risk="low",
        completeness="complete",
    )
    store.create_inventory_snapshot(
        organization_id=ORG,
        machine_id="m1",
        entries=[],
    )
    snap = store.list_inventory_snapshots(ORG)[0]
    store.create_installed_assets(
        str(snap["id"]),
        [{"asset_version_id": str(v2["id"]), "native_id": "n1"}],
    )

    extras = asset_extras(store, ORG, [asset], {str(asset["id"]): latest})
    ex = extras[str(asset["id"])]
    assert ex["description_ko"] == "데모 스킬 한국어 요약"
    rec = ex["recommendation"]
    assert rec["installed"] is True
    assert "already_installed" in rec["reasons"]
    assert "license_declared" in rec["reasons"]
    assert "analysis_available" in rec["reasons"]
    assert "scan_completed" in rec["reasons"]
    assert rec["required_permissions"] == ["network"]
    # 기존 대안 — 최신(v2)이 아닌 v1만 포함.
    assert [a["id"] for a in rec["alternatives"]] == [str(v1["id"])]
    # 지원 상태는 capability 입력 부재로 항상 unknown — 안전 단정 없음.
    assert rec["support_status"] == {"status": "unknown"}
    assert rec["scan"]["risk"] == "low"
    # 인기/별 점수 필드는 존재하지 않는다 — 안전·설치 가능 키 금지.
    assert "safe" not in rec and "installable" not in rec and "score" not in rec


def test_asset_extras_degrades_without_analysis_or_install(store: Store) -> None:
    asset = _mk_asset(store, name="bare", license_="")
    version = _mk_version(store, asset, hash_="h-x")
    latest = {str(asset["id"]): version}
    extras = asset_extras(store, ORG, [asset], latest)
    ex = extras[str(asset["id"])]
    # 분석 없음 → description_ko None, 이유에 analysis 미포함.
    assert ex["description_ko"] is None
    rec = ex["recommendation"]
    assert rec["installed"] is False
    assert "license_unverified" in rec["reasons"]
    assert "analysis_available" not in rec["reasons"]
    assert rec["scan"] is None
    assert rec["support_status"]["status"] == "unknown"
    # 버전 없는 자산도 안전하게 처리.
    bare_asset = _mk_asset(store, name="no-version")
    extras2 = asset_extras(store, ORG, [bare_asset], {})
    rec2 = extras2[str(bare_asset["id"])]["recommendation"]
    assert rec2["required_permissions"] == []
    assert rec2["alternatives"] == []
    assert rec2["installed"] is False
