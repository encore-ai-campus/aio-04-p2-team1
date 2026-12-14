"""enrollment-org-selection-v1 — 명시 조직 선택과 wrong-org 안전망 계약 테스트."""

from __future__ import annotations

import json
import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "orgsel.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "orgsel.db"), store=store)
    yield store, app
    store.close()


def _session_user(
    store: Store,
    memberships: list[tuple[str, str]],
    *,
    sub: str = "orgsel-user",
) -> tuple[dict, list[dict], str]:
    """사용자 1명 + (조직명, 역할) 멤버십 목록 + 첫 조직 current 세션."""
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    orgs = []
    for name, role in memberships:
        org = store.create_organization(name)
        if role:
            store.ensure_membership(str(org["id"]), str(user["id"]), role=role)
        orgs.append(org)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(orgs[0]["id"]))
    return user, orgs, token


def _set_session(c: TestClient, token: str) -> None:
    c.cookies.set(SESSION_COOKIE, token)


def _audit_details(store: Store, organization_id: str, action: str) -> list[dict]:
    rows = [row for row in store.list_audit_logs(organization_id) if row["action"] == action]
    out = []
    for row in rows:
        details = row["redacted_details"]
        out.append(json.loads(details) if isinstance(details, str) else details)
    return out


def _start_device(c: TestClient, fingerprint: str = "fp-orgsel") -> dict:
    r = c.post(
        "/api/v1/collector/device/start",
        json={
            "machine": {"name": "studio-mac", "os": "macOS 15"},
            "fingerprint": fingerprint,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_connector_enrollment_explicit_org_accepted_without_switching(api_env) -> None:
    """세션 current org는 A인데도 operator 멤버십이 있는 B를 명시하면 B에 발급된다."""
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgCurrent", "operator"), ("OrgTarget", "operator")],
        sub="orgsel-explicit",
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        r = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": str(orgs[1]["id"])},
        )
        assert r.status_code == 201, r.text
        issued = r.json()

        row = store._conn.execute(
            "SELECT organization_id FROM connector_enrollments WHERE id=?",
            (issued["enrollment_id"],),
        ).fetchone()
        assert row["organization_id"] == str(orgs[1]["id"])
        # 명시 선택은 일회성 요청 파라미터다 — 세션 current org를 바꾸지 않는다.
        me = c.get("/api/v1/me")
        assert me.status_code == 200
        assert me.json()["current_org_id"] == str(orgs[0]["id"])

        c.cookies.clear()
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {"name": "target-pc", "os": "linux"},
            },
        )
        assert r.status_code == 201, r.text
        enrolled = r.json()
        assert enrolled["organization_id"] == str(orgs[1]["id"])
        assert enrolled["cross_org_match_count"] == 0


def test_explicit_operator_target_works_when_current_org_is_viewer(api_env) -> None:
    """current org의 낮은 역할에 갇히지 않는다 — 대상 org의 operator 멤버십을 본다."""
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgViewerCurrent", "viewer"), ("OrgOperatorTarget", "operator")],
        sub="orgsel-cross-role",
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        r = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": str(orgs[1]["id"])},
        )
        assert r.status_code == 201, r.text
        row = store._conn.execute(
            "SELECT organization_id FROM connector_enrollments WHERE id=?",
            (r.json()["enrollment_id"],),
        ).fetchone()
        assert row["organization_id"] == str(orgs[1]["id"])


@pytest.mark.parametrize("path", ["/api/v1/connector-enrollments", "/api/v1/install-keys"])
def test_explicit_org_rejects_nonmember_viewer_and_unknown(api_env, path: str) -> None:
    """비멤버·viewer-only·미존재 조직은 구분하지 않고 403이다."""
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgCurrentReject", "operator"), ("OrgViewerTarget", "viewer")],
        sub=f"orgsel-reject-{path.rsplit('/', 1)[-1]}",
    )
    foreign = store.create_organization(f"OrgForeign{path}")
    with TestClient(app) as c:
        _set_session(c, sess)
        for org_id in (str(orgs[1]["id"]), str(foreign["id"]), "org-does-not-exist"):
            r = c.post(path, json={"organization_id": org_id})
            assert r.status_code == 403, (path, org_id, r.text)
            assert r.json()["error"]["code"] == "forbidden"
        enrollment_count = store._conn.execute(
            "SELECT COUNT(*) AS n FROM connector_enrollments",
        ).fetchone()["n"]
        assert enrollment_count == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM install_keys").fetchone()["n"] == 0


