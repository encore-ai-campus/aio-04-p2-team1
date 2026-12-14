"""디바이스 코드 등록(device authorization grant) 계약 테스트.

고정 계약:
- POST /api/v1/collector/device/start (무인증, 201)
- GET/POST /api/v1/collector/device/verify (세션 operator+, 200/404/409/410)
- POST /api/v1/collector/device/token (무인증, 202 pending / 200 approved / 400 무효)

app.py는 이 라우터를 아직 등록하지 않으므로(부모가 배선), 테스트는
create_app과 동일한 principal 미들웨어 규칙만 최소로 재현한 앱에
device_enroll.register를 직접 붙인다.
"""

from __future__ import annotations

import re
import secrets
import sqlite3

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from agentcenter.api.appctx import build_app_context
from agentcenter.api.routers import device_enroll
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import connectors as svc
from agentcenter.services.connectors import DeviceEnrollmentError
from agentcenter.store.db import Store

_VERIFY_PATH = "/api/v1/collector/device/verify"
_USER_CODE_RE = re.compile(r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "device.db")
    yield s
    s.close()


def _make_app(store: Store, tmp_path) -> FastAPI:
    settings = Settings(mode="debug", db_path=tmp_path / "device.db")
    ctx = build_app_context(store=store, settings=settings)
    app = FastAPI()
    app.state.store = store
    app.state.settings = settings

    @app.middleware("http")
    async def auth(request: Request, call_next):
        user = ctx._session_user(request)
        if user is not None:
            request.state.principal = {
                "kind": "session",
                "user": user,
                "connector": None,
            }
        elif request.url.path == _VERIFY_PATH:
            return ctx.err(401, "unauthorized", "invalid or missing credentials", request)
        return await call_next(request)

    device_enroll.register(app, ctx)
    return app


def _operator(store: Store, *, org_name: str, sub: str, role: str = "operator"):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return org, user, token


def _start(c: TestClient, **overrides):
    payload = {
        "machine": {"name": "studio-mac", "os": "macOS 15"},
        "fingerprint": "fp-device-1",
    }
    payload.update(overrides)
    return c.post("/api/v1/collector/device/start", json=payload)


def _force_expired(store: Store, enrollment_id: str) -> None:
    with store.tx() as conn:
        conn.execute(
            "UPDATE device_enrollments SET expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", enrollment_id),
        )


def _audits(store: Store, action: str) -> list:
    return store._conn.execute("SELECT * FROM audit_logs WHERE action=?", (action,)).fetchall()


# ---------- start ----------


def test_start_issues_device_and_user_codes(store: Store, tmp_path) -> None:
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        r = _start(c)
        assert r.status_code == 201
        body = r.json()
        # token_urlsafe(32) → 43자
        assert len(body["device_code"]) == 43
        assert _USER_CODE_RE.match(body["user_code"])
        # 사람이 오독하는 문자 제외
        assert not set(body["user_code"]) & set("0O1I")
        # 승인 화면의 정식 해시는 #infra — #device는 리다이렉트용 레거시.
        assert body["verification_uri"].endswith(f"/app/#infra?code={body['user_code']}")
        assert body["interval"] == 5
        assert body["expires_at"]

    row = store.get_device_enrollment_by_user_code(body["user_code"])
    assert row is not None
    assert row["status"] == "pending"
    assert row["device_code_hash"] == hash_token(body["device_code"])
    assert row["machine_name"] == "studio-mac"
    assert row["machine_os"] == "macOS 15"
    assert row["fingerprint"] == "fp-device-1"
    assert row["organization_id"] is None
    assert row["approved_by"] is None
    assert _audits(store, "device_enroll_started"), "start audit missing"


@pytest.mark.parametrize(
    "payload,field",
    [
        ({}, "machine.name"),
        ({"machine": {"name": "", "os": "linux"}}, "machine.name"),
        ({"machine": {"name": "x" * 129, "os": "linux"}}, "machine.name"),
        ({"machine": {"name": "ok", "os": "x" * 65}}, "machine.os"),
    ],
)
def test_start_validates_machine_meta(store: Store, tmp_path, payload, field) -> None:
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        r = c.post("/api/v1/collector/device/start", json=payload)
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "validation_failed"
        assert r.json()["error"]["details"]["field"] == field


# ---------- happy path ----------


