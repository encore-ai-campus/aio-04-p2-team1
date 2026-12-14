# mypy: disable-error-code="attr-defined"
"""커맨드 결과 검증·반영 서비스 (06_API §4.2, 04 §11, spec US1 AC6, FR-016).

커넥터가 `POST /commands/{id}/results`로 제출하는 단계 결과·전후 해시·
재조회 증거를 검증하고 operation_targets.result/before_ref/after_ref에
저장한다. 명령 종료 코드만으로 completed를 신뢰하지 않는다 — 모든 대상의
재조회 증거가 일치할 때만 operation을 completed로 전이한다.

검증 순서:
1. command 존재·조직·connector 소유 — 교차 조직·타 커넥터는 not_found.
2. command.connector revoked_at → connector_revoked.
3. recovery_epoch — command.recovery_epoch == settings.recovery_epoch,
   아니면 conflict(FR-013).
4. 멱등 — command.status != 'running'이면 result_ref의 payload_sha256과
   본문 해시를 비교: 같으면 저장된 결과를 replay, 다르면
   idempotency_conflict(409). running 상태에서 fence 불일치는
   stale_fence(409).
5. 본문 구조 — fencing_token·steps[](step_key·status enum)·before/after·
   requery·result_refs. grant_id가 있으면 (command_id,step_key) 원장의
   행 id와 일치해야 한다 — 다른 단계·명령의 grant 참조는 validation_failed.
6. shared_dependency — remove/disconnect 명령의 대상 자산 버전이 같은
   operation의 대상 머신 외에 다른 머신에 설치된 채 남아 있으면 409
   (잔존 공유 의존성 있는 삭제 차단, FR-016·IT-020).
7. 대상 결과 저장 — target.status(succeeded/failed/unverified)·
   before_ref/after_ref·result JSON(steps·해시·재조회 증거·fence·
   수행 시각·grant_id 목록 — grant 원문은 절대 저장하지 않는다).
8. grant 완료 전이 — 결과에 포함된 grant_id의 원장을 issued→completed로
   CAS 전이해 완료 단계 재실행을 원장 차원에서 막는다.
9. operation 최종 분류 — 모든 target이 결과를 가졌고(pending 없음)
   전원 재조회 검증 통과 시에만 completed. 혼합은 partial, 전원
   실패·미검증은 failed. 전이는 OPERATION_TRANSITIONS 허용 표 +
   version CAS(services.operations.transition_operation)로만 수행 —
   applying→verifying→completed 경로를 거친다.
10. command 종료 — finish_command(fencing_token CAS)로 status='completed'·
    result_ref(본문 payload_sha256 + result_refs + 완료 시각) 기록.
    fence가 그 사이 바뀌었으면 stale_fence — 이미 반영된 target 결과는
    멱등 재제출로 수렴한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from ..ops import recovery_epoch as epoch_ctl
from ..security import hash_token
from ..store.db import Store
from ..store.util import _iso, _now
from .operations import (
    OperationError,
    is_lock_contention_error,
    is_restore_target_row,
    operation_covered_machine_ids,
    shared_dependency_survivors,
    transition_operation,
)
from .writegrants import GRANT_STATE_COMPLETED, GRANT_STATE_ISSUED

logger = logging.getLogger("agentcenter.services.results")

# 단계 결과 status enum — 커넥터 보고값.
STEP_STATUSES = frozenset({"succeeded", "failed", "skipped"})

# remove/disconnect 계열 — 공유 의존성 잔존 검사가 필요한 action.
_SHARED_DEPENDENCY_ACTIONS = frozenset({"remove", "disconnect"})

# operation_targets.status에 기록하는 대상 결과 분류.
TARGET_SUCCEEDED = "succeeded"
TARGET_FAILED = "failed"
TARGET_UNVERIFIED = "unverified"

_MAX_STEPS = 100
_MAX_RESULT_REFS = 100


class ResultsError(Exception):
    """results 도메인 실패 — reason이 라우터의 오류 분류·로그 코드다.

    reason: not_found | stale_fence | connector_revoked | conflict |
    recovery_epoch_mismatch | idempotency_conflict | shared_dependency |
    validation_failed"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _payload_sha256(body: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _resolve_command_context(
    store: Store,
    *,
    command_id: str,
    organization_id: str,
    caller_connector_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """command → (command, target, operation) — writegrants와 동일 규칙."""
    command = store.get_command(command_id)
    if command is None or str(command.get("organization_id") or "") != organization_id:
        raise ResultsError("not_found", "command not found")
    command_connector = str(command.get("connector_id") or "")
    if caller_connector_id and command_connector != caller_connector_id:
        raise ResultsError("not_found", "command not found")
    connector = store.get_connector(command_connector) if command_connector else None
    if connector is not None and connector.get("revoked_at"):
        raise ResultsError("connector_revoked", "connector credential was revoked")
    target = store.get_operation_target(str(command.get("operation_target_id") or ""))
    if target is None or str(target.get("organization_id") or "") != organization_id:
        raise ResultsError("not_found", "command target not found")
    operation = store.get_change_operation(str(target.get("operation_id") or ""))
    if operation is None or str(operation.get("organization_id") or "") != organization_id:
        raise ResultsError("not_found", "operation not found")
    return command, target, operation


