"""ops.backup/restore/deletion_markers — 백업 집합·복원 검증 단위 테스트."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from agentcenter.artifacts.base import create_ref
from agentcenter.artifacts.local import LocalArtifactStore
from agentcenter.config import Settings
from agentcenter.ops import backup as bk
from agentcenter.ops import deletion_markers as dm
from agentcenter.ops import restore as rs
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "src.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "src.db",
        artifact_root=tmp_path / "artifacts",
    )
    yield store, settings, tmp_path
    store.close()


def _script_env(**extra: str) -> dict[str, str]:
    """Keep the minimal test environment while retaining Windows system DLL lookup."""
    result = {"PATH": os.environ.get("PATH", "")}
    if os.name == "nt":
        result["SystemRoot"] = os.environ["SystemRoot"]
    return result | extra


def _add_artifact(store: Store, settings: Settings, org_id: str, data: bytes = b"blob"):
    astore = LocalArtifactStore(settings.artifact_root)
    put = astore.put(org_id, data, media_type="application/octet-stream")
    return create_ref(store, org_id, put)


def test_backup_creates_manifest_and_copies_artifacts(env) -> None:
    store, settings, tmp_path = env
    org = store.create_organization("OrgB")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"hello-artifact")

    dest = tmp_path / "backup1"
    manifest = bk.create_backup(store, settings, dest, freeze_performed=True)

    assert manifest["backup_id"].startswith("bak-")
    assert manifest["consistent"] is True
    assert manifest["db"]["sha256"]
    entries = manifest["artifacts"]["entries"]
    assert len(entries) == 1
    assert entries[0]["status"] == "ok"
    assert entries[0]["artifact_id"] == str(ref["id"])
    # artifact 파일이 실제로 복사됐고 해시가 DB ref와 일치한다.
    copied = dest / entries[0]["backup_path"]
    assert copied.exists()
    assert manifest["artifacts"]["verification"]["missing"] == 0
    assert manifest["artifacts"]["verification"]["hash_mismatch"] == 0
    # manifest 파일 존재 + 비밀 키 미포함 확인
    mfile = dest / manifest["manifest_file"]
    assert mfile.exists()
    text = mfile.read_text()
    assert "encryption_key" not in text or "encryption_key_ref" in text


def test_backup_flags_missing_artifact(env) -> None:
    store, settings, tmp_path = env
    org = store.create_organization("OrgM")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"gone")
    # blob 파일을 지워 missing 상황을 만든다.
    astore = LocalArtifactStore(settings.artifact_root)
    (astore.path_for(org_id, str(ref["storage_key"]))).unlink()

    manifest = bk.create_backup(store, settings, tmp_path / "b2")
    v = manifest["artifacts"]["verification"]
    assert v["missing"] == 1
    assert manifest["artifacts"]["entries"][0]["status"] == "missing"


def test_backup_rerun_same_dest_rejected(env) -> None:
    """같은 dest로 두 번째 백업은 명시 거부 — manifest가 2개 쌓이면
    restore.load_manifest가 영구히 manifest_invalid가 된다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgDup")
    _add_artifact(store, settings, str(org["id"]), b"dup-blob")
    dest = tmp_path / "backupDup"
    bk.create_backup(store, settings, dest)
    files_before = sorted(p.name for p in dest.iterdir())

    with pytest.raises(bk.BackupError) as ei:
        bk.create_backup(store, settings, dest)
    assert ei.value.reason == "dest_not_empty"
    # 거부는 아무것도 쓰지 않는다 — 기존 백업 집합이 그대로 복원 가능해야 한다.
    assert sorted(p.name for p in dest.iterdir()) == files_before
    assert len(list(dest.glob("manifest-*.json"))) == 1
    assert rs.verify_backup_set(dest)["ok"] is True
    _, manifest = rs.load_manifest(dest)
    assert manifest["backup_id"]


def test_verify_backup_set_and_db_refs(env) -> None:
    store, settings, tmp_path = env
    org = store.create_organization("OrgV")
    org_id = str(org["id"])
    _add_artifact(store, settings, org_id, b"verify-me")
    dest = tmp_path / "backupV"
    manifest = bk.create_backup(store, settings, dest)

    set_check = rs.verify_backup_set(dest)
    assert set_check["ok"] is True

    refs = rs.verify_db_refs(store, manifest)
    assert refs["ok"] is True
    assert refs["db_refs_total"] == 1

    # manifest에서 항목을 빼면 ref_only 불일치가 보고돼야 한다.
    bad = json.loads(json.dumps(manifest))
    bad["artifacts"]["entries"] = []
    refs2 = rs.verify_db_refs(store, bad)
    assert refs2["ok"] is False
    assert refs2["ref_only_count"] == 1


