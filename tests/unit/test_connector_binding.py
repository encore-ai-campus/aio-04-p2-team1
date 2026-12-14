"""UT-003/UT-032 — 커넥터 바인딩·등록 토큰·철회 조직 격리 테스트.

- connector_binding_allows: 위조된 org/machine 주장 거부
- enroll_with_token: 등록 토큰 1회 소비·만료·credential 1회 반환(해시만 저장)
- revoke_connector: 조직 스코프 — 타 조직 connector_id 철회 불가
"""

from __future__ import annotations

import pytest

from agentcenter.security import hash_token
from agentcenter.services import connectors as connector_svc
from agentcenter.services.tenancy import connector_binding_allows
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def _org_machine(store: Store, name: str = "Org") -> tuple[dict, dict]:
    org = store.create_organization(name)
    machine = store.create_machine(org["id"], "m-" + name)
    return org, machine


# ---------- connector_binding_allows (UT-003/UT-032) ----------


def test_connector_binding_rejects_forged_claims(store: Store) -> None:
    org, machine = _org_machine(store)
    connector = store.create_connector(org["id"], machine["id"], hash_token("cred"))

    # 서버 측 바인딩과 일치하는 주장만 허용
    assert connector_binding_allows(connector, org["id"], machine["id"])
    # 위조된 조직 주장 — credential은 유효해도 org가 다르면 거부
    assert not connector_binding_allows(connector, "org-forged", machine["id"])
    # 위조된 머신 주장
    assert not connector_binding_allows(connector, org["id"], "machine-forged")
    # 둘 다 위조
    assert not connector_binding_allows(connector, "org-x", "machine-y")
    # 빈 주장도 바인딩된 행과는 불일치 — fail-closed
    assert not connector_binding_allows(connector, "", "")


def test_connector_binding_rejects_non_dict() -> None:
    assert not connector_binding_allows(None, "o", "m")  # type: ignore[arg-type]
    assert not connector_binding_allows({}, "o", "m")


# ---------- enroll_with_token ----------


def test_enroll_with_token_issues_credential_once(store: Store) -> None:
    org, machine = _org_machine(store)
    token, enrollment = connector_svc.issue_enrollment(
        store, org["id"], machine["id"], created_by="op-1"
    )
    assert enrollment["organization_id"] == org["id"]
    assert enrollment["machine_id"] == machine["id"]

    result = connector_svc.enroll_with_token(store, token)
    assert result is not None
    connector, credential_plain = result
    # 커넥터는 등록 토큰의 조직·머신에 결합된다
    assert connector["organization_id"] == org["id"]
    assert connector["machine_id"] == machine["id"]

    # credential 평문은 "ac_..." 형태, DB에는 해시만 저장된다
    assert credential_plain.startswith("ac_")
    assert connector["credential_hash"] == hash_token(credential_plain)
    assert credential_plain not in connector["credential_hash"]
    # 해시로 조회하면 유효 커넥터가 나온다(평문 저장이 아니라 해시 검증)
    assert store.get_connector_by_credential(hash_token(credential_plain))["id"] == connector["id"]

    # 등록 토큰은 1회만 소비 — 두 번째 enroll은 None
    assert connector_svc.enroll_with_token(store, token) is None


def test_enroll_with_token_invalid_and_empty(store: Store) -> None:
    assert connector_svc.enroll_with_token(store, "not-a-real-token") is None
    assert connector_svc.enroll_with_token(store, "") is None


def test_enroll_with_token_expired(store: Store) -> None:
    org, machine = _org_machine(store)
    token, enrollment = connector_svc.issue_enrollment(store, org["id"], machine["id"])
    # 만료 시각을 과거로 강제 — ttl 경과와 동일한 store 판정 경로를 탄다
    with store.tx() as c:
        c.execute(
            "UPDATE connector_enrollments SET expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", enrollment["id"]),
        )
    assert connector_svc.enroll_with_token(store, token) is None
    # 만료 토큰은 소비되지 않는다 — 행은 미소비 상태로 남는다
    row = store._conn.execute(
        "SELECT consumed_at FROM connector_enrollments WHERE id=?", (enrollment["id"],)
    ).fetchone()
    assert row["consumed_at"] is None


def test_issue_enrollment_default_ttl_is_ten_minutes(store: Store) -> None:
    org, machine = _org_machine(store)
    _token, row = connector_svc.issue_enrollment(store, org["id"], machine["id"])
    assert connector_svc.ENROLLMENT_TTL_MINUTES == 10
    # token_hash만 저장되고 평문 토큰은 행에 없다
    assert row["token_hash"] != _token
    assert len(row["token_hash"]) == 64  # sha256 hex


# ---------- revoke_connector 조직 격리 ----------


def test_revoke_connector_org_isolation(store: Store) -> None:
    org_a, machine_a = _org_machine(store, "OrgA")
    org_b, _machine_b = _org_machine(store, "OrgB")
    _enroll = connector_svc.enroll_with_token(
        store, connector_svc.issue_enrollment(store, org_a["id"], machine_a["id"])[0]
    )
    assert _enroll is not None
    connector, _cred = _enroll

    # 조직 B는 조직 A의 connector_id를 알아도 철회 못 한다 — None(404 의미)
    assert connector_svc.revoke_connector(store, org_b["id"], connector["id"]) is None
    # 여전히 유효하다
    assert store.get_connector_by_credential(connector["credential_hash"]) is not None

    # 없는 connector_id도 None
    assert connector_svc.revoke_connector(store, org_a["id"], "no-such-id") is None

    # 조직 A는 정상 철회 — 갱신된 행에 revoked_at이 찍힌다
    revoked = connector_svc.revoke_connector(store, org_a["id"], connector["id"])
    assert revoked is not None
    assert revoked["revoked_at"]
    # 철회 후 자격증명 조회는 차단된다
    assert store.get_connector_by_credential(connector["credential_hash"]) is None
