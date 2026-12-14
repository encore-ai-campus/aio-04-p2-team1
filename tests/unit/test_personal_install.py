"""Radar -> personal install, stage 4 consent (docs/radar-install-v1.json).

Owner-only (P1), allowed reachable source (R3), scan block threshold and fail-closed scan
states (P2), unknown-license acknowledgment (P3), CAS on current values, 24h single use,
server switch default off, no approval/evidence/catalog side effects.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_local_skills import _cookie, _seed

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services import personal_install as pi
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store

URL = "/api/v1/skills/personal-installs"
DIGEST = "d" * 64


@pytest.fixture()
def make_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    stores: list[Store] = []

    def _make(**over):
        db = tmp_path / f"pi{len(stores)}.db"
        store = Store(db)
        stores.append(store)
        settings = Settings(**{"mode": "debug", "db_path": db, "personal_skill_install": True,
                               **over})
        return store, create_app(settings=settings, store=store)

    yield _make
    for store in stores:
        store.close()


def _user_id(store: Store, email: str) -> str:
    return str(store._conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()[0])


def _setup(store: Store, *, owner: str = "op", license_: str = "MIT", risk: str = "low",
           scan_status: str = "completed", rule_version: str = RULE_SET_VERSION):
    oid, mid, _cid, _cred, op, vw = _seed(store)
    if owner:
        email = "sk-op@example.com" if owner == "op" else "sk-vw@example.com"
        assert store.update_machine(mid, expected_version=1, owner_user_id=_user_id(store, email))
    with store.tx() as c:
        c.execute(
            "INSERT INTO skill_sources(id,organization_id,machine_id,source_id,path,reachable)"
            " VALUES('s1',?,?,'claude','~/.claude/skills',1)",
            (oid, mid),
        )
    asset = store.create_asset(organization_id=oid, asset_type="skill", name="table",
                               license=license_)
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="a" * 40, content_hash="h1",
        manifest=json.dumps({"license": license_ or "unverified",
                             "skill_package": {"package_sha256": DIGEST}}),
    )
    report = store.create_scan_report(
        organization_id=oid, asset_version_id=str(version["id"]), content_hash="h1",
        rule_version=rule_version, status=scan_status, risk=risk, completeness="complete",
    )
    return oid, mid, op, vw, str(version["id"]), report


def _body(mid: str, vid: str, report: dict, **consent) -> dict:
    c = {"scan_report_id": report["id"], "risk": report["risk"], "license_state": "MIT",
         "acknowledged": True, **consent}
    return {"asset_version_id": vid, "machine_id": mid, "skill_source_id": "claude",
            "consent": c}


def test_owner_consent_created_single_use_and_no_catalog_side_effects(make_env):
    store, app = make_env()
    oid, mid, op, vw, vid, report = _setup(store)
    with TestClient(app) as c:
        # skill-ops-authz-v2 — 소유자가 아닌 멤버도 consent 가능(감사 카운트는 op 1건 기준).
        r = c.post(URL, json=_body(mid, vid, report), headers=_cookie(op))
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["state"] == "valid" and data["package_sha256"] == DIGEST
        assert data["basis"] == "personal_install" and data["service_catalog_eligible"] is False
        got = c.get(f"{URL}/{data['id']}", headers=_cookie(vw))
        assert got.status_code == 200 and got.json()["state"] == "valid"

        assert store.consume_personal_install_consent(data["id"], "op-1") is True
        assert store.consume_personal_install_consent(data["id"], "op-2") is False
        assert c.get(f"{URL}/{data['id']}", headers=_cookie(vw)).json()["state"] == "used"

        audit = store._conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE action='personal_install_consented'"
        ).fetchone()[0]
        assert audit == 1
        for table in ("skill_review_evidence", "approvals"):
            n = store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            assert n == 0, table


def test_api_key_cannot_create_personal_install_consent(make_env):
    """personal_install의 세션 바인딩은 user_id 한 줄이 유일한 방어 — 회귀 고정."""
    store, app = make_env()
    _oid, mid, _op, _vw, vid, report = _setup(store)
    with TestClient(app) as c:
        r = c.post(URL, json=_body(mid, vid, report), headers={"X-API-Key": "test-machine-key"})
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "user_session_required"


def test_expired_consent_state():
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert pi.consent_state({"operation_id": "", "expires_at": past}) == "expired"


def test_switch_off_and_membership_consent_rules(make_env):
    store, app = make_env(personal_skill_install=False)
    _oid, mid, op, _vw, vid, report = _setup(store)
    with TestClient(app) as c:
        r = c.post(URL, json=_body(mid, vid, report), headers=_cookie(op))
        assert r.status_code == 403 and r.json()["error"]["code"] == "personal_install_disabled"

    # skill-ops-authz-v2 — 소유권 무관하게 멤버 consent는 성공한다(타인 소유·무소유 모두).
    store, app = make_env()
    _oid, mid, op, _vw, vid, report = _setup(store, owner="vw")
    with TestClient(app) as c:
        r = c.post(URL, json=_body(mid, vid, report), headers=_cookie(op))
        assert r.status_code == 201, r.text

    store, app = make_env()
    _oid, mid, op, _vw, vid, report = _setup(store, owner="")
    with TestClient(app) as c:
        r = c.post(URL, json=_body(mid, vid, report), headers=_cookie(op))
        assert r.status_code == 201, r.text


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"risk": "high"}, "risk_blocked"),
        ({"risk": "critical"}, "risk_blocked"),
        ({"scan_status": "failed"}, "scan_failed"),
        ({"scan_status": "timed_out"}, "scan_failed"),
        ({"scan_status": "running"}, "scan_pending"),
        ({"rule_version": "old-rules"}, "scan_stale"),
    ],
)
def test_scan_threshold_and_fail_closed(make_env, over, code):
    store, app = make_env()
    _oid, mid, op, _vw, vid, report = _setup(store, **over)
    with TestClient(app) as c:
        r = c.post(URL, json=_body(mid, vid, report), headers=_cookie(op))
        assert r.status_code == 409 and r.json()["error"]["code"] == code


def test_source_cas_ack_and_unknown_license(make_env):
    store, app = make_env()
    _oid, mid, op, _vw, vid, report = _setup(store, risk="medium")
    with TestClient(app) as c:
        bad_src = {**_body(mid, vid, report), "skill_source_id": "cursor"}
        r = c.post(URL, json=bad_src, headers=_cookie(op))
        assert r.status_code == 422 and r.json()["error"]["code"] == "source_not_allowed"
        no_src = {**_body(mid, vid, report), "skill_source_id": "codex"}
        r = c.post(URL, json=no_src, headers=_cookie(op))
        assert r.status_code == 409 and r.json()["error"]["code"] == "source_unavailable"
        r = c.post(URL, json=_body(mid, vid, report, acknowledged=False), headers=_cookie(op))
        assert r.status_code == 422 and r.json()["error"]["code"] == "consent_required"
        r = c.post(URL, json=_body(mid, vid, report, risk="low"), headers=_cookie(op))
        assert r.status_code == 409 and r.json()["error"]["code"] == "consent_stale"
        # medium risk is installable after consent (P2)
        assert c.post(URL, json=_body(mid, vid, report), headers=_cookie(op)).status_code == 201

    store, app = make_env()
    _oid, mid, op, _vw, vid, report = _setup(store, license_="")
    with TestClient(app) as c:
        body = _body(mid, vid, report, license_state="unknown")
        r = c.post(URL, json=body, headers=_cookie(op))
        assert r.status_code == 422 and r.json()["error"]["code"] == "license_ack_required"
        body["consent"]["license_acknowledged"] = True
        r = c.post(URL, json=body, headers=_cookie(op))
        assert r.status_code == 201 and r.json()["license_state"] == "unknown"
