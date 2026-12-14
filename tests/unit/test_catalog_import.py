"""US1 단위 테스트 — import 오케스트레이션 (T016, catalog.py).

fetcher/extractor는 mock이 아니라 실제 모듈을 쓰되 네트워크 경계인
fetch_url만 주입한다(fetch_fn/mock 또는 monkeypatch) — 추출 안전성과
content_hash 계산은 실제 코드 경로를 검증한다.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import pytest

from agentcenter.config import Settings
from agentcenter.services import catalog
from agentcenter.services.catalog import (
    AssetImportError,
    enqueue_import,
    handle_job,
    run_import,
)
from agentcenter.services.fetcher import FetchError, FetchResult
from agentcenter.store.db import Store

ORG = "org1"
SRC_URL = "https://cdn.example.com/pkgs/demo.zip"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "catalog.db")
    yield s
    s.close()


@pytest.fixture()
def settings(tmp_path):
    return Settings(artifact_root=tmp_path / "artifacts")


@pytest.fixture()
def allowed_source(store):
    return store.create_source(
        organization_id=ORG,
        source_url="https://cdn.example.com",
        allowed=True,
        source_type="registry",
        policy_version="pol-1",
    )


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _manifest(**over: Any) -> bytes:
    base = {
        "name": "demo-skill",
        "version": "1.2.0",
        "license": "MIT",
        "dependencies": {"dep-a": "^1.0"},
        "permissions": {"network": True},
    }
    base.update(over)
    return json.dumps(base).encode()


def _fetch_result(data: bytes, *, final_url: str = SRC_URL) -> FetchResult:
    return FetchResult(
        data=data,
        final_url=final_url,
        content_type="application/zip",
        status_code=200,
    )


def _pkg(data: bytes | None = None) -> bytes:
    return (
        data
        if data is not None
        else _zip_bytes(
            {
                "manifest.json": _manifest(),
                "SKILL.md": b"# demo skill\n",
                "README.md": b"# Demo\n\nLicense: Apache-2.0\n",
            }
        )
    )


def test_skill_package_identity_preserves_archive_domain(store, settings, allowed_source):
    import hashlib

    data = _pkg()
    first = run_import(store, settings, organization_id=ORG, source_url=SRC_URL,
                       ref="a" * 40, fetch_fn=lambda *a, **k: _fetch_result(data))
    second = run_import(store, settings, organization_id=ORG, source_url=SRC_URL,
                        ref="b" * 40, fetch_fn=lambda *a, **k: _fetch_result(data))
    assert first["content_hash"] == hashlib.sha256(data).hexdigest()
    assert first["service_catalog_eligible"] is False
    assert second["exact_duplicates"] == [{"id": first["asset_version_id"],
                                           "asset_id": first["asset_id"], "source_ref": "a" * 40}]
    version = store.get_asset_version(first["asset_version_id"])
    manifest = json.loads(version["manifest"])
    assert manifest["skill_package"] == first["skill_package"]
    assert manifest["provenance"]["archive_sha256"] == first["content_hash"]
    assert store.find_same_skill_package("other-org", first["skill_package"]) == []
    foreign = store.create_asset(organization_id="other-org", name="foreign", asset_type="skill")
    foreign_version = store.create_asset_version(
        asset_id=foreign["id"], source_ref="c" * 40, content_hash=first["content_hash"],
        manifest=manifest,
    )
    matches = store.find_same_skill_package(ORG, first["skill_package"])
    assert foreign_version["id"] not in {row["id"] for row in matches}


def test_unsafe_skill_package_is_rejected_before_asset_registration(
    store, settings, allowed_source
):
    data = _zip_bytes({"SKILL.md": b"demo", "data.txt": b"one", "DATA.txt": b"two"})
    with pytest.raises(AssetImportError, match="ambiguous package path"):
        run_import(store, settings, organization_id=ORG, source_url=SRC_URL,
                   ref="a" * 40, fetch_fn=lambda *a, **k: _fetch_result(data))
    assert store.list_assets(ORG) == []


def test_run_import_creates_asset_and_immutable_version(store, settings, allowed_source) -> None:
    data = _pkg()
    result = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.2.0",
        fetch_fn=lambda *a, **k: _fetch_result(data),
    )
    assert result["asset_version_id"]
    version = store.get_asset_version(result["asset_version_id"])
    assert version is not None
    assert version["source_ref"] == "v1.2.0"
    assert version["content_hash"] == result["content_hash"]
    assert version["artifact_ref_id"]
    # manifest license가 자산·버전 요약에 반영된다.
    asset = store.get_asset(result["asset_id"])
    assert asset is not None and asset["license"] == "MIT"
    manifest = json.loads(version["manifest"])
    assert manifest["license"] == "MIT"
    # artifact blob이 실제로 저장됐다.
    ref = store.get_artifact_ref(version["artifact_ref_id"])
    assert ref is not None and ref["sha256"]
    blob = catalog.artifact_store_for(settings).read(ORG, ref["storage_key"])
    assert blob == data


def test_run_import_dedup_same_content_reuses_version(store, settings, allowed_source) -> None:
    data = _pkg()
    kw = dict(
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.2.0",
        fetch_fn=lambda *a, **k: _fetch_result(data),
    )
    r1 = run_import(store, settings, **kw)
    r2 = run_import(store, settings, **kw)
    assert r2["asset_version_id"] == r1["asset_version_id"]
    assert r2["reused"] is True
    # 자산도 중복 생성되지 않는다.
    assert len(store.list_assets(ORG)) == 1


def test_run_import_changed_content_creates_new_version(store, settings, allowed_source) -> None:
    kw = dict(organization_id=ORG, source_url=SRC_URL, ref="main")
    r1 = run_import(
        store,
        settings,
        **kw,
        fetch_fn=lambda *a, **k: _fetch_result(_pkg()),
    )
    changed = _zip_bytes(
        {
            "manifest.json": _manifest(version="9.9.9"),
            "SKILL.md": b"# changed\n",
        }
    )
    r2 = run_import(
        store,
        settings,
        **kw,
        fetch_fn=lambda *a, **k: _fetch_result(changed),
    )
    assert r2["asset_version_id"] != r1["asset_version_id"]
    assert r2["content_hash"] != r1["content_hash"]
    # 이전 버전은 그대로 — list에 두 버전.
    versions = store.list_asset_versions(r1["asset_id"])
    assert len(versions) == 2
    old = store.get_asset_version(r1["asset_version_id"])
    assert old is not None and old["content_hash"] == r1["content_hash"]


def test_run_import_single_file_non_archive(store, settings, allowed_source) -> None:
    """압축이 아닌 단일 파일도 자산으로 등록된다(unsupported_format 분기)."""
    body = b'{"name":"plain-asset","license":"BSD-3-Clause"}'
    result = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url="https://cdn.example.com/meta/asset.json",
        ref="sha256:deadbeef",
        fetch_fn=lambda *a, **k: FetchResult(
            data=body,
            final_url="https://cdn.example.com/meta/asset.json",
            content_type="application/json",
            status_code=200,
        ),
    )
    version = store.get_asset_version(result["asset_version_id"])
    assert version is not None
    asset = store.get_asset(result["asset_id"])
    assert asset is not None and asset["name"] == "asset.json"


def test_run_import_license_unverified_is_explicit(store, settings, allowed_source) -> None:
    """manifest·README에 license가 없으면 빈 값 — API가 unverified로 표시."""
    data = _zip_bytes({"SKILL.md": b"# no license info\n"})
    result = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="r1",
        fetch_fn=lambda *a, **k: _fetch_result(data),
    )
    asset = store.get_asset(result["asset_id"])
    assert asset is not None and asset["license"] == ""
    version = store.get_asset_version(result["asset_version_id"])
    assert version is not None
    assert json.loads(version["manifest"])["license"] == "unverified"


def test_run_import_fetch_error_propagates(store, settings, allowed_source) -> None:
    def boom(*a: Any, **k: Any) -> FetchResult:
        raise FetchError("private_address", "resolved address is not public")

    with pytest.raises(AssetImportError) as ei:
        run_import(
            store,
            settings,
            organization_id=ORG,
            source_url=SRC_URL,
            ref="r1",
            fetch_fn=boom,
        )
    assert ei.value.reason == "private_address"


def test_run_import_extraction_unsafe_path_fails(store, settings, allowed_source) -> None:
    """경로 탈출 멤버가 있으면 추출 거부 — 부분 결과로 자산 미등록."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.txt", b"evil")
    with pytest.raises(AssetImportError) as ei:
        run_import(
            store,
            settings,
            organization_id=ORG,
            source_url=SRC_URL,
            ref="r1",
            fetch_fn=lambda *a, **k: _fetch_result(buf.getvalue()),
        )
    assert ei.value.reason.startswith("extraction_")
    assert store.list_assets(ORG) == []


