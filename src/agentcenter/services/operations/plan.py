"""operations 계획 생성 — action/target 검증·plan_hash·target materialization.

계약 (06_API §4.1, 07_DB §6):
- create_operation(store, *, organization_id, action, asset_version_id,
  expected_snapshot_id, targets, created_by):
  action ∈ {install,remove,enable,disable,disconnect} 외 422.
  expected_snapshot_id 필수 — 조직 스코프의 inventory_snapshots 행이어야
  한다. targets의 machine/client/project/scope를 서버에서 검증한 뒤
  operation_targets를 materialize한다. 각 target의
  expected_configuration_hash는 expected_snapshot의
  configuration_hash를 그대로 결합한다(T051 — 스냅샷이 기대 구성을
  고정하고 계획은 그 해시에 묶인다).
- plan_hash = action·asset_version(content_hash)·expected_snapshot
  (id+configuration_hash)·targets(machine/client/project/scope+
  expected_configuration_hash)·organization·created_by의 정규화 JSON
  SHA-256 — 계획 변경은 새 operation(승인 invalidated 원칙, 07 §6).
  재시도는 parent_operation_id를 가진 새 ID — 기존 행을 덮지 않는다.
- disconnect는 연결 설정 해제로만 계획된다 — 원격 서버 삭제·프로세스
  종료·토큰 폐기를 자동 의미하지 않는다(FR-015). 본 스펙에는 커넥터
  명령 경로가 없으므로 action enum 수용 이상의 의미를 부여하지 않는다.
"""

from __future__ import annotations

from typing import Any

from ...store.db import Store
from .common import OperationError, _canonical, _require_str, _sha256_hex

# 06_API §4.1 — POST /operations action enum. merge_apply는 spec 004
# (merge-proposals) 범위 — merge_proposal_id 필수이며 services.merge_apply가
# proposal 상태·diff kind·차단 limitation을 검증한다.
ACTIONS = frozenset({"install", "remove", "enable", "disable", "disconnect", "merge_apply"})

# 06_API §4.1 — "scope는 어댑터가 검증한 user, project, local, workspace
# 중 허용된 값". 빈 문자열은 미지정(어댑터가 후속 검증)으로 허용한다.
TARGET_SCOPES = frozenset({"user", "project", "local", "workspace"})

_MAX_TARGETS = 200


def compute_plan_hash(
    *,
    organization_id: str,
    action: str,
    asset_version_id: str,
    content_hash: str,
    expected_snapshot_id: str,
    configuration_hash: str,
    created_by: str,
    targets: list[dict[str, Any]],
    merge: dict[str, Any] | None = None,
) -> str:
    """plan_hash — 대상·권한·해시·scope 결합의 결정적 해시.

    승인 원장(M3)이 plan_hash로 계획을 결합하므로 동일 입력은 항상 같은
    해시여야 하고, 대상·구성 해시·행위자 중 하나라도 바뀌면 달라져야
    한다(07 §6 "승인은 계획 해시뿐 아니라 대상·권한·적용 범위·asset
    hash·예상 구성을 포함"). merge_apply는 merge 인자(services.merge_apply.
    merge_plan_binding 결과 — proposal_id·revision·candidate hash)를 함께
    결합해 PATCH로 revision이 오른 계획이 옛 승인에 재사용되지 않게 한다
    (spec 004 UT-031)."""
    canonical_targets = sorted(
        (
            {
                "machine_id": str(t.get("machine_id") or ""),
                "client_id": str(t.get("client_id") or ""),
                "project_id": str(t.get("project_id") or ""),
                "scope": str(t.get("scope") or ""),
                "expected_snapshot_id": str(t.get("expected_snapshot_id") or ""),
                "expected_configuration_hash": str(t.get("expected_configuration_hash") or ""),
            }
            for t in targets
        ),
        key=_canonical,
    )
    payload: dict[str, Any] = {
        "action": action,
        "asset_version_id": asset_version_id,
        "configuration_hash": configuration_hash,
        "content_hash": content_hash,
        "created_by": created_by,
        "expected_snapshot_id": expected_snapshot_id,
        "organization_id": organization_id,
        "targets": canonical_targets,
    }
    if merge:
        payload["merge_proposal"] = dict(merge)
    return _sha256_hex(_canonical(payload))


