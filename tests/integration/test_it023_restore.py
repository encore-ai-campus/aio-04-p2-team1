"""IT-023 격리 복원·과거 권한 재생 차단 — spec 006 US2 (10_통합_test_cases §2).

이 테스트는 spec 003의 epoch 차단에 "실제 복원 절차"를 결합한다:

1. env A에서 승인→apply→command claim까지 진행하고 backup A를 만든다.
2. 백업 이후의 최신 삭제표식을 별도 마커 저장소에 기록한다.
3. 빈 격리 store(복사된 DB 파일 + 복사된 artifact 루트)에서
   ops.restore.run_post_restore를 실행한다 — 삭제표식 재적용,
   recovery_epoch B 발급(외부 제어 파일), 승인 무효화.
4. A의 승인·command·fence·Idempotency-Key 재전송이 쓰기를 만들지
   않는지 확인한다 — 외부 쓰기 0회, terminal 기록 불변.

주의: 전용 테스트 PostgreSQL+격리 네트워크에서의 "진짜" IT-023 실행은
별도 환경이 필요하다(10 §2 실행 제한). 이 테스트는 동일 계약을
SQLite 파일 복사로 재현한 로직 검증이다 — PG 환경 증거는
pilot/ops 리허설 기록으로 별도 남긴다.
"""

from __future__ import annotations

import shutil

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _bind_targets,
    _claim,
    _headers,
    _make_world,
    _results_body,
    _to_applying,
)

from agentcenter.api.app import create_app
from agentcenter.artifacts.base import create_ref
from agentcenter.artifacts.local import LocalArtifactStore
from agentcenter.config import Settings
from agentcenter.ops import backup as bk
from agentcenter.ops import deletion_markers as dm
from agentcenter.ops import recovery_epoch as re_
from agentcenter.ops import restore as rs
from agentcenter.store.db import Store


