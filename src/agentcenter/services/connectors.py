"""커넥터 등록(enrollment)·credential 발급·철회 서비스.

07_DB §3(connectors/connector_enrollments), 06_API §1.2/§2, FR-006~FR-008.

- 등록 토큰: 머신에 고정된 10분 만료 일회용 토큰. 원문은 발급 응답에
  1회만 반환하고 DB에는 SHA-256 해시만 저장한다. machine_id 없이
  발급하면 미바인딩 토큰 — enroll 시 클라이언트가 보고한 표시용
  메타데이터(machine.name/os)로 서버가 머신 행을 자동 생성한다
  (spec 009, contracts/self-enroll.md).
- enroll: 토큰 해시로 store.consume_connector_enrollment을 호출해
  원자적 1회 소비(만료·재사용은 store CAS가 차단)를 수행한 뒤
  new_api_key() credential을 발급한다. credential 원문도 1회만 반환하고
  해시만 connectors.credential_hash에 저장한다. 미바인딩 토큰의
  machine 페이로드가 잘못되면 EnrollMachineError를 던지고 tx가
  롤백돼 토큰은 소비되지 않는다 — 클라이언트가 수정해 재시도 가능.
- 철회: 조직 스코프 검증 후 store.revoke_connector — 다른 조직의
  connector_id를 알아도 철회할 수 없다(404 의미로 None 반환).
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, timedelta
from typing import Any

from ..ops import recovery_epoch as epoch_ctl
from ..security import hash_token, new_api_key
from ..store.db import Store
from ..store.util import _dt, _now

ENROLLMENT_TTL_MINUTES = 10

logger = logging.getLogger("agentcenter.services.connectors")

# install key 평문 형식 — `acik_` 접두로 식별(일회용 토큰 `ac_`와 구분은
# 저장소 해시라 의미 없지만 운영자가 원문을 볼 때 구분용).
INSTALL_KEY_PREFIX = "acik_"
# ttl_days=None → 무기한 키. 상한은 두지 않는다 — 폐기는 revoked_at이 담당.
INSTALL_KEY_MAX_TTL_DAYS = 3650
INSTALL_KEY_MAX_USES = 100000

# enroll machine 메타데이터 검증 한계 — contracts/self-enroll.md·
# data-model.md "검증 규칙" (name 1~128자, os ≤64자, 제어문자 제거).
MACHINE_NAME_MAX = 128
MACHINE_OS_MAX = 64
# 자동 생성 머신 이름이 최대 길이를 넘지 않도록 접미("-"+random6=7자)를
# 뺀 기본 이름 상한.
_MACHINE_NAME_BASE_MAX = MACHINE_NAME_MAX - 7
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


class EnrollMachineError(ValueError):
    """미바인딩 등록 토큰의 machine 페이로드 검증 실패.

    field는 라우터가 422 details.field로 매핑하는 요청 필드 경로
    (machine / machine.name / machine.os / machine.fingerprint)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def issue_enrollment(
    store: Store,
    organization_id: str,
    machine_id: str | None,
    *,
    created_by: str = "",
    ttl_minutes: int = ENROLLMENT_TTL_MINUTES,
) -> tuple[str, dict[str, Any]]:
    """등록 토큰 발급 — (평문 토큰, enrollment 행) 반환.

    평문 토큰은 이 반환값에만 존재한다. DB의 connector_enrollments에는
    hash_token(token)만 저장되며, 소비 시 만료·1회 사용이 store에서
    원자적으로 강제된다. machine_id=None이면 미바인딩 토큰 — enroll 시
    머신 행이 자동 생성된다(contracts/self-enroll.md)."""
    token = secrets.token_urlsafe(32)
    row = store.create_connector_enrollment(
        organization_id,
        machine_id,
        hash_token(token),
        ttl_minutes=ttl_minutes,
        created_by=created_by,
    )
    return token, row


def _clean_machine_text(value: str) -> str:
    """제어문자 제거 + 앞뒤 공백 정리 — machine.name/os는 표시용
    메타데이터이므로 권한·스코프 판정에는 쓰지 않는다(계약 보안 불변식)."""
    return _CONTROL_CHARS_RE.sub("", value).strip()


MACHINE_FINGERPRINT_MAX = 128
MACHINE_RETIREMENT_REASON = "stale_duplicate_reenroll"
_CROSS_ORG_STALE_AFTER = timedelta(days=7)


def _machine_meta(machine: Any) -> tuple[str, str, str]:
    """미바인딩 enroll의 machine 페이로드 검증·정규화 → (name, os, fingerprint).

    계약(contracts/self-enroll.md): machine.name 1~128자·machine.os
    ≤64자 필수, 제어문자는 제거한다. fingerprint는 선택 — 제공 시
    ≤128자의 문자열이며 동일 값이 이미 등록된 머신 행을 재사용하게 한다.
    위반 시 EnrollMachineError — machine 자체가 없으면 field=machine.name
    (계약 명시)."""
    if machine is None:
        raise EnrollMachineError("machine.name", "machine.name is required")
    if not isinstance(machine, Mapping):
        raise EnrollMachineError("machine", "machine must be an object")
    raw_name = machine.get("name")
    if not isinstance(raw_name, str):
        raise EnrollMachineError("machine.name", "machine.name is required")
    name = _clean_machine_text(raw_name)
    if not name or len(name) > MACHINE_NAME_MAX:
        raise EnrollMachineError("machine.name", f"machine.name must be 1-{MACHINE_NAME_MAX} chars")
    raw_os = machine.get("os")
    if raw_os is None:
        raise EnrollMachineError("machine.os", "machine.os is required")
    if not isinstance(raw_os, str):
        raise EnrollMachineError("machine.os", "machine.os must be a string")
    os_name = _clean_machine_text(raw_os)
    if len(os_name) > MACHINE_OS_MAX:
        raise EnrollMachineError("machine.os", f"machine.os must be <= {MACHINE_OS_MAX} chars")
    raw_fp = machine.get("fingerprint")
    if raw_fp is not None and not isinstance(raw_fp, str):
        raise EnrollMachineError("machine.fingerprint", "machine.fingerprint must be a string")
    fingerprint = _clean_machine_text(raw_fp or "")
    if len(fingerprint) > MACHINE_FINGERPRINT_MAX:
        raise EnrollMachineError(
            "machine.fingerprint",
            f"machine.fingerprint must be <= {MACHINE_FINGERPRINT_MAX} chars",
        )
    return name, os_name, fingerprint


