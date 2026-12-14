"""spec 003 적대적 리뷰 수정분 회귀 테스트.

- 보안#6: adapters.capability.capability_allows_write가
  services.operations._capability_verified와 같은 verified 술어를 쓴다 —
  verified_auto라도 verified_at이 비어 있으면 두 경로 모두 거부.
- 계약#6(N7): services.approvals.request_approval은 purpose=rollback을
  거부한다 — rollback 승인은 prepare_rollback의 전용 경로가
  rollback_plan_hash에 결합해 생성한다.
- 보안#8a: api.sensitive_fields가 write_grant·grant 원문 필드를
  비밀로 마스킹하되 grant_id·grant_state 등 비밀이 아닌 연결 필드는
  보존한다(FR-017 grant_id 감사 연결 요구).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentcenter.adapters.capability import capability_allows_write
from agentcenter.sensitive_fields import config_has_secret
from agentcenter.services.approvals import ApprovalError, request_approval
from agentcenter.services.audit import sanitize_details
from agentcenter.services.operations import _capability_verified
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "review.db")
    yield s
    s.close()


@pytest.fixture()
def settings():
    return SimpleNamespace(approval_ttl_hours=24, recovery_epoch=1)


def _op_at(store: Store, org_id: str, status: str = "awaiting_approval") -> dict:
    """desired 상태까지 store CAS로 전이한 operation."""
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id="ver-1",
        plan_hash="ph-" + org_id,
        created_by="user-1",
    )
    path = {
        "planned": [],
        "scanning": ["scanning"],
        "awaiting_approval": ["scanning", "awaiting_approval"],
    }
    for target in path.get(status, []):
        op = store.update_change_operation_status(
            str(op["id"]),
            expected_version=int(op["version"]),
            status=target,
        )
        assert op is not None
    return op


# ---------- 보안#6 — capability verified 술어 통일 ----------


def _allows(store: Store, org_id: str = "org1") -> tuple[bool, str]:
    return capability_allows_write(
        store,
        org_id,
        client="claude-code",
        version="1.0.0",
        os_name="windows",
        asset_type="skill",
        action="install",
    )


def _cap_record(store: Store, *, verified: bool) -> None:
    """client_family만 채우고 나머지 자연키는 비워(wildcard) 매칭되게 한다.

    list_capability_records의 client_family 필터는 정확 일치라 쿼리
    client('claude-code')와 같은 값을 기록해야 한다."""
    store.upsert_capability_record(
        organization_id="org1",
        client_family="claude-code",
        action="install",
        support_level="verified_auto",
        evidence_ref="experiments/IT-022#run-1",
        verified=verified,
    )


def test_verified_auto_without_verified_at_denied_both_paths(store: Store) -> None:
    """verified_at=NULL인 verified_auto 레코드 — 두 판정 경로 모두 거부.

    수정 전 capability_allows_write는 통과시켰으나 _capability_verified는
    거부해 dispatch 재검증과 authorize-write 판정이 어긋났다."""
    _cap_record(store, verified=False)
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == "missing_verified_at"
    # operations 측 재검증 술어와 같은 판정 — verified_at 없으면 False.
    assert _capability_verified(store, "org1", "install") is False


def test_verified_auto_with_verified_at_allowed_both_paths(store: Store) -> None:
    """verified_at+evidence_ref가 모두 있으면 두 경로 모두 허용."""
    _cap_record(store, verified=True)
    allowed, reason = _allows(store)
    assert (allowed, reason) == (True, "verified_auto")
    assert _capability_verified(store, "org1", "install") is True


def test_verified_auto_without_evidence_denied(store: Store) -> None:
    """verified_at은 있어도 evidence_ref가 없으면 capability_allows_write는
    거부한다(더 엄격한 게이트 — _capability_verified는 evidence를 보지
    않으므로 이 차이는 의도된 비대칭)."""
    store.upsert_capability_record(
        organization_id="org1",
        client_family="claude-code",
        action="install",
        support_level="verified_auto",
        evidence_ref="",
        verified=True,
    )
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == "missing_evidence"


# ---------- 계약#6(N7) — approval-requests의 purpose=rollback 차단 ----------


def test_request_approval_rejects_rollback_purpose(store: Store, settings) -> None:
    """awaiting_approval 상태에서도 purpose=rollback은 422(validation_failed).

    rollback 승인은 prepare_rollback 전용 경로가 rollback_plan_hash에
    결합해 만든다 — 이 경로로 만들면 apply plan_hash에 결합된 승인
    오염이 된다."""
    op = _op_at(store, "org1")
    with pytest.raises(ApprovalError) as ei:
        request_approval(
            store,
            settings,
            organization_id="org1",
            operation_id=str(op["id"]),
            purpose="rollback",
        )
    assert ei.value.reason == "validation_failed"
    # 승인 행이 만들어지지 않았는지 확인.
    assert store.list_approvals("org1", operation_id=str(op["id"])) == []


def test_request_approval_apply_still_works(store: Store, settings) -> None:
    """purpose=apply(기본값)는 기존대로 생성된다."""
    op = _op_at(store, "org1")
    approval, created = request_approval(
        store,
        settings,
        organization_id="org1",
        operation_id=str(op["id"]),
    )
    assert created is True
    assert approval["purpose"] == "apply"


# ---------- 보안#8a — sensitive_fields의 grant 마스킹 ----------


def test_grant_secret_fields_detected() -> None:
    assert config_has_secret({"write_grant": "wgt-secret"})
    assert config_has_secret({"grant": "grant-plain"})
    assert config_has_secret({"grant_token": "gt"})
    assert config_has_secret({"nested": {"write-grant": "x"}})


def test_grant_nonsecret_fields_not_detected() -> None:
    """grant_id·grant_state·grant_expires_at 등 식별자·상태 필드는
    비밀이 아니다 — 마스킹하면 FR-017의 grant_id 감사 연결이 깨진다."""
    assert not config_has_secret(
        {
            "grant_id": "grant-123",
            "grant_state": "issued",
            "grant_expires_at": "2026-01-01T00:00:00+00:00",
            "granted_at": "2026-01-01T00:00:00+00:00",
        }
    )


def test_sanitize_details_masks_grant_secret() -> None:
    out = sanitize_details(
        {
            "write_grant": "wgt-plaintext",
            "grant_id": "grant-123",
            "step_key": "install",
            "nested": {"grant": "inner-secret"},
        }
    )
    assert out["write_grant"] == "***"
    assert out["grant_id"] == "grant-123"
    assert out["step_key"] == "install"
    assert out["nested"]["grant"] == "***"