def _check_fence(command: dict[str, Any], fencing_token: int) -> None:
    """running + fence 일치 — 결과는 lease 만료만으로는 거부하지 않는다
    (fence가 권위 — 재claim이 fence를 올리면 자연스럽게 stale_fence가 된다).
    finish_command의 fencing_token CAS가 최종 직렬화 지점이다."""
    if str(command.get("status") or "") != "running":
        raise ResultsError("conflict", "command is not running")
    if int(command.get("fencing_token") or 0) != int(fencing_token):
        raise ResultsError("stale_fence", "fencing token does not match current claim")


def _require_int(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ResultsError(
            "validation_failed", f"{field} must be an integer"
        ) from None


def _parse_steps(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ResultsError("validation_failed", "steps must be a non-empty list")
    if len(raw) > _MAX_STEPS:
        raise ResultsError("validation_failed", f"steps exceeds {_MAX_STEPS}")
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ResultsError("validation_failed", "each step must be an object")
        step_key = str(item.get("step_key") or "").strip()
        status = str(item.get("status") or "").strip()
        if not step_key or len(step_key) > 200:
            raise ResultsError("validation_failed", "step.step_key is required")
        if step_key in seen:
            raise ResultsError("validation_failed", f"duplicate step_key: {step_key}")
        seen.add(step_key)
        if status not in STEP_STATUSES:
            raise ResultsError(
                "validation_failed",
                f"step.status must be one of {sorted(STEP_STATUSES)}",
            )
        steps.append(
            {
                "step_key": step_key,
                "status": status,
                "grant_id": str(item.get("grant_id") or "").strip(),
                "detail": str(item.get("detail") or "")[:2000],
                "result_ref": str(item.get("result_ref") or "")[:500],
            }
        )
    return steps


def _parse_hash_block(raw: Any, field: str) -> dict[str, str]:
    """before/after 블록 — {configuration_hash, ref} 정규화."""
    if raw is None:
        return {"configuration_hash": "", "ref": ""}
    if not isinstance(raw, dict):
        raise ResultsError("validation_failed", f"{field} must be an object")
    return {
        "configuration_hash": str(raw.get("configuration_hash") or ""),
        "ref": str(raw.get("ref") or "")[:500],
    }


def _parse_requery(raw: Any) -> dict[str, Any]:
    """재조회 증거 — {configuration_hash, evidence_ref, verified}."""
    if raw is None:
        return {"configuration_hash": "", "evidence_ref": "", "verified": False}
    if not isinstance(raw, dict):
        raise ResultsError("validation_failed", "requery must be an object")
    return {
        "configuration_hash": str(raw.get("configuration_hash") or ""),
        "evidence_ref": str(raw.get("evidence_ref") or "")[:500],
        "verified": raw.get("verified") is True,
    }


def _parse_result_refs(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ResultsError("validation_failed", "result_refs must be a list")
    if len(raw) > _MAX_RESULT_REFS:
        raise ResultsError("validation_failed", f"result_refs exceeds {_MAX_RESULT_REFS}")
    return [str(r)[:500] for r in raw]


def _requery_verified(after: dict[str, str], requery: dict[str, Any]) -> bool:
    """completed 판정의 재조회 증거 요건 — 명령 종료 코드가 아니라
    재조회 해시 일치 + 명시 verified + 증거 참조가 있어야 한다.
    after의 configuration_hash·ref가 모두 비어 있으면 '빈 해시 일치'로
    verified를 위장할 수 있으므로 증거 참조(해시 또는 ref) 하나는
    반드시 non-empty여야 한다(07 §8 재조회 증거)."""
    after_hash = str(after.get("configuration_hash") or "")
    after_ref = str(after.get("ref") or "")
    if not after_hash and not after_ref:
        return False
    return (
        requery.get("verified") is True
        and bool(str(requery.get("evidence_ref") or ""))
        and str(requery.get("configuration_hash") or "") == after_hash
    )


def _verify_grant_refs(
    store: Store,
    *,
    command: dict[str, Any],
    target: dict[str, Any],
    operation: dict[str, Any],
    steps: list[dict[str, Any]],
    fencing_token: int,
    recovery_epoch: int,
    required: bool = True,
) -> list[str]:
    """step.grant_id ↔ (command_id,step_key) 원장 행 검증 — 반환: 유효
    grant_id 목록(skipped 단계 제외).

    authorize-write 원장 우회 차단: skipped가 아닌 모든 step은 grant_id가
    필수이고, 참조된 원장은 ① 해당 (command_id,step_key)의 행,
    ② state='issued'(미소비)·fencing_token·recovery_epoch·plan_hash·
    configuration_hash가 현재 command/target과 일치, ③ expires_at 미경과
    여야 한다. 하나라도 어긋나면 validation_failed — grant 없이
    succeeded를 기록하는 경로를 닫는다(FR-007, 17 §4)."""
    command_id = str(command.get("id") or "")
    is_restore = _is_restore_command(command)
    expected_plan_hash = (
        str(command.get("payload_hash") or "")
        if is_restore
        else str(operation.get("plan_hash") or "")
    )
    expected_config_hash = str(target.get("expected_configuration_hash") or "")
    expected_purpose = "rollback" if is_restore else "apply"
    now_iso = _iso(_now()) or ""
    valid: list[str] = []
    for step in steps:
        if step.get("status") == "skipped":
            continue
        grant_id = str(step.get("grant_id") or "")
        if not grant_id:
            if required:
                raise ResultsError(
                    "validation_failed",
                    f"step {step['step_key']} requires a write grant_id",
                )
            continue
        row = store.get_write_authorization_by_step(command_id, step["step_key"])
        if row is None or str(row.get("id") or "") != grant_id:
            raise ResultsError(
                "validation_failed",
                f"unknown grant_id for step {step['step_key']}",
            )
        if str(row.get("state") or "") != GRANT_STATE_ISSUED:
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} is not issuable "
                f"(state={row.get('state')})",
            )
        if int(row.get("fencing_token") or 0) != int(fencing_token):
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} fence mismatch",
            )
        if int(row.get("recovery_epoch") or 0) != int(recovery_epoch):
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} epoch mismatch",
            )
        if str(row.get("plan_hash") or "") != expected_plan_hash:
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} plan_hash mismatch",
            )
        if str(row.get("purpose") or "") != expected_purpose:
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} purpose mismatch",
            )
        if str(row.get("configuration_hash") or "") != expected_config_hash:
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} configuration mismatch",
            )
        expires_at = str(row.get("expires_at") or "")
        if not expires_at or expires_at <= now_iso:
            raise ResultsError(
                "validation_failed",
                f"grant for step {step['step_key']} has expired",
            )
        valid.append(grant_id)
    return valid