def _unique_machine_name(store: Store, organization_id: str, name: str) -> str:
    """조직 내 같은 표시명 머신이 있으면 '<name>-<random6>' 접미를 단다.

    machines.name에는 UNIQUE 제약이 없다 — 이름은 표시용이고 식별자는
    id다(계약). 충돌이 계속돼도 표시명이므로 마지막 후보를 그대로 쓴다."""
    candidate = name
    for _ in range(5):
        if store.get_machine_by_name(organization_id, candidate) is None:
            return candidate
        suffix = secrets.token_hex(3)  # random6 — hex 6자
        candidate = f"{name[:_MACHINE_NAME_BASE_MAX]}-{suffix}"
    return candidate


def _reuse_machine_for_owner(
    store: Store, existing: dict[str, Any], owner_user_id: str
) -> dict[str, Any]:
    """fingerprint가 같은 기존 머신을 소유자 규칙에 맞게 재사용한다.

    owner 도입 전 레거시 행(owner='')은 이번 등록 주체를 소유자로 이어받는다.
    이미 다른 사용자 소유면 덮어쓰지 않고 거부한다. CAS 실패 뒤에는 최신
    owner를 다시 읽는다 — 동시 요청이 같은 owner를 먼저 기록한 경우는
    충돌이 아니다."""
    machine = existing
    for _ in range(3):
        machine_id = str(machine["id"])
        machine_owner = str(machine.get("owner_user_id") or "")
        if machine_owner == owner_user_id:
            return machine
        if machine_owner or not owner_user_id:
            break
        updated = store.update_machine(
            machine_id,
            expected_version=int(machine.get("version") or 0),
            owner_user_id=owner_user_id,
        )
        if updated is not None:
            logger.info("enroll claimed ownerless machine %s", machine_id)
            return updated
        latest = store.get_machine(machine_id)
        if latest is None:
            break
        machine = latest
    raise EnrollMachineError("machine.fingerprint", "machine owner differs from enrollment owner")


def _machines_matching_fingerprint(
    store: Store, organization_id: str, fingerprint: str
) -> list[dict[str, Any]]:
    """등록 fingerprint와 같은 물리 장치로 확신할 수 있는 조직 내부 머신들.

    1순위는 machines.fingerprint의 직접 바인딩이고, 2순위는 fingerprint가
    아직 비어 있는 레거시 머신에 바인딩된 connector가 상태 보고로 같은
    하드웨어 fingerprint를 증명한 경우다. hostname은 여기에 쓰지 않는다 —
    조직 내 서로 다른 PC가 같은 이름을 가질 수 있어 identity 근거가 되지
    못한다."""
    by_id: dict[str, dict[str, Any]] = {}
    for row in store.list_machines_by_fingerprint(organization_id, fingerprint):
        by_id[str(row["id"])] = row
    for row in store.list_legacy_machines_by_reported_fingerprint(organization_id, fingerprint):
        by_id.setdefault(str(row["id"]), row)
    # 직접 바인딩(fingerprint 채워진 행)이 레거시(상태 보고 매칭)보다 먼저 —
    # 중복 정리 때 강한 바인딩의 데이터가 산다.
    return sorted(
        by_id.values(),
        key=lambda row: (
            str(row.get("fingerprint") or "") == "",
            str(row.get("created_at") or ""),
            str(row.get("id") or ""),
        ),
    )


def _validate_replacement_owner(existing: dict[str, Any], owner_user_id: str) -> None:
    """다른 사용자 소유 머신은 재등록 fingerprint 일치만으로 retirement하지 않는다."""
    machine_owner = str(existing.get("owner_user_id") or "")
    if machine_owner and machine_owner != owner_user_id:
        raise EnrollMachineError(
            "machine.fingerprint", "machine owner differs from enrollment owner"
        )


def _principal_user_id(actor_principal: str) -> str:
    """`user:<id>` principal에서 사용자 id만 추출 — 다른 principal은 빈 값."""
    return actor_principal[5:] if actor_principal.startswith("user:") else ""


def _active_member_user(store: Store, organization_id: str, actor_principal: str) -> str:
    """user principal이 현재 조직 active 멤버면 id, 아니면 빈 값."""
    user_id = _principal_user_id(actor_principal)
    if not user_id:
        return ""
    member = store.get_membership(organization_id, user_id)
    if store.get_user_by_id(user_id) and member and member.get("status") == "active":
        return user_id
    return ""


def _active_operator(store: Store, organization_id: str, user_id: str) -> bool:
    """현재 활성 조직에서 실제 operator 권한을 행사할 수 있는 사용자인지 확인."""
    org = store.get_organization(organization_id)
    member = store.get_membership(organization_id, user_id)
    return bool(
        org
        and str(org.get("status") or "active") == "active"
        and store.get_user_by_id(user_id)
        and member
        and member.get("status") == "active"
        and member.get("role") == "operator"
    )


def _audit_actor(owner_user_id: str, actor_principal: str) -> tuple[str, str]:
    actor_type = "user" if owner_user_id else "system"
    actor_id = owner_user_id or "enrollment"
    if actor_principal.startswith("user:") and actor_principal[5:]:
        actor_type, actor_id = "user", actor_principal[5:]
    elif actor_principal == "api_key":
        actor_type, actor_id = "api_key", "api_key"
    return actor_type, actor_id


def _fingerprint_evidence(row: Mapping[str, Any]) -> str:
    if str(row.get("fingerprint") or ""):
        return "direct_machine_fingerprint"
    return "legacy_credential_reported_fingerprint"


def _audit_machine_retirement(
    store: Store,
    row: Mapping[str, Any],
    *,
    replaced_by_machine_id: str,
    target_organization_id: str,
    fingerprint: str,
    scope: str,
    result: Mapping[str, Any],
    owner_user_id: str,
    actor_principal: str,
    enrollment_kind: str,
    enrollment_id: str,
) -> None:
    """retire 감사 — raw fingerprint와 cross-org 상대 테넌트 식별자는 남기지 않는다."""
    actor_type, actor_id = _audit_actor(owner_user_id, actor_principal)
    details = {
        "machine_id": str(row.get("id") or ""),
        "scope": scope,
        "evidence": _fingerprint_evidence(row),
        "fingerprint_sha256": hashlib.sha256(fingerprint.encode()).hexdigest(),
        "revoked_connectors": int(result.get("revoked_connectors") or 0),
        "consumed_enrollments": int(result.get("consumed_enrollments") or 0),
        "enrollment_kind": enrollment_kind,
    }
    if scope == "same_org":
        # 같은 조직 내부 정리에서는 winner/enrollment id가 테넌트 경계를
        # 넘지 않으므로 운영 추적을 위해 그대로 남긴다. cross-org에서는
        # retire된 조직의 operator에게 상대 조직의 내부 식별자를 공개하지 않는다.
        details.update(
            {
                "replaced_by_machine_id": replaced_by_machine_id,
                "target_organization_id": target_organization_id,
                "enrollment_id": enrollment_id,
            }
        )
    store.audit(
        str(row.get("organization_id") or ""),
        actor_type,
        actor_id,
        "machine_retired_on_enroll",
        details,
        reason=MACHINE_RETIREMENT_REASON,
    )