def test_deletion_markers_record_and_apply(env) -> None:
    store, settings, tmp_path = env
    marker_path = tmp_path / "markers.jsonl"
    org = store.create_organization("OrgD")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"to-delete")

    m = dm.record_marker(
        organization_id=org_id,
        target_kind="artifact",
        target_id=str(ref["id"]),
        path=marker_path,
    )
    assert m["target_id"] == str(ref["id"])

    markers = dm.list_markers(path=marker_path)
    assert len(markers) == 1
    stats = dm.apply_markers(store, markers)
    assert stats["artifact_marked"] == 1
    after = store.get_artifact_ref(str(ref["id"]))
    assert after is not None and after["deleted_at"]


def test_run_post_restore_invalidates_authority(env) -> None:
    """복원 후 단계 — 삭제표식 재적용 + epoch 발급 + 승인/operation 무효화."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgR")
    org_id = str(org["id"])
    _add_artifact(store, settings, org_id, b"r1")

    # 백업 이후의 '최신' 삭제표식 — 별도 마커 저장소에 기록.
    marker_path = tmp_path / "live_markers.jsonl"
    refs = store._conn.execute("SELECT id FROM artifact_refs").fetchall()
    dm.record_marker(
        organization_id=org_id,
        target_kind="artifact",
        target_id=str(refs[0]["id"]),
        path=marker_path,
    )

    dest = tmp_path / "backupR"
    bk.create_backup(store, settings, dest)

    # 승인·operation을 직접 만든다 — pending 승인 1건 + planned op 1건.
    source = store.create_source(organization_id=org_id, source_url="https://x")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="a", asset_type="skill"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v", content_hash="h"
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=str(version["id"]),
        plan_hash="ph",
        created_by="u1",
    )
    approval = store.create_approval(
        organization_id=org_id,
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash="ph",
        expected_version=1,
        requested_by="u1",
    )

    # 최신 마커 경로를 env로 지정 — apply_deletion_markers_from_backup이
    # 백업본 + 최신 저장소 둘 다 읽는다.
    import os

    os.environ["AGENTCENTER_DELETION_MARKER_PATH"] = str(marker_path)
    try:
        report = rs.run_post_restore(
            store,
            settings,
            backup_dir=dest,
            actor="test",
            bump_epoch=True,
            allow_same_db=True,
        )
    finally:
        os.environ.pop("AGENTCENTER_DELETION_MARKER_PATH", None)

    assert report["backup_set"]["ok"] is True
    assert report["db_refs"]["ok"] is True
    assert report["read_only"] is False
    assert report["new_epoch"] == 2
    assert report["deletion_markers"]["artifact_marked"] >= 1
    # 삭제표식 재적용 — artifact_refs.deleted_at 설정됨.
    row = store.get_artifact_ref(str(refs[0]["id"]))
    assert row is not None and row["deleted_at"]

    if approval is not None:
        after = store.get_approval(str(approval["id"]))
        assert after is not None and after["decision"] == "invalidated"


def _make_pending_approval(store: Store, org_id: str):
    source = store.create_source(organization_id=org_id, source_url="https://x")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="a", asset_type="skill"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v", content_hash="h"
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=str(version["id"]),
        plan_hash="ph",
        created_by="u1",
    )
    approval = store.create_approval(
        organization_id=org_id,
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash="ph",
        expected_version=1,
        requested_by="u1",
    )
    return op, approval


def test_invalidate_restored_authority_revokes_global_authority(env) -> None:
    """복원 무효화는 조직 스코프 외에 세션·커넥터·등록 토큰·outbox·
    jobs·멱등 기록까지 전역 폐기한다 — 과거 세대 자격이 살아나지 않게."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgG")
    org_id = str(org["id"])
    user = store.create_user("iss-g", "sub-g")
    assert user is not None
    store.create_session(str(user["id"]), "sess-hash-1")
    store.create_connector(org_id, "mach-g", "cred-hash-g")
    store.create_connector_enrollment(org_id, "mach-g", "enroll-hash-g")
    store.enqueue_outbox("agg-g", "evt.g", org_id)
    job = store.create_job("sync", org_id)
    with store.tx() as c:
        c.execute(
            "UPDATE jobs SET state='running', lease_owner='w1', lease_until='x' WHERE id=?",
            (str(job["id"]),),
        )
    claim = store.idempotency_claim("p1", "/r", "kh", "bh")
    assert claim["state"] == "claimed"

    stats = rs.invalidate_restored_authority(store, actor="t")
    assert stats["sessions_revoked"] == 1
    assert stats["connectors_revoked"] == 1
    assert stats["enrollments_discarded"] == 1
    assert stats["outbox_discarded"] == 1
    assert stats["jobs_requeued"] == 1
    assert stats["idempotency_purged"] == 1

    row = store._conn.execute(
        "SELECT revoked_at FROM auth_sessions WHERE id='sess-hash-1'"
    ).fetchone()
    assert row is not None and row["revoked_at"]
    conn = store._conn.execute(
        "SELECT revoked_at FROM connectors WHERE machine_id='mach-g'"
    ).fetchone()
    assert conn is not None and conn["revoked_at"]
    enr = store._conn.execute(
        "SELECT consumed_at FROM connector_enrollments WHERE machine_id='mach-g'"
    ).fetchone()
    assert enr is not None and enr["consumed_at"]
    ob = store._conn.execute("SELECT published_at FROM outbox").fetchone()
    assert ob is not None and ob["published_at"]
    jb = store._conn.execute("SELECT state, lease_owner FROM jobs").fetchone()
    assert jb is not None and jb["state"] == "queued" and jb["lease_owner"] is None
    assert (
        store._conn.execute("SELECT COUNT(*) c FROM idempotency_records").fetchone()["c"]
        == 0
    )