# 커넥터가 제출하는 자유 텍스트 필드 — write_grant 원문·grant 해시·일반
# 시크릿 패턴이 ledger에 영구 저장·API 노출되지 않게 제출 시점에 거부한다
# (07 §8: grant 원문은 응답에만 존재, 17 §4).
_SECRET_LIKE = re.compile(
    r"(?i)(api[_-]?key|secret|password|passwd|access[_-]?token|"
    r"auth[_-]?token|bearer)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
)


def _submitted_strings(
    steps: list[dict[str, Any]],
    before: dict[str, str],
    after: dict[str, str],
    requery: dict[str, Any],
    result_refs: list[str],
) -> list[str]:
    """스캔 대상 문자열 수집 — step detail/result_ref, before/after ref,
    requery evidence_ref, result_refs. grant_id·configuration_hash 같은
    식별자·해시 필드는 비밀이 아니므로 제외한다."""
    values: list[str] = []
    for step in steps:
        values.append(str(step.get("detail") or ""))
        values.append(str(step.get("result_ref") or ""))
    values.append(str(before.get("ref") or ""))
    values.append(str(after.get("ref") or ""))
    values.append(str(requery.get("evidence_ref") or ""))
    values.extend(str(r) for r in result_refs)
    return [v for v in values if v]


