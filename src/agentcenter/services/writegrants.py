# mypy: disable-error-code="attr-defined"
"""authorize-write 검증·write_grant 발급 (06_API §4.2, 04 §1.1·§11, 17 §4~§5).

커넥터가 각 **쓰기 직전** 호출하는 단계별 권한 발급 경로. 서버는 현재
자격·머신·승인·만료·능력·계획·구성·lease·복구 세대를 재검증하고 해당
명령·단계·대상·purpose에만 유효한 짧은 단일 단계 grant를 발급한다.

검증 순서(거부 사유가 다르면 첫 실패로 거부 — fail-closed):
1. command 존재·조직·connector 소유(교차 조직·타 커넥터는 not_found).
2. command.connector의 revoked_at — 커넥터 철회는 connector_revoked.
3. recovery_epoch — command·요청 본문·settings.recovery_epoch 삼중 일치
   (FR-013, IT-023: DB 복원으로 부활한 과거 세대 명령 차단).
4. command.status=='running' + 본문 fencing_token==현재 fencing_token +
   lease_until 유효 — 아니면 stale_fence(재claim 필요).
5. operation.status ∈ {applying, verifying} — 그 외 invalid_state.
6. plan_hash == operation.plan_hash — 아니면 plan_hash_mismatch.
7. expected_configuration_hash == operation_targets
   .expected_configuration_hash — 아니면 configuration_drift.
8. purpose별 승인 — decision='approved'·purpose·plan_hash 일치·미만료
   승인 행이 없으면 approval_expired.
9. capability — action 수준 verified_auto 레코드 재확인
   (services.operations._capability_verified 재사용), 없으면
   unsupported_capability.
10. step_key별 원장 — (command_id,step_key) UNIQUE.
    - state='completed' 등 종결 → conflict(완료 단계 재실행 금지).
    - state='issued' 미실행 → 전체 재검증 통과 후 CAS 재발급
      (issued→reissuing→issued). 응답 expires_at은 최초 발급 만료를
      계승한다 — 재발급이 TTL을 연장하지 않는다.
    - state='issued' 만료 → 행 삭제 후 신규 발급(새 TTL).
    - state='reissuing' → 동시 재발급 경합 → conflict.

write_grant 원문은 응답에만 존재한다 — 원장에는 SHA-256 해시와 fence·
recovery_epoch·만료를 담은 result_ref JSON만 저장하고, grant 원문은
로그·audit·멱등 캐시 어디에도 남기지 않는다(07 §8, 17 §4).
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import timedelta
from typing import Any

from ..ops import recovery_epoch as epoch_ctl
from ..security import hash_token
from ..store.db import Store
from ..store.util import _dt, _iso, _now
from .approvals import approval_is_expired
from .operations import (
    _capability_verified,
    operation_covered_machine_ids,
    shared_dependency_survivors,
)

logger = logging.getLogger("agentcenter.services.writegrants")

# command_write_authorizations.state enum — 서비스 계층이 정의한다
# (store는 임의 state 문자열을 받는다).
GRANT_STATE_ISSUED = "issued"
GRANT_STATE_REISSUING = "reissuing"
GRANT_STATE_COMPLETED = "completed"
GRANT_STATE_REVOKED = "revoked"
GRANT_STATE_EXPIRED = "expired"

# 재발급이 거부되는 종결 상태 — 완료 단계 재실행 금지(FR-007).
_GRANT_TERMINAL_STATES = frozenset(
    {GRANT_STATE_COMPLETED, GRANT_STATE_REVOKED, GRANT_STATE_EXPIRED}
)

# authorize-write가 grant를 발급할 수 있는 operation 상태 —
# applying/verifying 외(취소·완료·차단)에는 새 쓰기 권한을 내주지 않는다.
_WRITABLE_OPERATION_STATES = frozenset({"applying", "verifying"})

_STEP_KEY_MAX = 200


class WriteGrantError(Exception):
    """authorize-write 도메인 실패 — reason이 라우터의 오류 분류다.

    reason: not_found | stale_fence | connector_revoked | conflict |
    plan_hash_mismatch | configuration_drift | approval_expired |
    unsupported_capability | shared_dependency | recovery_epoch_mismatch |
    validation_failed"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