def test_run_post_restore_read_only_skips_destructive(env) -> None:
    """검증 불일치(read_only) 시 삭제표식·epoch·권한 무효화를 수행하지
    않는다 — 부분 적용이 복원 상태를 더 나쁘게 만들기 때문."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgRO")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"ro-blob")
    _op, approval = _make_pending_approval(store, org_id)

    dest = tmp_path / "backupRO"
    bk.create_backup(store, settings, dest)

    # 복원 "대상"의 blob을 손상 — verify_restored_blobs 실패를 유도한다.
    astore = LocalArtifactStore(settings.artifact_root)
    (astore.path_for(org_id, str(ref["storage_key"]))).unlink()

    report = rs.run_post_restore(
        store, settings, backup_dir=dest, actor="t", bump_epoch=True
    )
    assert report["backup_set"]["ok"] is True
    assert report["db_refs"]["ok"] is True
    assert report["restored_blobs"]["ok"] is False
    assert report["read_only"] is True
    assert report["deletion_markers"] == {"skipped": "read_only"}
    assert report["authority"] == {"skipped": "read_only"}
    # epoch·승인 무효화는 실행되지 않는다.
    assert report["new_epoch"] == 1
    assert settings.recovery_epoch == 1
    pa = store.get_approval(str(approval["id"]))
    assert pa is not None and pa["decision"] == "pending"


def test_run_post_restore_force_destructive_overrides_read_only(env) -> None:
    """--force-destructive는 불일치를 알고 진행할 때만 — 명시 플래그로만."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgFD")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"fd-blob")
    _op, approval = _make_pending_approval(store, org_id)
    dest = tmp_path / "backupFD"
    bk.create_backup(store, settings, dest)
    astore = LocalArtifactStore(settings.artifact_root)
    (astore.path_for(org_id, str(ref["storage_key"]))).unlink()

    report = rs.run_post_restore(
        store,
        settings,
        backup_dir=dest,
        actor="t",
        bump_epoch=True,
        force_destructive=True,
        allow_same_db=True,
    )
    assert report["read_only"] is True
    assert report["destructive_allowed"] is True
    assert report["authority"]["pending_invalidated"] >= 1
    pa = store.get_approval(str(approval["id"]))
    assert pa is not None and pa["decision"] == "invalidated"


