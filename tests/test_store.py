"""Store foundation 스모크 테스트 — 스키마 생성·tx·세션·멱등성."""

from __future__ import annotations

import pytest

from agentcenter.store.db import Store

EXPECTED_TABLES = {
    "organizations",
    "users",
    "memberships",
    "projects",
    "machines",
    "client_installations",
    "connectors",
    "connector_enrollments",
    "capability_records",
    "auth_sessions",
    "audit_logs",
    "jobs",
    "outbox",
    "idempotency_records",
    "schema_migrations",
}


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    yield s
    s.close()


def _tables(store: Store) -> set[str]:
    rows = store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r["name"] for r in rows}


def test_schema_tables_created(store: Store) -> None:
    assert EXPECTED_TABLES <= _tables(store)


def test_tx_commit_and_rollback(store: Store) -> None:
    org = store.create_organization("Acme")
    assert store.get_organization(org["id"])["name"] == "Acme"
    with pytest.raises(RuntimeError):
        with store.tx() as c:
            c.execute(
                "INSERT INTO organizations(id,name,status,created_at,updated_at)"
                " VALUES('x','y','active','t','t')"
            )
            raise RuntimeError("boom")
    assert store.get_organization("x") is None


def test_oidc_user_upsert_and_membership(store: Store) -> None:
    user = store.upsert_oidc_user("https://idp.example.com", "sub-1", "Alice", "a@x.com")
    assert user["oidc_subject"] == "sub-1"
    # 재로그인 — 같은 행, 표시 정보 갱신
    again = store.upsert_oidc_user("https://idp.example.com", "sub-1", "Alice2", "")
    assert again["id"] == user["id"]
    assert again["display_name"] == "Alice2"
    assert again["email"] == "a@x.com"  # 빈 값으로 기존 이메일을 지우지 않음
    # 다른 issuer+sub는 별개 사용자
    other = store.upsert_oidc_user("https://idp2.example.com", "sub-1")
    assert other["id"] != user["id"]


def test_session_lifecycle(store: Store) -> None:
    from agentcenter.security import hash_token, new_session_token

    user = store.upsert_oidc_user("iss", "sub")
    org = store.create_organization("Org")
    store.ensure_membership(org["id"], user["id"], role="operator")
    token = new_session_token()
    store.create_session(user["id"], hash_token(token), ttl_days=30, org_id=org["id"])
    got = store.get_session_user(hash_token(token))
    assert got is not None and got["id"] == user["id"]
    assert got["current_org_id"] == org["id"]
    store.revoke_session(hash_token(token))
    assert store.get_session_user(hash_token(token)) is None


def test_connector_enrollment_single_consume(store: Store) -> None:
    from agentcenter.security import hash_token

    org = store.create_organization("Org")
    machine = store.create_machine(org["id"], "m1")
    token_hash = hash_token("enroll-token-1")
    store.create_connector_enrollment(org["id"], machine["id"], token_hash)
    consumed = store.consume_connector_enrollment(token_hash)
    assert consumed is not None
    assert consumed["machine_id"] == machine["id"]
    # 두 번째 소비는 CAS로 차단
    assert store.consume_connector_enrollment(token_hash) is None


def test_connector_credential_lookup_and_revoke(store: Store) -> None:
    from agentcenter.security import hash_token

    org = store.create_organization("Org")
    machine = store.create_machine(org["id"], "m1")
    cred_hash = hash_token("connector-secret")
    conn = store.create_connector(org["id"], machine["id"], cred_hash)
    found = store.get_connector_by_credential(cred_hash)
    assert found is not None and found["id"] == conn["id"]
    assert found["organization_id"] == org["id"]
    store.revoke_connector(conn["id"])
    assert store.get_connector_by_credential(cred_hash) is None


def test_idempotency_store_and_lookup(store: Store) -> None:
    body_hash = Store.hash_request_body('{"a":1}')
    store.idempotency_store(
        "user-1",
        "/api/v1/projects",
        "key-hash-1",
        body_hash,
        resource_id="res-1",
        response_status=201,
    )
    rec = store.idempotency_lookup("user-1", "/api/v1/projects", "key-hash-1")
    assert rec is not None
    assert rec["body_hash"] == body_hash
    assert rec["response_status"] == 201
    # 다른 principal/route는 조회되지 않는다
    assert store.idempotency_lookup("user-2", "/api/v1/projects", "key-hash-1") is None
    assert store.idempotency_lookup("user-1", "/api/v1/machines", "key-hash-1") is None


def test_audit_append_only(store: Store) -> None:
    aid = store.audit(
        "org-1", "user", "u-1", "auth_login_oidc", {"method": "oidc"}, request_id="r1"
    )
    rows = store.list_audit_logs("org-1")
    assert len(rows) == 1
    assert rows[0]["id"] == aid
    assert rows[0]["request_id"] == "r1"
    assert rows[0]["redacted_details"] == '{"method": "oidc"}'
