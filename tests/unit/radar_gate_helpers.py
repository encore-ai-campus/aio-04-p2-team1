"""Shared setup for tests that read Radar lists (radar-access-v2 needs a live collector)."""

import secrets

from agentcenter.security import hash_token


def connect_owned(store, oid, user_id, name="own-pc"):
    """An owned machine with a connector whose heartbeat was just received."""
    machine = store.create_machine(oid, name, owner_user_id=str(user_id))
    cred = "conn-" + secrets.token_urlsafe(16)
    connector = store.create_connector(oid, str(machine["id"]), hash_token(cred))
    store.touch_connector_seen(str(connector["id"]))
    return str(machine["id"]), str(connector["id"])


def connect_seeded(store, oid):
    """Give both users created by test_local_skills._seed a connected machine of their own."""
    for ident in ("sk-op", "sk-viewer"):
        user = store.upsert_oidc_user("https://idp.test", ident)
        connect_owned(store, oid, user["id"], name=f"{ident}-pc")
