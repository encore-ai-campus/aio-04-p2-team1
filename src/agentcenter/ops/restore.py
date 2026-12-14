"""격리 복원 검증·권한 무효화 — 15 §6 복원 리허설 + §7 재생 방지 (T021~T023).

이 모듈은 "복원 후" 단계만 담당한다 — 실제 DB/artifact 바이트 복원
(pg_restore·파일 복사)은 scripts/restore.sh와 운영 절차가 수행한다.

복원 후 순서(15 §6-5~§7):
1. verify_backup_set — backup 디렉터리의 manifest·파일 해시 대조.
2. verify_db_refs — 복원된 DB의 artifact_refs와 manifest 객체 집합·
   해시 대조. 불일치 시 ok=False → 호출부는 읽기 전용을 유지한다
   (성공 집계 금지).
3. apply_deletion_markers — 백업 시점 이후의 최신 삭제표식 재적용.
4. issue_new_epoch — recovery_epoch를 제어 저장소에서 B로 발급
   (DB 복원값으로 덮어쓰지 않는다).
5. invalidate_restored_authority — pending 승인 invalidated, 승인된
   승인은 원본 보존+무효화 감사, 쓰기 전 단계 operation은 blocked,
   applying/verifying은 재조회 전 단정하지 않고 그대로 둔다(epoch가
   command·grant·결과 경로를 차단한다 — spec 003 기존 구현).

`python -m agentcenter.ops.restore`로 CLI 실행 가능 — scripts/
restore.sh가 격리 환경 변수 확인 후 호출한다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from ..config import Settings
from ..store.db import Store
from ..store.util import _iso, _now
from . import deletion_markers, recovery_epoch
from .backup import DbIdentityError, db_identity
from .secrets import apply_contract_env

logger = logging.getLogger("agentcenter.ops.restore")


class RestoreError(Exception):
    """복원 검증 실패 — reason: manifest_missing | manifest_invalid |
    hash_mismatch | db_refs_mismatch | epoch_error |
    same_db_confirmation_required."""

    def __init__(self, reason: str, message: str = "", *, details: dict[str, Any] | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(message or reason)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_join(bdir: Path, rel: str, *, what: str = "path") -> Path:
    """manifest가 기록한 상대 경로를 backup 디렉터리 안으로 제한한다.

    `..`·절대 경로가 들어오면 manifest_invalid로 거부 — 조작된
    manifest가 backup 디렉터리 밖 파일을 읽게 하는 경로 이탈을 차단."""
    candidate = Path(rel)
    if candidate.is_absolute():
        raise RestoreError("manifest_invalid", f"{what} must be relative: {rel!r}")
    resolved = (bdir / candidate).resolve()
    root = bdir.resolve()
    if resolved != root and root not in resolved.parents:
        raise RestoreError(
            "manifest_invalid", f"{what} escapes backup dir: {rel!r}"
        )
    return resolved


def load_manifest(backup_dir: str | os.PathLike[str]) -> tuple[Path, dict[str, Any]]:
    """backup 디렉터리에서 manifest 로드 — manifest-*.json 1개만 허용."""
    bdir = Path(backup_dir)
    manifests = sorted(bdir.glob("manifest-*.json"))
    if not manifests:
        raise RestoreError("manifest_missing", f"no manifest-*.json in {bdir}")
    if len(manifests) > 1:
        raise RestoreError("manifest_invalid", f"multiple manifests in {bdir}")
    try:
        doc = json.loads(manifests[0].read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise RestoreError("manifest_invalid", f"manifest unreadable: {type(e).__name__}") from e
    if not isinstance(doc, dict) or doc.get("v") != 1:
        raise RestoreError("manifest_invalid", "manifest schema version unsupported")
    db = doc.get("db")
    if db is not None and not isinstance(db, dict):
        raise RestoreError("manifest_invalid", "manifest 'db' must be an object")
    artifacts = doc.get("artifacts")
    if artifacts is not None:
        if not isinstance(artifacts, dict):
            raise RestoreError("manifest_invalid", "manifest 'artifacts' must be an object")
        entries = artifacts.get("entries")
        if entries is not None:
            if not isinstance(entries, list):
                raise RestoreError(
                    "manifest_invalid", "manifest 'artifacts.entries' must be a list"
                )
            if any(not isinstance(e, dict) for e in entries):
                raise RestoreError("manifest_invalid", "manifest artifact entry must be an object")
    deletion_markers = doc.get("deletion_markers")
    if deletion_markers is not None and not isinstance(deletion_markers, dict):
        raise RestoreError("manifest_invalid", "manifest 'deletion_markers' must be an object")
    return bdir, doc


def verify_backup_set(backup_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """backup 디렉터리 자체의 무결성 — manifest 해시·DB 파일·artifact
    파일의 sha256을 재계산해 대조한다."""
    bdir, manifest = load_manifest(backup_dir)
    problems: list[dict[str, Any]] = []

    db = manifest.get("db") or {}
    db_name = str(db.get("file") or "")
    if db_name:
        try:
            db_path = _safe_join(bdir, db_name, what="db.file")
        except RestoreError:
            problems.append({"file": db_name, "problem": "path_escape"})
            db_path = None
        if db_path is not None:
            if not db_path.exists():
                problems.append({"file": db_name, "problem": "db_file_missing"})
            elif _sha256_file(db_path) != str(db.get("sha256") or ""):
                problems.append({"file": db_name, "problem": "db_hash_mismatch"})

    artifact_results: list[dict[str, Any]] = []
    for entry in (manifest.get("artifacts") or {}).get("entries") or []:
        rel = str(entry.get("backup_path") or "")
        expected = str(entry.get("backup_sha256") or "")
        if not rel:
            continue
        try:
            fpath = _safe_join(bdir, rel, what="artifacts.backup_path")
        except RestoreError:
            result = {
                "storage_key": entry.get("storage_key"),
                "artifact_id": entry.get("artifact_id"),
                "problem": "path_escape",
            }
            problems.append(result)
            artifact_results.append(result)
            continue
        result = {"storage_key": entry.get("storage_key"), "artifact_id": entry.get("artifact_id")}
        if not fpath.exists():
            result["problem"] = "file_missing"
            problems.append(result)
        elif expected and _sha256_file(fpath) != expected:
            result["problem"] = "hash_mismatch"
            problems.append(result)
        else:
            result["ok"] = True
        artifact_results.append(result)

    # manifest 자체 무결성 — .sha256 사이드카가 최종 파일의 해시를
    # 기록한다(backup.py가 기록). 사이드카 부재·불일치는 변조·손상.
    # manifest-*.json은 load_manifest가 1개임을 보장한다.
    manifest_files = sorted(bdir.glob("manifest-*.json"))
    if manifest_files:
        mpath = manifest_files[0]
        sidecar = Path(str(mpath) + ".sha256")
        recorded = ""
        sidecar_unreadable = False
        if sidecar.exists():
            try:
                parts = sidecar.read_text(encoding="utf-8").split()
                recorded = parts[0] if parts else ""
            except OSError:
                sidecar_unreadable = True
        if not sidecar.exists():
            problems.append({"file": mpath.name, "problem": "manifest_sidecar_missing"})
        elif sidecar_unreadable:
            problems.append({"file": mpath.name, "problem": "manifest_sidecar_unreadable"})
        elif not recorded or _sha256_file(mpath) != recorded:
            problems.append({"file": mpath.name, "problem": "manifest_hash_mismatch"})

    return {
        "ok": not problems,
        "problems": problems,
        "artifacts_checked": len(artifact_results),
        "backup_id": manifest.get("backup_id"),
    }


def verify_db_refs(store: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    """복원된 DB의 artifact_refs ↔ manifest 객체 집합·해시 대조 (15 §3).

    - file_only: 파일은 있으나 DB 참조 없음 → 불일치
    - ref_only: DB 참조 있으나 manifest 파일 없음 → 불일치
    - hash_mismatch: 같은 storage_key인데 sha256 상이 → 불일치
    반환 ok=False면 호출부는 읽기 전용을 유지해야 한다."""
    entries = {
        str(e.get("storage_key") or ""): e
        for e in (manifest.get("artifacts") or {}).get("entries") or []
        if e.get("storage_key")
    }
    rows = store._conn.execute(
        "SELECT storage_key, sha256, organization_id, deleted_at FROM artifact_refs"
    ).fetchall()
    db_keys = {str(r["storage_key"]): dict(r) for r in rows}

    file_only = sorted(set(entries) - set(db_keys))
    ref_only = sorted(set(db_keys) - set(entries))
    hash_mismatch = sorted(
        k
        for k in set(entries) & set(db_keys)
        if str(entries[k].get("sha256") or "") != str(db_keys[k].get("sha256") or "")
    )
    ok = not (file_only or ref_only or hash_mismatch)
    return {
        "ok": ok,
        "file_only_count": len(file_only),
        "ref_only_count": len(ref_only),
        "hash_mismatch_count": len(hash_mismatch),
        # 전체 목록은 로그 폭주 방지를 위해 상위 50건만.
        "file_only": file_only[:50],
        "ref_only": ref_only[:50],
        "hash_mismatch": hash_mismatch[:50],
        "db_refs_total": len(db_keys),
        "manifest_entries_total": len(entries),
    }


def verify_restored_blobs(store: Any, settings: Any) -> dict[str, Any]:
    """복원 "대상" artifact_root의 실제 바이트 검증 (15 §6-5).

    verify_backup_set은 backup 디렉터리의 파일만 보고, verify_db_refs는
    DB 참조만 본다 — 그 사이에 artifact 바이트 복원(매니페스트
    backup_path → storage_key 재배치)이 빠지거나 손상되면 참조는
    있어도 내용이 없다. 이 함수는 복원된 저장소의 각 artifact_ref에
    대해 파일 존재 + sha256 재계산을 대조한다.

    반환 ok=False면 호출부는 read_only를 유지해야 한다."""
    from ..artifacts.local import LocalArtifactStore

    root = getattr(settings, "artifact_root", None)
    if root is None:
        return {"ok": False, "reason": "artifact_root_not_configured", "checked": 0}
    astore = LocalArtifactStore(root)
    rows = store._conn.execute(
        "SELECT organization_id, storage_key, sha256, deleted_at FROM artifact_refs"
    ).fetchall()
    problems: list[dict[str, Any]] = []
    checked = 0
    for r in rows:
        org = str(r["organization_id"] or "")
        key = str(r["storage_key"] or "")
        expected = str(r["sha256"] or "")
        if not key:
            continue
        checked += 1
        entry = {"storage_key": key, "organization_id": org}
        try:
            target = astore.path_for(org, key)
        except Exception as e:
            entry["problem"] = "path_invalid"
            entry["error"] = type(e).__name__
            problems.append(entry)
            continue
        if not target.exists():
            entry["problem"] = "blob_missing"
            problems.append(entry)
            continue
        digest = _sha256_file(target)
        # ref.sha256이 비어 있으면 storage_key 접미사(=콘텐츠 해시)를 기대값으로.
        want = expected or key.rsplit("/", 1)[-1]
        if want and digest != want:
            entry["problem"] = "blob_hash_mismatch"
            problems.append(entry)
    return {
        "ok": not problems,
        "checked": checked,
        "missing": sum(1 for p in problems if p.get("problem") == "blob_missing"),
        "hash_mismatch": sum(
            1 for p in problems if p.get("problem") == "blob_hash_mismatch"
        ),
        "problems": problems[:50],
    }


def restore_artifacts_from_backup(
    settings: Any, backup_dir: str | os.PathLike[str], manifest: dict[str, Any]
) -> dict[str, Any]:
    """manifest의 artifact 항목을 복원 대상 artifact_root에 재배치한다.

    backup_path(백업 디렉터리 내 상대 경로) → storage_key(조직/content-
    addressed 경로) 매핑으로 파일을 복사한다. 복사 전 소스 sha256을
    manifest 기록과 대조하고, 대상에 동일 해시가 이미 있으면 건너뛴다
    (멱등 — 재실행 안전). 삭제 표식된 ref의 blob도 복원한다 — 삭제
    재적용은 별도 단계(deletion_markers)의 책임이다.

    반환 stats의 hash_mismatch/missing_source>0이면 호출부는
    verify_restored_blobs로 최종 확인해야 한다."""
    import shutil

    from ..artifacts.local import LocalArtifactStore

    bdir = Path(backup_dir)
    root = getattr(settings, "artifact_root", None)
    if root is None:
        return {"ok": False, "reason": "artifact_root_not_configured"}
    astore = LocalArtifactStore(root)
    stats: dict[str, Any] = {
        "restored": 0,
        "skipped_existing": 0,
        "missing_source": 0,
        "hash_mismatch": 0,
        "problems": [],
    }
    for entry in (manifest.get("artifacts") or {}).get("entries") or []:
        key = str(entry.get("storage_key") or "")
        org = str(entry.get("organization_id") or "")
        rel = str(entry.get("backup_path") or "")
        want = str(entry.get("sha256") or "") or key.rsplit("/", 1)[-1]
        if not (key and org and rel):
            continue
        try:
            src = _safe_join(bdir, rel, what="artifacts.backup_path")
        except RestoreError:
            stats["hash_mismatch"] += 1
            stats["problems"].append({"storage_key": key, "problem": "path_escape"})
            continue
        if not src.exists():
            stats["missing_source"] += 1
            stats["problems"].append({"storage_key": key, "problem": "source_missing"})
            continue
        if _sha256_file(src) != want:
            stats["hash_mismatch"] += 1
            stats["problems"].append({"storage_key": key, "problem": "source_hash_mismatch"})
            continue
        try:
            dst = astore.path_for(org, key)
        except Exception as e:
            stats["hash_mismatch"] += 1
            stats["problems"].append(
                {"storage_key": key, "problem": "path_invalid", "error": type(e).__name__}
            )
            continue
        if dst.exists() and _sha256_file(dst) == want:
            stats["skipped_existing"] += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        # 같은 디렉터리 임시 파일 + os.replace — 부분 쓰기 파일이
        # content-addressed 경로에 보이지 않게 한다.
        tmp = dst.parent / f".restore-{uuid.uuid4().hex}"
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            stats["hash_mismatch"] += 1
            stats["problems"].append(
                {"storage_key": key, "problem": "write_failed", "error": type(e).__name__}
            )
            continue
        stats["restored"] += 1
    stats["ok"] = stats["missing_source"] == 0 and stats["hash_mismatch"] == 0
    return stats


def apply_deletion_markers_from_backup(
    store: Any, backup_dir: str | os.PathLike[str], manifest: dict[str, Any]
) -> dict[str, Any]:
    """백업에 포함된 삭제표식 + '최신' 삭제표식 저장소를 모두 재적용.

    삭제표식 저장소는 백업과 분리된 내구 위치이므로, 복원 환경에는
    별도로 주입된 최신 마커 파일(AGENTCENTER_DELETION_MARKER_PATH)이
    있을 수 있다 — 두 소스를 합쳐 적용한다."""
    bdir = Path(backup_dir)
    markers: list[dict[str, Any]] = []
    marker_file = str((manifest.get("deletion_markers") or {}).get("file") or "")
    candidates: list[Path] = []
    if marker_file:
        try:
            candidates.append(_safe_join(bdir, marker_file, what="deletion_markers.file"))
        except RestoreError:
            logger.warning("deletion marker path escapes backup dir — skipped")
    candidates.append(deletion_markers.marker_store_path())
    seen_ids: set[str] = set()
    for path in candidates:
        if not path.exists():
            continue
        for m in deletion_markers.iter_markers(path):
            mid = str(m.get("marker_id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            markers.append(m)
    stats = deletion_markers.apply_markers(store, markers)
    stats["markers_total"] = len(markers)
    return stats


def _count(cur: Any) -> int:
    return int(getattr(cur, "rowcount", 0) or 0)


def invalidate_restored_authority(store: Any, *, actor: str = "restore") -> dict[str, Any]:
    """복원된 승인·명령·세션·커넥터 권한 무효화 (15 §7, FR-OPS-011).

    - pending 승인 → decision='invalidated' (원본 행은 유지, 결정만 전이)
    - approved 승인 → 행은 보존하고 'approval_restore_voided' 감사 기록
      (approved는 새 쓰기 권한이 아니다 — 15 §7)
    - 쓰기 전 단계 operation(planned/scanning/awaiting_approval) → blocked
    - applying/verifying operation → 건드리지 않는다 — 재조회 전 성공·
      실패를 단정하지 않는다. command·write_grant는 recovery_epoch
      불일치로 이미 차단된다(spec 003).
    - 종료 기록(completed/rolled_back/failed/partial/cancelled)은 불변.
    - auth_sessions 전체 폐기 — 복원 DB의 세션 쿠키는 전부 무효.
    - connectors 전체 폐기 — 과거 세대 credential이 새 epoch의 command를
      claim하지 못하게 한다(recovery_epoch='' 미기록 credential 포함).
      복원 후 커넥터는 새 등록(enroll)으로만 연결한다.
    - 미소비 connector_enrollments 폐기 — 복원 시점의 등록 토큰 재사용 차단.
    - 미발행 outbox 폐기 — 과거 세대 이벤트의 사후 발행 방지.
    - running jobs → queued 재큐 — lease/fence는 복원 전 세대 것.
    - idempotency_records 전체 폐기 — epoch가 다른 멱등 네임스페이스의
      캐시 재생이 새 부수효과·오판정을 만들지 않게 한다.
    """
    from ..services.operations import OPERATION_TRANSITIONS, transition_operation

    stats: dict[str, Any] = {
        "pending_invalidated": 0,
        "approved_voided": 0,
        "operations_blocked": 0,
        "operations_deferred": 0,
        "terminal_untouched": 0,
        "sessions_revoked": 0,
        "connectors_revoked": 0,
        "enrollments_discarded": 0,
        "outbox_discarded": 0,
        "jobs_requeued": 0,
        "idempotency_purged": 0,
    }
    now = _iso(_now()) or ""

    # ---- 조직 스코프 승인·operation ----
    # 승인 목록은 페이지네이션 없이 전수 조회한다 — limit 상한(1000)을
    # 넘는 조직에서도 누락 없이 무효화해야 하기 때문이다(복원은 드문
    # 절차라 전수 스캔 비용이 허용된다).
    org_rows = store._conn.execute("SELECT id FROM organizations").fetchall()
    org_ids = [str(r["id"]) for r in org_rows]

    for org_id in org_ids:
        approval_rows = store._conn.execute(
            "SELECT id, decision, operation_id, plan_hash FROM approvals"
            " WHERE organization_id=?",
            (org_id,),
        ).fetchall()
        for a in approval_rows:
            approval = {
                "id": str(a["id"]),
                "decision": str(a["decision"] or ""),
                "operation_id": str(a["operation_id"] or ""),
                "plan_hash": str(a["plan_hash"] or ""),
            }
            decision = approval["decision"]
            if decision == "pending":
                updated = store.update_approval_decision(
                    str(approval.get("id") or ""),
                    decision="invalidated",
                    decided_by=f"restore:{actor}",
                    expected_decision="pending",
                )
                if updated is not None:
                    stats["pending_invalidated"] += 1
            elif decision == "approved":
                # 원본 승인 기록은 보존 — 무효화는 감사 이력으로 남긴다.
                try:
                    store.audit(
                        org_id,
                        "system",
                        actor,
                        "approval_restore_voided",
                        {
                            "approval_id": str(approval.get("id") or ""),
                            "operation_id": str(approval.get("operation_id") or ""),
                            "plan_hash": str(approval.get("plan_hash") or ""),
                        },
                        decision="voided",
                        reason="post_restore_authority_invalidated",
                    )
                    stats["approved_voided"] += 1
                except Exception:
                    logger.exception("failed to audit approval_restore_voided")

        op_rows = store._conn.execute(
            "SELECT * FROM change_operations WHERE organization_id=?", (org_id,)
        ).fetchall()
        for row in op_rows:
            op = dict(row)
            status = str(op.get("status") or "")
            if status in {"planned", "scanning", "awaiting_approval"} and "blocked" in (
                OPERATION_TRANSITIONS.get(status, frozenset())
            ):
                try:
                    transition_operation(
                        store,
                        op,
                        "blocked",
                        audit_action="operation_restore_blocked",
                        actor_type="system",
                        actor_id=actor,
                        reason="post_restore_authority_invalidated",
                    )
                    stats["operations_blocked"] += 1
                except Exception:
                    logger.exception("failed to block operation %s", op.get("id"))
            elif status in {"applying", "verifying"}:
                stats["operations_deferred"] += 1
            elif status in {
                "completed",
                "rolled_back",
                "failed",
                "partial",
                "cancelled",
                "blocked",
            }:
                stats["terminal_untouched"] += 1

    # ---- 전역 권한 폐기 (조직 무관) — 복원 DB의 모든 인증 수단 무효화 ----
    # 각 UPDATE는 revoked_at/consumed_at/published_at IS NULL 조건으로
    # 이미 폐기된 행을 다시 세지 않는다. 실패는 전체를 롤백하지 않고
    # 로그로 남긴다 — 부분 폐기라도 epoch 차단은 유지된다.
    global_revocations = (
        (
            "sessions_revoked",
            "UPDATE auth_sessions SET revoked_at=? WHERE revoked_at IS NULL",
            (now,),
        ),
        (
            "connectors_revoked",
            "UPDATE connectors SET revoked_at=?, updated_at=? WHERE revoked_at IS NULL",
            (now, now),
        ),
        (
            "enrollments_discarded",
            "UPDATE connector_enrollments SET consumed_at=? WHERE consumed_at IS NULL",
            (now,),
        ),
        (
            "outbox_discarded",
            "UPDATE outbox SET published_at=? WHERE published_at IS NULL",
            (now,),
        ),
        (
            "jobs_requeued",
            "UPDATE jobs SET state='queued', lease_owner=NULL, lease_until=NULL,"
            " updated_at=? WHERE state='running'",
            (now,),
        ),
    )
    for key, sql, params in global_revocations:
        try:
            with store.tx() as c:
                cur = c.execute(sql, params)
            stats[key] = _count(cur)
        except Exception:
            logger.exception("post-restore revocation failed: %s", key)

    # 멱등성 기록 — epoch가 다른 네임스페이스의 재생 캐시를 폐기한다.
    try:
        with store.tx() as c:
            cur = c.execute("DELETE FROM idempotency_records")
        stats["idempotency_purged"] = _count(cur)
    except Exception:
        logger.exception("post-restore idempotency purge failed")

    try:
        store.audit(
            "",
            "system",
            actor,
            "restore_authority_invalidated",
            {k: v for k, v in stats.items()},
            decision="applied",
        )
    except Exception:
        logger.exception("failed to audit restore_authority_invalidated")
    return stats


def run_post_restore(
    store: Store,
    settings: Settings,
    *,
    backup_dir: str | os.PathLike[str],
    actor: str = "restore",
    bump_epoch: bool = True,
    force_destructive: bool = False,
    restore_blobs: bool = False,
    allow_same_db: bool = False,
) -> dict[str, Any]:
    """복원 후 검증·무효화 오케스트레이션 — scripts/restore.sh와 CLI가 호출.

    반환 리포트의 read_only=True면 backup set·DB 참조·복원 바이트
    중 하나라도 불일치 — 쓰기 재개 전에 원인 조사·재복원이 필요하다
    (15 §6-5). read_only 상태에서는 삭제표식·epoch·권한 무효화 같은
    파괴 단계를 기본적으로 수행하지 않는다 — 검증 실패 위에서 epoch를
    올리거나 권한을 태우면 진단·재시도 경로가 사라진다. 예외적으로
    운영자가 위험을 알고 진행할 때만 force_destructive=True를 명시한다
    (CLI --force-destructive).

    오복원 가드: 복원 대상 DB 지문이 manifest의 원본 DB 지문과 같으면
    (백업을 뜬 그 DB에 그대로 복원 — 라이브 세션·커넥터가 즉사한다)
    파괴적 무효화를 실행하지 않고 RestoreError로 거부한다. 운영자가
    의도한 경우에만 allow_same_db=True(CLI --allow-same-db)를 명시한다.
    지문은 DSN 표기의 정규화 비교다 — 서버 신원의 증거가 아니다(같은 DSN
    표기의 격리 사본과 원본은 지문으로 구별 불가). 라이브 또는 출처 DSN을
    지문으로 정규화할 수 없으면 대조가 불가능 — 같은 방식으로 거부한다
    (fail-closed).

    blob_check: 복원 "대상" artifact_root의 파일 존재+sha256 대조 —
    backup 세트와 DB 참조가 맞아도 바이트 복원이 빠지면 read_only다."""
    report: dict[str, Any] = {
        "backup_dir": str(backup_dir),
        "started_at": _iso(_now()) or "",
    }
    set_check = verify_backup_set(backup_dir)
    report["backup_set"] = set_check
    _, manifest = load_manifest(backup_dir)
    report["backup_id"] = manifest.get("backup_id")

    # 오복원 가드 — manifest 원본 DB 지문 ↔ 실행 중 store의 DB 지문.
    # 지문은 DSN 정규화 비교일 뿐 서버 신원의 증거가 아니다(오탐·미탐 가능)
    # — 다른 지문이면 통과하되 경고로 남긴다(사후 감사). 정규화 불가(DSN
    # 파싱 실패·dbname 없음)는 대조 불가이므로 fail-closed로 거부한다.
    db_section = manifest.get("db")
    if not isinstance(db_section, dict):
        db_section = {}
    source_id = str(db_section.get("source_id") or "")
    source_id_kind = str(db_section.get("source_id_kind") or "")
    source_id_omitted = db_section.get("source_id_omitted") == "unparseable_dsn"

    live_identity = ""
    live_identity_error = ""
    try:
        live_identity = db_identity(_resolve_dsn(settings))
    except DbIdentityError as exc:
        live_identity_error = str(exc)

    same_source_db: bool | None = None
    if source_id and not live_identity_error:
        same_source_db = live_identity == source_id
        if same_source_db is False:
            logger.warning(
                "restore target fingerprint differs from backup source "
                "(source=%s%s live=%s) — proceeding without same-db confirmation",
                source_id,
                f" kind={source_id_kind}" if source_id_kind else "",
                live_identity,
            )
    report["target_db"] = {
        "backup_source_id": source_id,
        "backup_source_kind": source_id_kind,
        "same_as_backup_source": same_source_db,
    }

    # artifact 바이트 복원 — 운영 절차(15 §6-4)에서 manifest의
    # backup_path→storage_key 재배치를 수행한 뒤 검증한다. 플래그를
    # 켜면 이 단계가 그 재배치를 직접 수행한다(멱등).
    if restore_blobs:
        report["artifact_restore"] = restore_artifacts_from_backup(
            settings, backup_dir, manifest
        )

    refs = verify_db_refs(store, manifest)
    report["db_refs"] = refs
    blobs = verify_restored_blobs(store, settings)
    report["restored_blobs"] = blobs
    report["read_only"] = not (set_check["ok"] and refs["ok"] and blobs["ok"])

    destructive_allowed = (not report["read_only"]) or force_destructive
    report["destructive_allowed"] = destructive_allowed
    if not destructive_allowed:
        # 검증 실패 — 읽기 전용 진단 리포트만 반환한다. 삭제표식·epoch·
        # 권한 무효화는 수행하지 않는다(부분 적용이 상태를 더 나쁘게 한다).
        report["deletion_markers"] = {"skipped": "read_only"}
        report["authority"] = {"skipped": "read_only"}
        report["new_epoch"] = recovery_epoch.current_epoch(settings)
        report["finished_at"] = _iso(_now()) or ""
        return report

    # 오복원 가드 — 지문이 같은데 확인 플래그가 없으면 파괴 단계 전에
    # 중단한다(삭제표식·epoch·세션/커넥터 무효화 모두 실행하지 않는다).
    # 지문 부재(옛 manifest·필드 삭제)·양쪽 지문 정규화 불가도 대조 불가이므로
    # 확인 없이는 거부한다 — 아니면 필드 하나 지워서 가드를 우회할 수 있다.
    if not allow_same_db and same_source_db is not False:
        if same_source_db:
            message = (
                "restore target database fingerprint matches the backup source — "
                "this is either the source database or an isolated copy with an "
                "identical DSN/path (indistinguishable by fingerprint); refusing "
                "destructive post-restore invalidation "
                "(sessions/connectors/enrollments/outbox/jobs/idempotency) — "
                "re-run with --allow-same-db only when wiping this database's "
                "live authority is intended"
            )
        elif live_identity_error:
            message = (
                "live database DSN cannot be normalized into a fingerprint "
                f"({live_identity_error}); cannot prove the restore target is "
                "not the backup source — re-run with --allow-same-db only after "
                "confirming the target database is isolated and never live"
            )
        elif source_id_omitted:
            message = (
                "backup source DSN was not normalizable into a fingerprint at "
                "backup time (db.source_id omitted) — cannot prove the restore "
                "target is not the backup source; re-run with --allow-same-db "
                "only after confirming the target database is isolated and "
                "never live"
            )
        else:
            message = (
                "manifest has no db.source_id (backup set predates the guard or "
                "was edited) — cannot prove the restore target is not the backup "
                "source; re-run with --allow-same-db only after confirming the "
                "target database is isolated and never live"
            )
        raise RestoreError("same_db_confirmation_required", message)

    report["deletion_markers"] = apply_deletion_markers_from_backup(store, backup_dir, manifest)

    if bump_epoch:
        new_epoch = recovery_epoch.bump_epoch(
            settings, actor=actor, reason="post_restore_epoch_rotation", store=store
        )
        report["new_epoch"] = new_epoch
        # services 계층이 읽는 settings.recovery_epoch도 즉시 반영 —
        # 같은 프로세스에서 후속 요청이 옛 epoch를 쓰지 않게 한다.
        try:
            settings.recovery_epoch = new_epoch
        except Exception as e:
            # settings가 frozen/dataclass frozen 등으로 쓰기 불가 — epoch는
            # 제어 파일에 이미 기록됐으므로 서비스 재시작 시 반영된다.
            logger.debug("settings.recovery_epoch not writable: %s", type(e).__name__)
    else:
        report["new_epoch"] = recovery_epoch.current_epoch(settings)

    report["authority"] = invalidate_restored_authority(store, actor=actor)
    report["finished_at"] = _iso(_now()) or ""
    return report


def _resolve_dsn(settings: Settings) -> str:
    from ..config import database_dsn

    return database_dsn(settings)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="post-restore verification & invalidation")
    parser.add_argument("backup_dir", help="backup set directory containing manifest-*.json")
    parser.add_argument("--actor", default="restore", help="audit actor id")
    parser.add_argument("--no-epoch-bump", action="store_true", help="skip epoch rotation")
    parser.add_argument(
        "--force-destructive",
        action="store_true",
        help=(
            "read_only(검증 불일치) 상태에서도 삭제표식·epoch·권한 "
            "무효화를 수행한다 — 불일치 원인을 알고 진행할 때만 사용"
        ),
    )
    parser.add_argument(
        "--restore-artifacts",
        action="store_true",
        help=(
            "manifest의 artifact 백업 파일을 artifact_root의 storage_key "
            "경로로 먼저 복원한 뒤 검증·무효화를 진행한다(15 §6-4 재배치)"
        ),
    )
    parser.add_argument(
        "--allow-same-db",
        action="store_true",
        help=(
            "복원 대상 DB 지문이 백업 출처와 같아도 파괴적 무효화를 진행한다 "
            "— 지문은 DSN 표기 비교라 원본일 수도, 동일 DSN/경로의 격리 "
            "사본일 수도 있다(지문으로 구별 불가). 백업을 뜬 라이브 DB를 "
            "의도적으로 무효화할 때만 사용(기본은 same_db_confirmation_"
            "required로 거부)"
        ),
    )
    args = parser.parse_args()

    apply_contract_env()
    settings = Settings()
    dsn = _resolve_dsn(settings)
    store = Store(
        dsn, runtime_message_retention_days=int(settings.conversation_retention_days)
    )
    try:
        report = run_post_restore(
            store,
            settings,
            backup_dir=args.backup_dir,
            actor=args.actor,
            bump_epoch=not args.no_epoch_bump,
            force_destructive=args.force_destructive,
            restore_blobs=args.restore_artifacts,
            allow_same_db=args.allow_same_db,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        # read_only 또는 백업 집합 불일치 시에도 리포트는 출력하되
        # 종료 코드는 검증 실패를 표시한다(호출부가 쓰기 재개를 막도록).
        return 0 if report.get("read_only") is False else 2
    except RestoreError as e:
        # 거부·검증 실패는 리포트 대신 사유 JSON + 비정상 종료 —
        # restore.sh가 쓰기를 재개하지 않게 한다.
        print(
            json.dumps(
                {"ok": False, "error": e.reason, "message": str(e)},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