def _check_submitted_secrets(
    store: Store,
    *,
    organization_id: str,
    command_id: str,
    steps: list[dict[str, Any]],
    before: dict[str, str],
    after: dict[str, str],
    requery: dict[str, Any],
    result_refs: list[str],
) -> None:
    """제출 필드의 비밀 누출 검사 — 해당 command의 grant 평문·해시 재사용
    또는 일반 시크릿 패턴이면 validation_failed로 거부한다."""
    grant_sha256s: set[str] = set()
    for row in store.list_for_command(organization_id, command_id, limit=500):
        ref = _parse_json_obj(row.get("result_ref"))
        sha = str(ref.get("grant_sha256") or "")
        if sha:
            grant_sha256s.add(sha)
    for value in _submitted_strings(
        steps, before, after, requery, result_refs
    ):
        if _SECRET_LIKE.search(value):
            raise ResultsError(
                "validation_failed",
                "submitted evidence contains a secret-like value",
            )
        if not grant_sha256s:
            continue
        # 평문 grant 재사용 — hash_token(제출값)이 저장 해시와 일치.
        if hash_token(value.strip()) in grant_sha256s:
            raise ResultsError(
                "validation_failed",
                "submitted evidence contains a write grant",
            )
        # grant SHA-256 해시 자체의 재게재.
        if any(sha in value for sha in grant_sha256s):
            raise ResultsError(
                "validation_failed",
                "submitted evidence contains a write grant hash",
            )


def _shared_dependency_survivors(
    store: Store,
    *,
    organization_id: str,
    operation: dict[str, Any],
) -> list[str]:
    """remove/disconnect 대상의 공유 의존성 잔존 머신 — 판정 본체는
    services.operations.shared_dependency_survivors로 이동했다
    (authorize-write·apply dispatch와 같은 검사를 공유, FR-016)."""
    covered = operation_covered_machine_ids(
        store, organization_id, str(operation.get("id") or "")
    )
    return shared_dependency_survivors(store, organization_id, operation, covered)


def _complete_grants(store: Store, grant_ids: list[str]) -> None:
    """결과에 포함된 grant를 issued→completed로 CAS 전이 — 완료 단계의
    재실행을 원장 차원에서 막는다(FR-007). 이미 completed면 멱등 통과,
    reissuing 등 경합 상태는 다음 결과 제출이 재시도한다."""
    for gid in grant_ids:
        row = store.get_write_authorization(gid)
        if row is None or str(row.get("state") or "") == GRANT_STATE_COMPLETED:
            continue
        store.update_write_authorization_state(
            gid,
            expected_state=GRANT_STATE_ISSUED,
            state=GRANT_STATE_COMPLETED,
        )