def test_start_verify_approve_token_happy_path(store: Store, tmp_path) -> None:
    org, user, sess = _operator(store, org_name="OrgA", sub="op-a")
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()
        user_code = started["user_code"]

        # 1) 운영자 코드 확인 — 소문자/하이픈 생략도 정규화된다
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={"code": user_code.replace("-", "").lower()},
        )
        assert r.status_code == 200
        detail = r.json()
        assert detail["status"] == "pending"
        assert detail["machine_name"] == "studio-mac"
        assert detail["machine_os"] == "macOS 15"
        assert detail["user_code"] == user_code
        assert detail["requested_at"] and detail["expires_at"]

        # 2) 승인
        r = c.post(_VERIFY_PATH, json={"user_code": user_code})
        assert r.status_code == 200
        assert r.json() == {
            "status": "approved",
            "machine_name": "studio-mac",
            "machine_os": "macOS 15",
            "organization_id": str(org["id"]),
            "cross_org_matches": [],
        }
        c.cookies.clear()

        # 3) 폴링 → credential 1회
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 200
        issued = r.json()
        assert issued["status"] == "approved"
        assert issued["credential"].startswith("ac_")
        assert issued["connector_id"] and issued["machine_id"]
        assert issued["organization_id"] == str(org["id"])
        assert issued["recovery_epoch"]

        connector = store.get_connector(issued["connector_id"])
        machine = store.get_machine(issued["machine_id"])
        assert connector is not None and machine is not None
        assert connector["organization_id"] == str(org["id"])
        assert machine["organization_id"] == str(org["id"])
        assert machine["name"] == "studio-mac"
        assert machine["fingerprint"] == "fp-device-1"
        # credential은 해시로만 저장된다
        assert connector["credential_hash"] == hash_token(issued["credential"])

        # 4) 두 번째 폴링 → 400 device_invalid (단일 소비)
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "device_invalid"

        # 5) 재승인도 409 — 이미 소비됨
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post(_VERIFY_PATH, json={"user_code": user_code})
        assert r.status_code == 409

    row = store.get_device_enrollment_by_user_code(user_code)
    assert row is not None
    assert row["status"] == "consumed"
    assert row["consumed_at"]
    assert row["approved_by"] == f"user:{user['id']}"
    assert row["organization_id"] == str(org["id"])
    assert row["connector_id"] == issued["connector_id"]
    # 머신/커넥터는 각 1개 — 소비 tx가 한 번만 실행됐다
    assert len(store.list_machines(str(org["id"]))) == 1
    assert store.get_machine(str(issued["machine_id"]))["owner_user_id"] == str(user["id"])
    assert _audits(store, "device_enroll_approved"), "approve audit missing"
    assert _audits(store, "device_enroll_consumed"), "consume audit missing"


def test_reinstall_same_fingerprint_reuses_machine_row(store: Store, tmp_path) -> None:
    """재설치 시나리오 — 새 device code로 같은 fingerprint를 재등록하면
    머신 행을 계승해 생성 데이터를 보존하고 중복 머신을 남기지 않는다."""
    org, user, sess = _operator(store, org_name="OrgReinstall", sub="op-reinstall")
    app = _make_app(store, tmp_path)
    machine_ids: list[str] = []
    with TestClient(app) as c:
        for _ in range(2):
            started = _start(c).json()
            c.cookies.set(SESSION_COOKIE, sess)
            assert (
                c.post(_VERIFY_PATH, json={"user_code": started["user_code"]}).status_code == 200
            )
            c.cookies.clear()
            r = c.post(
                "/api/v1/collector/device/token",
                json={"device_code": started["device_code"]},
            )
            assert r.status_code == 200
            machine_ids.append(str(r.json()["machine_id"]))

    # 두 번의 등록은 같은 machine_id를 반환하고 행은 하나뿐이다.
    assert machine_ids[0] == machine_ids[1]
    assert store.get_machine(machine_ids[0]) is not None
    machines = store.list_machines(str(org["id"]))
    assert [str(m["id"]) for m in machines] == [machine_ids[1]]
    assert machines[0]["fingerprint"] == "fp-device-1"
    assert machines[0]["owner_user_id"] == str(user["id"])
    audits = [
        row
        for row in store.list_audit_logs(str(org["id"]))
        if row["action"] == "machine_reused_on_enroll"
    ]
    assert len(audits) == 1
    assert audits[0]["actor_type"] == "user"
    assert audits[0]["actor_id"] == str(user["id"])


def test_poll_pending_returns_202(store: Store, tmp_path) -> None:
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 202
        assert r.json() == {"status": "pending"}
    row = store.get_device_enrollment_by_user_code(started["user_code"])
    assert row is not None and row["status"] == "pending"


# ---------- 클라이언트 credential / 멱등 재폴링 ----------


def _token(c: TestClient, device_code: str, credential: str | None = None):
    payload = {"device_code": device_code}
    if credential is not None:
        payload["credential"] = credential
    return c.post("/api/v1/collector/device/token", json=payload)