@pytest.mark.parametrize("path", ["/api/v1/connector-enrollments", "/api/v1/install-keys"])
@pytest.mark.parametrize("bad", [123, True, "", "   ", ["org"]])
def test_explicit_org_malformed_is_422(api_env, path: str, bad) -> None:
    store, app = api_env
    _user, _orgs, sess = _session_user(
        store,
        [("OrgMalformed", "operator")],
        sub=f"orgsel-malformed-{path.rsplit('/', 1)[-1]}-{type(bad).__name__}",
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        r = c.post(path, json={"organization_id": bad})
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "validation_failed"
        assert r.json()["error"]["details"]["field"] == "organization_id"


def test_explicit_org_rejects_suspended_org_and_inactive_membership(api_env) -> None:
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgStateCurrent", "operator"), ("OrgStateTarget", "operator")],
        sub="orgsel-state",
    )
    target = str(orgs[1]["id"])
    with TestClient(app) as c:
        _set_session(c, sess)
        with store.tx() as conn:
            conn.execute("UPDATE organizations SET status='suspended' WHERE id=?", (target,))
        r = c.post("/api/v1/connector-enrollments", json={"organization_id": target})
        assert r.status_code == 403, r.text

        with store.tx() as conn:
            conn.execute("UPDATE organizations SET status='active' WHERE id=?", (target,))
            conn.execute(
                "UPDATE memberships SET status='inactive' WHERE organization_id=?",
                (target,),
            )
        r = c.post("/api/v1/connector-enrollments", json={"organization_id": target})
        assert r.status_code == 403, r.text


def test_explicit_org_ignores_global_admin_role(api_env) -> None:
    """legacy omission은 전역 admin 승격을 따르지만 explicit target은 멤버십만 본다."""
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [("OrgGlobalRole", "viewer")],
        sub="orgsel-global-admin",
    )
    with store.tx() as conn:
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (str(user["id"]),))
    with TestClient(app) as c:
        _set_session(c, sess)
        org_id = str(orgs[0]["id"])
        omitted = c.post("/api/v1/connector-enrollments", json={})
        assert omitted.status_code == 201, omitted.text
        explicit = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": org_id},
        )
        assert explicit.status_code == 403, explicit.text


def test_install_key_explicit_org_accepted(api_env) -> None:
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgKeyCurrent", "operator"), ("OrgKeyTarget", "operator")],
        sub="orgsel-key",
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        r = c.post(
            "/api/v1/install-keys",
            json={"label": "fleet-b", "organization_id": str(orgs[1]["id"])},
        )
        assert r.status_code == 201, r.text
        key = r.json()["key"]
        keys = store.list_install_keys(str(orgs[1]["id"]))
        assert len(keys) == 1
        assert keys[0]["label"] == "fleet-b"
        assert store.list_install_keys(str(orgs[0]["id"])) == []

        c.cookies.clear()
        r = c.post(
            "/api/v1/connectors/enroll",
            json={"token": key, "machine": {"name": "fleet-pc", "os": "linux"}},
        )
        assert r.status_code == 201, r.text
        assert r.json()["organization_id"] == str(orgs[1]["id"])


def test_api_key_explicit_org_is_rejected(api_env) -> None:
    """API 키는 멤버십이 없으므로 명시 org 선택으로 권한 범위를 넓히지 않는다."""
    store, app = api_env
    first = store.create_organization("OrgApiKeyFirst")
    other = store.create_organization("OrgApiKeyOther")
    with TestClient(app) as c:
        r = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": str(other["id"])},
            headers={"X-API-Key": "test-machine-key"},
        )
        assert r.status_code == 403, r.text
        assert r.json()["error"]["message"] == (
            "requires active operator membership in the target organization"
        )
        enrollment_count = store._conn.execute(
            "SELECT COUNT(*) AS n FROM connector_enrollments",
        ).fetchone()["n"]
        assert enrollment_count == 0
        assert store.get_organization(str(first["id"])) is not None


