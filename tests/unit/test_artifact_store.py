"""US4 artifact 저장소 단위 테스트 — put/read/delete·sha256·조직 격리·
경로 탈출 차단·삭제 표식 (T042, UT 연결).

HTTP 다운로드 경로(/api/v1/artifacts/{id}/content)는 deps.require_org가
필요해 여기서는 LocalArtifactStore + artifact_refs/store 계층을 직접
검증한다. 라우터는 조직 scope·삭제·무결성 검사를 모두 수행하며
tests의 다른 계층(통합 테스트)에서 커버한다.
"""

from __future__ import annotations

import hashlib
import os
import shutil

import pytest

from agentcenter.artifacts.base import (
    ArtifactDenied,
    ArtifactIntegrityError,
    ArtifactNotFound,
    create_ref,
)
from agentcenter.artifacts.local import LocalArtifactStore
from agentcenter.store.db import Store

ORG_A = "org-alpha"
ORG_B = "org-beta"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


@pytest.fixture()
def ast(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


def test_put_read_roundtrip(ast: LocalArtifactStore) -> None:
    data = b"hello artifact"
    res = ast.put(ORG_A, data, media_type="text/plain")
    assert res["sha256"] == hashlib.sha256(data).hexdigest()
    assert res["size_bytes"] == len(data)
    assert res["storage_key"].startswith(f"{ORG_A}/")
    assert ast.read(ORG_A, res["storage_key"]) == data


def test_storage_key_content_addressed(ast: LocalArtifactStore) -> None:
    data = b"same bytes"
    r1 = ast.put(ORG_A, data)
    r2 = ast.put(ORG_A, data)
    assert r1["storage_key"] == r2["storage_key"]  # 내용 주소 — 중복 저장 없음


def test_head_metadata(ast: LocalArtifactStore) -> None:
    data = b"meta check"
    res = ast.put(ORG_A, data)
    head = ast.head(ORG_A, res["storage_key"])
    assert head["size_bytes"] == len(data)
    assert head["sha256"] == res["sha256"]


def test_read_wrong_org_denied(ast: LocalArtifactStore) -> None:
    res = ast.put(ORG_A, b"secret")
    with pytest.raises(ArtifactDenied):
        ast.read(ORG_B, res["storage_key"])
    with pytest.raises(ArtifactDenied):
        ast.head(ORG_B, res["storage_key"])
    with pytest.raises(ArtifactDenied):
        ast.delete(ORG_B, res["storage_key"])


def test_path_traversal_denied(ast: LocalArtifactStore) -> None:
    for bad_key in (
        "../escape",
        f"{ORG_A}/../../etc/passwd",
        "/etc/passwd",
        "C:/windows/system32",
        f"{ORG_A}//double",
        f"{ORG_A}/./dot",
        f"{ORG_A}/..",
        "",
        f"{ORG_B}/{'a' * 64}",  # 다른 조직 키 형식
    ):
        with pytest.raises(ArtifactDenied):
            ast.read(ORG_A, bad_key)


def test_backslash_denied(ast: LocalArtifactStore) -> None:
    with pytest.raises(ArtifactDenied):
        ast.read(ORG_A, f"{ORG_A}\\..\\escape")


def test_missing_file_not_found(ast: LocalArtifactStore) -> None:
    sha = "0" * 64
    with pytest.raises(ArtifactNotFound):
        ast.read(ORG_A, f"{ORG_A}/{sha[:2]}/{sha}")


def test_integrity_error_on_corruption(ast: LocalArtifactStore, tmp_path) -> None:
    res = ast.put(ORG_A, b"original")
    target = ast.root / res["storage_key"]
    target.write_bytes(b"tampered!!")  # 같은 길이 아니어도 해시 불일치
    with pytest.raises(ArtifactIntegrityError):
        ast.read(ORG_A, res["storage_key"])


def test_symlink_escape_denied(ast: LocalArtifactStore, tmp_path) -> None:
    """승인 루트 안쪽 경로 컴포넌트가 외부를 가리키는 symlink면 거부."""
    if os.name == "nt":
        pytest.skip("symlink 생성 권한 — POSIX 전용 검증")
    data = b"linked"
    res = ast.put(ORG_A, data)
    parts = res["storage_key"].split("/")
    org_dir = ast.root / parts[0]
    assert org_dir.is_dir()

    # org 디렉터리를 지우고 외부 디렉터리를 가리키는 symlink로 교체.
    outside = tmp_path / "outside"
    shutil.copytree(org_dir, outside / parts[0])
    shutil.rmtree(org_dir)
    os.symlink(outside / parts[0], org_dir)

    with pytest.raises(ArtifactDenied):
        ast.read(ORG_A, res["storage_key"])


def test_symlink_final_component_denied(ast: LocalArtifactStore, tmp_path) -> None:
    if os.name == "nt":
        pytest.skip("symlink 생성 권한 — POSIX 전용 검증")
    res = ast.put(ORG_A, b"real")
    target = ast.root / res["storage_key"]
    outside = tmp_path / "loot.txt"
    outside.write_bytes(b"evil content")  # 내용도 다르게 — 어떤 경로로든 통과 불가
    target.unlink()
    os.symlink(outside, target)
    with pytest.raises((ArtifactDenied, ArtifactNotFound, ArtifactIntegrityError)):
        ast.read(ORG_A, res["storage_key"])


def test_root_symlink_rejected(tmp_path) -> None:
    real = tmp_path / "real-root"
    real.mkdir()
    link = tmp_path / "link-root"
    os.symlink(real, link)
    with pytest.raises(ValueError):
        LocalArtifactStore(link)


def test_delete_removes_file(ast: LocalArtifactStore) -> None:
    res = ast.put(ORG_A, b"delete me")
    ast.delete(ORG_A, res["storage_key"])
    with pytest.raises(ArtifactNotFound):
        ast.read(ORG_A, res["storage_key"])


def test_delete_missing_raises(ast: LocalArtifactStore) -> None:
    sha = "1" * 64
    with pytest.raises(ArtifactNotFound):
        ast.delete(ORG_A, f"{ORG_A}/{sha[:2]}/{sha}")


def test_create_ref_and_mark_deleted(store: Store, ast: LocalArtifactStore) -> None:
    res = ast.put(ORG_A, b"ref me", media_type="text/plain")
    ref = create_ref(store, ORG_A, res, media_type="text/plain")
    assert ref["organization_id"] == ORG_A
    assert ref["storage_key"] == res["storage_key"]
    assert ref["sha256"] == res["sha256"]
    assert ref["size_bytes"] == len(b"ref me")
    assert ref["deleted_at"] is None

    got = store.get_artifact_ref(str(ref["id"]))
    assert got is not None and got["storage_key"] == res["storage_key"]
    assert store.get_artifact_ref_by_key(res["storage_key"]) is not None
    assert store.list_artifact_refs(ORG_A)[0]["id"] == ref["id"]
    assert store.list_artifact_refs(ORG_B) == []

    assert store.mark_artifact_deleted(str(ref["id"])) is True
    got = store.get_artifact_ref(str(ref["id"]))
    assert got is not None and got["deleted_at"]
    # 삭제 표식 후 기본 목록에서 제외, include_deleted로만 조회.
    assert store.list_artifact_refs(ORG_A) == []
    assert len(store.list_artifact_refs(ORG_A, include_deleted=True)) == 1
    # 재삭제 표식은 False(멱등 아님 — 이미 deleted).
    assert store.mark_artifact_deleted(str(ref["id"])) is False


def test_artifact_download_http(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/v1/artifacts/{id}[/content] — 조직 scope·삭제·무결성 경로.

    api_key principal은 첫 active 조직에 귀속되므로(org=org1), org2 소유
    artifact는 404여야 한다."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-artifact-key")
    from fastapi.testclient import TestClient

    from agentcenter.api.app import create_app
    from agentcenter.config import Settings

    store = Store(tmp_path / "api.db")
    root = tmp_path / "artifacts"
    settings = Settings(mode="debug", db_path=tmp_path / "api.db", artifact_root=root)
    app = create_app(settings=settings, store=store)
    ast = LocalArtifactStore(root)
    auth = {"Authorization": "Bearer test-artifact-key"}

    org1 = store.create_organization("Org One")
    org2 = store.create_organization("Org Two")
    oid1, oid2 = str(org1["id"]), str(org2["id"])

    res1 = ast.put(oid1, b"org one bytes", media_type="text/plain")
    ref1 = create_ref(store, oid1, res1, media_type="text/plain")
    res2 = ast.put(oid2, b"org two bytes", media_type="text/plain")
    ref2 = create_ref(store, oid2, res2, media_type="text/plain")

    with TestClient(app) as c:
        # 메타데이터 — 200, 본문 필드 없음
        r = c.get(f"/api/v1/artifacts/{ref1['id']}", headers=auth)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["sha256"] == res1["sha256"]
        assert body["size_bytes"] == len(b"org one bytes")
        assert body["organization_id"] == oid1
        assert body["deleted"] is False
        assert "content" not in body

        # 본문 다운로드 — 바이트 그대로 + media_type
        r = c.get(f"/api/v1/artifacts/{ref1['id']}/content", headers=auth)
        assert r.status_code == 200, r.text
        assert r.content == b"org one bytes"
        assert r.headers["content-type"].startswith("text/plain")
        assert r.headers["x-artifact-sha256"] == res1["sha256"]

        # 교차 조직 — api_key는 org1에 귀속 → org2 artifact는 404
        r = c.get(f"/api/v1/artifacts/{ref2['id']}", headers=auth)
        assert r.status_code == 404
        r = c.get(f"/api/v1/artifacts/{ref2['id']}/content", headers=auth)
        assert r.status_code == 404

        # 삭제 표식 → 404
        store.mark_artifact_deleted(str(ref1["id"]))
        r = c.get(f"/api/v1/artifacts/{ref1['id']}/content", headers=auth)
        assert r.status_code == 404

        # 미인증 → 401
        r = c.get(f"/api/v1/artifacts/{ref2['id']}/content")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"

        # 존재하지 않는 id → 404
        r = c.get("/api/v1/artifacts/nonexistent", headers=auth)
        assert r.status_code == 404
    store.close()


def test_deep_root_put_read_head_delete(tmp_path) -> None:
    """QA 2026-12-10 (E-3): 깊은 승인 루트(240자 이상)에서도 전 수명주기가 동작한다.

    Windows LongPathsEnabled=0 호스트에서는 대상 경로가 MAX_PATH(260)를 넘는다.
    """
    root = tmp_path
    while len(str(root)) < 240:
        root = root / ("d" * 40)
    deep = LocalArtifactStore(root / "artifacts")
    res = deep.put(ORG_A, b"deep payload")
    assert len(str(deep.root / res["storage_key"])) > 260
    assert deep.read(ORG_A, res["storage_key"]) == b"deep payload"
    assert deep.head(ORG_A, res["storage_key"])["size_bytes"] == len(b"deep payload")
    deep.delete(ORG_A, res["storage_key"])
    with pytest.raises(ArtifactNotFound):
        deep.read(ORG_A, res["storage_key"])


def test_os_path_prefix_is_windows_only() -> None:
    from pathlib import Path

    from agentcenter.artifacts.local import _os_path

    if os.name != "nt":
        assert _os_path(Path("/srv/a/b")) == "/srv/a/b"
        return
    assert _os_path(Path("C:/a/b")) == "\\\\?\\C:\\a\\b"
    assert _os_path(Path("//srv/share/a")) == "\\\\?\\UNC\\srv\\share\\a"
    assert _os_path(Path("rel/a")) == "rel\\a"