@pytest.fixture()
def env_a(tmp_path, monkeypatch):
    """환경 A — 운영 측. epoch 제어 파일 + artifact 루트 + 마커 저장소."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    epoch_file = tmp_path / "control" / "recovery_epoch"
    re_.initialize_epoch_file(epoch_file, 1)
    marker_path = tmp_path / "control" / "deletion_markers.jsonl"
    monkeypatch.setenv("AGENTCENTER_DELETION_MARKER_PATH", str(marker_path))

    db = tmp_path / "a" / "agentcenter.db"
    store = Store(db)
    settings = Settings(
        mode="debug",
        db_path=db,
        artifact_root=tmp_path / "a" / "artifacts",
        recovery_epoch=1,
        recovery_epoch_file=str(epoch_file),
    )
    app = create_app(settings=settings, store=store)
    yield {
        "store": store,
        "app": app,
        "settings": settings,
        "tmp": tmp_path,
        "epoch_file": epoch_file,
        "marker_path": marker_path,
    }
    store.close()


def _add_artifact(store: Store, settings: Settings, org_id: str, data: bytes):
    astore = LocalArtifactStore(settings.artifact_root)
    put = astore.put(org_id, data, media_type="application/octet-stream")
    return create_ref(store, org_id, put)


def test_it023_restore_replay_blocked(env_a) -> None:
    a = env_a
    store_a: Store = a["store"]
    settings_a: Settings = a["settings"]
    tmp = a["tmp"]

    # ---- A 환경에서 변경 작업 + claim까지 진행 ----
    w = _make_world(store_a, n_machines=2)
    org_id = w["org_id"]
    # 백업 대상 artifact 1건 + 대기 승인이 있는 두 번째 operation.
    art = _add_artifact(store_a, settings_a, org_id, b"it023-artifact")
    with TestClient(a["app"]) as c:
        world = _to_applying(c, store_a, settings_a, w, key="it023")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store_a, w, op_id)
        claim = _claim(c, w, 0)
        cmd0 = w["targets_by_machine"][0]["command_id"]

        # pending 승인 1건 추가 — 복원 후 invalidated 대상.
        pending_op = store_a.create_change_operation(
            organization_id=org_id, action="install", plan_hash="ph2"
        )
        pending_approval = store_a.create_approval(
            organization_id=org_id,
            operation_id=str(pending_op["id"]),
            purpose="apply",
            plan_hash="ph2",
            expected_version=1,
            requested_by="it023",
        )

        # 전역 권한 행 — 복원 후 invalidate_restored_authority가 전부
        # 폐기해야 하는 과거 세대 자격(15 §7).
        user = store_a.create_user("iss-it023", "sub-it023")
        assert user is not None
        store_a.create_session(str(user["id"]), "it023-session-hash")
        store_a.create_connector_enrollment(
            org_id, w["machine_ids"][0], "it023-enroll-hash"
        )
        store_a.enqueue_outbox(
            str(pending_op["id"]), "operation.pending", org_id
        )
        it023_job = store_a.create_job("it023-job", org_id)
        with store_a.tx() as c:
            c.execute(
                "UPDATE jobs SET state='running', lease_owner='w1' WHERE id=?",
                (str(it023_job["id"]),),
            )
        store_a.idempotency_claim(
            "it023-principal", "/api/v1/x", "it023-kh", "it023-bh"
        )

        # ---- backup A 생성 (freeze_performed 명시) ----
        backup_dir = tmp / "backupA"
        manifest = bk.create_backup(
            store_a,
            settings_a,
            backup_dir,
            actor="it023",
            freeze_performed=True,
        )
        assert manifest["artifacts"]["verification"]["missing"] == 0

        # ---- 백업 이후의 최신 삭제표식 (백업보다 최신 — 15 §5) ----
        dm.record_marker(
            organization_id=org_id,
            target_kind="artifact",
            target_id=str(art["id"]),
            path=a["marker_path"],
        )

    # ---- 격리 환경 B 준비 — DB 파일 복사 + artifact 복사 + 같은 제어 저장소 ----
    b_root = tmp / "b"
    b_root.mkdir()
    # 실제 복원은 backup A의 DB 덤프를 사용한다 — 라이브 DB 파일이
    # 아니라 백업 산출물로 복원하는 것이 IT-023의 전제다.
    db_dump = backup_dir / str(manifest["db"]["file"])
    assert db_dump.exists()
    shutil.copy2(db_dump, b_root / "agentcenter.db")
    # artifact 바이트는 run_post_restore(restore_blobs=True)가 manifest의
    # backup_path→storage_key 매핑으로 실제 재배치한다(15 §6-4) —
    # 백업 산출물의 평면 파일명을 그대로 복사하는 것은 실제 절차가 아니다.
    (b_root / "artifacts").mkdir()

    store_b = Store(b_root / "agentcenter.db")
    settings_b = Settings(
        mode="debug",
        db_path=b_root / "agentcenter.db",
        artifact_root=b_root / "artifacts",
        recovery_epoch=1,  # 복원된 DB의 옛 값 — 제어 파일이 덮어쓴다
        recovery_epoch_file=str(a["epoch_file"]),
    )
    app_b = create_app(settings=settings_b, store=store_b)
    try:
        report = rs.run_post_restore(
            store_b,
            settings_b,
            backup_dir=backup_dir,
            actor="it023",
            bump_epoch=True,
            restore_blobs=True,
        )
        assert report["backup_set"]["ok"] is True
        assert report["db_refs"]["ok"] is True
        # 바이트 복원 재배치 + 사후 검증 — restore_blobs=True 경로.
        assert report["artifact_restore"]["restored"] >= 1
        assert report["restored_blobs"]["ok"] is True
        assert report["read_only"] is False
        # epoch B = 2 — 제어 파일 기준(복원 DB의 1이 아니다).
        assert report["new_epoch"] == 2
        assert re_.read_epoch_file(a["epoch_file"]) == 2

        # 삭제표식 재적용 — 복원 DB의 artifact_refs.deleted_at 설정.
        ref_row = store_b.get_artifact_ref(str(art["id"]))
        assert ref_row is not None and ref_row["deleted_at"], (
            "최신 삭제표식이 복원 후 재적용되지 않았다"
        )

        # 승인 무효화 — pending → invalidated, approved → 원본 보존+voided 감사.
        pa = store_b.get_approval(str(pending_approval["id"]))
        assert pa is not None and pa["decision"] == "invalidated"
        # apply에 쓰인 승인은 approved로 남되 voided 감사가 있어야 한다.
        voided = store_b._conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='approval_restore_voided'"
        ).fetchone()
        assert int(voided["c"]) >= 1

        # 전역 권한 폐기 — 세션·커넥터·등록 토큰·outbox·jobs·멱등 기록.
        auth = report["authority"]
        assert auth["sessions_revoked"] >= 1
        assert auth["connectors_revoked"] >= 2
        assert auth["enrollments_discarded"] >= 1
        assert auth["outbox_discarded"] >= 1
        assert auth["jobs_requeued"] >= 1
        assert auth["idempotency_purged"] >= 1
        sess = store_b._conn.execute(
            "SELECT revoked_at FROM auth_sessions WHERE id='it023-session-hash'"
        ).fetchone()
        assert sess is not None and sess["revoked_at"]
        active_conns = store_b._conn.execute(
            "SELECT COUNT(*) c FROM connectors WHERE revoked_at IS NULL"
        ).fetchone()
        assert int(active_conns["c"]) == 0
        enr = store_b._conn.execute(
            "SELECT consumed_at FROM connector_enrollments WHERE token_hash='it023-enroll-hash'"
        ).fetchone()
        assert enr is not None and enr["consumed_at"]
        ob = store_b._conn.execute(
            "SELECT published_at FROM outbox WHERE aggregate_id=?",
            (str(pending_op["id"]),),
        ).fetchone()
        assert ob is not None and ob["published_at"]
        jb = store_b._conn.execute(
            "SELECT state, lease_owner FROM jobs WHERE kind='it023-job'"
        ).fetchone()
        assert jb is not None and jb["state"] == "queued" and jb["lease_owner"] is None
        idem = store_b._conn.execute(
            "SELECT COUNT(*) c FROM idempotency_records"
        ).fetchone()
        assert int(idem["c"]) == 0

        # ---- 과거 권한 재생 — 외부 쓰기 0회 확인 ----
        # 복원 절차가 모든 connectors를 폐기했으므로 과거 credential은
        # 인증 단계(401)에서 끊긴다 — epoch 검사 이전에 자격 자체가 죽는다.
        with TestClient(app_b) as c:
            target0 = w["targets_by_machine"][0]["target"]
            # ① authorize-write 재시도 — 폐기된 credential → 401.
            r_grant = c.post(
                f"/api/v1/commands/{cmd0}/authorize-write",
                json={
                    "fencing_token": claim["fencing_token"],
                    "plan_hash": op["plan_hash"],
                    "purpose": "apply",
                    "step_key": "install",
                    "expected_configuration_hash": str(target0["expected_configuration_hash"]),
                    "recovery_epoch": 1,
                },
                headers={"Authorization": f"Bearer {w['connector_plains'][0]}"},
            )
            assert r_grant.status_code == 401, r_grant.text

            # ② 동일 Idempotency-Key results 재전송 — 멱등 기록도 폐기됐고
            # credential도 죽어 있다 → 401.
            body = _results_body(claim, verified=True, after_hash="cfg-x")
            r_res = c.post(
                f"/api/v1/commands/{cmd0}/results",
                json=body,
                headers={
                    "Authorization": f"Bearer {w['connector_plains'][0]}",
                    "Idempotency-Key": "it023-res-replay",
                },
            )
            assert r_res.status_code == 401, r_res.text

            # ③ 두 번째 command claim 재시도 — 폐기된 credential → 401.
            cmd1 = w["targets_by_machine"][1]["command_id"]
            r_claim = c.post(
                f"/api/v1/commands/{cmd1}/claim",
                json={},
                headers={"Authorization": f"Bearer {w['connector_plains'][1]}"},
            )
            assert r_claim.status_code == 401, r_claim.text

            # ④ 복원 후 새로 등록한 커넥터도 과거 command를 가져가지 못한다 —
            # command.connector_id는 폐기된 옛 connector를 가리키므로
            # 커넥터 credential은 404(자기 command만 claim 가능)로 차단된다.
            from agentcenter.security import new_api_key

            new_plain, _p, new_hash = new_api_key()
            new_conn = store_b.create_connector(
                org_id, w["machine_ids"][0], new_hash
            )
            r_new = c.post(
                f"/api/v1/commands/{cmd0}/claim",
                json={},
                headers={"Authorization": f"Bearer {new_plain}"},
            )
            assert r_new.status_code == 404, r_new.text
            assert str(new_conn["id"]) != str(
                store_b.get_command(cmd0)["connector_id"]
            )

            # 외부 쓰기 0회 — write grant 원장에 새 행이 없고 command 상태는
            # 복원 시점 그대로(running/queued)다.
            # (TestClient lifespan이 종료 시 store를 닫으므로 이 검사는
            # with 블록 안에서 수행한다.)
            grants = store_b.list_for_command(org_id, cmd0, limit=10)
            assert grants == []
            fresh0 = store_b.get_command(cmd0)
            assert fresh0 is not None and fresh0["status"] == "running"
            fresh1 = store_b.get_command(cmd1)
            assert fresh1 is not None and fresh1["status"] == "queued"

            # terminal 기록 불변 — operation 상태가 blocked로 내려간 것은
            # pre-write 작업뿐이고 applying은 재조회 전 단정하지 않는다.
            op_b = store_b.get_change_operation(op_id)
            assert op_b is not None
            # applying이었으므로 blocked 전이 대상이 아니다 — 상태 유지.
            assert op_b["status"] in {"applying", "blocked", "verifying"}
    finally:
        store_b.close()
