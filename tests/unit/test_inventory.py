"""US2 단위 테스트 — 인벤토리 스냅샷 서비스 (T024, services/inventory.py).

검증:
- ingest_snapshot 검증·materialization: 불변 snapshot + installed_assets
  투영, native_id/parent/evidence 보존, raw credential 키 거부.
- snapshot↔asset_version 매핑(T027): 명시 id·content_hash 해석,
  타 조직 버전 연결 거부.
- current_inventory_items: 머신별 최신 스냅샷만, project/machine 필터,
  shared 의존성 플래그.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from agentcenter.services.inventory import (
    SnapshotError,
    current_inventory_items,
    ingest_snapshot,
)
from agentcenter.store.db import Store

ORG = "org1"
MACHINE = "machine-1"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "inventory.db")
    yield s
    s.close()


def _mk_asset_version(store: Store, org: str = ORG, *, name: str = "demo", hash_: str = "h1"):
    asset = store.create_asset(organization_id=org, name=name, asset_type="skill", provider="acme")
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash=hash_,
        manifest={"name": name},
        permissions=["network"],
        dependencies=["dep-a"],
    )
    return asset, version


def test_ingest_snapshot_materializes_installed_assets(store: Store) -> None:
    asset, version = _mk_asset_version(store)
    result = ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        client_id="client-1",
        project_id="",
        scope="project",
        configuration_hash="cfg-abc",
        observed_at="2026-12-02T01:00:00Z",
        entries=[
            {
                "native_id": "skill:demo",
                "asset_version_id": str(version["id"]),
                "enabled": True,
                "auth_binding_ref": "binding-ref-1",
                "scope": "project",
                "parent": "plugin:parent-1",
                "manifest": {"entry": "main"},
            },
            {"native_id": "mcp:other", "enabled": False},
        ],
    )
    snap = result["snapshot"]
    assert snap["organization_id"] == ORG
    assert snap["machine_id"] == MACHINE
    assert snap["configuration_hash"] == "cfg-abc"
    assert snap["observed_at"] == "2026-12-02T01:00:00Z"
    assert snap["received_at"]
    # snapshot.entries는 정규화된 투영 — 자산 행에만 의존.
    assert len(json.loads(snap["entries"])) == 2

    installed = result["installed"]
    assert len(installed) == 2
    first = next(r for r in installed if r["native_id"] == "skill:demo")
    assert first["asset_version_id"] == str(version["id"])
    assert first["enabled"] == 1
    assert first["auth_binding_ref"] == "binding-ref-1"
    evidence = json.loads(first["evidence"])
    # parent·manifest 등 컬럼 외 필드는 evidence에 보존된다.
    assert evidence["parent"] == "plugin:parent-1"
    assert evidence["manifest"] == {"entry": "main"}
    second = next(r for r in installed if r["native_id"] == "mcp:other")
    assert second["enabled"] == 0
    assert second["asset_version_id"] == ""
    assert asset is not None


def test_ingest_snapshot_rejects_invalid_entries(store: Store) -> None:
    with pytest.raises(SnapshotError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries="not-a-list",  # type: ignore[arg-type]
        )
    with pytest.raises(SnapshotError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=["just-a-string"],  # type: ignore[list-item]
        )
    # raw credential 키는 거부 — auth_binding_ref(참조)와 구분된다.
    with pytest.raises(SnapshotError) as ei:
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[{"native_id": "x", "token": "sekret"}],
        )
    assert "credential" in str(ei.value)
    # 비boolean enabled도 거부.
    with pytest.raises(SnapshotError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[{"native_id": "x", "enabled": "yes"}],
        )
    # 실패한 ingest는 snapshot도 남기지 않는다(검증이 생성보다 먼저).
    assert store.list_inventory_snapshots(ORG) == []


def test_snapshot_version_mapping_explicit_and_hash(store: Store) -> None:
    asset, version = _mk_asset_version(store, hash_="deadbeef")
    other_org_asset = store.create_asset(organization_id="org2", name="foreign", asset_type="skill")
    foreign_version = store.create_asset_version(
        asset_id=str(other_org_asset["id"]),
        source_ref="v9",
        content_hash="foreignhash",
    )

    result = ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        entries=[
            # 명시 id — 조직 자산 버전으로 연결.
            {"native_id": "a", "asset_version_id": str(version["id"])},
            # content_hash 매핑 — name 힌트로 자산을 좁힌다.
            {"native_id": "b", "name": "demo", "content_hash": "deadbeef"},
            # 타 조직 버전 명시 → 연결 거부("" 유지).
            {"native_id": "c", "asset_version_id": str(foreign_version["id"])},
            # 해석 불가 → "".
            {"native_id": "d", "content_hash": "no-such-hash"},
        ],
    )
    by_native = {r["native_id"]: r for r in result["installed"]}
    assert by_native["a"]["asset_version_id"] == str(version["id"])
    assert by_native["b"]["asset_version_id"] == str(version["id"])
    assert by_native["c"]["asset_version_id"] == ""
    assert by_native["d"]["asset_version_id"] == ""
    assert asset is not None


def test_current_inventory_items_latest_snapshot_only(store: Store, monkeypatch) -> None:
    from agentcenter.store.catalog_domain import inventory

    _asset, version = _mk_asset_version(store)
    monkeypatch.setattr(inventory, "_now", lambda: datetime(2026, 12, 9, tzinfo=UTC))
    # 각 스냅샷 뒤 설치 항목도 ID를 하나 소비한다.
    ids = iter(["f" * 32, "e" * 32, "0" * 32, "1" * 32])
    monkeypatch.setattr(inventory, "_new_id", lambda: next(ids))
    # 오래된 스냅샷 → 최신 스냅샷 순으로 2건. 최신만 노출돼야 한다.
    ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        configuration_hash="cfg-old",
        entries=[{"native_id": "old-entry", "asset_version_id": str(version["id"])}],
    )
    ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        configuration_hash="cfg-new",
        entries=[{"native_id": "new-entry"}],
    )
    items = current_inventory_items(store, ORG, machine_id=MACHINE)
    assert len(items) == 1
    assert items[0]["native_id"] == "new-entry"
    assert items[0]["configuration_hash"] == "cfg-new"
    assert items[0]["machine_id"] == MACHINE
    # asset 미등록 entry는 asset=None이지만 행은 반환된다.
    assert items[0]["asset"] is None


def test_current_inventory_items_shared_dependency(store: Store) -> None:
    _asset, version = _mk_asset_version(store)
    machine2 = "machine-2"
    for mid in (MACHINE, machine2):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=mid,
            entries=[{"native_id": f"n-{mid}", "asset_version_id": str(version["id"])}],
        )
    items = current_inventory_items(store, ORG)
    assert len(items) == 2
    # 같은 asset_version이 2대 머신에 설치 → shared=True.
    assert all(i["shared"] is True for i in items)
    assert all(i["asset_version"]["id"] == str(version["id"]) for i in items)
    assert all(i["dependencies"] == ["dep-a"] for i in items)
    # machine 필터는 해당 머신만.
    only = current_inventory_items(store, ORG, machine_id=machine2)
    assert len(only) == 1 and only[0]["machine_id"] == machine2
    # 조직 격리 — 다른 조직 행은 보이지 않는다.
    assert current_inventory_items(store, "org-other") == []


def test_ingest_snapshot_rejects_nested_credential_keys(store: Store) -> None:
    """M3 — evidence/manifest 등 임의 깊이의 중첩 credential 키도 거부."""
    # evidence dict 안쪽 — top-level 검사를 우회하는 대표 경로.
    with pytest.raises(SnapshotError) as ei:
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[{"native_id": "x", "evidence": {"api_key": "sekret"}}],
        )
    assert "credential" in str(ei.value)
    # 깊이 4중첩 manifest 안의 password.
    with pytest.raises(SnapshotError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[
                {
                    "native_id": "x",
                    "manifest": {"a": {"b": {"c": {"password": "pw"}}}},
                }
            ],
        )
    # 키 정규화 — camelCase·하이픈·대문자 변형도 잡는다.
    for bad_key in ("apiKey", "api-key", "ACCESS_TOKEN", "clientSecret"):
        with pytest.raises(SnapshotError):
            ingest_snapshot(
                store,
                organization_id=ORG,
                machine_id=MACHINE,
                entries=[{"native_id": "x", "config": {bad_key: "v"}}],
            )
    # list 안쪽 dict의 credential 키도 거부.
    with pytest.raises(SnapshotError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[{"native_id": "x", "plugins": [{"refresh_token": "t"}]}],
        )


def test_ingest_snapshot_rejects_compound_credential_keys(store: Store) -> None:
    """M3 — aws_secret_access_key 같은 복합 credential 명명도 거부한다.

    정규화 완전일치만으로는 'awssecretaccesskey'가 누락된다 — 컴포넌트·
    복합 패턴 매칭이 이를 잡아야 한다."""
    for bad_key in (
        "aws_secret_access_key",
        "awsSecretAccessKey",
        "secret_access_key",
        "secretAccessKey",
        "signing_secret",
        "session_token",
        "sessionToken",
        "private_key",
        "encryption_key",
        "ssh_key",
        "clientsecret",
        # 구분자 변형 — '.'/'/'/':'로 컴포넌트 분할을 우회하는 evasion.
        "aws.secret",
        "aws.secret_access_key",
        "api.key",
        "api/key",
        "user.credentials",
        "config:client_secret",
        # 숫자 infix 우회.
        "secret1",
        "api1key",
    ):
        with pytest.raises(SnapshotError):
            ingest_snapshot(
                store,
                organization_id=ORG,
                machine_id=MACHINE,
                entries=[{"native_id": "x", "config": {bad_key: "v"}}],
            )


def test_ingest_snapshot_allows_credential_lookalike_keys(store: Store) -> None:
    """M3 — token_count·tokenizer·primary_key 등 지표/스키마 필드명은
    credential로 오인하지 않는다."""
    result = ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        entries=[
            {
                "native_id": "x",
                "config": {
                    "token_count": 1200,
                    "tokenizer": "cl100k",
                    "primary_key": "id",
                    "monkey": "business",
                    "secretary": "admin",
                },
            }
        ],
    )
    assert result["installed"]


def test_ingest_snapshot_allows_benign_nested_config(store: Store) -> None:
    """M3 — benign 중첩 설정은 그대로 evidence에 보존된다."""
    result = ingest_snapshot(
        store,
        organization_id=ORG,
        machine_id=MACHINE,
        entries=[
            {
                "native_id": "x",
                "config": {"nested": {"timeout": 30, "flags": ["a", "b"]}},
                "metadata": {"author": "acme", "keywords": ["demo"]},
            }
        ],
    )
    evidence = json.loads(result["installed"][0]["evidence"])
    assert evidence["config"]["nested"]["timeout"] == 30
    assert evidence["metadata"]["keywords"] == ["demo"]


def test_ingest_snapshot_atomic_on_materialization_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3 — snapshot 생성 후 installed_assets 실패 시 snapshot도 롤백된다."""
    def _boom(*a: Any, **k: Any) -> list:
        raise RuntimeError("materialization failed")

    monkeypatch.setattr(store, "create_installed_assets", _boom)
    with pytest.raises(RuntimeError):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            entries=[{"native_id": "x"}],
        )
    # 부분 커밋 없음 — snapshot 행이 남지 않는다.
    assert store.list_inventory_snapshots(ORG) == []


def test_configuration_hash_not_unique(store: Store) -> None:
    """SC-006 — 동일 configuration_hash의 별도 관측치는 별개 snapshot."""
    for _ in range(2):
        ingest_snapshot(
            store,
            organization_id=ORG,
            machine_id=MACHINE,
            configuration_hash="same-hash",
            entries=[],
        )
    snaps = store.list_inventory_snapshots(ORG, machine_id=MACHINE)
    assert len(snaps) == 2
    assert {s["configuration_hash"] for s in snaps} == {"same-hash"}