def test_enqueue_import_policy_and_dedup(store, settings, allowed_source) -> None:
    """허용 호스트만 접수 — 미허용 호스트·비https·자격증명 URL 거부."""
    with pytest.raises(AssetImportError) as ei:
        enqueue_import(
            store,
            settings,
            organization_id=ORG,
            source_url="https://evil.example.net/x.zip",
            ref="r1",
        )
    assert ei.value.reason == "host_not_allowed"

    with pytest.raises(AssetImportError) as ei:
        enqueue_import(
            store,
            settings,
            organization_id=ORG,
            source_url="http://cdn.example.com/x.zip",
            ref="r1",
        )
    assert ei.value.reason == "not_allowed_scheme"

    with pytest.raises(AssetImportError) as ei:
        enqueue_import(
            store,
            settings,
            organization_id=ORG,
            source_url="https://user:pw@cdn.example.com/x.zip",
            ref="r1",
        )
    assert ei.value.reason == "credentials_in_url"

    result = enqueue_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.0.0",
        requested_by="user:u1",
    )
    job = result["job"]
    assert job["kind"] == catalog.JOB_KIND == "asset_import"
    assert job["organization_id"] == ORG
    # resource_id는 요청 기술자 JSON — source_url·ref·source_id 결합.
    payload = json.loads(job["resource_id"])
    assert payload["source_url"] == SRC_URL
    assert payload["ref"] == "v1.0.0"
    assert payload["source_id"] == str(allowed_source["id"])

    # 동일 (url,ref) 재enqueue는 기존 job 재사용 — 중복 job 없음.
    again = enqueue_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.0.0",
    )
    assert again["deduplicated"] is True
    assert again["job"]["id"] == job["id"]