def test_run_post_restore_refuses_same_db_without_confirmation(env) -> None:
    """복원 대상 DB가 백업 원본과 같으면(라이브 DB 타격) 파괴적 무효화를
    확인(--allow-same-db) 없이 실행하지 않는다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgSame")
    org_id = str(org["id"])
    _add_artifact(store, settings, org_id, b"same-db-blob")
    user = store.create_user("iss-same", "sub-same")
    assert user is not None
    store.create_session(str(user["id"]), "same-sess")
    dest = tmp_path / "backupSame"
    bk.create_backup(store, settings, dest)

    with pytest.raises(rs.RestoreError) as ei:
        rs.run_post_restore(store, settings, backup_dir=dest, actor="t")
    assert ei.value.reason == "same_db_confirmation_required"
    # 거부 시점까지 무효화·epoch bump는 하나도 적용되지 않는다.
    sess = store._conn.execute(
        "SELECT revoked_at FROM auth_sessions WHERE id='same-sess'"
    ).fetchone()
    assert sess is not None and sess["revoked_at"] is None
    assert settings.recovery_epoch == 1

    report = rs.run_post_restore(
        store, settings, backup_dir=dest, actor="t", allow_same_db=True
    )
    assert report["target_db"]["same_as_backup_source"] is True
    assert report["authority"]["sessions_revoked"] == 1
    assert report["new_epoch"] == 2


def test_db_identity_normalizes_pg_and_sqlite(env) -> None:
    """지문은 비밀번호·사용자·스킴 표기·상대 경로에 흔들리지 않는다."""
    store, settings, tmp_path = env
    a = bk.db_identity("postgresql://u1:p1@db.example:5432/app")
    b = bk.db_identity("postgres://u2:p2@DB.EXAMPLE/app")
    assert a == b
    assert a != bk.db_identity("postgresql://db.example:5432/other")
    assert a != bk.db_identity("postgresql://db.example:5433/app")
    assert bk.db_identity(str(tmp_path / "x.db")) == bk.db_identity(
        str((tmp_path / "x.db").resolve())
    )


def test_run_post_restore_refuses_manifest_without_source_id(env) -> None:
    """db.source_id를 지운 manifest는 대조 불가 — 필드 하나로 가드를
    우회할 수 없도록 확인 없이는 거부한다."""
    import hashlib

    store, settings, tmp_path = env
    org = store.create_organization("OrgNoSrc")
    _add_artifact(store, settings, str(org["id"]), b"nosrc-blob")
    dest = tmp_path / "backupNoSrc"
    bk.create_backup(store, settings, dest)

    mpath = next(dest.glob("manifest-*.json"))
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    doc["db"].pop("source_id")
    mpath.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    mpath.with_name(mpath.name + ".sha256").write_text(
        f"{hashlib.sha256(mpath.read_bytes()).hexdigest()}  {mpath.name}\n",
        encoding="utf-8",
    )

    # 서명(사이드카)은 맞으므로 백업 집합 검증은 통과 — 게이트에서 거부된다.
    assert rs.verify_backup_set(dest)["ok"] is True
    with pytest.raises(rs.RestoreError) as ei:
        rs.run_post_restore(store, settings, backup_dir=dest, actor="t")
    assert ei.value.reason == "same_db_confirmation_required"
    assert settings.recovery_epoch == 1


def test_run_post_restore_allows_isolated_target_db(env) -> None:
    """격리 DB(백업 덤프 사본)로의 복원은 확인 없이 진행된다."""
    import shutil

    store, settings, tmp_path = env
    org = store.create_organization("OrgIso")
    _add_artifact(store, settings, str(org["id"]), b"iso-blob")
    dest = tmp_path / "backupIso"
    manifest = bk.create_backup(store, settings, dest)

    iso = tmp_path / "iso" / "agentcenter.db"
    iso.parent.mkdir()
    shutil.copy2(dest / str(manifest["db"]["file"]), iso)
    store_iso = Store(iso)
    settings_iso = Settings(
        mode="debug", db_path=iso, artifact_root=settings.artifact_root
    )
    try:
        report = rs.run_post_restore(store_iso, settings_iso, backup_dir=dest, actor="t")
    finally:
        store_iso.close()
    assert report["target_db"]["same_as_backup_source"] is False
    assert report["read_only"] is False
    assert report["authority"] != {"skipped": "read_only"}


def test_db_identity_multihost_rotation_and_order() -> None:
    """멀티호스트 DSN 지문 — 자격증명 제외, host:port 쌍 정렬, 순서 무관."""
    original = bk.db_identity("postgres://u1:p1@h2:5432,h1:5432/app")
    rotated = bk.db_identity("postgres://u2:p2@h1:5432,h2:5432/app")
    assert original == rotated
    assert original != bk.db_identity("postgres://u1:p1@h1:5432,h3:5432/app")
    assert original != bk.db_identity("postgres://u1:p1@h1:5432,h2:5433/app")


def test_db_identity_socket_dsn() -> None:
    """유닉스 소켓 DSN — 소켓 경로가 지문에 포함돼 TCP host DSN과 충돌하지 않는다."""
    via_socket = bk.db_identity("postgresql://u:p@/app?host=/var/run/postgresql")
    assert via_socket != bk.db_identity("postgresql://u:p@otherhost/app")
    assert via_socket == bk.db_identity("postgresql://u2:p2@/app?host=/var/run/postgresql")


def test_db_identity_rejects_missing_dbname() -> None:
    """dbname 없는 PG DSN / libpq 파싱 실패 — DbIdentityError(fail-closed), 메시지에 DSN 미포함."""
    for dsn in (
        "postgresql://u:p@h1:5432",
        "postgresql://u:p@h1:5432/",
        "postgresql://",
        "postgresql://u:p@h1:5432/db%zz",
    ):
        with pytest.raises(bk.DbIdentityError) as ei:
            bk.db_identity(dsn)
        assert "h1" not in str(ei.value)
        assert "u:p" not in str(ei.value)


def test_create_backup_unnormalizable_dsn_omits_source_id(env, monkeypatch) -> None:
    """정규화 불가 DSN 백업 — 원문 지문 대신 누락 마커를 기록하고 manifest 기록은 계속된다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgOmit")
    _add_artifact(store, settings, str(org["id"]), b"omit-blob")

    def fake_dump(dsn, dest_dir, backup_id):
        p = dest_dir / f"db-{backup_id}.dump"
        p.write_bytes(b"fake-dump")
        return p

    monkeypatch.setattr(bk, "_dump_pg", fake_dump)
    dest = tmp_path / "backupOmit"
    manifest = bk.create_backup(store, settings, dest, dsn="postgresql://u:p@h1:5432")
    assert "source_id" not in manifest["db"]
    assert manifest["db"]["source_id_omitted"] == "unparseable_dsn"
    text = (dest / manifest["manifest_file"]).read_text(encoding="utf-8")
    assert "source_id_omitted" in text
    assert "h1:5432" not in text

    # 복원 게이트 — 백업 출처 지문을 만들 수 없으므로 fail-closed로 거부한다.
    with pytest.raises(rs.RestoreError) as ei:
        rs.run_post_restore(store, settings, backup_dir=dest, actor="t")
    assert ei.value.reason == "same_db_confirmation_required"
    assert "source_id omitted" in str(ei.value)
    assert settings.recovery_epoch == 1


