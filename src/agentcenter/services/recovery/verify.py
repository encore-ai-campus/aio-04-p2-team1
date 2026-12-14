"""복구(rollback) execute 사전 검증 — 계획 artifact 로드·무결성, 제한
복구 범위, 계획↔현재 대상 대조, capability 재검증.

모두 쓰기 전 read-only 검사다 — 실패는 RecoveryError로 execute를
차단하고 외부 쓰기 0회를 보장한다. 외부에서 보이는 이름은 패키지
__init__이 그대로 재수출한다."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ...adapters.capability import capability_allows_write
from ...artifacts.base import ArtifactNotFound
from ...artifacts.local import LocalArtifactStore
from ...store.db import Store
from ...store.util import _iso, _now
from .. import approvals as approval_svc
from .common import RecoveryError, _is_restore_target_row


def _load_rollback_plan(
    store: Store,
    settings: Any,
    approval: dict[str, Any],
    plan_hash: str,
) -> dict[str, Any]:
    """승인 scope_snapshot의 artifact_id로 복원 계획을 로드·검증한다.

    검증: artifact_refs 존재·미삭제·보존 기한 내·조직 일치 → blob 본문
    sha256 대조 → 문서 내 rollback_plan_hash가 승인 plan_hash와 일치.
    어느 하나라도 실패하면 restore_impossible — execute를 차단한다."""
    scope = approval_svc._parse_json_obj(approval.get("scope_snapshot"))
    artifact_id = str(scope.get("artifact_id") or "")
    if not artifact_id:
        raise RecoveryError("restore_impossible", "rollback approval has no plan artifact binding")
    ref = store.get_artifact_ref(artifact_id)
    organization_id = str(approval.get("organization_id") or "")
    now_iso = _iso(_now()) or ""
    if (
        ref is None
        or str(ref.get("organization_id") or "") != organization_id
        or ref.get("deleted_at")
        or (str(ref.get("retention_until") or "") and str(ref.get("retention_until")) <= now_iso)
    ):
        raise RecoveryError(
            "restore_impossible",
            "rollback plan artifact is missing, deleted or expired",
            details={"artifact_id": artifact_id},
        )
    try:
        astore = LocalArtifactStore(getattr(settings, "artifact_root", None) or "data/artifacts")
        data = astore.read(organization_id, str(ref.get("storage_key") or ""))
    except (ArtifactNotFound, OSError, ValueError) as e:
        raise RecoveryError("restore_impossible", f"rollback plan artifact unreadable: {e}") from e
    if hashlib.sha256(data).hexdigest() != str(ref.get("sha256") or ""):
        raise RecoveryError("restore_impossible", "rollback plan artifact hash mismatch")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise RecoveryError("restore_impossible", "rollback plan artifact is not valid JSON") from e
    if not isinstance(doc, dict):
        raise RecoveryError("restore_impossible", "rollback plan artifact malformed")
    doc_hash = str(doc.get("rollback_plan_hash") or "")
    if doc_hash != plan_hash or plan_hash != str(approval.get("plan_hash") or ""):
        raise RecoveryError(
            "plan_hash_mismatch",
            "rollback plan artifact does not match the approved plan_hash",
        )
    return doc


def _verify_limited_recovery_scope(
    approval: dict[str, Any], plan: dict[str, Any], now_iso: str
) -> None:
    """사전 승인된 제한 복구 범위 검증 (FR-012, UT-023).

    scope_snapshot.limited_recovery가 있으면 그 범위 안에서만 execute를
    허용한다 — 명시된 plan_hash·허용 대상·유효기간이 현재 계획과
    일치해야 한다. 없으면 일반 승인(prepare가 만든 전체 범위 계획)으로
    간주해 추가 제한을 두지 않는다."""
    scope = approval_svc._parse_json_obj(approval.get("scope_snapshot"))
    limited = scope.get("limited_recovery")
    if not isinstance(limited, dict) or not limited:
        return
    bound_hash = str(limited.get("plan_hash") or "")
    approval_hash = str(approval.get("plan_hash") or "")
    if bound_hash and bound_hash != approval_hash:
        raise RecoveryError(
            "approval_invalid",
            "limited recovery scope plan_hash does not match approval",
        )
    valid_until = str(limited.get("valid_until") or "")
    if valid_until and valid_until <= now_iso:
        raise RecoveryError("approval_expired", "limited recovery scope has expired")
    allowed = limited.get("target_ids")
    if isinstance(allowed, list) and allowed:
        plan_targets = {str(t.get("target_id") or "") for t in plan.get("targets") or []}
        allowed_set = {str(a) for a in allowed}
        if not plan_targets <= allowed_set:
            raise RecoveryError(
                "approval_invalid",
                "rollback plan targets exceed the approved limited scope",
                details={"outside_scope": sorted(plan_targets - allowed_set)},
            )


def _plan_targets_current(
    store: Store,
    organization_id: str,
    operation_id: str,
    plan: dict[str, Any],
) -> list[dict[str, Any]]:
    """계획 대상 ↔ 현재 operation_targets 대조 — 계획 후 대상 집합이나
    기대 구성이 바뀌었으면 재prepare를 요구한다(06 §4.1 '변경 대상이나
    복원할 백업이 달라지면 다시 준비·승인'). 복원 target 행은 계획의
    대상이 아니므로 비교에서 제외한다."""
    current = {
        str(t.get("id") or ""): t
        for t in store.list_operation_targets(organization_id, operation_id=operation_id, limit=500)
        if not _is_restore_target_row(t)
    }
    matched: list[dict[str, Any]] = []
    for entry in plan.get("targets") or []:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("target_id") or "")
        row = current.get(tid)
        if row is None:
            raise RecoveryError(
                "plan_hash_mismatch",
                "rollback plan target no longer exists — re-prepare required",
            )
        if str(row.get("expected_configuration_hash") or "") != str(
            entry.get("restore_configuration_hash") or ""
        ):
            raise RecoveryError(
                "plan_hash_mismatch",
                "target expected configuration changed since rollback prepare",
            )
        matched.append(row)
    if {str(t.get("id") or "") for t in matched} != set(current):
        raise RecoveryError(
            "plan_hash_mismatch",
            "operation targets changed since rollback prepare — re-prepare required",
        )
    return matched


def _recheck_rollback_capability(
    store: Store,
    organization_id: str,
    operation: dict[str, Any],
    plan: dict[str, Any],
) -> None:
    """복원 대상별 capability 재검증 — apply의 _recheck_capability와 같은
    규칙(verified_auto+evidence만 허용, FR-005). 승인~execute 사이에
    capability가 회수·만료됐으면 쓰기 전 read-only 단계에서 차단한다
    (spec 003 fix-diff R4 — writegrants의 action-level 재검증보다 강한
    client/version/os/asset_type 조합 판정).

    조합: client=client_installation.provider_family 또는 client_name,
    version=client_version, os=machine.os, asset_type=원 operation의
    asset asset_type, action=원 operation.action — 복원 쓰기도 원래
    변경 작업과 같은 capability 자연키를 요구한다(복원 전용 action
    레코드는 없다)."""
    action = str(operation.get("action") or "")
    version = store.get_asset_version(str(operation.get("asset_version_id") or ""))
    asset = store.get_asset(str((version or {}).get("asset_id") or ""))
    asset_type = str((asset or {}).get("asset_type") or "")
    for entry in plan.get("targets") or []:
        if not isinstance(entry, dict):
            continue
        machine_id = str(entry.get("machine_id") or "")
        machine = store.get_machine(machine_id) if machine_id else None
        client_id = str(entry.get("client_id") or "")
        client = store.get_client_installation(client_id) if client_id else None
        client_family = ""
        client_version = ""
        if client is not None:
            client_family = str(client.get("provider_family") or client.get("client_name") or "")
            client_version = str(client.get("client_version") or "")
        allowed, why = capability_allows_write(
            store,
            organization_id,
            client=client_family,
            version=client_version,
            os_name=str((machine or {}).get("os") or ""),
            asset_type=asset_type,
            action=action,
        )
        if not allowed:
            raise RecoveryError(
                "unsupported_capability",
                f"capability check failed for rollback target {entry.get('target_id')}: {why}",
                details={
                    "target_id": str(entry.get("target_id") or ""),
                    "reason": why,
                },
            )