def test_handle_job_completes_and_sets_resource_id(
    store, settings, allowed_source, monkeypatch
) -> None:
    """job 핸들러 — fetch mock 후 asset_version 생성 + resource_id 교체."""
    data = _pkg()
    monkeypatch.setattr(
        catalog,
        "fetch_url",
        lambda *a, **k: _fetch_result(data),
    )
    enq = enqueue_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.2.0",
    )
    job = enq["job"]
    handle_job(store, settings, job)
    fresh = store.get_job(str(job["id"]))
    assert fresh is not None
    version_id = fresh["resource_id"]
    # 요청 기술자 JSON이 아니라 asset_version_id로 확정됐다.
    assert version_id and not version_id.startswith("{")
    version = store.get_asset_version(version_id)
    assert version is not None
    assert version["source_ref"] == "v1.2.0"


def test_run_import_content_hash_is_artifact_sha256(store, settings, allowed_source) -> None:
    """M1 — content_hash는 아카이브 artifact blob의 sha256과 동일하다.

    이전에는 파일별 sha256의 복합 해시라 artifact_ref.sha256과 달라
    버전↔blob 무결성 검증이 어긋났다."""
    data = _pkg()
    result = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.2.0",
        fetch_fn=lambda *a, **k: _fetch_result(data),
    )
    version = store.get_asset_version(result["asset_version_id"])
    assert version is not None
    ref = store.get_artifact_ref(str(version["artifact_ref_id"]))
    assert ref is not None
    assert version["content_hash"] == ref["sha256"]
    assert result["content_hash"] == ref["sha256"]


def test_run_import_manifest_readme_pointer(store, settings, allowed_source) -> None:
    """M2 — manifest.readme에 README 텍스트 포인터가 저장된다."""
    result = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url=SRC_URL,
        ref="v1.2.0",
        fetch_fn=lambda *a, **k: _fetch_result(_pkg()),
    )
    version = store.get_asset_version(result["asset_version_id"])
    assert version is not None
    readme = json.loads(version["manifest"])["readme"]
    assert readme["path"] == "README.md"
    assert "License: Apache-2.0" in readme["text"]


def test_run_import_dedup_scoped_by_provider_host(store, settings, allowed_source) -> None:
    """C5 — 같은 이름이라도 provider(host)가 다르면 별개 자산이다.

    이전에는 (name, provider="") 조합만으로 dedup해 다른 호스트의
    동명 자산이 첫 호스트 자산에 흡수됐다."""
    data = _pkg()

    def fetch_for(final_url: str):
        return lambda *a, **k: _fetch_result(data, final_url=final_url)

    r1 = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url="https://a.example.com/x.zip",
        ref="r1",
        fetch_fn=fetch_for("https://a.example.com/x.zip"),
    )
    r2 = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url="https://b.example.com/x.zip",
        ref="r1",
        fetch_fn=fetch_for("https://b.example.com/x.zip"),
    )
    # 동명(demo-skill)이어도 호스트가 다르면 자산이 분리된다.
    assert r1["asset_id"] != r2["asset_id"]
    assert len(store.list_assets(ORG)) == 2
    # 같은 호스트 재import는 같은 자산·같은 버전으로 dedup된다.
    r3 = run_import(
        store,
        settings,
        organization_id=ORG,
        source_url="https://a.example.com/x.zip",
        ref="r1",
        fetch_fn=fetch_for("https://a.example.com/x.zip"),
    )
    assert r3["asset_id"] == r1["asset_id"]
    assert r3["asset_version_id"] == r1["asset_version_id"]
    assert r3["reused"] is True