def test_device_approval_explicit_org_controls_binding(api_env) -> None:
    """current org가 viewer여도 명시한 operator org으로 device 승인이 결합된다."""
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [("OrgDeviceViewer", "viewer"), ("OrgDeviceTarget", "operator")],
        sub="orgsel-device",
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[1]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "pending"
        assert r.json()["cross_org_matches"] == []

        r = c.post(
            "/api/v1/collector/device/verify",
            json={
                "user_code": started["user_code"],
                "organization_id": str(orgs[1]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["organization_id"] == str(orgs[1]["id"])
        assert r.json()["cross_org_matches"] == []

        c.cookies.clear()
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["organization_id"] == str(orgs[1]["id"])
        machine = store.get_machine(str(r.json()["machine_id"]))
        assert machine is not None
        assert machine["organization_id"] == str(orgs[1]["id"])
        assert machine["owner_user_id"] == str(user["id"])


def test_device_lookup_explicit_org_preserves_bound_org_isolation(api_env) -> None:
    """이미 B에 결합된 코드는 명시 target이 A이면 여전히 404다."""
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgLookupA", "operator"), ("OrgLookupB", "operator")],
        sub="orgsel-lookup",
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, sess)
        approved = c.post(
            "/api/v1/collector/device/verify",
            json={
                "user_code": started["user_code"],
                "organization_id": str(orgs[1]["id"]),
            },
        )
        assert approved.status_code == 200, approved.text
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert r.status_code == 404
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[1]["id"]),
            },
        )
        assert r.status_code == 200
        assert r.json()["organization_id"] == str(orgs[1]["id"])


def test_cross_org_signal_count_and_audit_without_identifiers(api_env) -> None:
    """완료 응답·감사는 건수만 알린다 — 다른 조직 id/name/fingerprint는 싣지 않는다."""
    store, app = api_env
    _user, orgs, sess = _session_user(
        store,
        [("OrgSignalTarget", "operator"), ("OrgSignalOther", "operator")],
        sub="orgsel-signal",
    )
    other_owner = store.upsert_oidc_user(
        "https://idp.test",
        "orgsel-other-owner",
        display_name="other owner",
        email="other-owner@example.com",
    )
    # owner 불일치는 파괴적 retirement guard일 뿐, 이 비파괴 경고를 눌러서는 안 된다.
    foreign = store.create_machine(
        str(orgs[1]["id"]),
        "shared-pc",
        fingerprint="fp-orgsel",
        owner_user_id=str(other_owner["id"]),
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        issued = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": str(orgs[0]["id"])},
        ).json()
        c.cookies.clear()
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {
                    "name": "shared-pc",
                    "os": "linux",
                    "fingerprint": "fp-orgsel",
                },
            },
        )
        assert r.status_code == 201, r.text
        assert r.json()["cross_org_match_count"] == 1

        assert store.get_machine(str(foreign["id"])) is not None, (
            "live duplicate must not be retired"
        )
        details = _audit_details(store, str(orgs[0]["id"]), "connector_enrolled")
        assert len(details) == 1
        assert details[0]["cross_org_match_count"] == 1
        blob = json.dumps(details[0])
        assert str(orgs[1]["id"]) not in blob
        assert "OrgSignalOther" not in blob
        assert "fp-orgsel" not in blob


def test_cross_org_signal_suppressed_without_operator_membership(api_env) -> None:
    """다른 조직 operator가 아니면 enrollment은 성공하지만 신호는 비어 있다."""
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [("OrgNoLeakTarget", "operator"), ("OrgNoLeakOther", "viewer")],
        sub="orgsel-noleak",
    )
    store.create_machine(
        str(orgs[1]["id"]),
        "shared-pc",
        fingerprint="fp-orgsel",
        owner_user_id=str(user["id"]),
    )
    with TestClient(app) as c:
        _set_session(c, sess)
        issued = c.post(
            "/api/v1/connector-enrollments",
            json={"organization_id": str(orgs[0]["id"])},
        ).json()
        c.cookies.clear()
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {
                    "name": "shared-pc",
                    "os": "linux",
                    "fingerprint": "fp-orgsel",
                },
            },
        )
        assert r.status_code == 201, r.text
        assert r.json()["cross_org_match_count"] == 0
        details = _audit_details(store, str(orgs[0]["id"]), "connector_enrolled")
        assert len(details) == 1
        assert "cross_org_match_count" not in details[0]