# operation_targets.status에 기록하는 대상 결과 분류 — 이 집합 밖의
# 상태(pending·applying 등 미보고)는 '결과 미제출'로 간주해 operation
# 최종 분류를 보류한다.
_TARGET_REPORTED = frozenset({TARGET_SUCCEEDED, TARGET_FAILED, TARGET_UNVERIFIED})


def _classify_targets(targets: list[dict[str, Any]]) -> str | None:
    """operation 최종 상태 분류 — None이면 아직 확정하지 않는다.

    - 미보고(pending·applying 등 _TARGET_REPORTED 밖) target이 하나라도
      있으면 None — 다른 명령의 결과를 기다린다.
    - 전원 succeeded(재조회 검증) → 'completed'.
    - 전원 failed/unverified → 'failed'.
    - 혼합 → 'partial'."""
    if not targets:
        return None
    statuses = [str(t.get("status") or "") for t in targets]
    if any(s not in _TARGET_REPORTED for s in statuses):
        return None
    if all(s == TARGET_SUCCEEDED for s in statuses):
        return "completed"
    if all(s in (TARGET_FAILED, TARGET_UNVERIFIED) for s in statuses):
        return "failed"
    return "partial"


def _is_restore_command(command: dict[str, Any]) -> bool:
    """rollback execute가 발행한 복원 command 판별 — action='rollback'."""
    return str(command.get("action") or "") == "rollback"


def _finalize_rollback(
    store: Store,
    *,
    organization_id: str,
    operation_id: str,
    op: dict[str, Any],
) -> str:
    """rollback_pending의 복원 결과 집계 — 복원 target만 분류한다.

    복원 target은 execute가 만든 kind='rollback_target' 행으로, 그
    command는 action='rollback'이다. 원 apply target의 결과는 건드리지
    않는다. 전원 재조회 검증 시에만 rolled_back — 실패·미검증은
    failed/partial로 증거를 보존한다(US2 AC-4, '복구 실패 증거')."""
    targets = store.list_operation_targets(
        organization_id, operation_id=operation_id, limit=1000
    )
    # 복원 행 판별은 result.kind='rollback_target' 마커로 통일한다 —
    # prepare의 plan 대조(_plan_targets_current)와 같은 predicate라
    # 재prepare 후에도 같은 행 집합을 본다.
    restore = [t for t in targets if is_restore_target_row(t)]
    if not restore:
        return str(op.get("status") or "rollback_pending")
    reported = [t for t in restore if str(t.get("status") or "") in _TARGET_REPORTED]
    if len(reported) < len(restore):
        return "rollback_pending"
    if all(str(t.get("status") or "") == TARGET_SUCCEEDED for t in reported):
        final = "rolled_back"
    elif all(
        str(t.get("status") or "") in (TARGET_FAILED, TARGET_UNVERIFIED)
        for t in reported
    ):
        final = "failed"
    else:
        final = "partial"
    try:
        updated = transition_operation(store, op, final)
        return str(updated.get("status") or final)
    except OperationError:
        fresh = store.get_change_operation(operation_id)
        return str((fresh or op).get("status") or "rollback_pending")


def _finalize_operation(
    store: Store,
    *,
    organization_id: str,
    operation_id: str,
) -> str:
    """target 결과 집계 → operation 상태 CAS 전이.

    반환: 최종(또는 현재) operation.status. applying→verifying→completed
    경로를 transition_operation의 허용 표로 강제한다 — 표에 없는 전이는
    OperationError가 나며 호출부가 삼켜 현재 상태를 유지한다.
    rollback_pending은 복원 target의 재조회 증거로 rolled_back/failed/
    partial을 결정한다."""
    op = store.get_change_operation(operation_id)
    if op is None or str(op.get("organization_id") or "") != organization_id:
        return ""
    current = str(op.get("status") or "")
    if current == "rollback_pending":
        return _finalize_rollback(
            store,
            organization_id=organization_id,
            operation_id=operation_id,
            op=op,
        )
    if current not in ("applying", "verifying"):
        return current
    targets = store.list_operation_targets(
        organization_id, operation_id=operation_id, limit=500
    )
    final = _classify_targets(targets)
    if final is None:
        return current
    try:
        if current == "applying" and final == "completed":
            # 정상 경로 applying→verifying→completed — 중간 상태를 거친다.
            op = transition_operation(store, op, "verifying")
        updated = transition_operation(store, op, final)
        return str(updated.get("status") or final)
    except OperationError:
        # 동시 전이·허용 표 위반 — 최신 상태를 다시 읽어 반환한다.
        fresh = store.get_change_operation(operation_id)
        return str((fresh or op).get("status") or current)


