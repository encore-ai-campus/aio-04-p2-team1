"""users.role — 전역 사용자 역할(admin/lead/member) 부여·노출·RBAC 매핑."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.api.deps import resolve_scope
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store
from agentcenter.store.identity import ADMIN_EMAIL


def _request(principal: dict) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(principal=principal))


def test_admin_email_user_created_as_admin(tmp_path) -> None:
    store = Store(tmp_path / "role.db")
    try:
        user = store.create_user("iss", "sub-admin", email=ADMIN_EMAIL.upper())
        assert user is not None
        assert user["role"] == "admin"
    finally:
        store.close()


def test_other_user_created_as_member(tmp_path) -> None:
    store = Store(tmp_path / "role.db")
    try:
        user = store.create_user("iss", "sub-member", email="someone@example.com")
        assert user is not None
        assert user["role"] == "member"
    finally:
        store.close()


def test_get_user_by_id_returns_role(tmp_path) -> None:
    store = Store(tmp_path / "role.db")
    try:
        user = store.create_user("iss", "sub-lookup", email=ADMIN_EMAIL)
        assert user is not None
        row = store.get_user_by_id(user["id"])
        assert row is not None
        assert row["role"] == "admin"
    finally:
        store.close()


def test_upsert_does_not_overwrite_role(tmp_path) -> None:
    store = Store(tmp_path / "role.db")
    try:
        user = store.create_user("iss", "sub-upsert", email=ADMIN_EMAIL)
        assert user is not None
        updated = store.upsert_oidc_user(
            "iss", "sub-upsert", display_name="Renamed", email=ADMIN_EMAIL
        )
        assert updated["role"] == "admin"
    finally:
        store.close()


@pytest.mark.parametrize(
    ("email", "membership_role", "expected"),
    [
        (ADMIN_EMAIL, "viewer", "operator"),
        ("member@example.com", "operator", "operator"),  # 기존 operator 강등 금지
        ("member@example.com", "approver", "approver"),  # 기존 approver 강등 금지
    ],
)
def test_resolve_scope_maps_user_role(
    tmp_path, email: str, membership_role: str, expected: str
) -> None:
    store = Store(tmp_path / "scope.db")
    try:
        org = store.create_organization("RoleOrg")
        user = store.create_user("iss", f"sub-{email}", email=email)
        assert user is not None
        store.ensure_membership(org["id"], user["id"], role=membership_role)
        scope = resolve_scope(
            _request(
                {
                    "kind": "session",
                    "user": {**user, "current_org_id": org["id"]},
                }
            ),
            None,
            store,
        )
        assert scope is not None
        assert scope.role == expected
    finally:
        store.close()


def test_resolve_scope_lead_maps_to_approver(tmp_path) -> None:
    store = Store(tmp_path / "scope.db")
    try:
        org = store.create_organization("LeadOrg")
        user = store.create_user("iss", "sub-lead", email="lead@example.com")
        assert user is not None
        store.ensure_membership(org["id"], user["id"], role="viewer")
        with store.tx() as c:
            c.execute("UPDATE users SET role='lead' WHERE id=?", (user["id"],))
        scope = resolve_scope(
            _request(
                {
                    "kind": "session",
                    "user": {**user, "current_org_id": org["id"]},
                }
            ),
            None,
            store,
        )
        assert scope is not None
        assert scope.role == "approver"
    finally:
        store.close()


def test_me_includes_user_role(tmp_path) -> None:
    settings = Settings(mode="debug", db_path=tmp_path / "me.db")
    store = Store(tmp_path / "me.db")
    try:
        app = create_app(settings=settings, store=store)
        user = store.create_user("iss", "sub-me", email=ADMIN_EMAIL)
        assert user is not None
        token = "session-token-for-me-test"
        store.create_session(user["id"], hash_token(token))
        with TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE, token)
            resp = client.get("/api/v1/me")
        assert resp.status_code == 200
        assert resp.json()["user"]["role"] == "admin"
    finally:
        store.close()


def test_migration_preserves_explicit_role(tmp_path) -> None:
    """v18 백필은 이미 지정된 역할(lead/member)을 덮어쓰면 안 된다 (HIGH)."""
    store = Store(tmp_path / "mig-preserve.db")
    try:
        user = store.create_user("iss", "sub-mig", email=ADMIN_EMAIL)
        assert user is not None
        with store.tx() as c:
            c.execute("UPDATE users SET role='lead' WHERE id=?", (user["id"],))
        assert store._migrate_user_role() is True
        row = store.get_user_by_id(user["id"])
        assert row is not None and row["role"] == "lead"
    finally:
        store.close()


def test_migration_backfills_when_column_is_new(tmp_path) -> None:
    """컬럼이 없던 기존 DB에서는 운영자 계정을 admin으로 백필한다."""
    store = Store(tmp_path / "mig-new.db")
    try:
        user = store.create_user("iss", "sub-mig2", email=ADMIN_EMAIL)
        assert user is not None
        with store.tx() as c:
            c.execute("ALTER TABLE users DROP COLUMN role")
        assert store._migrate_user_role() is True
        row = store.get_user_by_id(user["id"])
        assert row is not None and row["role"] == "admin"
    finally:
        store.close()


def test_legacy_v17_user_role_record_is_renumbered(tmp_path) -> None:
    db = tmp_path / "legacy-v17.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO schema_migrations(version, name, applied_at)"
            " VALUES(17, 'user_role', 'now')"
        )
        conn.commit()
    finally:
        conn.close()

    store = Store(db)
    try:
        versions = {row["name"]: row["version"] for row in store.schema_migrations()}
        assert versions["skill_package_identity"] == 17
        assert versions["user_role"] == 18
    finally:
        store.close()


def test_role_is_bound_to_subject_not_email(tmp_path) -> None:
    """역할은 OIDC subject에 귀속 — 이메일 변경으로 admin이 유지되고, 역방향 승격도 없다."""
    store = Store(tmp_path / "subject.db")
    try:
        admin = store.create_user("iss", "sub-admin", email=ADMIN_EMAIL)
        assert admin is not None and admin["role"] == "admin"
        changed = store.upsert_oidc_user("iss", "sub-admin", email="moved@example.com")
        assert changed is not None and changed["role"] == "admin"  # admin 유지

        member = store.create_user("iss", "sub-member", email="plain@example.com")
        assert member is not None and member["role"] == "member"
        changed = store.upsert_oidc_user("iss", "sub-member", email=ADMIN_EMAIL)
        assert changed is not None and changed["role"] == "member"  # 승격 없음
    finally:
        store.close()