# 재발급 CAS 두 단계(issued→reissuing→issued) 사이에 프로세스가 죽으면
# 행이 reissuing에 고착된다 — 이 시간을 넘긴 reissuing은 '진행 중'이
# 아니라 고착으로 보고 issued로 회복한다. CAS 쌍은 통상 마이크로초
# 단위라 60초는 매우 여유 있는 임계다.
_REISSUING_STALE_SECONDS = 60.0

# result_ref에 보존하는 이전 grant 해시 이력 상한 — 재발급이 반복돼도
# 원장 행이 비대해지지 않게 최근 것만 유지한다.
_GRANT_HISTORY_MAX = 8


def _grant_ref(
    *,
    grant: str,
    fencing_token: int,
    recovery_epoch: int,
    expires_at: str,
    grant_history: list[str] | None = None,
) -> str:
    """원장 result_ref — grant 원문 대신 검증 참조만 저장한다.

    재발급으로 fencing_token이 바뀌어도 마지막 발급의 fence·epoch·만료를
    JSON에 보존한다(불변 컬럼 fencing_token/recovery_epoch/expires_at은
    최초 발급값을 유지). grant_history가 있으면 직전까지 발급됐던
    grant_sha256 이력을 'grant_sha256_history'에 최신순으로 담는다 —
    재발급으로 현재 해시가 교체돼도 과거 grant 평문·해시 재사용 탐지에
    필요한 참조가 소실되지 않게 하기 위함이다."""
    payload: dict[str, Any] = {
        "v": 1,
        "grant_sha256": hash_token(grant),
        "fencing_token": int(fencing_token),
        "recovery_epoch": int(recovery_epoch),
        "expires_at": expires_at,
        "issued_at": _iso(_now()) or "",
    }
    if grant_history:
        payload["grant_sha256_history"] = list(grant_history)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _grant_history_from_ref(result_ref: str) -> list[str]:
    """기존 result_ref에서 '이번에 대체되는' grant 해시 이력 추출.

    반환은 최신순(현재 grant_sha256 → 과거 history)·중복 제거·상한
    _GRANT_HISTORY_MAX."""
    try:
        ref = json.loads(result_ref) if result_ref else {}
    except json.JSONDecodeError:
        return []
    if not isinstance(ref, dict):
        return []
    history: list[str] = []
    old = ref.get("grant_sha256_history")
    if isinstance(old, list):
        history.extend(str(h) for h in old if str(h))
    prev = str(ref.get("grant_sha256") or "")
    if prev:
        history = [h for h in history if h != prev]
        history.insert(0, prev)
    seen: set[str] = set()
    out: list[str] = []
    for h in history:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out[:_GRANT_HISTORY_MAX]


def _writable_operation_statuses(purpose: str) -> tuple[str, ...]:
    """purpose별 grant 허용 operation 상태 — 원장 가드 EXISTS 절에 쓴다."""
    if purpose == "rollback":
        return ("rollback_pending",)
    return tuple(sorted(_WRITABLE_OPERATION_STATES))