def test_run_post_restore_refuses_unnormalizable_live_dsn(env, monkeypatch) -> None:
    """복원 시점 라이브 DSN 정규화 불가 — 지문 대조가 불가능하므로 fail-closed로 거부한다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgLiveErr")
    _add_artifact(store, settings, str(org["id"]), b"live-err-blob")
    dest = tmp_path / "backupLiveErr"
    bk.create_backup(store, settings, dest)

    monkeypatch.setattr(settings, "database_url", "postgresql://u:p@h1:5432")
    with pytest.raises(rs.RestoreError) as ei:
        rs.run_post_restore(store, settings, backup_dir=dest, actor="t")
    assert ei.value.reason == "same_db_confirmation_required"
    assert "cannot be normalized" in str(ei.value)
    assert settings.recovery_epoch == 1


def test_create_backup_rejects_dest_with_leftovers(env) -> None:
    """잔여 파일만 있는 dest도 거부 — 비어있지 않은 dest는 깨끗한 백업 디렉터리가 아니다."""
    store, settings, tmp_path = env
    dest = tmp_path / "backupLeftover"
    dest.mkdir()
    (dest / "db-bak-old000000000000.sqlite3").write_bytes(b"stale")
    with pytest.raises(bk.BackupError) as ei:
        bk.create_backup(store, settings, dest)
    assert ei.value.reason == "dest_not_empty"
    assert "db-bak-old000000000000.sqlite3" in str(ei.value)
    # 아무것도 쓰지 않고 거부된다 — 잔여 파일은 그대로 남는다.
    assert sorted(p.name for p in dest.iterdir()) == ["db-bak-old000000000000.sqlite3"]


def test_restore_artifacts_from_backup_roundtrip(env) -> None:
    """manifest backup_path→storage_key 재배치 — 해시 검증·멱등·경로 이탈 차단."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgRA")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"restore-me")
    dest = tmp_path / "backupRA"
    manifest = bk.create_backup(store, settings, dest)

    astore = LocalArtifactStore(settings.artifact_root)
    target = astore.path_for(org_id, str(ref["storage_key"]))
    target.unlink()
    assert not target.exists()

    stats = rs.restore_artifacts_from_backup(settings, dest, manifest)
    assert stats["ok"] is True
    assert stats["restored"] == 1
    assert target.exists()

    # 멱등 — 재실행은 기존 파일을 해시 대조 후 건너뛴다.
    stats2 = rs.restore_artifacts_from_backup(settings, dest, manifest)
    assert stats2["restored"] == 0
    assert stats2["skipped_existing"] == 1

    # 조작된 manifest의 경로 이탈은 거부된다.
    bad = json.loads(json.dumps(manifest))
    bad["artifacts"]["entries"][0]["backup_path"] = "../escape"
    stats3 = rs.restore_artifacts_from_backup(settings, dest, bad)
    assert stats3["ok"] is False
    assert stats3["problems"][0]["problem"] == "path_escape"


def test_verify_restored_blobs_detects_missing(env) -> None:
    store, settings, tmp_path = env
    org = store.create_organization("OrgVB")
    org_id = str(org["id"])
    ref = _add_artifact(store, settings, org_id, b"blob-check")
    assert rs.verify_restored_blobs(store, settings)["ok"] is True
    astore = LocalArtifactStore(settings.artifact_root)
    (astore.path_for(org_id, str(ref["storage_key"]))).unlink()
    blobs = rs.verify_restored_blobs(store, settings)
    assert blobs["ok"] is False
    assert blobs["missing"] == 1