def _resolve_asset_version(
    store: Store, organization_id: str, asset_version_id: str
) -> dict[str, Any]:
    """asset_version 존재 + 소속 조직 판정 — 교차 조직은 not_found로
    존재를 숨긴다(scans.py와 동일 규칙: asset_versions는 조직 컬럼이
    없어 소속 asset.organization_id로 판정)."""
    version = store.get_asset_version(asset_version_id)
    if version is None:
        raise OperationError("not_found", "asset version not found")
    asset = store.get_asset(str(version.get("asset_id") or ""))
    asset_org = str((asset or {}).get("organization_id") or "")
    if asset is None or asset_org not in ("", organization_id):
        # 공개 카탈로그 자산(org='')은 어느 조직의 계획 대상도 될 수 있다 —
        # GET /assets 노출·inventory 스냅샷 매핑과 같은 규칙. 그 외 조직
        # 자산은 존재를 숨기기 위해 not_found(교차 조직 404).
        raise OperationError("not_found", "asset version not found")
    return version


def _resolve_snapshot(store: Store, organization_id: str, snapshot_id: str) -> dict[str, Any]:
    snap = store.get_inventory_snapshot(snapshot_id)
    if snap is None or str(snap.get("organization_id") or "") != organization_id:
        raise OperationError("not_found", "inventory snapshot not found")
    return snap