def test_device_verify_surfaces_guarded_cross_org_matches(api_env) -> None:
    """운영자 인증 verify 응답은 다른 operator 조직의 id/name을 보여 준다."""
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [("OrgDeviceSignalTarget", "operator"), ("OrgDeviceSignalOther", "operator")],
        sub="orgsel-device-signal",
    )
    foreign = store.create_machine(
        str(orgs[1]["id"]),
        "shared-pc",
        fingerprint="fp-orgsel",
        owner_user_id=str(user["id"]),
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, sess)
        params = {
            "code": started["user_code"],
            "organization_id": str(orgs[0]["id"]),
        }
        r = c.get("/api/v1/collector/device/verify", params=params)
        assert r.status_code == 200, r.text
        detail = r.json()
        assert detail["cross_org_matches"] == [
            {
                "organization_id": str(orgs[1]["id"]),
                "organization_name": "OrgDeviceSignalOther",
            }
        ]
        assert "fingerprint" not in detail

        r = c.post(
            "/api/v1/collector/device/verify",
            json={
                "user_code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["cross_org_matches"] == detail["cross_org_matches"]

        c.cookies.clear()
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["cross_org_match_count"] == 1

        _set_session(c, sess)
        r = c.get("/api/v1/collector/device/verify", params=params)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "consumed"
        assert r.json()["cross_org_matches"] == detail["cross_org_matches"]

        assert store.get_machine(str(foreign["id"])) is not None
        details = _audit_details(store, str(orgs[0]["id"]), "device_enroll_consumed")
        assert len(details) == 1
        assert details[0]["cross_org_match_count"] == 1
        blob = json.dumps(details[0])
        assert str(orgs[1]["id"]) not in blob
        assert "OrgDeviceSignalOther" not in blob
        assert "fp-orgsel" not in blob


def test_post_completion_matches_require_viewer_operator_in_match_org(api_env) -> None:
    """승인자는 다른 조직 operator여도, 그곳 operator가 아닌 조회자에겐 이름을 숨긴다."""
    store, app = api_env
    approver, orgs, approver_sess = _session_user(
        store,
        [("OrgViewerGuardTarget", "operator"), ("OrgViewerGuardOther", "operator")],
        sub="orgsel-approver",
    )
    store.create_machine(
        str(orgs[1]["id"]),
        "shared-pc",
        fingerprint="fp-orgsel",
        owner_user_id=str(approver["id"]),
    )
    viewer = store.upsert_oidc_user(
        "https://idp.test",
        "orgsel-target-only-viewer",
        display_name="target only",
        email="target-only@example.com",
    )
    store.ensure_membership(str(orgs[0]["id"]), str(viewer["id"]), role="operator")
    viewer_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(
        viewer["id"],
        hash_token(viewer_token),
        org_id=str(orgs[0]["id"]),
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, approver_sess)
        approved = c.post(
            "/api/v1/collector/device/verify",
            json={
                "user_code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert approved.status_code == 200, approved.text
        assert len(approved.json()["cross_org_matches"]) == 1
        c.cookies.clear()
        consumed = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert consumed.status_code == 200, consumed.text

        _set_session(c, viewer_token)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "consumed"
        assert r.json()["cross_org_matches"] == []


def test_device_verify_hides_cross_org_matches_without_other_operator(api_env) -> None:
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [("OrgDeviceHideTarget", "operator"), ("OrgDeviceHideOther", "viewer")],
        sub="orgsel-device-hide",
    )
    store.create_machine(
        str(orgs[1]["id"]),
        "shared-pc",
        fingerprint="fp-orgsel",
        owner_user_id=str(user["id"]),
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["cross_org_matches"] == []


def test_cross_org_match_uses_legacy_reported_fingerprint_not_hostname(api_env) -> None:
    """증거는 machine-identity-v1과 같다 — legacy credential fp는 맞고 hostname은 아니다."""
    store, app = api_env
    user, orgs, sess = _session_user(
        store,
        [
            ("OrgLegacyTarget", "operator"),
            ("OrgLegacyOther", "operator"),
            ("OrgLegacyHostOnly", "operator"),
        ],
        sub="orgsel-legacy-signal",
    )
    legacy = store.create_machine(
        str(orgs[1]["id"]),
        "different-name",
        fingerprint="",
        owner_user_id=str(user["id"]),
    )
    connector = store.create_connector(
        str(orgs[1]["id"]), str(legacy["id"]), hash_token("legacy-cred")
    )
    assert (
        store.update_connector_status(
            str(connector["id"]),
            "0.2.0",
            {},
            "2026-01-01T00:00:00+00:00",
            reported_fingerprint="fp-orgsel",
        )
        is not None
    )
    # hostname만 같은 행은 fingerprint가 다르므로 증거가 아니다. 별도 조직에
    # 두어 hostname을 evidence로 오인하면 cross_org_matches가 늘어나는지 본다.
    store.create_machine(
        str(orgs[2]["id"]),
        "studio-mac",
        fingerprint="fp-unrelated",
        owner_user_id=str(user["id"]),
    )
    with TestClient(app) as c:
        started = _start_device(c)
        _set_session(c, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={
                "code": started["user_code"],
                "organization_id": str(orgs[0]["id"]),
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["cross_org_matches"] == [
            {
                "organization_id": str(orgs[1]["id"]),
                "organization_name": "OrgLegacyOther",
            }
        ]