def test_backup_encryption_key_resolution(tmp_path) -> None:
    assert bk.backup_encryption_key({}) == ("", "")
    keyfile = tmp_path / "k"
    keyfile.write_text("key-material\n")
    k, ref = bk.backup_encryption_key(
        {"AGENTCENTER_BACKUP_ENCRYPTION_KEY_FILE": str(keyfile)}
    )
    assert k == "key-material"
    assert ref.startswith("file:")
    k2, ref2 = bk.backup_encryption_key(
        {
            "AGENTCENTER_BACKUP_ENCRYPTION_KEY": "raw-pass",
            "AGENTCENTER_BACKUP_ENCRYPTION_KEY_REF": "vault://backup/1",
        }
    )
    assert k2 == "raw-pass"
    assert ref2 == "vault://backup/1"


def test_backup_encryption_roundtrip(env) -> None:
    """openssl+tar가 있으면 암호화→복호화→verify_backup_set 전수 대조."""
    import shutil

    if shutil.which("openssl") is None or shutil.which("tar") is None:
        pytest.skip("openssl/tar not available")
    store, settings, tmp_path = env
    org = store.create_organization("OrgEnc")
    org_id = str(org["id"])
    _add_artifact(store, settings, org_id, b"enc-blob")
    dest = tmp_path / "backupEnc"
    bk.create_backup(store, settings, dest)

    meta = bk.encrypt_backup_set(
        dest, key="test-passphrase-0123456789abcdef", key_ref="test:ref"
    )
    archive = tmp_path / meta["archive"]
    assert archive.exists() and archive.stat().st_size > 0
    sidecar = tmp_path / f"{meta['archive']}.meta.json"
    # 사이드카에는 키 원문이 아니라 참조만 있어야 한다.
    sidecar_text = sidecar.read_text()
    assert "test-passphrase" not in sidecar_text
    assert meta["key_ref"] == "test:ref"

    report = bk.verify_encrypted_backup(archive, key="test-passphrase-0123456789abcdef")
    assert report["ok"] is True

    # 잘못된 키는 복호화 단계에서 실패한다.
    with pytest.raises(bk.BackupError):
        bk.decrypt_backup_set(
            archive, tmp_path / "dec-wrong", key="wrong-passphrase"
        )


def _malformed_db_str(doc: dict) -> None:
    doc["db"] = "not-an-object"


def _malformed_artifacts_list(doc: dict) -> None:
    doc["artifacts"] = ["not-an-object"]


def _malformed_entry_str(doc: dict) -> None:
    doc["artifacts"]["entries"] = ["not-an-object"]


def _malformed_deletion_markers_list(doc: dict) -> None:
    doc["deletion_markers"] = ["not-an-object"]


@pytest.mark.parametrize(
    "mutate",
    [
        _malformed_db_str,
        _malformed_artifacts_list,
        _malformed_entry_str,
        _malformed_deletion_markers_list,
    ],
    ids=["db_str", "artifacts_list", "entry_str", "deletion_markers_list"],
)
def test_load_manifest_rejects_malformed_structure(env, mutate) -> None:
    """구조가 망가진 manifest — 후속 AttributeError 대신 load_manifest가
    manifest_invalid로 거부해야 한다(호출부 전체를 한 지점에서 막는다)."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgMal")
    _add_artifact(store, settings, str(org["id"]), b"mal-blob")
    dest = tmp_path / "backupMal"
    bk.create_backup(store, settings, dest)

    mpath = next(dest.glob("manifest-*.json"))
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    mutate(doc)
    mpath.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(rs.RestoreError) as ei:
        rs.load_manifest(dest)
    assert ei.value.reason == "manifest_invalid"
    # verify_backup_set도 동일 오류를 전파한다 — AttributeError로 크래시하면 안 된다.
    with pytest.raises(rs.RestoreError) as ei2:
        rs.verify_backup_set(dest)
    assert ei2.value.reason == "manifest_invalid"


def test_create_backup_records_source_id_kind(env, monkeypatch) -> None:
    """지문이 가리키는 출처 DB 종류를 manifest에 기록한다 — sqlite 환경과
    PG 더미 dump 환경 각각에서 kind가 정확해야 한다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgKind")
    _add_artifact(store, settings, str(org["id"]), b"kind-blob")

    dest = tmp_path / "backupKind"
    manifest = bk.create_backup(store, settings, dest)
    assert manifest["db"]["source_id"]
    assert manifest["db"]["source_id_kind"] == "sqlite"
    text = (dest / manifest["manifest_file"]).read_text(encoding="utf-8")
    assert "source_id_kind" in text

    def fake_dump(dsn, dest_dir, backup_id):
        p = dest_dir / f"db-{backup_id}.dump"
        p.write_bytes(b"fake-dump")
        return p

    monkeypatch.setattr(bk, "_dump_pg", fake_dump)
    dest_pg = tmp_path / "backupKindPg"
    manifest_pg = bk.create_backup(
        store, settings, dest_pg, dsn="postgresql://u:p@h1:5432/app"
    )
    assert manifest_pg["db"]["source_id_kind"] == "pg"