def test_token_with_client_credential_replays_same_ids(store: Store, tmp_path) -> None:
    """클라이언트 credential — 응답에 credential을 다시 담지 않고,
    같은 credential 재폴링은 같은 ids를 멱등 재생한다."""
    org, _user, sess = _operator(store, org_name="OrgCred", sub="op-cred")
    client_cred = "ac_" + secrets.token_urlsafe(24)
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()
        c.cookies.set(SESSION_COOKIE, sess)
        assert c.post(_VERIFY_PATH, json={"user_code": started["user_code"]}).status_code == 200
        c.cookies.clear()

        r = _token(c, started["device_code"], client_cred)
        assert r.status_code == 200
        issued = r.json()
        # 클라이언트 제공 credential은 응답에 재노출하지 않는다
        assert "credential" not in issued
        assert issued["organization_id"] == str(org["id"])
        assert issued["connector_id"] and issued["machine_id"]

        connector = store.get_connector(issued["connector_id"])
        assert connector is not None
        assert connector["credential_hash"] == hash_token(client_cred)
        row = store.get_device_enrollment_by_user_code(started["user_code"])
        assert row is not None
        assert row["status"] == "consumed"
        assert row["connector_id"] == issued["connector_id"]

        # 응답 유실 복구 — 같은 credential이면 같은 ids, credential 없음
        replay = _token(c, started["device_code"], client_cred)
        assert replay.status_code == 200
        body = replay.json()
        assert "credential" not in body
        assert body["connector_id"] == issued["connector_id"]
        assert body["machine_id"] == issued["machine_id"]
        assert body["organization_id"] == issued["organization_id"]
        assert _audits(store, "device_enroll_replayed"), "replay audit missing"

        # 다른 credential은 400 — 소비된 코드는 credential 소지 증명이 필요
        wrong = _token(c, started["device_code"], "ac_" + secrets.token_urlsafe(24))
        assert wrong.status_code == 400
        assert wrong.json()["error"]["code"] == "device_invalid"

        # credential 없는 재폴링도 400 (재생 불가)
        assert _token(c, started["device_code"]).status_code == 400

        # 머신은 한 번만 생성됐다
        assert len(store.list_machines(str(org["id"]))) == 1


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "ac_short",
        "ac_" + "a" * 19,
        "ac_" + "a" * 65,
        "ac_" + "!" * 20,
        "AC_" + "a" * 20,
        123,
    ],
)
def test_token_rejects_malformed_credential(store: Store, tmp_path, bad) -> None:
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        r = _token(c, "device-code", bad)
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "validation_failed"
        assert r.json()["error"]["details"]["field"] == "credential"


def test_token_ownerless_legacy_machine_is_reused_for_approver(store: Store, tmp_path) -> None:
    """소유자 미지정 레거시 머신은 재등록 시 행을 계승하고 승인자
    소유가 된다 — owner 도입 전 설치분이 422로 영구히 막히지 않게 한다."""
    org, user, sess = _operator(store, org_name="OrgLegacyClaim", sub="op-legacy-claim")
    legacy = store.create_machine(
        str(org["id"]),
        "legacy-pc",
        os="windows",
        fingerprint="fp-device-1",
        owner_user_id="",
    )
    app = _make_app(store, tmp_path)
    with TestClient(app, raise_server_exceptions=False) as c:
        started = _start(c).json()
        c.cookies.set(SESSION_COOKIE, sess)
        assert c.post(_VERIFY_PATH, json={"user_code": started["user_code"]}).status_code == 200
        c.cookies.clear()

        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 200
        new_machine_id = str(r.json()["machine_id"])
        assert new_machine_id == str(legacy["id"])

    assert store.get_machine(str(legacy["id"])) is not None
    machine = store.get_machine(new_machine_id)
    assert machine is not None
    assert machine["owner_user_id"] == str(user["id"])


def test_token_owner_conflict_returns_422_instead_of_500(store: Store, tmp_path) -> None:
    """같은 fingerprint라도 소유자가 다른 기존 머신이면 소비 tx는 롤백하고
    클라이언트는 만료까지 재폴링하지 않도록 명확한 422를 받는다."""
    org, _user, sess = _operator(store, org_name="OrgOwnerConflict", sub="op-owner-conflict")
    other = store.upsert_oidc_user("https://idp.test", "other-owner")
    store.create_machine(
        str(org["id"]),
        "legacy-pc",
        os="windows",
        fingerprint="fp-device-1",
        owner_user_id=str(other["id"]),
    )
    app = _make_app(store, tmp_path)
    with TestClient(app, raise_server_exceptions=False) as c:
        started = _start(c).json()
        c.cookies.set(SESSION_COOKIE, sess)
        assert c.post(_VERIFY_PATH, json={"user_code": started["user_code"]}).status_code == 200
        c.cookies.clear()

        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "validation_failed"
        assert r.json()["error"]["details"]["field"] == "machine.fingerprint"

    row = store.get_device_enrollment_by_user_code(started["user_code"])
    assert row is not None
    assert row["status"] == "approved"
    assert row["connector_id"] is None