def _retire_machine_and_audit(
    store: Store,
    row: Mapping[str, Any],
    *,
    replaced_by_machine_id: str,
    target_organization_id: str,
    fingerprint: str,
    scope: str,
    owner_user_id: str,
    actor_principal: str,
    enrollment_kind: str,
    enrollment_id: str,
) -> bool:
    """tombstone + 감사 공통 경로. 이미 retire됐거나 동시 삭제면 False."""
    machine_id = str(row.get("id") or "")
    result = store.retire_machine(
        machine_id,
        reason=MACHINE_RETIREMENT_REASON,
        replaced_by_machine_id=replaced_by_machine_id,
    )
    if result is None or result.get("already_retired"):
        return False
    _audit_machine_retirement(
        store,
        row,
        replaced_by_machine_id=replaced_by_machine_id,
        target_organization_id=target_organization_id,
        fingerprint=fingerprint,
        scope=scope,
        result=result,
        owner_user_id=owner_user_id,
        actor_principal=actor_principal,
        enrollment_kind=enrollment_kind,
        enrollment_id=enrollment_id,
    )
    logger.info("enroll retired duplicate machine %s scope=%s", machine_id, scope)
    return True


def _timestamp_is_recent(value: Any, cutoff: Any) -> bool:
    """활동 시각이 cutoff 이후면 True — 파싱 불가/미래 시각은 fail-safe로 최신 취급."""
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = _dt(value)
    except ValueError:
        return True
    if parsed is None:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed > cutoff


def _machine_is_cross_org_stale(
    store: Store, row: Mapping[str, Any], *, now: Any | None = None
) -> bool:
    """cross-org retirement의 7일 비활성 증거.

    머신 row 자체가 최근 만들어졌거나 갱신됐으면 살아있는 운영 대상으로 본다.
    활성 connector가 없으면 오래된 row는 stale이고, 있으면 생성/heartbeat/
    상태 보고/런타임 관측 중 하나라도 최근이면 stale이 아니다."""
    cutoff = (now or _now()) - _CROSS_ORG_STALE_AFTER
    machine_id = str(row.get("id") or "")
    organization_id = str(row.get("organization_id") or "")
    if _timestamp_is_recent(row.get("created_at"), cutoff) or _timestamp_is_recent(
        row.get("updated_at"), cutoff
    ):
        return False
    connectors = store.list_connectors_for_machine(organization_id, machine_id)
    for connector in connectors:
        if connector.get("revoked_at"):
            continue
        if any(
            _timestamp_is_recent(connector.get(field), cutoff)
            for field in (
                "created_at",
                "last_seen_at",
                "collector_status_at",
                "runtime_observed_at",
            )
        ):
            return False
    # heartbeat만 끊겨도 인벤토리/이벤트/스킬/usage/op 결과가 계속 오는
    # 수집기는 살아있다. connector 최신 시각만 보면 이런 활성 머신을
    # cross-org cleanup으로 오인해 폐기할 수 있다.
    if store.machine_has_activity_since(organization_id, machine_id, cutoff.isoformat()):
        return False
    return True


def _machines_matching_fingerprint_all_orgs(store: Store, fingerprint: str) -> list[dict[str, Any]]:
    """cross-org 내부 스캔 — direct 바인딩 우선, legacy credential 증거 보조."""
    by_id: dict[str, dict[str, Any]] = {}
    for row in store.list_machines_by_fingerprint_all_orgs(fingerprint):
        by_id[str(row["id"])] = row
    for row in store.list_legacy_machines_by_reported_fingerprint_all_orgs(fingerprint):
        by_id.setdefault(str(row["id"]), row)
    return sorted(
        by_id.values(),
        key=lambda row: (
            str(row.get("fingerprint") or "") == "",
            str(row.get("created_at") or ""),
            str(row.get("id") or ""),
        ),
    )


def live_cross_org_fingerprint_matches(
    store: Store,
    organization_id: str,
    fingerprint: str,
    actor_principal: str,
    *,
    viewer_principal: str = "",
) -> list[dict[str, str]]:
    """다른 조직 live fingerprint 일치 조직을 반환한다 — 비파괴 wrong-org 신호용.

    증거 스캔은 machine-identity-v1과 같은 direct/legacy fingerprint 규칙을
    사용한다. 반환값은 조직 id/name뿐이며 raw fingerprint·machine id는 포함하지
    않는다. actor(등록 주체)와 viewer(응답을 보는 주체)가 모두 대상 조직과
    일치 조직의 active operator일 때만 노출한다. viewer를 생략하면 bearer
    enrollment credential에 위임된 actor 권한만으로 건수 신호를 만들 수 있다."""
    fingerprint = str(fingerprint or "")
    actor_user_id = _principal_user_id(actor_principal)
    if not fingerprint or not actor_user_id:
        return []
    if viewer_principal:
        viewer_user_id = _principal_user_id(viewer_principal)
        if not viewer_user_id:
            return []
    else:
        viewer_user_id = actor_user_id
    user_ids = {actor_user_id, viewer_user_id}
    if any(not _active_operator(store, organization_id, user_id) for user_id in user_ids):
        return []
    matches: dict[str, dict[str, str]] = {}
    for row in _machines_matching_fingerprint_all_orgs(store, fingerprint):
        row_org = str(row.get("organization_id") or "")
        if not row_org or row_org == organization_id or row_org in matches:
            continue
        if any(not _active_operator(store, row_org, user_id) for user_id in user_ids):
            continue
        org = store.get_organization(row_org)
        if org is None:
            continue
        matches[row_org] = {
            "organization_id": row_org,
            "organization_name": str(org.get("name") or row_org),
        }
    return sorted(
        matches.values(),
        key=lambda item: (item["organization_name"].lower(), item["organization_id"]),
    )


def device_enrollment_cross_org_matches(
    store: Store,
    user_code: str,
    organization_id: str,
    actor_principal: str,
) -> list[dict[str, str]]:
    """device enrollment row의 fingerprint로 wrong-org 신호를 계산한다.

    승인 전에는 현재 운영자가 곧 등록 주체다. 승인 후에는 approved_by가 등록
    주체지만, 현재 조회 주체도 같은 조직의 operator가 아니면 노출하지 않는다 —
    다른 운영자에게 승인자의 cross-org 정보를 대신 보여 주지 않기 위함이다."""
    canonical = normalize_user_code(user_code)
    if not canonical:
        return []
    row = store.get_device_enrollment_by_user_code(canonical)
    if row is None:
        return []
    enrolling_principal = str(row.get("approved_by") or "") or actor_principal
    return live_cross_org_fingerprint_matches(
        store,
        organization_id,
        str(row.get("fingerprint") or ""),
        enrolling_principal,
        viewer_principal=actor_principal,
    )


