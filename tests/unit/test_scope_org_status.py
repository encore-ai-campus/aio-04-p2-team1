"""resolve_scope — 비활성 조직은 세션·커넥터 모두 거부한다."""

from __future__ import annotations

import secrets
from types import SimpleNamespace

from agentcenter.api.deps import resolve_scope
from agentcenter.security import hash_token
from agentcenter.store.db import Store


def _request(principal: dict) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(principal=principal))


def _suspend(store: Store, org_id: str) -> None:
    with store.tx() as c:
        c.execute("UPDATE organizations SET status='suspended' WHERE id=?", (org_id,))


def test_session_skips_suspended_org(tmp_path) -> None:
    store = Store(tmp_path / "scope.db")
    try:
        user = store.upsert_oidc_user("iss", "sub-scope")
        suspended = store.create_organization("Suspended")
        active = store.create_organization("Active")
        store.ensure_membership(suspended["id"], user["id"], role="operator")
        store.ensure_membership(active["id"], user["id"], role="viewer")
        _suspend(store, suspended["id"])

        scope = resolve_scope(
            _request(
                {
                    "kind": "session",
                    "user": {**user, "current_org_id": suspended["id"]},
                }
            ),
            None,
            store,
        )
        assert scope is not None
        assert scope.org_id == active["id"]
        assert scope.role == "viewer"
    finally:
        store.close()


def test_connector_in_suspended_org_is_rejected(tmp_path) -> None:
    store = Store(tmp_path / "scope.db")
    try:
        org = store.create_organization("Suspended")
        machine = store.create_machine(org["id"], "m1", os="macos")
        credential = "ac_" + secrets.token_urlsafe(24)
        conn = store.create_connector(
            org["id"], machine["id"], hash_token(credential)
        )
        _suspend(store, org["id"])
        scope = resolve_scope(
            _request({"kind": "connector", "connector": conn}),
            None,
            store,
        )
        assert scope is None
    finally:
        store.close()


def test_personal_org_creation_is_idempotent(tmp_path) -> None:
    store = Store(tmp_path / "scope.db")
    try:
        user = store.upsert_oidc_user("iss", "sub-personal")
        first = store.create_personal_org_if_absent(user["id"], "Personal")
        second = store.create_personal_org_if_absent(user["id"], "Personal")
        assert first is not None
        assert second is None
        memberships = store.list_user_memberships(user["id"])
        assert len(memberships) == 1
        assert memberships[0]["role"] == "operator"
    finally:
        store.close()