# ---------- expiry ----------


def test_expired_verify_410_and_token_400(store: Store, tmp_path) -> None:
    _org, _user, sess = _operator(store, org_name="OrgExp", sub="op-exp")
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()
        row = store.get_device_enrollment_by_user_code(started["user_code"])
        assert row is not None
        _force_expired(store, str(row["id"]))

        c.cookies.set(SESSION_COOKIE, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={"code": started["user_code"]},
        )
        assert r.status_code == 200
        assert r.json()["status"] == "expired"

        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 410
        assert r.json()["error"]["code"] == "expired"
        c.cookies.clear()

        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "device_invalid"


def test_approved_but_expired_token_is_invalid(store: Store, tmp_path) -> None:
    org, _user, _sess = _operator(store, org_name="OrgExp2", sub="op-exp2")
    started = svc.start_device_enrollment(store, "pc", "linux")
    svc.approve_device_enrollment(store, started["user_code"], str(org["id"]), "user:approver")
    row = store.get_device_enrollment_by_user_code(started["user_code"])
    assert row is not None
    _force_expired(store, str(row["id"]))

    with pytest.raises(DeviceEnrollmentError) as exc:
        svc.poll_device_enrollment(store, started["device_code"])
    assert exc.value.status == 400
    # 만료 전이가 커밋돼 이후 조회에도 반영된다
    fresh = store.get_device_enrollment_by_user_code(started["user_code"])
    assert fresh is not None and fresh["status"] == "expired"
    # machine/connector는 만들어지지 않았다
    assert store.list_machines(str(org["id"])) == []


# ---------- not found / isolation / roles ----------


def test_approved_but_expired_verify_lookup_reports_expired(store: Store) -> None:
    """승인 후 소비 전에 만료된 코드도 운영자 조회에서 expired로 보여야 한다."""
    org, _user, _sess = _operator(store, org_name="OrgExp3", sub="op-exp3")
    started = svc.start_device_enrollment(store, "pc", "linux")
    svc.approve_device_enrollment(store, started["user_code"], str(org["id"]), "user:approver")
    row = store.get_device_enrollment_by_user_code(started["user_code"])
    assert row is not None
    _force_expired(store, str(row["id"]))

    detail = svc.get_device_enrollment(store, started["user_code"])
    assert detail is not None
    assert detail["status"] == "expired"


def test_unknown_codes(store: Store, tmp_path) -> None:
    _org, _user, sess = _operator(store, org_name="OrgUnknown", sub="op-unknown")
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={"code": "ZZZZ-ZZZZ"},
        )
        assert r.status_code == 404
        r = c.post(_VERIFY_PATH, json={"user_code": "ZZZZ-ZZZZ"})
        assert r.status_code == 404
        r = c.post(_VERIFY_PATH, json={"user_code": "short"})
        assert r.status_code == 404
        c.cookies.clear()
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": "not-a-real-device-code"},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "device_invalid"


def test_wrong_org_approval_binds_approver_org(store: Store, tmp_path) -> None:
    org_a, _ua, sess_a = _operator(store, org_name="OrgIsoA", sub="op-iso-a")
    org_b, _ub, sess_b = _operator(store, org_name="OrgIsoB", sub="op-iso-b")
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()

        # B가 승인 — 결합 조직은 B여야 한다(클라이언트/다른 조직 주장 무시)
        c.cookies.set(SESSION_COOKIE, sess_b)
        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 200
        c.cookies.clear()
        r = c.post(
            "/api/v1/collector/device/token",
            json={"device_code": started["device_code"]},
        )
        assert r.status_code == 200
        issued = r.json()
        connector = store.get_connector(issued["connector_id"])
        machine = store.get_machine(issued["machine_id"])
        assert connector is not None and machine is not None
        assert connector["organization_id"] == str(org_b["id"])
        assert machine["organization_id"] == str(org_b["id"])

        # A는 이 등록에서 아무 것도 얻지 못한다 — 결합된 B 조직이 아니면
        # 조회/재승인 모두 404 (존재 여부 비노출).
        c.cookies.set(SESSION_COOKIE, sess_a)
        r = c.get(_VERIFY_PATH, params={"code": started["user_code"]})
        assert r.status_code == 404
        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 404
        assert store.list_machines(str(org_a["id"])) == []

        # 결합 조직 B는 계속 조회할 수 있다
        c.cookies.set(SESSION_COOKIE, sess_b)
        r = c.get(_VERIFY_PATH, params={"code": started["user_code"]})
        assert r.status_code == 200
        assert r.json()["organization_id"] == str(org_b["id"])
        assert r.json()["status"] == "consumed"