def _lock_machine_rows_in_order(store: Store, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """후보 machine row를 (organization_id,id) 순으로 FOR UPDATE한다.

    조직 id를 먼저 놓으면 대상 조직보다 뒤에 정렬되는 후보의 잠금을 winner
    확정 후로 미룰 수 있다 — insert-race로 뒤늦게 발견되는 같은 조직 winner도
    전역 순서를 깨지 않고 그 사이에 끼워 넣을 수 있다."""
    locked_rows: list[dict[str, Any]] = []
    for row in sorted(
        rows,
        key=lambda item: (
            str(item.get("organization_id") or ""),
            str(item.get("id") or ""),
        ),
    ):
        locked = store.get_machine_for_update(str(row.get("id") or ""))
        if locked is not None:
            locked_rows.append(locked)
    return locked_rows


def _retire_cross_org_duplicates(
    store: Store,
    *,
    target_organization_id: str,
    winner_machine_id: str,
    fingerprint: str,
    owner_user_id: str,
    actor_principal: str,
    enrollment_kind: str,
    enrollment_id: str,
    prelocked_rows: list[dict[str, Any]],
) -> list[str]:
    """조건을 모두 만족하는 stale cross-org 중복만 tombstone한다.

    사용자 principal이 양쪽 조직의 현재 operator가 아니거나, 다른 사용자 소유거나,
    최근 활동이 있으면 아무 것도 하지 않는다. 정책 실패는 조용한 skip이다 —
    enroll 응답·오류로 어느 조직이 fingerprint에 일치했는지 새지 않게 한다.
    rows는 호출부가 same-org 후보와 합쳐 (organization_id,id) 전역 순서를
    지켜 미리 잠근 최신 행이어야 한다 — 조직마다 반대 순서로 FOR UPDATE를
    잡는 PG 데드락을 피하기 위함이다."""
    actor_user_id = _principal_user_id(actor_principal)
    if not actor_user_id or not _active_operator(store, target_organization_id, actor_user_id):
        return []
    retired: list[str] = []
    for locked in prelocked_rows:
        row_org = str(locked.get("organization_id") or "")
        machine_id = str(locked.get("id") or "")
        if row_org == target_organization_id or machine_id == winner_machine_id:
            continue
        if not _active_operator(store, row_org, actor_user_id):
            continue
        machine_owner = str(locked.get("owner_user_id") or "")
        if machine_owner and machine_owner != actor_user_id:
            continue
        if not _machine_is_cross_org_stale(store, locked):
            continue
        if _retire_machine_and_audit(
            store,
            locked,
            replaced_by_machine_id=winner_machine_id,
            target_organization_id=target_organization_id,
            fingerprint=fingerprint,
            scope="cross_org",
            owner_user_id=owner_user_id,
            actor_principal=actor_principal,
            enrollment_kind=enrollment_kind,
            enrollment_id=enrollment_id,
        ):
            retired.append(machine_id)
    return retired


def _create_self_enrolled_machine(
    store: Store,
    organization_id: str,
    name: str,
    os_name: str,
    fingerprint: str = "",
    owner_user_id: str = "",
    actor_principal: str = "",
    enrollment_kind: str = "",
    enrollment_id: str = "",
) -> dict[str, Any]:
    """미바인딩 enroll의 머신 자동 생성 — org는 토큰의 organization_id만
    사용한다(클라이언트가 보낸 org 주장은 받지 않는다 — 계약 보안 불변식).
    machine.name/os는 표시용 메타데이터로 권한·스코프 근거가 아니다.

    fingerprint가 있고 같은 장치로 확정되는 머신이 이미 있으면 그 행을
    재사용한다 — 번역·검토 결정·인벤토리 같은 머신 스코프 생성 데이터는
    재설치를 겪어도 조직의 자산이므로 보존한다. split-brain 방지는 행
    삭제가 아니라 기존 커넥터 전량 폐기로 달성한다 — 재등록 후 살아있는
    credential은 방금 발급된 것뿐이고 live 머신 행은 fingerprint당 1개다.
    UNIQUE 도입 전의 레거시 중복 행은 가장 오래된 행만 남기고 나머지는
    tombstone으로 retire해 이력을 보존한다. cross-org stale 중복은
    machine-identity-v1의 operator-in-both-orgs 조건에서만 retire한다.
    다른 사용자 소유 머신은 재사용하지 않고 거부한다. fingerprint는
    클라이언트 주장값이지만 enroll 토큰/설치 키 소지가 신뢰 경계이며,
    API는 fingerprint를 외부에 반환하지 않는다."""
    retired_duplicate_ids: list[str] = []
    reused_existing: dict[str, Any] | None = None
    cross_org_rows: list[dict[str, Any]] = []
    postcreate_cross_scan_rows: list[dict[str, Any]] = []
    if fingerprint:
        # PG에서는 같은 fingerprint의 enroll 트랜잭션을 먼저 직렬화한다.
        # row lock의 (organization_id,id) 순서는 그대로 유지하지만,
        # insert-race winner처럼 스캔 시점에 존재하지 않던 row까지 순서
        # 증명에 포함시킬 필요는 이 lock으로 사라진다. SQLite는 BEGIN
        # IMMEDIATE가 같은 직렬화를 제공하므로 store 메서드가 no-op이다.
        store.lock_machine_fingerprint_for_enrollment(fingerprint)
        existing_rows = _machines_matching_fingerprint(store, organization_id, fingerprint)
        # cross-org 정리가 가능한 user principal이면 후보를 전역
        # (organization_id,id) 순으로 잠근다. 대상 조직보다 뒤에 정렬되는
        # 조직의 row는 winner 생성/확정 뒤에 잠근다 — insert-race로 뒤늦게
        # 발견되는 같은 조직 winner도 전역 순서를 깨지 않고 끼워 넣기 위해서다.
        # operator가 아니면 cross-org 스캔 자체를 하지 않아 핫패스 비용을 줄인다.
        actor_user_id = _principal_user_id(actor_principal)
        cross_scan_rows: list[dict[str, Any]] = []
        if actor_user_id and _active_operator(store, organization_id, actor_user_id):
            raw_cross_rows = _machines_matching_fingerprint_all_orgs(store, fingerprint)
            # 어차피 권한 부족으로 skip할 조직의 row는 잠그지 않는다 — 핫패스의
            # 락 범위를 실제 retirement 자격이 있는 후보로 좁힌다. 최종 권한은
            # retire 직전에 다시 확인한다.
            cross_scan_rows = [
                row
                for row in raw_cross_rows
                if str(row.get("organization_id") or "") == organization_id
                or _active_operator(store, str(row.get("organization_id") or ""), actor_user_id)
            ]
        candidates: dict[str, dict[str, Any]] = {}
        for row in [*existing_rows, *cross_scan_rows]:
            candidates.setdefault(str(row["id"]), row)
        precreate_scan_rows = [
            row
            for row in candidates.values()
            if str(row.get("organization_id") or "") <= organization_id
        ]
        precreate_locked = _lock_machine_rows_in_order(store, precreate_scan_rows)
        locked_by_id = {str(row["id"]): row for row in precreate_locked}
        postcreate_cross_scan_rows = [
            row
            for row in cross_scan_rows
            if str(row.get("organization_id") or "") > organization_id
        ]
        # 소유자 검증은 락 아래의 최신 row로 한다 — PG에서 동시 소유자 변경이
        # 검증과 retire/reuse 사이에 끼어드는 것을 막는다. 목록 순서는 winner
        # 규칙의 원래 정렬을 유지하고 잠금만 (organization_id,id) 순이었다.
        existing_rows = [
            locked_by_id[str(row["id"])] for row in existing_rows if str(row["id"]) in locked_by_id
        ]
        cross_org_rows = [
            locked_by_id[str(row["id"])]
            for row in cross_scan_rows
            if str(row["id"]) in locked_by_id
        ]
        for existing in existing_rows:
            _validate_replacement_owner(existing, owner_user_id)
        if existing_rows:
            reused_existing = _reuse_machine_for_owner(store, existing_rows[0], owner_user_id)
            # UNIQUE 도입 전 레거시 중복은 tombstone으로 정리한다 — 승자 행뿐
            # 아니라 패자 행의 머신 스코프 이력도 보존한다.
            for dup in existing_rows[1:]:
                dup_id = str(dup["id"])
                if dup_id == str(reused_existing["id"]):
                    continue
                if _retire_machine_and_audit(
                    store,
                    dup,
                    replaced_by_machine_id=str(reused_existing["id"]),
                    target_organization_id=organization_id,
                    fingerprint=fingerprint,
                    scope="same_org",
                    owner_user_id=owner_user_id,
                    actor_principal=actor_principal,
                    enrollment_kind=enrollment_kind,
                    enrollment_id=enrollment_id,
                ):
                    retired_duplicate_ids.append(dup_id)
    unique_name = _unique_machine_name(store, organization_id, name)

    def audit_reuse(new_machine_id: str, reason: str, *, revoked: int = 0) -> None:
        actor_type, actor_id = _audit_actor(owner_user_id, actor_principal)
        store.audit(
            organization_id,
            actor_type,
            actor_id,
            "machine_reused_on_enroll",
            {
                "machine_id": new_machine_id,
                "retired_duplicate_ids": retired_duplicate_ids,
                "revoked_connectors": revoked,
                "owner_user_id": owner_user_id,
            },
            reason=reason,
        )

    def reuse_side_effects(machine_id: str, reason: str) -> None:
        # 재사용 결정 직후 기존 credential을 전량 폐기한다 — 이후 호출부가
        # 새 커넥터를 만들므로 폐기 시점에 새 credential은 아직 없다. tx
        # 롤백이면 폐기도 함께 되돌아간다. 미소비 등록 토큰은 과거 세대
        # credential 발급 경로이므로 함께 소비한다(delete_machine 계약과 같음).
        # 레거시 행(fingerprint='')은 이번에 증명된 fingerprint를 채워
        # UNIQUE 인덱스의 보호로 올린다 — 이미 값이 있으면 backfill이 거부한다.
        #
        # 행 락이 PG 동시 재등록을 직렬화한다 — 락 없이는 두 tx가 서로의
        # 미커밋 신규 커넥터를 보지 못해 둘 다 살아남을 수 있다. 락을 기다린
        # 후행 tx는 상대의 커밋된 커넥터까지 보고 폐기하므로 마지막 커밋만
        # 살아남는다. SQLite는 immediate tx가 같은 직렬화를 제공한다.
        store.get_machine_for_update(machine_id)
        revoked = store.revoke_machine_connectors(machine_id)
        store.consume_machine_enrollments(machine_id)
        if fingerprint:
            try:
                store.backfill_machine_fingerprint(organization_id, machine_id, fingerprint)
            except store._integrity_errors:
                # 동시 등록이 같은 fingerprint를 먼저 채웠다 — 바인딩은 이미
                # 존재하므로 계승 진행에 영향 없음(collector_status와 같은 패턴).
                pass
        audit_reuse(machine_id, reason, revoked=revoked)

    def finish(machine: dict[str, Any]) -> dict[str, Any]:
        # 같은 트랜잭션에서 cross-org stale 중복을 정리한다. 정책 불일치는
        # 조용한 skip이고 DB 오류는 enroll 전체 롤백으로 원자성을 지킨다.
        # 대상 조직보다 뒤에 정렬되는 후보는 winner가 확정된 이 시점에 잠가도
        # (organization_id,id) 전역 순서가 유지된다.
        if fingerprint:
            locked_cross_rows = [
                *cross_org_rows,
                *_lock_machine_rows_in_order(store, postcreate_cross_scan_rows),
            ]
            _retire_cross_org_duplicates(
                store,
                target_organization_id=organization_id,
                winner_machine_id=str(machine["id"]),
                fingerprint=fingerprint,
                owner_user_id=owner_user_id,
                actor_principal=actor_principal,
                enrollment_kind=enrollment_kind,
                enrollment_id=enrollment_id,
                prelocked_rows=locked_cross_rows,
            )
        return machine

    if reused_existing is not None:
        machine_id = str(reused_existing["id"])
        logger.info("enroll reusing machine %s via fingerprint", machine_id)
        reuse_side_effects(machine_id, "fingerprint_reenroll")
        return finish(reused_existing)

    try:
        created = store.create_machine(
            organization_id,
            unique_name,
            os=os_name,
            fingerprint=fingerprint,
            owner_user_id=owner_user_id,
        )
    except store._integrity_errors:
        # PG 동시 enroll — 조회~삽입 사이에 같은 fingerprint의 행이 생겼다.
        # 패자는 승자 행을 재사용하되 같은 폐기·감사 경로를 탄다 — 승자의
        # 방금 발급된 credential도 폐기되므로 마지막 커밋만 살아남는다.
        # 죽은 credential을 받은 클라이언트는 인증 실패 후 재등록해 수렴한다
        # (자동 재등록은 수집기의 기본 복구 경로). 폐기 없이 두 credential을
        # 살려두는 것보다 이 편이 split-brain 불변식을 지킨다.
        if fingerprint:
            winner = store.get_machine_by_fingerprint(organization_id, fingerprint)
            if winner is not None:
                reused = _reuse_machine_for_owner(store, winner, owner_user_id)
                logger.info(
                    "enroll reusing machine %s via fingerprint (insert race)",
                    winner.get("id"),
                )
                reuse_side_effects(str(reused["id"]), "fingerprint_reenroll_insert_race")
                return finish(reused)
        raise
    return finish(created)


def enroll_with_token(
    store: Store,
    plain_token: str,
    *,
    settings: Any = None,
    machine: Any = None,
    enrollment_context_out: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str] | None:
    """등록 토큰 소비 → 커넥터 자격증명 발급.

    반환: (connector 행, credential 평문) — 평문은 이 응답에 1회만
    포함되고 DB에는 해시만 남는다. 토큰이 무효·만료·이미 소비됐으면
    None (호출부는 401/404로 변환).

    machine: 미바인딩 토큰(machine_id NULL)일 때만 사용하는 클라이언트
    보고 메타데이터 {"name","os"} — 바인딩 토큰이면 완전히 무시한다.
    미바인딩인데 machine이 없거나 검증에 실패하면 EnrollMachineError를
    던진다(호출부는 422로 변환). 검증 실패는 tx 롤백으로 토큰을
    소비하지 않는다 — 페이로드 수정 후 같은 토큰으로 재시도할 수 있다.

    멱등 재생이 아니다 — 등록 응답 유실 시 복구는 새 등록+이전
    credential 철회 경로를 쓴다(06_API §1.2, spec Edge Cases)."""
    if not plain_token:
        return None
    token_hash = hash_token(plain_token)
    # 토큰 소비와 커넥터 생성을 단일 tx로 묶는다 — consume만 커밋되고
    # create가 실패하면 일회용 토큰이 소실돼 복구 불가가 된다. consume의
    # 내부 tx는 이 바깥 tx 안에서 savepoint로 중첩된다.
    with store.tx(immediate=True):
        enrollment = store.consume_connector_enrollment(token_hash)
        install_key: dict[str, Any] | None = None
        if enrollment is None:
            # 일회용 토큰이 아니면 조직 설치 키를 시도 — 상용 무인 배포용
            # 재사용 키. claim은 revoked·만료·max_uses를 원자적으로 검사하고
            # use_count를 올린다 — machine 생성 실패 시 tx 롤백으로 되돌아간다.
            install_key = store.claim_install_key(token_hash)
            if install_key is None:
                return None
            org_id = str(install_key["organization_id"])
            bound_machine_id = None
        else:
            org_id = str(enrollment["organization_id"])
            bound_machine_id = enrollment.get("machine_id")
        actor_principal = ""
        if install_key is not None:
            actor_principal = str(install_key.get("created_by") or "")
        elif enrollment is not None:
            actor_principal = str(enrollment.get("created_by") or "")
        enrollment_kind = ""
        enrollment_id = ""
        if install_key is not None:
            enrollment_kind = "install_key"
            enrollment_id = str(install_key.get("id") or "")
        elif enrollment is not None:
            enrollment_kind = "connector_enrollment"
            enrollment_id = str(enrollment.get("id") or "")
        if enrollment_context_out is not None:
            enrollment_context_out.update(
                {
                    "actor_principal": actor_principal,
                    "unbound": not bool(bound_machine_id),
                    "enrollment_kind": enrollment_kind,
                },
            )
        owner_user_id = _active_member_user(store, org_id, actor_principal)
        if bound_machine_id:
            machine_id = str(bound_machine_id)
        else:
            # 미바인딩 토큰/설치 키 — 서버가 머신 행을 자동 생성하고 org는
            # 토큰 행의 organization_id만 신뢰한다.
            name, os_name, fingerprint = _machine_meta(machine)
            created = _create_self_enrolled_machine(
                store,
                org_id,
                name,
                os_name,
                fingerprint,
                owner_user_id,
                actor_principal=actor_principal,
                enrollment_kind=enrollment_kind,
                enrollment_id=enrollment_id,
            )
            machine_id = str(created["id"])
        credential_plain, _prefix, credential_hash = new_api_key()
        # 등록 시점의 recovery_epoch를 credential에 결합한다 — 복원으로
        # epoch가 상승하면 이 credential은 dispatch의 epoch 검사에서
        # 차단된다(빈 값='미기록'으로 두면 과거 세대 credential이 새
        # epoch의 command를 claim할 수 있다 — 15 §7).
        connector = store.create_connector(
            org_id,
            machine_id,
            credential_hash,
            recovery_epoch=str(epoch_ctl.current_epoch(settings) or 1),
            install_key_id=str(install_key["id"]) if install_key is not None else "",
        )
    return connector, credential_plain


def issue_install_key(
    store: Store,
    organization_id: str,
    *,
    label: str = "",
    created_by: str = "",
    ttl_days: int | None = None,
    max_uses: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """조직 설치 키 발급 — (평문 키, install_keys 행) 반환.

    평문은 `acik_`+token_urlsafe(32). ttl_days=None이면 무기한,
    max_uses=None이면 사용 횟수 무제한. DB에는 SHA-256 해시만 저장된다.
    무기한·무제한 키는 폐기(revoke)만이 회수 경로다."""
    if ttl_days is not None and not (1 <= ttl_days <= INSTALL_KEY_MAX_TTL_DAYS):
        raise ValueError(f"ttl_days must be 1-{INSTALL_KEY_MAX_TTL_DAYS} or null")
    if max_uses is not None and not (1 <= max_uses <= INSTALL_KEY_MAX_USES):
        raise ValueError(f"max_uses must be 1-{INSTALL_KEY_MAX_USES} or null")
    token = INSTALL_KEY_PREFIX + secrets.token_urlsafe(32)
    expires_at = None
    if ttl_days is not None:
        expires_at = _now() + timedelta(days=ttl_days)
    row = store.create_install_key(
        organization_id,
        hash_token(token),
        label=label,
        created_by=created_by,
        expires_at=expires_at,
        max_uses=max_uses,
    )
    return token, row


def list_install_keys(store: Store, organization_id: str) -> list[dict[str, Any]]:
    """조직 스코프 설치 키 목록 — key_hash는 제거해 반환한다."""
    rows = store.list_install_keys(organization_id)
    return [{k: v for k, v in r.items() if k != "key_hash"} for r in rows]


def revoke_install_key_with_cascade(
    store: Store, organization_id: str, key_id: str
) -> tuple[dict[str, Any] | None, int]:
    """조직 스코프 설치 키 폐기 + 파생 credential 회수 수 반환."""
    rows = {str(r.get("id")): r for r in store.list_install_keys(organization_id)}
    row = rows.get(str(key_id))
    if row is None:
        return None, 0
    _revoked, cascaded = store.revoke_install_key_cascade(str(key_id))
    updated = next(
        (r for r in store.list_install_keys(organization_id) if str(r.get("id")) == str(key_id)),
        row,
    )
    return {k: v for k, v in updated.items() if k != "key_hash"}, cascaded


def revoke_install_key(store: Store, organization_id: str, key_id: str) -> dict[str, Any] | None:
    """조직 스코프 설치 키 폐기 — revoke_connector와 같은 404 의미."""
    row, _cascaded = revoke_install_key_with_cascade(store, organization_id, key_id)
    return row


def revoke_connector(
    store: Store, organization_id: str, connector_id: str
) -> dict[str, Any] | None:
    """조직 스코프 커넥터 철회 — (갱신된 connector 행 | None).

    connector_id가 존재하지 않거나 다른 조직 소속이면 None — 존재 여부를
    드러내지 않기 위해 호출부는 404로 변환한다(교차 조직 철회 차단).
    이미 철회된 행도 None이 아니라 갱신된 행을 돌려줄 수 있다 —
    store.revoke_connector는 revoked_at IS NULL 조건으로 한 번만
    갱신하지만 get_connector는 철회된 행도 반환한다."""
    connector = store.get_connector(connector_id)
    if connector is None:
        return None
    if str(connector.get("organization_id") or "") != str(organization_id or ""):
        return None
    store.revoke_connector(connector_id)
    updated = store.get_connector(connector_id)
    return updated if updated is not None else connector


# ---------------------------------------------------------------------------
# 디바이스 코드 등록 (device authorization grant)
#
# 설치 파일에 install key를 박지 않기 위한 흐름:
#   1) 클라이언트(설치 스크립트)가 무인증 start → device_code(비밀, 폴링용)
#      와 user_code(사람이 입력하는 8자리)를 받는다. DB에는 해시/표시값만.
#   2) 운영자가 웹에서 user_code를 승인하면 요청자의 조직에 결합된다.
#   3) 클라이언트가 device_code로 poll → 승인 전 202 pending, 승인 후
#      머신/커넥터를 만들고 credential 평문을 1회 반환한다. 소비는 CAS로
#      단일 tx에서 원자적이다.
# ---------------------------------------------------------------------------

DEVICE_CODE_TTL_SECONDS = 600
DEVICE_POLL_INTERVAL_SECONDS = 5

# 사람이 오독하지 않는 문자만 — 0/O·1/I 제외(32자).
_USER_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_USER_CODE_LEN = 8

# 클라이언트 생성 credential — `ac_` + URL-safe 20~64자. 클라이언트가
# 미리 만들어 두면 승인 응답 유실 후 같은 값으로 재폴링해 ids를 복구할
# 수 있다(서버 생성 credential은 응답에만 존재).
_CLIENT_CREDENTIAL_RE = re.compile(r"ac_[A-Za-z0-9_-]{20,64}")


def is_client_credential(value: Any) -> bool:
    """클라이언트 credential 형식 검사 — `ac_` + URL-safe 20~64자."""
    return isinstance(value, str) and _CLIENT_CREDENTIAL_RE.fullmatch(value) is not None


class DeviceEnrollmentError(ValueError):
    """디바이스 등록 흐름의 계약 오류 — 라우터가 status/code로 매핑한다."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _new_user_code() -> str:
    raw = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(_USER_CODE_LEN))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_user_code(raw: str) -> str:
    """사용자 입력 코드 정규화 — 대소문자/하이픈/공백 무시.

    형식이 8자가 아니면 ""를 반환해 조회 자체를 건너뛴다(쿼리 오라클 방지)."""
    cleaned = "".join(ch for ch in str(raw or "").upper() if ch.isalnum())
    if len(cleaned) != _USER_CODE_LEN:
        return ""
    return f"{cleaned[:4]}-{cleaned[4:]}"


def _device_expired(row: Mapping[str, Any]) -> bool:
    exp = _dt(row.get("expires_at"))
    return exp is None or exp <= _now()


def start_device_enrollment(
    store: Store,
    name: str,
    os_name: str,
    fingerprint: str = "",
    *,
    ttl_seconds: int = DEVICE_CODE_TTL_SECONDS,
) -> dict[str, Any]:
    """디바이스 코드 발급 — (device_code 평문, user_code, expires_at).

    device_code는 이 반환값에만 존재하고 DB에는 SHA-256 해시만 남는다.
    user_code UNIQUE 충돌 시 새 코드 쌍으로 재시도한다."""
    for _ in range(8):
        device_code = secrets.token_urlsafe(32)
        user_code = _new_user_code()
        try:
            row = store.create_device_enrollment(
                hash_token(device_code),
                user_code,
                name,
                os_name,
                fingerprint,
                ttl_seconds=ttl_seconds,
            )
        except store._integrity_errors:
            continue  # user_code/device_code 충돌 — 재시도
        return {
            "device_code": device_code,
            "user_code": row["user_code"],
            "expires_at": row["expires_at"],
            "interval": DEVICE_POLL_INTERVAL_SECONDS,
        }
    raise RuntimeError("device enrollment code allocation failed")


def get_device_enrollment(store: Store, user_code: str) -> dict[str, Any] | None:
    """user_code → 운영자 확인용 상세. 만료된 pending/approved는 lazy expired."""
    canonical = normalize_user_code(user_code)
    if not canonical:
        return None
    row = store.get_device_enrollment_by_user_code(canonical)
    if row is None:
        return None
    if row.get("status") in ("pending", "approved") and _device_expired(row):
        store.expire_device_enrollment(str(row["id"]))
        row = store.get_device_enrollment_by_user_code(canonical) or {
            **row,
            "status": "expired",
        }
    return {
        "user_code": row["user_code"],
        "machine_name": row.get("machine_name") or "",
        "machine_os": row.get("machine_os") or "",
        "status": row.get("status") or "pending",
        "organization_id": str(row.get("organization_id") or ""),
        "expires_at": row.get("expires_at"),
        "requested_at": row.get("created_at"),
    }


def approve_device_enrollment(
    store: Store, user_code: str, organization_id: str, approved_by: str
) -> dict[str, Any]:
    """user_code 승인 — 요청자 조직에 결합한다.

    404(미존재) / 410(만료) / 409(pending 아님)을 DeviceEnrollmentError로
    구분해 던진다."""
    canonical = normalize_user_code(user_code)
    row = store.get_device_enrollment_by_user_code(canonical) if canonical else None
    if row is None:
        raise DeviceEnrollmentError("not_found", "device enrollment not found", status=404)
    bound_org = str(row.get("organization_id") or "")
    if bound_org and bound_org != str(organization_id or ""):
        # 이미 다른 조직에 결합된 코드 — 존재 여부를 드러내지 않는다.
        raise DeviceEnrollmentError("not_found", "device enrollment not found", status=404)
    if row.get("status") == "expired" or (row.get("status") == "pending" and _device_expired(row)):
        store.expire_device_enrollment(str(row["id"]))
        raise DeviceEnrollmentError("expired", "device enrollment has expired", status=410)
    if row.get("status") != "pending":
        raise DeviceEnrollmentError("conflict", "device enrollment is not pending", status=409)
    updated = store.approve_device_enrollment(str(row["id"]), organization_id, approved_by)
    if updated is None:
        # CAS 실패 — 동시 승인/만료 경합. 최신 상태로 원인을 구분한다.
        fresh = store.get_device_enrollment_by_user_code(canonical)
        if fresh is None:
            raise DeviceEnrollmentError("not_found", "device enrollment not found", status=404)
        fresh_org = str(fresh.get("organization_id") or "")
        if fresh_org and fresh_org != str(organization_id or ""):
            raise DeviceEnrollmentError("not_found", "device enrollment not found", status=404)
        if fresh.get("status") == "expired" or _device_expired(fresh):
            raise DeviceEnrollmentError("expired", "device enrollment has expired", status=410)
        raise DeviceEnrollmentError("conflict", "device enrollment is not pending", status=409)
    return updated


def _device_replay(store: Store, row: Mapping[str, Any], credential_hash: str) -> dict[str, Any]:
    """소비된 등록의 멱등 재폴링 — credential 해시가 일치할 때만 ids 반환.

    응답 유실 복구 경로다. credential 원문은 다시 반환하지 않는다.
    해시가 없거나 커넥터가 사라졌거나 일치하지 않으면 device_invalid."""
    connector_id = str(row.get("connector_id") or "")
    connector = store.get_connector(connector_id) if connector_id else None
    stored_hash = str((connector or {}).get("credential_hash") or "")
    if (
        connector is None
        or not credential_hash
        or not stored_hash
        or not secrets.compare_digest(stored_hash, credential_hash)
    ):
        raise DeviceEnrollmentError(
            "device_invalid", "device code is invalid, expired, or already used"
        )
    return {
        "status": "approved",
        "enrollment_id": str(row["id"]),
        "organization_id": str(connector.get("organization_id") or ""),
        "connector_id": connector_id,
        "machine_id": str(connector.get("machine_id") or ""),
        "credential": None,
        "recovery_epoch": connector.get("recovery_epoch") or "",
        "replayed": True,
    }


def poll_device_enrollment(
    store: Store,
    device_code: str,
    *,
    settings: Any = None,
    credential: str | None = None,
    enrollment_context_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """device_code 폴링 — pending 202, approved 200, 그 외 400.

    반환: {"status": "pending"} 또는
    {"status": "approved", "enrollment_id", "organization_id", "connector_id",
     "machine_id", "credential", "recovery_epoch", "replayed"}.

    credential은 클라이언트가 미리 생성한 `ac_` 토큰(선택). 제공되면 그
    해시로 커넥터를 만들고 응답에서 credential을 다시 돌려주지 않는다 —
    소비 후 재폴링 시 같은 값의 해시가 일치해야 ids를 복구할 수 있다.
    미제공 시 서버가 생성해 이 응답에 1회만 담는다.

    승인 전이 아니거나 만료된 코드는 DeviceEnrollmentError
    ("device_invalid", 400) — 미존재와 무효를 구분하지 않는다(오라클 방지).
    이미 소비된 코드는 row.connector_id로 커넥터를 찾아 credential 해시가
    일치할 때만 200을 재생한다(멱등 재폴링).
    머신 생성·커넥터 생성·상태 전이는 하나의 tx다 — 실패 시 롤백되어
    코드가 소비되지 않는다."""
    if not device_code:
        raise DeviceEnrollmentError(
            "device_invalid", "device code is invalid, expired, or already used"
        )
    if credential is not None and not is_client_credential(credential):
        raise DeviceEnrollmentError(
            "device_invalid", "device code is invalid, expired, or already used"
        )
    device_hash = hash_token(device_code)
    credential_hash = hash_token(credential) if credential is not None else ""
    with store.tx(immediate=True):
        row = store.get_device_enrollment_by_device_code(device_hash)
        if row is not None:
            status = row.get("status")
            if status == "consumed":
                # 응답 유실 복구 — 만료 시각과 무관하게 credential 소지가
                # 증명되면 같은 ids를 돌려준다(쓰기 없음).
                if enrollment_context_out is not None:
                    enrollment_context_out["actor_principal"] = str(row.get("approved_by") or "")
                    enrollment_context_out["unbound"] = True
                    enrollment_context_out["enrollment_kind"] = "device_enrollment"
                return _device_replay(store, row, credential_hash)
            if status == "pending" and not _device_expired(row):
                return {"status": "pending"}
            if status == "approved" and not _device_expired(row):
                organization_id = str(row.get("organization_id") or "")
                if organization_id:
                    approved_by = str(row.get("approved_by") or "")
                    if enrollment_context_out is not None:
                        enrollment_context_out["actor_principal"] = approved_by
                        enrollment_context_out["unbound"] = True
                        enrollment_context_out["enrollment_kind"] = "device_enrollment"
                    machine = _create_self_enrolled_machine(
                        store,
                        organization_id,
                        str(row.get("machine_name") or ""),
                        str(row.get("machine_os") or ""),
                        str(row.get("fingerprint") or ""),
                        approved_by.removeprefix("user:")
                        if approved_by.startswith("user:")
                        else "",
                        actor_principal=approved_by,
                        enrollment_kind="device_enrollment",
                        enrollment_id=str(row.get("id") or ""),
                    )
                    machine_id = str(machine["id"])
                    credential_plain: str | None
                    if credential is not None:
                        credential_plain = None
                    else:
                        credential_plain, _prefix, credential_hash = new_api_key()
                    connector = store.create_connector(
                        organization_id,
                        machine_id,
                        credential_hash,
                        recovery_epoch=str(epoch_ctl.current_epoch(settings) or 1),
                    )
                    if not store.consume_device_enrollment(str(row["id"]), str(connector["id"])):
                        # 경합 — 다른 폴링이 먼저 소비했다. 롤백으로 방금
                        # 만든 머신/커넥터도 취소된다.
                        raise DeviceEnrollmentError(
                            "device_invalid",
                            "device code is invalid, expired, or already used",
                        )
                    return {
                        "status": "approved",
                        "enrollment_id": str(row["id"]),
                        "organization_id": organization_id,
                        "connector_id": str(connector["id"]),
                        "machine_id": machine_id,
                        "credential": credential_plain,
                        "recovery_epoch": connector.get("recovery_epoch") or "",
                        "replayed": False,
                    }
            # 만료 전이는 이 tx에서 커밋돼야 다음 조회에 반영된다 —
            # 여기서 예외를 던지면 롤백되므로 아래에서 던진다.
            store.expire_device_enrollment(str(row["id"]))
    raise DeviceEnrollmentError(
        "device_invalid", "device code is invalid, expired, or already used"
    )
