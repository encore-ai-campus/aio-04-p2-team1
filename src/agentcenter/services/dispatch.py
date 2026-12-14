# mypy: disable-error-code="attr-defined"
"""apply 디스패치 — 승인 재검증 + 원자 명령 발행 (spec 003 US1, FR-005).

apply_operation 흐름:
1. operation 상태·승인 재검증(읽기 전용):
   - status == 'awaiting_approval' 필수 — 다른 상태는 invalid_state.
   - 승인 선택: approval_id 지정 또는 최신 approved·purpose=apply·
     plan_hash 일치 승인. decision/만료/plan_hash/expected_version을 검증.
   - drift 재검증: snapshot configuration_hash·asset content_hash로
     plan_hash를 재계산해 operation.plan_hash와 비교한다. 승인 후 계획
     입력이 바뀌었으면 configuration_drift/plan_hash_mismatch로 409하고
     관련 승인을 invalidated로 내린다(IT-010 — 외부 쓰기 0회).
   - scope 재검증: 대상 machine/project/client가 계획 시점과 같은 조직·
     귀속·활성 상태인지 확인(승인 후 재할당 차단).
   - capability 재검증: 대상별 (client, version, os, asset_type, action)
     조합이 adapters.capability.capability_allows_write를 통과해야 한다 —
     verified_auto+evidence_ref만 허용, 나머지는 unsupported_capability.
   - connector 재검증: 대상 machine의 활성 커넥터 존재·미철회·
     recovery_epoch 일치.
2. 원자 커밋 — 하나의 store.tx() 안에서:
   - change_operations 상태 CAS(awaiting_approval→applying,
     expected_version=요청값)
   - 대상별 commands 행 생성(status='queued', payload_hash=plan_hash,
     recovery_epoch=settings.recovery_epoch). (connector_id,
     operation_target_id) UNIQUE 충돌은 기존 행을 재사용한다 — apply
     응답 유실 후 재시도·크래시 재기동에서 중복 명령이 생기지 않는다.
   - outbox 이벤트 enqueue(명령 발행 사실을 dispatcher/outbox 경로에 기록)
   - 감사 행 기록(actor 분리는 라우트 감사와 별개로 여기서도 남긴다)

실패 의미:
- 승인 만료(approved인데 expires_at 경과) → approval_expired + operation
  blocked(자동 재승인 없음, spec AC-4).
- 승인 거부·무효·미결정 → approval_invalid/approval_decided 계열 409.
- drift → 승인 invalidated + 409, operation은 awaiting_approval 유지
  (재계획 안내 — 새 planned operation이 필요).
- capability 미달 → unsupported_capability + operation blocked.
- connector 없음/철회/epoch 불일치 → connector_revoked /
  recovery_epoch_mismatch 409.
"""

from __future__ import annotations

import json
import logging
from typing import Any, NoReturn

from ..adapters.capability import capability_allows_write
from ..config import Settings
from ..ops import recovery_epoch as epoch_ctl
from ..store.db import Store
from . import approvals as approval_svc
from .operations import (
    OperationError,
    compute_plan_hash,
    get_operation_or_error,
    is_lock_contention_error,
    shared_dependency_survivors,
    try_transition_operation,
)

logger = logging.getLogger("agentcenter.services.dispatch")