def test_run_post_restore_reports_source_id_kind(env) -> None:
    """복원 리포트가 백업 출처 kind를 노출한다(target_db.backup_source_kind)."""
    import shutil

    store, settings, tmp_path = env
    org = store.create_organization("OrgKindRep")
    _add_artifact(store, settings, str(org["id"]), b"kindrep-blob")
    dest = tmp_path / "backupKindRep"
    manifest = bk.create_backup(store, settings, dest)

    iso = tmp_path / "iso_kindrep" / "agentcenter.db"
    iso.parent.mkdir()
    shutil.copy2(dest / str(manifest["db"]["file"]), iso)
    store_iso = Store(iso)
    settings_iso = Settings(
        mode="debug", db_path=iso, artifact_root=settings.artifact_root
    )
    try:
        report = rs.run_post_restore(store_iso, settings_iso, backup_dir=dest, actor="t")
    finally:
        store_iso.close()
    assert report["target_db"]["backup_source_kind"] == "sqlite"
    assert report["target_db"]["same_as_backup_source"] is False


@pytest.mark.parametrize(
    ("case_id", "rewrite"),
    [
        ("non_dict", lambda doc: "[1,2]"),
        ("bad_version", lambda doc: json.dumps({**doc, "v": 2})),
        ("db_str", lambda doc: json.dumps({**doc, "db": "not-an-object"})),
    ],
    ids=["non_dict", "bad_version", "db_str"],
)
def test_encrypt_backup_set_rejects_malformed_manifest(env, case_id, rewrite) -> None:
    """encrypt_backup_set은 restore.load_manifest와 동일하게 manifest 구조를
    검증해야 한다(H1) — 망가진 manifest면 tar/openssl 전에 BackupError로
    거부된다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgEncBad")
    _add_artifact(store, settings, str(org["id"]), b"enc-bad-blob")
    dest = tmp_path / "backupEncBad"
    bk.create_backup(store, settings, dest)
    mpath = next(dest.glob("manifest-*.json"))
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    mpath.write_text(rewrite(doc), encoding="utf-8")

    with pytest.raises(bk.BackupError) as ei:
        bk.encrypt_backup_set(dest, key="test-passphrase-0123456789abcdef")
    assert ei.value.reason == "manifest_invalid", case_id


@pytest.mark.parametrize(
    "bad_id",
    ["../escaped", {"a": 1}, "a/b", "  spaced  "],
    ids=["traversal", "dict", "subdir", "whitespace"],
)
def test_encrypt_backup_set_rejects_unsafe_backup_id(env, bad_id) -> None:
    """manifest의 backup_id는 산출물 파일명으로 직접 쓰인다(H1) — 경로
    구분자·공백·비문자열 값은 BackupError로 거부돼야 한다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgEncId")
    _add_artifact(store, settings, str(org["id"]), b"enc-id-blob")
    dest = tmp_path / "backupEncId"
    bk.create_backup(store, settings, dest)
    mpath = next(dest.glob("manifest-*.json"))
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    doc["backup_id"] = bad_id
    mpath.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )

    with pytest.raises(bk.BackupError) as ei:
        bk.encrypt_backup_set(dest, key="test-passphrase-0123456789abcdef")
    assert ei.value.reason == "manifest_invalid"
    assert not (tmp_path / "escaped.tar.enc").exists()