def _resolve_target(
    store: Store,
    organization_id: str,
    raw: Any,
    *,
    expected_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """targets[] 1건 검증·materialize — operation_targets 행 필드 반환."""
    if not isinstance(raw, dict):
        raise OperationError("validation_failed", "each target must be an object")
    machine_id = _require_str(raw.get("machine_id"), "targets[].machine_id")
    machine = store.get_machine(machine_id)
    if machine is None or str(machine.get("organization_id") or "") != organization_id:
        raise OperationError("not_found", "target machine not found")

    client_id = ""
    raw_client = raw.get("client_id")
    if raw_client is not None and str(raw_client).strip():
        client_id = str(raw_client).strip()
        client = store.get_client_installation(client_id)
        if client is None or str(client.get("organization_id") or "") != organization_id:
            raise OperationError("not_found", "target client not found")
        # 클라이언트 설치는 특정 머신에 귀속 — 다른 머신의 대상을 가리키는
        # 조합은 계획 오류다.
        if str(client.get("machine_id") or "") != machine_id:
            raise OperationError("validation_failed", "client_id does not belong to machine_id")

    project_id = ""
    raw_project = raw.get("project_id")
    if raw_project is not None and str(raw_project).strip():
        project_id = str(raw_project).strip()
        project = store.get_project(project_id)
        if (
            project is None
            or str(project.get("organization_id") or "") != organization_id
            or str(project.get("status") or "") != "active"
        ):
            raise OperationError("not_found", "target project not found")

    scope = ""
    raw_scope = raw.get("scope")
    if raw_scope is not None and str(raw_scope).strip():
        scope = str(raw_scope).strip()
        if scope not in TARGET_SCOPES:
            raise OperationError(
                "validation_failed",
                f"scope must be one of {sorted(TARGET_SCOPES)}",
            )
    # project scope는 대상 프로젝트가 있어야 의미가 있다(06 §4.1 —
    # scope는 capability 계약으로 검증되는 어댑터 검증 값).
    if scope == "project" and not project_id:
        raise OperationError("validation_failed", "project scope requires project_id")

    return {
        "machine_id": machine_id,
        "client_id": client_id,
        "project_id": project_id,
        "scope": scope,
        "expected_snapshot_id": str(expected_snapshot.get("id") or ""),
        "expected_configuration_hash": str(expected_snapshot.get("configuration_hash") or ""),
        "status": "pending",
    }


def create_operation(
    store: Store,
    *,
    organization_id: str,
    action: str,
    asset_version_id: str,
    expected_snapshot_id: str,
    targets: Any,
    created_by: str,
    merge_proposal_id: str = "",
    parent_operation_id: str = "",
) -> dict[str, Any]:
    """POST /operations 본체 — 검증→plan_hash→planned operation+targets.

    반환: {"operation": change_operations 행, "targets": operation_targets
    행 목록}. 실패는 OperationError."""
    action = str(action or "").strip()
    if action not in ACTIONS:
        raise OperationError(
            "validation_failed",
            f"action must be one of {sorted(ACTIONS)}",
        )
    version = _resolve_asset_version(
        store, organization_id, _require_str(asset_version_id, "asset_version_id")
    )
    snapshot = _resolve_snapshot(
        store,
        organization_id,
        _require_str(expected_snapshot_id, "expected_snapshot_id"),
    )
    if not isinstance(targets, list) or not targets:
        raise OperationError("validation_failed", "targets must be a non-empty list")
    if len(targets) > _MAX_TARGETS:
        raise OperationError("validation_failed", f"targets exceeds {_MAX_TARGETS}")

    materialized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in targets:
        entry = _resolve_target(store, organization_id, raw, expected_snapshot=snapshot)
        # 동일 대상 중복은 한 행으로 접는다 — 부분 적용·명령 발행이 같은
        # 대상을 두 번 치지 않도록 계획 단계에서 정규화한다.
        key = _canonical(
            {
                "machine_id": entry["machine_id"],
                "client_id": entry["client_id"],
                "project_id": entry["project_id"],
                "scope": entry["scope"],
            }
        )
        if key in seen:
            continue
        seen.add(key)
        materialized.append(entry)

    # merge_apply — proposal 검증(ready·candidate 일치·diff kind·차단
    # limitation·원본 드리프트·공유 의존성) 후 plan_hash에 proposal
    # revision·후보 해시를 결합한다(spec 004 US3). 다른 action에
    # merge_proposal_id가 붙으면 거부 — 결합 필드가 해시에 반영되지 않는
    # 채 원장만 연결되는 것을 막는다.
    merge_binding: dict[str, Any] | None = None
    if action == "merge_apply":
        from .. import merge_apply as merge_apply_svc  # 지연 import — 순환 방지

        if not str(merge_proposal_id or "").strip():
            raise OperationError("validation_failed", "merge_apply requires merge_proposal_id")
        covered = {str(t.get("machine_id") or "") for t in materialized}
        proposal = merge_apply_svc.validate_merge_apply(
            store,
            organization_id=organization_id,
            merge_proposal_id=str(merge_proposal_id),
            asset_version_id=str(version.get("id") or ""),
            expected_snapshot_id=str(snapshot.get("id") or ""),
            covered_machine_ids=covered,
        )
        merge_binding = merge_apply_svc.merge_plan_binding(store, proposal)
    elif str(merge_proposal_id or "").strip():
        raise OperationError(
            "validation_failed",
            "merge_proposal_id is only valid with action=merge_apply",
        )

    plan_hash = compute_plan_hash(
        organization_id=organization_id,
        action=action,
        asset_version_id=str(version.get("id") or ""),
        content_hash=str(version.get("content_hash") or ""),
        expected_snapshot_id=str(snapshot.get("id") or ""),
        configuration_hash=str(snapshot.get("configuration_hash") or ""),
        created_by=created_by,
        targets=materialized,
        merge=merge_binding,
    )
    # operation 행과 targets는 하나의 tx — targets 삽입이 중간에 실패하면
    # target 없는 planned operation이 남아 scan·승인까지 도달할 수 있다.
    with store.tx():
        operation = store.create_change_operation(
            organization_id=organization_id,
            action=action,
            asset_version_id=str(version.get("id") or ""),
            merge_proposal_id=str(merge_proposal_id or "")[:200],
            parent_operation_id=str(parent_operation_id or "")[:64],
            plan_hash=plan_hash,
            created_by=created_by,
        )
        target_rows = store.create_operation_targets(str(operation["id"]), materialized)
    return {"operation": operation, "targets": target_rows}