class DispatchError(Exception):
    """apply 디스패치 실패 — reason이 HTTP 매핑·오류 코드의 기준.

    reason: validation_failed | not_found | invalid_state |
    version_conflict | approval_missing | approval_invalid |
    approval_expired | approval_decided | plan_hash_mismatch |
    configuration_drift | scope_changed | unsupported_capability |
    connector_revoked | recovery_epoch_mismatch | shared_dependency"""

    def __init__(self, reason: str, message: str = "", *, details: dict[str, Any] | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(message or reason)


def _active_connector_for_machine(
    store: Store, organization_id: str, machine_id: str
) -> dict[str, Any] | None:
    """머신의 활성 커넥터 1건 — revoked_at IS NULL 중 최신.

    store.list_connectors_for_machine은 created_at DESC 정렬로 반환하므로
    첫 비철회 행이 최신 활성 커넥터다. 연결 철회는 revoked_at으로 판정 —
    credential 조회 경로와 동일 기준."""
    for row in store.list_connectors_for_machine(organization_id, machine_id):
        if not row.get("revoked_at"):
            return row
    return None


def _target_scope_rows(
    store: Store,
    organization_id: str,
    target: dict[str, Any],
    cache: dict[tuple[str, str], Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """대상 scope 재검증 — (machine, client_installation, project) 조회.

    반환값의 None은 '행 없음'이 아니라 호출부가 org·귀속·활성을 판정한다.
    machine/client/project가 계획 시점과 다른 조직·귀속으로 바뀌었으면
    scope_changed로 차단한다(승인 후 재할당 edge case).

    cache를 넘기면 (kind, id) 키로 조회 결과를 apply_operation 전체에서
    공유한다 — 대상이 같은 machine/client/project를 공유할 때 target당
    반복되던 N+1 조회를 제거한다."""

    def _cached(kind: str, key: str, fn: Any) -> Any:
        if cache is None or not key:
            return fn(key) if key else None
        ck = (kind, key)
        if ck not in cache:
            cache[ck] = fn(key)
        return cache[ck]

    machine = _cached(
        "machine", str(target.get("machine_id") or ""), store.get_machine
    )
    client = _cached(
        "client", str(target.get("client_id") or ""), store.get_client_installation
    )
    project = _cached("project", str(target.get("project_id") or ""), store.get_project)
    return machine, client, project


def _recheck_scope_full(
    store: Store,
    settings: Settings,
    organization_id: str,
    target: dict[str, Any],
    cache: dict[tuple[str, str], Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    machine, client, project = _target_scope_rows(store, organization_id, target, cache)
    machine_id = str(target.get("machine_id") or "")
    if machine is None or str(machine.get("organization_id") or "") != organization_id:
        raise DispatchError("scope_changed", "target machine no longer in scope")
    client_id = str(target.get("client_id") or "")
    if client_id:
        if client is None or str(client.get("organization_id") or "") != organization_id:
            raise DispatchError("scope_changed", "target client no longer in scope")
        if str(client.get("machine_id") or "") != machine_id:
            raise DispatchError("scope_changed", "target client moved to another machine")
    project_id = str(target.get("project_id") or "")
    if project_id:
        if (
            project is None
            or str(project.get("organization_id") or "") != organization_id
            or str(project.get("status") or "") != "active"
        ):
            raise DispatchError("scope_changed", "target project no longer active")
    if cache is not None:
        ck = ("connector", machine_id)
        if ck not in cache:
            cache[ck] = _active_connector_for_machine(store, organization_id, machine_id)
        connector = cache[ck]
    else:
        connector = _active_connector_for_machine(store, organization_id, machine_id)
    if connector is None:
        raise DispatchError(
            "connector_revoked",
            "no active connector for target machine",
            details={"machine_id": machine_id},
        )
    # FR-013 — connector에 기록된 복구 세대가 현재 운영 epoch와 다르면
    # 과거 세대의 연결로 간주해 차단한다(빈 값은 미기록 — 호환을 위해 허용).
    conn_epoch = str(connector.get("recovery_epoch") or "").strip()
    # 체크 시점에 제어 저장소를 다시 읽는다 — settings.recovery_epoch은
    # 프로세스 시작 스냅샷이라 복원 후 bump를 놓친다(15 §7).
    current_epoch = str(epoch_ctl.current_epoch(settings))
    if conn_epoch and conn_epoch != current_epoch:
        raise DispatchError(
            "recovery_epoch_mismatch",
            "connector recovery_epoch does not match current epoch",
            details={"machine_id": machine_id, "connector_id": connector.get("id")},
        )
    return machine, client, project, connector


def _recheck_snapshot_and_plan(
    store: Store,
    operation: dict[str, Any],
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    """snapshot·plan drift 재검증 — 변경 감지 시 승인 무효화 후 raise.

    - 각 target의 expected_snapshot_id 행이 존재하고 configuration_hash가
      target.expected_configuration_hash와 같아야 한다.
    - 현재 version.content_hash·snapshot.configuration_hash·targets·
      created_by로 plan_hash를 재계산해 operation.plan_hash와 비교한다 —
      승인 후 artifact/콘텐츠 해시가 바뀌면 달라진다(IT-010).
    반환: plan 재계산에 쓴 snapshot 행."""
    organization_id = str(operation.get("organization_id") or "")
    snapshot: dict[str, Any] | None = None
    for t in targets:
        snap_id = str(t.get("expected_snapshot_id") or "")
        snap = store.get_inventory_snapshot(snap_id) if snap_id else None
        if snap is None or str(snap.get("organization_id") or "") != organization_id:
            _invalidate_and_raise(
                store,
                operation,
                "configuration_drift",
                "expected snapshot missing or out of scope",
            )
        if snapshot is None:
            snapshot = snap
        if str(snap.get("configuration_hash") or "") != str(
            t.get("expected_configuration_hash") or ""
        ):
            _invalidate_and_raise(
                store,
                operation,
                "configuration_drift",
                "snapshot configuration_hash changed since plan",
            )
    version = store.get_asset_version(str(operation.get("asset_version_id") or ""))
    if version is None:
        _invalidate_and_raise(
            store, operation, "configuration_drift", "asset version missing"
        )
    # merge_apply — proposal이 여전히 ready이고 후보가 operation의
    # asset_version과 같아야 한다. PATCH로 revision이 오르면 아래
    # merge_plan_binding이 새 revision을 반환해 재계산 해시가 어긋나고
    # plan_hash_mismatch로 승인 무효화된다(spec 004 UT-031).
    merge_binding: dict[str, Any] | None = None
    proposal_id = str(operation.get("merge_proposal_id") or "")
    if proposal_id:
        proposal = store.get_merge_proposal(proposal_id)
        if (
            proposal is None
            or str(proposal.get("organization_id") or "") != organization_id
            or str(proposal.get("status") or "") != "ready"
            or str(proposal.get("candidate_version_id") or "")
            != str(operation.get("asset_version_id") or "")
        ):
            _invalidate_and_raise(
                store,
                operation,
                "configuration_drift",
                "merge proposal is no longer applicable",
            )
        from . import merge_apply as merge_apply_svc  # 지연 import — 순환 방지

        merge_binding = merge_apply_svc.merge_plan_binding(store, proposal)
    recomputed = compute_plan_hash(
        organization_id=organization_id,
        action=str(operation.get("action") or ""),
        asset_version_id=str(version.get("id") or ""),
        content_hash=str(version.get("content_hash") or ""),
        expected_snapshot_id=str((snapshot or {}).get("id") or ""),
        configuration_hash=str((snapshot or {}).get("configuration_hash") or ""),
        created_by=str(operation.get("created_by") or ""),
        targets=[
            {
                "machine_id": t.get("machine_id"),
                "client_id": t.get("client_id"),
                "project_id": t.get("project_id"),
                "scope": t.get("scope"),
                "expected_snapshot_id": t.get("expected_snapshot_id"),
                "expected_configuration_hash": t.get("expected_configuration_hash"),
            }
            for t in targets
        ],
        merge=merge_binding,
    )
    if recomputed != str(operation.get("plan_hash") or ""):
        _invalidate_and_raise(
            store,
            operation,
            "plan_hash_mismatch",
            "plan inputs changed since approval",
        )
    assert snapshot is not None
    return snapshot


def _invalidate_and_raise(
    store: Store, operation: dict[str, Any], reason: str, message: str
) -> NoReturn:
    """drift 공통 경로 — operation의 미종결 승인을 invalidated로 내리고
    DispatchError를 던진다(외부 쓰기 0회, 재계획 안내)."""
    approval_svc.invalidate_approvals_for_operation(
        store,
        organization_id=str(operation.get("organization_id") or ""),
        operation_id=str(operation.get("id") or ""),
        actor_id="dispatch",
    )
    code = "configuration_drift" if reason == "configuration_drift" else "plan_hash_mismatch"
    raise DispatchError(code, message)


def _recheck_capability(
    store: Store,
    organization_id: str,
    operation: dict[str, Any],
    targets: list[dict[str, Any]],
    scope_rows: dict[str, tuple[Any, Any, Any, Any]],
) -> None:
    """대상별 capability 재검증 — verified_auto+evidence만 허용(FR-005).

    조합: (client_family=client_installation.provider_family 또는
    client_name, version=client_version, os=machine.os,
    asset_type=asset.asset_type, action=operation.action).
    client_id가 없는 대상은 client 필드를 비워 capability 레코드의
    자연키 매칭에 맡긴다(광범위 verified_auto 레코드가 받는다)."""
    action = str(operation.get("action") or "")
    version = store.get_asset_version(str(operation.get("asset_version_id") or ""))
    asset = store.get_asset(str((version or {}).get("asset_id") or ""))
    asset_type = str((asset or {}).get("asset_type") or "")
    for t in targets:
        machine, client, _project, _conn = scope_rows[str(t.get("id") or "")]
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
            raise DispatchError(
                "unsupported_capability",
                f"capability check failed for target {t.get('id')}: {why}",
                details={"target_id": t.get("id"), "reason": why},
            )


def apply_operation(
    store: Store,
    settings: Settings,
    *,
    organization_id: str,
    operation_id: str,
    expected_version: int,
    approval_id: str = "",
    plan_hash: str = "",
    actor_id: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """POST /operations/{id}/apply 본체 — 재검증 후 원자 디스패치.

    반환: {"operation": 갱신 행, "approval": 승인 행, "commands": [...]}.
    실패는 DispatchError — 라우터가 reason→HTTP·오류 코드로 매핑한다."""
    try:
        op = get_operation_or_error(store, organization_id, operation_id)
    except OperationError as e:
        raise DispatchError(e.reason, str(e)) from e
    if str(op.get("status") or "") != "awaiting_approval":
        raise DispatchError(
            "invalid_state",
            f"apply requires status=awaiting_approval, got {op.get('status')}",
        )
    # 요청이 plan_hash를 실어 보냈는데 operation과 다르면 클라이언트 오류 —
    # 승인 무효화 없이 409로 거부한다(내부 drift와 구분).
    op_plan_hash = str(op.get("plan_hash") or "")
    if plan_hash and str(plan_hash).strip() != op_plan_hash:
        raise DispatchError("plan_hash_mismatch", "plan_hash does not match operation")

    # 만료 스윕 후 승인 선택·검증.
    store.expire_stale_approvals(organization_id=organization_id)
    try:
        approval = approval_svc.find_apply_approval(
            store, organization_id, op, approval_id=approval_id
        )
    except approval_svc.ApprovalError as e:
        # approval_id가 다른 작업·조직의 것이거나 부적합 — ApprovalError의
        # reason은 DispatchError reason과 같은 코드 체계로 매핑된다.
        raise DispatchError(e.reason, str(e)) from e
    if approval is None:
        raise DispatchError(
            "approval_missing",
            "no approved apply approval for this operation",
        )
    approval_org = str(approval.get("organization_id") or "")
    if approval_org != organization_id:
        raise DispatchError("not_found", "approval not found")
    if str(approval.get("purpose") or "") != "apply":
        raise DispatchError("approval_invalid", "approval purpose is not apply")
    decision = str(approval.get("decision") or "")
    if decision == "expired" or approval_svc.approval_is_expired(approval):
        # 승인 만료 — 작업 blocked, 자동 재승인 없음(spec AC-4).
        try_transition_operation(
            store,
            op,
            "blocked",
            audit_action="operation_blocked",
            actor_type="system",
            actor_id="dispatch",
            reason="approval_expired",
            details={"approval_id": approval.get("id")},
        )
        raise DispatchError("approval_expired", "approval has expired")
    if decision != "approved":
        raise DispatchError(
            "approval_invalid",
            f"approval decision is {decision or 'pending'}, not approved",
        )
    if str(approval.get("plan_hash") or "") != op_plan_hash:
        approval_svc.invalidate_approvals_for_operation(
            store,
            organization_id=organization_id,
            operation_id=str(op.get("id") or ""),
            actor_id="dispatch",
        )
        raise DispatchError(
            "plan_hash_mismatch", "approval plan_hash does not match operation"
        )
    if int(approval.get("expected_version") or 0) != int(op.get("version") or 0):
        raise DispatchError(
            "approval_invalid", "approval expected_version is stale"
        )

    targets = store.list_operation_targets(
        organization_id, operation_id=str(op.get("id") or ""), limit=500
    )
    if not targets:
        raise DispatchError("invalid_state", "operation has no targets")

    # drift·scope·capability·connector 재검증 — 모두 쓰기 전 read-only.
    _recheck_snapshot_and_plan(store, op, targets)
    scope_rows: dict[str, tuple[Any, Any, Any, Any]] = {}
    scope_cache: dict[tuple[str, str], Any] = {}
    for t in targets:
        scope_rows[str(t.get("id") or "")] = _recheck_scope_full(
            store, settings, organization_id, t, scope_cache
        )
    _recheck_capability(store, organization_id, op, targets, scope_rows)

    # 공유 의존성 — remove/disconnect 계획은 대상 머신 집합 밖에 같은
    # 자산 버전이 설치된 채 남아 있으면 디스패치하지 않는다. authorize-
    # write·results와 같은 판정(services.operations.shared_dependency_
    # survivors)을 쓰기 전에 적용해 물리 쓰기 후 409 wedge를 막는다
    # (FR-016, IT-020).
    if str(op.get("action") or "") in ("remove", "disconnect"):
        covered = {
            str(t.get("machine_id") or "") for t in targets if t.get("machine_id")
        }
        survivors = shared_dependency_survivors(
            store, organization_id, op, covered
        )
        if survivors:
            raise DispatchError(
                "shared_dependency",
                "asset version is still installed on machines outside this operation",
                details={"survivor_machine_ids": survivors},
            )

    # merge_apply — 계획 생성 이후의 드리프트(제거 대상의 신규 설치·
    # proposal 상태 변화)를 apply 직전에 재검증한다. proposal 상태·
    # revision drift는 _recheck_snapshot_and_plan이 이미 처리했고,
    # 여기서는 제거 대상 공유 의존성만 다시 본다(spec 004 FR-011).
    if str(op.get("action") or "") == "merge_apply":
        from . import merge_apply as merge_apply_svc  # 지연 import — 순환 방지

        try:
            merge_apply_svc.validate_merge_apply(
                store,
                organization_id=organization_id,
                merge_proposal_id=str(op.get("merge_proposal_id") or ""),
                asset_version_id=str(op.get("asset_version_id") or ""),
                expected_snapshot_id=str(
                    (targets[0].get("expected_snapshot_id") or "") if targets else ""
                ),
                covered_machine_ids={
                    str(t.get("machine_id") or "")
                    for t in targets
                    if t.get("machine_id")
                },
            )
        except OperationError as e:
            raise DispatchError(e.reason, str(e)) from e

    if op.get("action") == "install":
        from .skill_registration import evaluate_version

        version = store.get_asset_version(str(op.get("asset_version_id") or ""))
        asset = store.get_asset(str((version or {}).get("asset_id") or ""))
        if asset and str(asset.get("asset_type") or "").lower() == "skill":
            # Re-derived at apply time: stale/expired/revoked approvals fail closed.
            status = evaluate_version(store, organization_id, version or {})
            # radar-install-v1: a valid personal consent bound to this operation (owner,
            # machine, digest, current scan) authorizes it instead of catalog approval.
            from .personal_install import consent_for_operation

            authorized = status["service_catalog_eligible"] or (
                consent_for_operation(store, organization_id, op) is not None
            )
            if (
                not authorized
                or str(asset.get("organization_id") or "") != organization_id
            ):
                raise DispatchError(
                    "skill_registration_blocked", "Skill service approval is required",
                    details=status,
                )

    # ---- 원자 커밋: 상태 CAS + 명령 원장 + outbox + 감사 ----
    # PG deadlock(40P01)·SQLite busy는 tx 롤백 후 409로 변환한다 —
    # 잠금 순서 충돌은 운영 오류가 아니라 재시도 가능한 경합이다.
    command_ids: list[str] = []
    commands: list[dict[str, Any]] = []
    try:
        with store.tx():
            updated = store.update_change_operation_status(
                str(op.get("id") or ""),
                expected_version=int(expected_version),
                status="applying",
            )
            if updated is None:
                raise DispatchError(
                    "version_conflict", "operation was modified concurrently"
                )
            for t in targets:
                _machine, _client, _project, connector = scope_rows[
                    str(t.get("id") or "")
                ]
                try:
                    # 중첩 tx = PG savepoint — UNIQUE 충돌이 바깥 tx를
                    # abort시키지 않게 해 아래 재조회가 가능하게 한다.
                    with store.tx():
                        cmd = store.create_command(
                            organization_id=organization_id,
                            operation_target_id=str(t.get("id") or ""),
                            connector_id=str(connector.get("id") or ""),
                            action=str(op.get("action") or ""),
                            payload_hash=op_plan_hash,
                            authorization_ref=str(approval.get("id") or ""),
                            recovery_epoch=int(epoch_ctl.current_epoch(settings) or 1),
                            status="queued",
                        )
                except store._integrity_errors:
                    # (connector_id, operation_target_id) UNIQUE 충돌 — 이전
                    # apply가 중간에 죽었거나 응답이 유실된 재시도. 기존 명령을
                    # 재사용해 이중 발행을 막는다(중복 쓰기 0건, IT-011/012).
                    existing = store.get_command_by_target(
                        organization_id, str(t.get("id") or "")
                    )
                    if existing is None:
                        raise
                    cmd = existing
                commands.append(cmd)
                command_ids.append(str(cmd.get("id") or ""))
            store.enqueue_outbox(
                str(op.get("id") or ""),
                "operation.applying",
                organization_id=organization_id,
                payload_ref=json.dumps(
                    {
                        "operation_id": op.get("id"),
                        "approval_id": approval.get("id"),
                        "plan_hash": op_plan_hash,
                        "command_ids": command_ids,
                    },
                    ensure_ascii=False,
                ),
            )
            store.audit(
                organization_id,
                "system",
                actor_id or "dispatch",
                "operation_apply_dispatched",
                {
                    "operation_id": op.get("id"),
                    "approval_id": approval.get("id"),
                    "plan_hash": op_plan_hash,
                    "command_ids": command_ids,
                    "recovery_epoch": int(epoch_ctl.current_epoch(settings) or 1),
                    "request_id": request_id,
                },
                decision="applying",
                operation_id=str(op.get("id") or "") or None,
                request_id=request_id,
            )
    except Exception as e:
        if is_lock_contention_error(e):
            raise DispatchError(
                "version_conflict",
                "concurrent modification deadlock — retry the apply",
            ) from e
        raise
    logger.info(
        "operation apply dispatched op=%s approval=%s commands=%d",
        op.get("id"),
        approval.get("id"),
        len(commands),
    )
    return {"operation": updated, "approval": approval, "commands": commands}