def _replay_response(
    store: Store,
    *,
    command: dict[str, Any],
    target: dict[str, Any],
    operation: dict[str, Any],
) -> dict[str, Any]:
    """종료된 command의 동일 본문 재제출 — 저장된 결과를 재생한다."""
    stored = _parse_json_obj(command.get("result_ref"))
    return {
        "command_id": str(command.get("id") or ""),
        "status": str(command.get("status") or ""),
        "operation_id": str(operation.get("id") or ""),
        "operation_status": str(operation.get("status") or ""),
        "operation_target_id": str(target.get("id") or ""),
        "target_status": str(target.get("status") or ""),
        "grant_ids": list(stored.get("grant_ids") or []),
        "performed_at": str(stored.get("finished_at") or ""),
        "replayed": True,
    }


def submit_results(
    store: Store,
    settings: Any,
    *,
    command_id: str,
    organization_id: str,
    caller_connector_id: str = "",
    body: dict[str, Any],
) -> dict[str, Any]:
    """POST /commands/{id}/results 본체.

    반환: {"command_id","status","operation_id","operation_status",
    "operation_target_id","target_status","replayed"}. 실패는
    ResultsError."""
    command, target, operation = _resolve_command_context(
        store,
        command_id=command_id,
        organization_id=organization_id,
        caller_connector_id=caller_connector_id,
    )
    # 체크 시점에 제어 저장소 재조회 — settings 스냅샷은 복원 후 bump를 놓친다.
    current_epoch = int(epoch_ctl.current_epoch(settings) or 1)
    if int(command.get("recovery_epoch") or 0) != current_epoch:
        raise ResultsError(
            "recovery_epoch_mismatch",
            "command recovery_epoch does not match the current server epoch",
        )

    # ---- 멱등 — 종료된 command는 본문 해시로 replay/conflict 판정 ----
    payload_sha = _payload_sha256(body)
    command_status = str(command.get("status") or "")
    if command_status != "running":
        stored = _parse_json_obj(command.get("result_ref"))
        stored_sha = str(stored.get("payload_sha256") or "")
        if stored_sha and stored_sha == payload_sha:
            return _replay_response(
                store, command=command, target=target, operation=operation
            )
        raise ResultsError(
            "idempotency_conflict",
            "command already finished with a different result payload",
        )

    # ---- fence ----
    fencing_token = _require_int(body.get("fencing_token"), "fencing_token")
    _check_fence(command, fencing_token)

    # ---- 본문 구조 ----
    steps = _parse_steps(body.get("steps"))
    before = _parse_hash_block(body.get("before"), "before")
    after = _parse_hash_block(body.get("after"), "after")
    requery = _parse_requery(body.get("requery"))
    result_refs = _parse_result_refs(body.get("result_refs"))
    verified = _requery_verified(after, requery)

    # ---- 공유 의존성 — 거부하되 wedge시키지 않는다 ----
    # remove/disconnect의 잔존 공유 의존성이 있으면 이 결과를 succeeded로
    # 믿을 수 없다. 예전에는 409만 반환하고 command를 running으로 둬
    # operation이 영구 applying에 갇혔다 — 이제 target을 unverified로,
    # command를 failed로 분류해 operation 최종 분류가 진행되게 한 뒤
    # shared_dependency 오류를 반환한다(증거는 거부, 상태는 수렴).
    # 복원 command(action='rollback')는 삭제가 아니라 되돌리기라 제외.
    # 공유 의존성이 있는 op은 authorize-write도 차단돼 grant를 받을 수
    # 없으므로, 차단 경로에서는 grant_id 필수를 면제한다 — 그렇지 않으면
    # 결과 제출이 영구 422로 wedge된다.
    action = str(operation.get("action") or command.get("action") or "")
    blocked_reason = ""
    blocked_survivors: list[str] = []
    if action in _SHARED_DEPENDENCY_ACTIONS and not _is_restore_command(command):
        blocked_survivors = _shared_dependency_survivors(
            store, organization_id=organization_id, operation=operation
        )
        if blocked_survivors:
            blocked_reason = "shared_dependency"

    # ---- grant 참조 검증(필수·상태·fence·plan·만료) + 비밀 누출 검사 ----
    grant_ids = _verify_grant_refs(
        store,
        command=command,
        target=target,
        operation=operation,
        steps=steps,
        fencing_token=fencing_token,
        recovery_epoch=current_epoch,
        required=not blocked_reason,
    )
    _check_submitted_secrets(
        store,
        organization_id=organization_id,
        command_id=command_id,
        steps=steps,
        before=before,
        after=after,
        requery=requery,
        result_refs=result_refs,
    )

    # ---- 대상 결과 분류·저장 ----
    any_failed = any(s["status"] == "failed" for s in steps)
    any_succeeded = any(s["status"] == "succeeded" for s in steps)
    if blocked_reason:
        # 공유 의존성 차단 — 재조회 '검증됨' 주장을 받아들이지 않는다.
        verified = False
        target_status = TARGET_UNVERIFIED
    elif verified:
        target_status = TARGET_SUCCEEDED
    elif any_failed or not any_succeeded:
        target_status = TARGET_FAILED
    else:
        target_status = TARGET_UNVERIFIED
    command_end = "failed" if blocked_reason else "completed"

    performed_at = _iso(_now()) or ""
    result_payload = {
        "command_id": command_id,
        "fencing_token": fencing_token,
        "steps": steps,
        "before": before,
        "after": after,
        "requery": requery,
        "verified": verified,
        "grant_ids": grant_ids,
        "result_refs": result_refs,
        "performed_at": performed_at,
    }
    if blocked_reason:
        result_payload["blocked_reason"] = blocked_reason
        result_payload["survivor_machine_ids"] = blocked_survivors
    is_restore = _is_restore_command(command)
    if is_restore:
        result_payload["phase"] = "rollback"
    # 복원 target은 생성 시 result에 kind/source_target_id 마커를 담고
    # 있다 — 결과 반영 시 마커를 보존하기 위해 기존 result 위에 병합한다
    # (원 apply target은 result를 그대로 교체 — apply 결과는 단일 phase).
    existing_result = _parse_json_obj(target.get("result"))
    if is_restore or existing_result.get("kind") == "rollback_target":
        result_payload = {**existing_result, **result_payload}

    # ---- command 종료 CAS — result_ref에 본문 해시·결과 참조·시각 ----
    result_ref = json.dumps(
        {
            "payload_sha256": payload_sha,
            "result_refs": result_refs,
            "grant_ids": grant_ids,
            "finished_at": performed_at,
            "end_status": command_end,
        },
        ensure_ascii=False,
        sort_keys=True,
    )

    # ---- 원자 반영: fence CAS를 포함한 모든 쓰기를 단일 tx로 ----
    # 검증(읽기)과 커밋 사이에 재claim·cancel이 끼어들면 finish_command의
    # fencing_token CAS가 실패해 전체가 롤백된다 — target 결과·grant 완료·
    # operation 전이가 '커밋됐는데 command는 running'인 모순 상태로
    # 남지 않는다(동시 제출 패자의 target write 잔존 차단).
    # 잠금 순서는 command→target→grant→operation — cancel_operation의
    # tx(command→grant→operation)와 같은 순서를 따라 PG 다중 인스턴스
    # deadlock을 피한다(spec 003 fix-diff R2). finish_command를 tx 첫
    # 문장으로 옮겨도 fence CAS의 원자성은 동일하다 — 실패 시 전체
    # 롤백이라 부분 커밋은 없다.
    try:
        with store.tx():
            finished = store.finish_command(
                command_id,
                fencing_token=fencing_token,
                status=command_end,
                result_ref=result_ref,
            )
            if not finished:
                # 그 사이 재claim·종료됨 — fence CAS가 최종 방어선.
                # tx 전체가 롤백돼 target/grant/operation 변경도 남지 않는다.
                raise ResultsError(
                    "stale_fence", "command fence changed during result submission"
                )

            updated_target = store.update_operation_target_status(
                str(target.get("id") or ""),
                status=target_status,
                before_ref=before.get("ref") or None,
                after_ref=after.get("ref") or None,
                result=result_payload,
            )
            if updated_target is None:
                raise ResultsError("not_found", "operation target not found")

            _complete_grants(store, grant_ids)
            # command 종결 — 결과에 소비되지 않은 issued/reissuing grant를
            # revoked로 수렴시킨다(R5: step 생략·skipped 보고의 grant 잔류
            # 차단 — '발급됐지만 이 command로는 사용 불가'를 원장에 명시).
            # 단일 UPDATE라 동시 재발급·소비 CAS와 원자적으로 직렬화된다.
            revoked = store.revoke_unfinished_write_authorizations(
                organization_id, command_id
            )
            if revoked:
                logger.info(
                    "command %s finished with %d unconsumed grants revoked",
                    command_id,
                    revoked,
                )

            # fence 재확인 — finish_command를 tx 앞으로 옮긴 대가로
            # 'target/grant 쓰기 도중 fence 변경' 창이 생겼다. command 행은
            # finish_command의 UPDATE가 커밋까지 잠그므로 PG/실제 경합에서는
            # 중간 변경이 불가하지만, 같은 연결의 직접 UPDATE(테스트의
            # 결정적 경합 재현 등)를 잡기 위해 커밋 전 토큰을 재대조한다.
            # 다르면 전체 롤백 — finish_command 포함 아무것도 남지 않는다.
            fence_now = store.get_command(command_id)
            if fence_now is None or int(
                fence_now.get("fencing_token") or 0
            ) != int(fencing_token):
                raise ResultsError(
                    "stale_fence",
                    "command fence changed during result submission",
                )

            # ---- operation 최종 분류 (pending target이 남아 있으면 보류) ----
            operation_status = (
                _finalize_operation(
                    store,
                    organization_id=organization_id,
                    operation_id=str(operation.get("id") or ""),
                )
                or str(operation.get("status") or "")
            )
    except Exception as e:
        if is_lock_contention_error(e):
            # PG deadlock(40P01)·SQLite busy — tx는 롤백됐다. 409로
            # 변환해 커넥터 재시도에 맡긴다(대상 결과는 미반영).
            raise ResultsError(
                "conflict", "concurrent modification deadlock — retry results"
            ) from e
        raise

    if blocked_reason:
        # 상태는 이미 failed/unverified로 수렴 커밋됐다 — 증거 제출만
        # 거부한다(동일 본문 재제출은 result_ref 해시 replay로 200 수렴).
        raise ResultsError(
            blocked_reason,
            "asset version is still installed on machines outside this operation",
        )

    logger.info(
        "command results recorded command=%s op=%s target=%s fence=%s "
        "target_status=%s operation_status=%s verified=%s",
        command_id,
        operation.get("id"),
        target.get("id"),
        fencing_token,
        target_status,
        operation_status,
        verified,
    )
    return {
        "command_id": command_id,
        "status": command_end,
        "operation_id": str(operation.get("id") or ""),
        "operation_status": operation_status,
        "operation_target_id": str(target.get("id") or ""),
        "target_status": target_status,
        "grant_ids": grant_ids,
        "performed_at": performed_at,
        "replayed": False,
    }