def test_verify_backup_script_reports_manifest_error_as_json(tmp_path) -> None:
    """scripts/verify_backup.py는 RestoreError를 잡지 않으면 traceback으로
    죽는다(H2) — JSON 오류 리포트와 exit 2가 계약이다."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    bad = tmp_path / "badset"
    bad.mkdir()
    (bad / "manifest-x.json").write_text("[1,2]", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), str(bad)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "manifest_invalid"


def test_backup_cli_verify_encrypted_reports_restore_error(tmp_path, monkeypatch, capsys) -> None:
    """backup CLI --verify-encrypted 검증 중 RestoreError가 나면 traceback이
    아니라 JSON 오류 리포트와 exit 2가 나가야 한다(H2).

    H1 수정 후 encrypt_backup_set은 망가진 manifest를 거부하므로, 수신측·
    외부 archive 시나리오를 재현하기 위해 archive를 수작업으로 만든다."""
    import shutil

    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl not available")
    key = "test-passphrase-0123456789abcdef"
    # 1) 망가진 manifest 디렉터리를 tar.gz로 묶는다(최상위 상대 경로).
    src = tmp_path / "craft"
    src.mkdir()
    (src / "manifest-x.json").write_text("[1,2]", encoding="utf-8")
    tar_path = tmp_path / "bundle.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for p in sorted(src.iterdir()):
            tf.add(p, arcname=p.name)
    # 2) encrypt_backup_set과 동일한 openssl 파라미터로 암호화한다
    #    (패스프레이즈는 argv가 아니라 env로만 전달).
    archive = tmp_path / "handcrafted.tar.enc"
    pass_env = "TEST_BACKUP_PASSPHRASE"
    enc_env = dict(os.environ)
    enc_env[pass_env] = key
    proc = subprocess.run(  # noqa: S603
        [
            openssl,
            "enc",
            "-aes-256-cbc",
            "-pbkdf2",
            "-salt",
            "-pass",
            f"env:{pass_env}",
            "-in",
            str(tar_path),
            "-out",
            str(archive),
        ],
        env=enc_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-300:]
    # 3) main()의 verify 분기는 키를 env=None(os.environ 폴백)으로 해석한다.
    monkeypatch.setenv("AGENTCENTER_BACKUP_ENCRYPTION_KEY", key)
    monkeypatch.setattr(sys, "argv", ["backup", "--verify-encrypted", str(archive)])
    rc = bk.main()
    out = capsys.readouterr().out
    assert rc == 2
    report = json.loads(out)
    assert report["ok"] is False
    assert report["error"] == "manifest_invalid"


def test_verify_backup_script_reports_non_utf8_manifest_as_json(tmp_path) -> None:
    """비-UTF-8 manifest도 load_manifest가 RestoreError로 정규화해야 한다(F1) —
    스크립트의 JSON 계약이 성립해야 한다."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    bad = tmp_path / "badset-utf8"
    bad.mkdir()
    (bad / "manifest-x.json").write_bytes(b"\xff\xfe\x00not-utf8")
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), str(bad)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "manifest_invalid"


def test_verify_backup_script_reports_secret_file_error_as_json(tmp_path) -> None:
    """apply_contract_env()의 필수 *_FILE 읽기 실패는 JSON 오류 리포트 + exit 2
    (F2a) — traceback 크래시가 아니어야 한다."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), str(tmp_path / "unused-set")],
        capture_output=True,
        text=True,
        timeout=120,
        # 상속 env에 논리 이름이 이미 설정되면 파일 참조가 건너뛰어질 수
        # 있어 최소 env로 실패를 강제한다.
        env=_script_env(SESSION_SIGNING_KEY_FILE=str(tmp_path / "missing.key")),
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "secret_file_error"


def test_verify_backup_script_reports_non_utf8_secret_file_as_json(tmp_path) -> None:
    """비-UTF-8 비밀 파일도 스크립트 경계에서 UnicodeDecodeError를 잡아 JSON
    오류 리포트가 나와야 한다(L1) — traceback 크래시가 아니어야 한다."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    binary = tmp_path / "binary.key"
    binary.write_bytes(b"\xff\xfe\x00not-utf8")
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), str(tmp_path / "unused-set")],
        capture_output=True,
        text=True,
        timeout=120,
        env=_script_env(SESSION_SIGNING_KEY_FILE=str(binary)),
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "secret_file_error"
    # 메시지 안전 브랜치(verify_backup.py:47)가 바이트 파편을 노출하지 않을 것.
    assert report["message"] == "UnicodeDecodeError"


def test_verify_backup_script_reports_db_error_as_json(env) -> None:
    """Store(dsn) 접속 실패는 JSON 오류 리포트 + exit 2(F2b) — traceback
    크래시가 아니어야 한다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgDbErr")
    _add_artifact(store, settings, str(org["id"]), b"dberr-blob")
    dest = tmp_path / "backupDbErr"
    bk.create_backup(store, settings, dest)
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    # localhost port 1은 즉시 connection refused가 난다.
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(script),
            str(dest),
            "--dsn",
            "postgresql://u:p@127.0.0.1:1/db",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=_script_env(),
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "db_error"


def test_verify_backup_script_db_error_message_hides_dsn_fragments(env) -> None:
    """db_error 메시지는 malformed DSN의 자격증명 파편을 에코하면 안 된다(L2) —
    예외 타입명만 남긴다."""
    store, settings, tmp_path = env
    org = store.create_organization("OrgDbLeak")
    _add_artifact(store, settings, str(org["id"]), b"db-leak-blob")
    dest = tmp_path / "backupDbLeak"
    bk.create_backup(store, settings, dest)
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_backup.py"
    # 비밀번호에 공백이 있는 DSN은 접속 전에 libpq conninfo 파싱에서 실패한다 —
    # psycopg가 문제 파편을 오류 메시지에 원문 그대로 싣는다.
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(script),
            str(dest),
            "--dsn",
            "postgresql://u:pa ss@h/db",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=_script_env(),
    )
    assert proc.returncode == 2, proc.stderr
    # 리포트(stdout)에 자격증명 파편이 나타나면 안 된다.
    assert "pa ss" not in proc.stdout
    # stderr에도 자격증명 파편이 없어야 한다.
    assert "pa ss" not in proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["error"] == "db_error"