def test_verify_allows_member_viewer(store: Store, tmp_path) -> None:
    """v2 — 조직 멤버는 역할 무관하게 device verify를 쓸 수 있다.

    멤버가 자기 머신 수집기를 스스로 등록하는 플로우의 핵심 경로다.
    무세션은 여전히 401이다."""
    _org, _user, sess = _operator(store, org_name="OrgViewer", sub="op-viewer", role="viewer")
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        started = _start(c).json()
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.get(
            "/api/v1/collector/device/verify",
            params={"code": started["user_code"]},
        )
        assert r.status_code == 200, r.text
        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 200, r.text
        # 무세션은 401
        c.cookies.clear()
        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 401


# ---------- 단일 소비 원자성 (store CAS) ----------


def test_consume_cas_is_single_use(store: Store) -> None:
    org = store.create_organization("OrgCas")
    started = svc.start_device_enrollment(store, "cas-pc", "linux")
    row = store.get_device_enrollment_by_user_code(started["user_code"])
    assert row is not None
    approved = store.approve_device_enrollment(str(row["id"]), str(org["id"]), "user:cas")
    assert approved is not None
    assert store.consume_device_enrollment(str(row["id"])) is True
    assert store.consume_device_enrollment(str(row["id"])) is False
    # 승인 CAS도 한 번만 성공한다
    assert store.approve_device_enrollment(str(row["id"]), str(org["id"]), "user:cas") is None


def test_token_without_device_code_is_422(store: Store, tmp_path) -> None:
    app = _make_app(store, tmp_path)
    with TestClient(app) as c:
        r = c.post("/api/v1/collector/device/token", json={})
        assert r.status_code == 422
        assert r.json()["error"]["details"]["field"] == "device_code"


def test_verify_rate_limits_failures_but_not_valid_use(store: Store, tmp_path) -> None:
    """실패한 verify 조회/승인만 IP당 30회/분 — 유효 운영자 조회·승인은
    레이트리밋 상태에서도 통과한다."""
    _org, _user, sess = _operator(store, org_name="OrgVerifyRl", sub="op-verify-rl")
    app = _make_app(store, tmp_path)
    # 전역 카운터는 scope+IP 키라 고유 IP로 다른 테스트와 격리한다.
    with TestClient(app, client=("198.51.100.7", 50001)) as c:
        started = _start(c).json()
        c.cookies.set(SESSION_COOKIE, sess)
        for i in range(30):
            r = c.get(_VERIFY_PATH, params={"code": "ZZZZ-ZZZZ"})
            assert r.status_code == 404, (i, r.status_code)
        r = c.get(_VERIFY_PATH, params={"code": "ZZZZ-ZZZZ"})
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "too_many_attempts"

        # 유효 조회와 승인은 스로틀되지 않는다
        r = c.get(_VERIFY_PATH, params={"code": started["user_code"]})
        assert r.status_code == 200
        r = c.post(_VERIFY_PATH, json={"user_code": started["user_code"]})
        assert r.status_code == 200
        assert r.json()["organization_id"] == str(_org["id"])


def test_existing_db_reopen_adds_connector_id(tmp_path) -> None:
    """connector_id가 없던 기존 DB를 다시 열면 pre-schema ensure가
    컬럼을 보강하고 기존 행을 보존한다."""
    path = tmp_path / "legacy-device.db"
    store = Store(path)
    store.create_organization("OrgLegacyDevice")
    started = svc.start_device_enrollment(store, "legacy-pc", "linux")
    store.close()

    conn = sqlite3.connect(str(path))
    conn.execute("ALTER TABLE device_enrollments DROP COLUMN connector_id")
    conn.commit()
    conn.close()

    store2 = Store(path)
    try:
        cols = {str(r[1]) for r in store2._conn.execute("PRAGMA table_info(device_enrollments)")}
        assert "connector_id" in cols
        row = store2.get_device_enrollment_by_user_code(started["user_code"])
        assert row is not None
        assert row["connector_id"] is None
        assert row["machine_name"] == "legacy-pc"
    finally:
        store2.close()