def _parse_epoch(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _require_int(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise WriteGrantError("validation_failed", f"{field} must be an integer") from None


def _resolve_command_context(
    store: Store,
    settings: Any,
    *,
    command_id: str,
    organization_id: str,
    caller_connector_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """command → (command, target, operation) 조직·소유 검증.

    커넥터 호출(caller_connector_id 비어 있지 않음)은 command.connector_id와
    일치해야 하며, 불일치·교차 조직은 존재 비공개로 not_found."""
    command = store.get_command(command_id)
    if command is None or str(command.get("organization_id") or "") != organization_id:
        raise WriteGrantError("not_found", "command not found")
    command_connector = str(command.get("connector_id") or "")
    if caller_connector_id and command_connector != caller_connector_id:
        raise WriteGrantError("not_found", "command not found")
    connector = store.get_connector(command_connector) if command_connector else None
    if connector is not None and connector.get("revoked_at"):
        raise WriteGrantError("connector_revoked", "connector credential was revoked")
    target = store.get_operation_target(str(command.get("operation_target_id") or ""))
    if target is None or str(target.get("organization_id") or "") != organization_id:
        raise WriteGrantError("not_found", "command target not found")
    operation = store.get_change_operation(str(target.get("operation_id") or ""))
    if operation is None or str(operation.get("organization_id") or "") != organization_id:
        raise WriteGrantError("not_found", "operation not found")
    return command, target, operation


def _check_fence_and_lease(command: dict[str, Any], fencing_token: int) -> None:
    """running 상태 + fence 일치 + lease 유효 — 아니면 stale_fence."""
    if str(command.get("status") or "") != "running":
        raise WriteGrantError("stale_fence", "command is not running")
    if int(command.get("fencing_token") or 0) != int(fencing_token):
        raise WriteGrantError("stale_fence", "fencing token does not match current claim")
    lease_until = _dt(str(command.get("lease_until") or ""))
    if lease_until is None or lease_until <= _now():
        raise WriteGrantError("stale_fence", "command lease has expired")


def _check_epoch(command: dict[str, Any], settings: Any, body_epoch: int) -> None:
    """command·요청·운영 설정의 recovery_epoch 삼중 일치 (FR-013)."""
    # 체크 시점에 제어 저장소 재조회 — settings 스냅샷은 복원 후 bump를 놓친다.
    current = _parse_epoch(epoch_ctl.current_epoch(settings))
    command_epoch = _parse_epoch(command.get("recovery_epoch"))
    if current is None or command_epoch != current or body_epoch != current:
        raise WriteGrantError(
            "recovery_epoch_mismatch",
            "recovery_epoch does not match the current server epoch",
        )


def _check_approval(
    store: Store,
    *,
    organization_id: str,
    operation: dict[str, Any],
    purpose: str,
    plan_hash: str,
) -> None:
    """purpose·plan_hash 일치의 미만료 approved 승인이 있어야 grant 발급.

    승인 행은 decision='approved'로 좁혀 조회하고 만료는
    approvals.approval_is_expired로 판정한다 — 승인 만료·무효화·거부 후의
    새 쓰기는 approval_expired로 차단한다(FR-007, 17 §4)."""
    op_id = str(operation.get("id") or "")
    for row in store.list_approvals(
        organization_id, operation_id=op_id, decision="approved", limit=100
    ):
        if (
            str(row.get("purpose") or "") == purpose
            and str(row.get("plan_hash") or "") == plan_hash
            and not approval_is_expired(row)
        ):
            return
    raise WriteGrantError("approval_expired", "no valid approved authorization for this step")


def _create_authorization(
    store: Store,
    *,
    organization_id: str,
    command: dict[str, Any],
    operation: dict[str, Any],
    target: dict[str, Any],
    step_key: str,
    purpose: str,
    plan_hash: str,
    fencing_token: int,
    recovery_epoch: int,
    ttl_seconds: int,
) -> tuple[dict[str, Any], str]:
    """command_write_authorizations 신규 행 — (command_id,step_key) UNIQUE.

    반환: (행, write_grant 평문). 동시 발급으로 UNIQUE 충돌이 나면
    store._integrity_errors를 잡아 기존 행을 다시 읽고 None을 반환한다 —
    호출부가 재발급 경로로 수렴한다."""
    grant = secrets.token_urlsafe(32)
    now = _now()
    expires_at = _iso(now + timedelta(seconds=max(1, int(ttl_seconds)))) or ""
    ref = _grant_ref(
        grant=grant,
        fencing_token=fencing_token,
        recovery_epoch=recovery_epoch,
        expires_at=expires_at,
    )
    try:
        row = store.create_write_authorization(
            organization_id=organization_id,
            command_id=str(command.get("id") or ""),
            step_key=step_key,
            purpose=purpose,
            plan_hash=plan_hash,
            configuration_hash=str(target.get("expected_configuration_hash") or ""),
            fencing_token=fencing_token,
            recovery_epoch=recovery_epoch,
            expires_at=expires_at,
            state=GRANT_STATE_ISSUED,
            result_ref=ref,
            # 원자 가드 — INSERT 문장 안에서 command running+fence+lease·
            # operation writable·connector 미revoked를 재확인한다.
            # tx 내 SELECT 재조회만으로는 PG read-committed(=tx(immediate)
            # no-op)에서 문장 사이의 cancel·재claim 커밋을 막지 못한다.
            guard_command_id=str(command.get("id") or ""),
            guard_organization_id=organization_id,
            guard_fencing_token=fencing_token,
            guard_lease_min=_iso(_now()) or "",
            guard_operation_statuses=_writable_operation_statuses(purpose),
        )
    except store._integrity_errors:
        return {}, grant
    if row is None:
        # 가드 불일치(0행 삽입) — 검증~삽입 사이에 command/operation/
        # connector 상태가 바뀌었다. 같은 tx에서 command를 다시 읽어
        # fence·lease 계열은 stale_fence로, 그 외는 conflict로 매핑한다.
        cmd = store.get_command(str(command.get("id") or ""))
        if cmd is None:
            raise WriteGrantError("not_found", "command not found")
        _check_fence_and_lease(cmd, fencing_token)
        raise WriteGrantError(
            "conflict", "operation or connector state changed during grant issuance"
        )
    return row, grant


def _reissue_authorization(
    store: Store,
    existing: dict[str, Any],
    *,
    organization_id: str,
    command: dict[str, Any],
    operation: dict[str, Any],
    target: dict[str, Any],
    step_key: str,
    purpose: str,
    plan_hash: str,
    fencing_token: int,
    recovery_epoch: int,
    ttl_seconds: int,
) -> tuple[dict[str, Any], str]:
    """미실행('issued') grant의 재발급 — 전체 재검증은 호출부 완료 후 여기서
    CAS로 직렬화한다. 반환: (행, write_grant 평문)."""
    state = str(existing.get("state") or "")
    if state in _GRANT_TERMINAL_STATES:
        raise WriteGrantError("conflict", f"step {step_key} already has a terminal grant ({state})")
    if state == GRANT_STATE_REISSUING:
        # reissuing 고착 회복 — 두 CAS 사이에 프로세스가 죽었거나 guard
        # 불일치로 두 번째 CAS가 실패한 행은 영구 reissuing이 된다.
        # updated_at이 임계를 넘었으면 '진행 중'이 아니라고 보고 issued로
        # CAS 복귀한 뒤 정상 재발급 경로로 진행한다. 신선한 reissuing은
        # 실제 동시 재발급이 진행 중이므로 conflict 유지.
        stale_before = _iso(_now() - timedelta(seconds=_REISSUING_STALE_SECONDS)) or ""
        recovered = store.recover_reissuing_write_authorization(
            str(existing.get("id") or ""), stale_before=stale_before
        )
        if recovered is None:
            raise WriteGrantError("conflict", "concurrent grant re-issuance in progress")
        existing = recovered
        state = GRANT_STATE_ISSUED
    if state != GRANT_STATE_ISSUED:
        raise WriteGrantError("conflict", f"grant state {state} cannot be re-issued")

    now_iso = _iso(_now()) or ""
    expires_at_raw = str(existing.get("expires_at") or "")
    expired = bool(expires_at_raw) and expires_at_raw <= now_iso

    if expired:
        # 만료된 미실행 grant는 행을 지우고 새 TTL로 재발급한다 —
        # expires_at 컬럼은 갱신 경로가 없어 delete+insert가 유일하다.
        # state='issued' 조건 DELETE라 동시 소비·완료와 직렬화된다.
        with store.tx(immediate=True) as c:
            cur = c.execute(
                "DELETE FROM command_write_authorizations WHERE id=? AND state=? AND expires_at<=?",
                (str(existing.get("id") or ""), GRANT_STATE_ISSUED, now_iso),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                raise WriteGrantError("conflict", "grant changed concurrently")
        row, grant = _create_authorization(
            store,
            organization_id=organization_id,
            command=command,
            operation=operation,
            target=target,
            step_key=step_key,
            purpose=purpose,
            plan_hash=plan_hash,
            fencing_token=fencing_token,
            recovery_epoch=recovery_epoch,
            ttl_seconds=ttl_seconds,
        )
        if not row:
            # 경합으로 다른 발급이 먼저 INSERT — 기존 행 기준으로 재귀하지
            # 않고 conflict로 수렴시킨다(재시도는 전체 재검증을 다시 거친다).
            raise WriteGrantError("conflict", "concurrent grant issuance")
        return row, grant

    # 미만료 재발급 — issued→reissuing CAS로 단일 승자를 정하고 새 grant를
    # 발급한 뒤 reissuing→issued CAS로 result_ref(해시·fence 참조)를 교체.
    # 두 CAS 모두 command running+fence+lease·operation writable·
    # connector 미revoked EXISTS 가드를 AND로 건다 — PG read-committed
    # 다중 인스턴스에서 CAS와 command cancel·재claim이 원자적으로
    # 직렬화되도록(검증~CAS 사이 경합 차단).
    guard_statuses = _writable_operation_statuses(purpose)
    won = store.update_write_authorization_state(
        str(existing.get("id") or ""),
        expected_state=GRANT_STATE_ISSUED,
        state=GRANT_STATE_REISSUING,
        guard_command_id=str(command.get("id") or ""),
        guard_organization_id=organization_id,
        guard_fencing_token=fencing_token,
        guard_lease_min=_iso(_now()) or "",
        guard_operation_statuses=guard_statuses,
    )
    if won is None:
        # CAS 실패 — 동시 재발급 경합 또는 가드 불일치(command cancel·
        # 재claim·operation 상태 변화). 같은 tx 바깥에서 command를 다시
        # 읽어 fence 계열은 stale_fence로 정확히 매핑한다.
        cmd = store.get_command(str(command.get("id") or ""))
        if cmd is not None:
            _check_fence_and_lease(cmd, fencing_token)
        raise WriteGrantError("conflict", "concurrent grant re-issuance")

    grant = secrets.token_urlsafe(32)
    # 재발급으로 현재 grant_sha256이 교체되기 전에 기존 해시를 이력으로
    # 보존한다 — 결과 검증의 grant 평문·해시 재사용 탐지가 과거 발급분도
    # 커버할 수 있게(result_ref JSON 안에만 존재, 원문은 절대 미저장).
    ref = _grant_ref(
        grant=grant,
        fencing_token=fencing_token,
        recovery_epoch=recovery_epoch,
        expires_at=expires_at_raw,
        grant_history=_grant_history_from_ref(str(existing.get("result_ref") or "")),
    )
    updated = store.update_write_authorization_state(
        str(existing.get("id") or ""),
        expected_state=GRANT_STATE_REISSUING,
        state=GRANT_STATE_ISSUED,
        result_ref=ref,
        fencing_token=fencing_token,
        guard_command_id=str(command.get("id") or ""),
        guard_organization_id=organization_id,
        guard_fencing_token=fencing_token,
        guard_lease_min=_iso(_now()) or "",
        guard_operation_statuses=guard_statuses,
    )
    if updated is None:
        # reissuing에 갇힌 행 — 이후 모든 재발급·결과 반영이 conflict가
        # 된다. recover_reissuing_write_authorization이 updated_at 임계
        # 경과 후 issued로 회복시키는 경로를 제공한다(서비스는 다음
        # authorize-write 시도에서 자동 회복). 로그를 남긴다.
        logger.error(
            "write authorization %s stuck in reissuing state",
            existing.get("id"),
        )
        raise WriteGrantError("conflict", "grant re-issuance failed")
    return updated, grant


def authorize_write(
    store: Store,
    settings: Any,
    *,
    command_id: str,
    organization_id: str,
    caller_connector_id: str = "",
    body: dict[str, Any],
) -> dict[str, Any]:
    """POST /commands/{id}/authorize-write 본체.

    반환: {"grant_id","write_grant","expires_at","step_key","fencing_token",
    "reissued"}. write_grant 평문은 이 반환값에만 존재해야 한다.
    실패는 WriteGrantError."""
    command, target, operation = _resolve_command_context(
        store,
        settings,
        command_id=command_id,
        organization_id=organization_id,
        caller_connector_id=caller_connector_id,
    )

    # 본문 필수값 검증
    fencing_token = _require_int(body.get("fencing_token"), "fencing_token")
    body_epoch = _require_int(body.get("recovery_epoch"), "recovery_epoch")
    plan_hash = str(body.get("plan_hash") or "").strip()
    purpose = str(body.get("purpose") or "").strip()
    step_key = str(body.get("step_key") or "").strip()
    expected_config_hash = str(body.get("expected_configuration_hash") or "")
    if not plan_hash:
        raise WriteGrantError("validation_failed", "plan_hash is required")
    if purpose not in ("apply", "rollback"):
        raise WriteGrantError("validation_failed", "purpose must be 'apply' or 'rollback'")
    if not step_key or len(step_key) > _STEP_KEY_MAX:
        raise WriteGrantError("validation_failed", "step_key is required")
    if not expected_config_hash:
        raise WriteGrantError("validation_failed", "expected_configuration_hash is required")

    _check_epoch(command, settings, body_epoch)
    _check_fence_and_lease(command, fencing_token)

    op_status = str(operation.get("status") or "")
    op_plan_hash = str(operation.get("plan_hash") or "")
    if purpose == "rollback":
        # 복원 쓰기 — operation은 rollback_pending이어야 하고 plan_hash는
        # apply 계획 해시가 아니라 승인된 rollback_plan_hash(=이 command의
        # payload_hash)에 결합된다(06 §4.1, 07 §6 — apply 승인을 rollback에
        # 재사용할 수 없다, UT-023).
        if op_status != "rollback_pending":
            raise WriteGrantError("conflict", f"operation is not writable (status={op_status})")
        if plan_hash != str(command.get("payload_hash") or ""):
            raise WriteGrantError(
                "plan_hash_mismatch",
                "plan_hash does not match the rollback command payload",
            )
        bound_plan_hash = plan_hash
    else:
        if op_status not in _WRITABLE_OPERATION_STATES:
            raise WriteGrantError("conflict", f"operation is not writable (status={op_status})")
        if plan_hash != op_plan_hash:
            raise WriteGrantError("plan_hash_mismatch", "plan_hash does not match the operation")
        bound_plan_hash = op_plan_hash

    target_config_hash = str(target.get("expected_configuration_hash") or "")
    if expected_config_hash != target_config_hash:
        raise WriteGrantError(
            "configuration_drift",
            "expected_configuration_hash does not match the planned target",
        )

    _check_approval(
        store,
        organization_id=organization_id,
        operation=operation,
        purpose=purpose,
        plan_hash=bound_plan_hash,
    )

    action = str(operation.get("action") or "")
    if not _capability_verified(store, organization_id, action):
        raise WriteGrantError(
            "unsupported_capability",
            f"no verified_auto capability for action={action}",
        )

    # 공유 의존성 — remove/disconnect 쓰기 grant는 잔존 공유 의존성이
    # 있으면 발급하지 않는다(물리 쓰기 전 차단 — results 시점 409만으로는
    # grant 발급·물리 쓰기가 이미 일어난 뒤라 wedge된다, FR-016).
    # purpose='rollback'은 삭제가 아니라 복원이라 검사 대상이 아니다.
    if purpose != "rollback" and action in ("remove", "disconnect"):
        covered = operation_covered_machine_ids(
            store, organization_id, str(operation.get("id") or "")
        )
        survivors = shared_dependency_survivors(store, organization_id, operation, covered)
        if survivors:
            raise WriteGrantError(
                "shared_dependency",
                "asset version is still installed on machines outside this operation",
            )

    # 단계 원장 — 완료 단계 재발급 금지, 미실행 재발급은 위 전체 재검증 통과
    # 후 CAS로 직렬화한다.
    try:
        ttl_seconds = int(getattr(settings, "write_grant_ttl_seconds", 300) or 300)
    except (TypeError, ValueError):
        ttl_seconds = 300

    # ---- 원자 발급: 재검증 + 원장 쓰기를 단일 tx로 묶는다 ----
    # 위 검증은 read-only 스냅샷 — cancel(revoke)·재claim과의 경합으로
    # grant INSERT 전에 command/operation/connector 상태가 바뀔 수 있다.
    # BEGIN IMMEDIATE 안에서 최신 행을 다시 읽어 같은 조건을 재확인한
    # 뒤에만 grant를 만든다 — 고아 grant(취소된 command의 쓰기 권한) 차단.
    # command 행은 FOR UPDATE(PG)로 먼저 잠근다 — results/cancel의
    # finish_command 종료 UPDATE와 행 락으로 직렬화돼, 상대 tx가
    # commit하기 전에는 이 tx가 command의 terminal 상태를 보지 못하고
    # grant를 발급하지 않는다. 잠금 순서 command→grant는 results의
    # tx(command→target→grant→operation)·cancel의 tx(command→grant→
    # operation)와 같은 순서라 PG 다중 인스턴스 deadlock을 만들지 않는다.
    # 잠금 후 행은 이 tx가 커밋할 때까지 변경될 수 없으므로 아래 일반
    # SELECT는 잠긴 최신 committed 상태를 읽는다.
    with store.tx(immediate=True):
        store.get_command_for_update(command_id)
        fresh_command = store.get_command(command_id)
        if fresh_command is None:
            raise WriteGrantError("not_found", "command not found")
        _check_fence_and_lease(fresh_command, fencing_token)
        fresh_op = store.get_change_operation(str(operation.get("id") or ""))
        if fresh_op is None:
            raise WriteGrantError("not_found", "operation not found")
        if purpose == "rollback":
            fresh_writable = str(fresh_op.get("status") or "") == "rollback_pending"
        else:
            fresh_writable = str(fresh_op.get("status") or "") in (_WRITABLE_OPERATION_STATES)
        if not fresh_writable:
            raise WriteGrantError("conflict", "operation is no longer writable")
        command_connector = str(fresh_command.get("connector_id") or "")
        fresh_connector = store.get_connector(command_connector) if command_connector else None
        if fresh_connector is not None and fresh_connector.get("revoked_at"):
            raise WriteGrantError("connector_revoked", "connector credential was revoked")

        existing = store.get_write_authorization_by_step(command_id, step_key)
        if existing is None:
            row, grant = _create_authorization(
                store,
                organization_id=organization_id,
                command=fresh_command,
                operation=fresh_op,
                target=target,
                step_key=step_key,
                purpose=purpose,
                plan_hash=bound_plan_hash,
                fencing_token=fencing_token,
                recovery_epoch=body_epoch,
                ttl_seconds=ttl_seconds,
            )
            if not row:
                # UNIQUE 경합 — 상대가 먼저 발급했다. 기존 행을 다시 읽어
                # 상태에 따라 종결 거부 또는 재발급 경로로 보낸다.
                existing = store.get_write_authorization_by_step(command_id, step_key)
                if existing is None:
                    raise WriteGrantError("conflict", "concurrent grant issuance")
                row, grant = _reissue_authorization(
                    store,
                    existing,
                    organization_id=organization_id,
                    command=fresh_command,
                    operation=fresh_op,
                    target=target,
                    step_key=step_key,
                    purpose=purpose,
                    plan_hash=bound_plan_hash,
                    fencing_token=fencing_token,
                    recovery_epoch=body_epoch,
                    ttl_seconds=ttl_seconds,
                )
                return _grant_response(row, grant, reissued=True)
            return _grant_response(row, grant, reissued=False)

        row, grant = _reissue_authorization(
            store,
            existing,
            organization_id=organization_id,
            command=fresh_command,
            operation=fresh_op,
            target=target,
            step_key=step_key,
            purpose=purpose,
            plan_hash=bound_plan_hash,
            fencing_token=fencing_token,
            recovery_epoch=body_epoch,
            ttl_seconds=ttl_seconds,
        )
        return _grant_response(row, grant, reissued=True)


def _grant_response(row: dict[str, Any], grant: str, *, reissued: bool) -> dict[str, Any]:
    return {
        "grant_id": str(row.get("id") or ""),
        "write_grant": grant,
        "expires_at": str(row.get("expires_at") or ""),
        "step_key": str(row.get("step_key") or ""),
        "fencing_token": int(row.get("fencing_token") or 0),
        "reissued": reissued,
    }


# 명시적 재수출 — results.py가 grant 완료 전이에 같은 state 어휘를 쓴다.
__all__ = [
    "GRANT_STATE_COMPLETED",
    "GRANT_STATE_ISSUED",
    "GRANT_STATE_REISSUING",
    "WriteGrantError",
    "authorize_write",
]
