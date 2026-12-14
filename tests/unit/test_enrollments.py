"""spec 009 US1 — 미바인딩 enrollment 토큰·enroll 머신 자동 생성 테스트.

contracts/self-enroll.md 계약 검증:

- POST /connector-enrollments: machine_id 생략/null → 미바인딩 토큰
  (응답 machine_id=null), 제공 시 기존 바인딩 동작
- POST /connectors/enroll: 미바인딩 토큰 + machine{name,os} 필수 →
  서버가 토큰 org로 머신 행 자동 생성 후 connector 발급.
  machine 누락·검증 실패 → 422 validation_failed(field 지정),
  토큰은 소비되지 않아 재시도 가능. 바인딩 토큰은 machine 무시.
- org는 토큰의 organization_id만 사용 — 요청 본문의 org 주장은 불신.
"""

from __future__ import annotations

import json
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import connectors as connector_svc
from agentcenter.services.connectors import EnrollMachineError
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def _org(store: Store, name: str = "Org") -> dict:
    return store.create_organization(name)


def test_existing_machine_owner_column_migration(tmp_path) -> None:
    path = tmp_path / "legacy-owner.db"
    old = Store(path)
    org = _org(old)
    machine = old.create_machine(str(org["id"]), "old-pc")
    with old.tx() as db:
        db.execute("DELETE FROM schema_migrations WHERE name='machine_owner'")
        db.execute("ALTER TABLE machines DROP COLUMN owner_user_id")
    old.close()
    upgraded = Store(path)
    try:
        assert upgraded.get_machine(str(machine["id"]))["owner_user_id"] == ""
        assert any(row["name"] == "machine_owner" for row in upgraded.schema_migrations())
    finally:
        upgraded.close()


# ---------- 서비스 레벨: 미바인딩 토큰 발급·소비 ----------


def test_issue_enrollment_without_machine_id(store: Store) -> None:
    """machine_id=None → 미바인딩 토큰 행이 발급된다."""
    org = _org(store)
    token, row = connector_svc.issue_enrollment(store, org["id"], None)
    assert row["organization_id"] == org["id"]
    assert row["machine_id"] is None
    # 평문 토큰은 반환값에만 — DB에는 해시만
    assert row["token_hash"] == hash_token(token)


def test_enroll_unbound_token_creates_machine(store: Store) -> None:
    """미바인딩 토큰 + machine{name,os} → 머신 자동 생성 + connector 발급."""
    org = _org(store)
    token, _row = connector_svc.issue_enrollment(store, org["id"], None)

    result = connector_svc.enroll_with_token(
        store, token, machine={"name": "studio-mac", "os": "macOS 15"}
    )
    assert result is not None
    connector, credential = result
    machine_id = str(connector["machine_id"])
    machine = store.get_machine(machine_id)
    assert machine is not None
    assert machine["name"] == "studio-mac"
    assert machine["os"] == "macOS 15"
    # 조직은 토큰의 org — 클라이언트 주장이 아니라 서버 측 값
    assert machine["organization_id"] == org["id"]
    assert connector["organization_id"] == org["id"]
    assert credential.startswith("ac_")


def test_enroll_unbound_token_ignores_client_org_claim(store: Store) -> None:
    """machine 페이로드에 org 주장을 섞어 보내도 무시된다 — org는 토큰 소속."""
    org = _org(store, "OrgReal")
    other = _org(store, "OrgOther")
    token, _row = connector_svc.issue_enrollment(store, org["id"], None)

    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={
            "name": "pc-1",
            "os": "linux",
            "organization_id": other["id"],  # 위조 주장 — 무시돼야 함
        },
    )
    assert result is not None
    connector, _cred = result
    machine = store.get_machine(str(connector["machine_id"]))
    assert machine is not None
    assert machine["organization_id"] == org["id"]
    assert machine["organization_id"] != other["id"]


def test_enroll_fingerprint_scoped_to_org(store: Store) -> None:
    """user principal/operator 증거가 없으면 타 조직 같은 fp/hostname은 건드리지 않는다."""
    org1 = _org(store, "Org1")
    org2 = _org(store, "Org2")
    t1, _ = connector_svc.issue_enrollment(store, org1["id"], None)
    r1 = connector_svc.enroll_with_token(
        store, t1, machine={"name": "same-host", "os": "linux", "fingerprint": "same-fp"}
    )
    assert r1 is not None
    t2, _ = connector_svc.issue_enrollment(store, org2["id"], None)
    r2 = connector_svc.enroll_with_token(
        store, t2, machine={"name": "same-host", "os": "linux", "fingerprint": "same-fp"}
    )
    assert r2 is not None
    assert str(r1[0]["machine_id"]) != str(r2[0]["machine_id"])
    assert store.get_machine(str(r1[0]["machine_id"])) is not None


def test_enroll_fingerprint_reuses_machine_row_preserving_data(store: Store) -> None:
    """같은 하드웨어 fingerprint 재등록은 머신 행을 재사용한다 — 번역·검토 결정
    같은 머신 스코프 생성 데이터를 보존하면서 credential만 회전한다."""
    org = _org(store)
    token1, _ = connector_svc.issue_enrollment(store, org["id"], None)
    first = connector_svc.enroll_with_token(
        store,
        token1,
        machine={"name": "desktop-x", "os": "windows", "fingerprint": "fp-reuse"},
    )
    assert first is not None
    old_connector, _old_credential = first
    old_machine_id = str(old_connector["machine_id"])
    old_installation = store.create_client_installation(
        str(org["id"]), machine_id=old_machine_id, client_name="old-client"
    )
    korean_row, _op = store.create_local_korean_request(
        str(org["id"]),
        machine_id=old_machine_id,
        source_id="claude",
        name="demo-skill",
        package_sha256="a" * 64,
        config_version="test-v1",
        requested_by="test",
    )
    decision, created = store.create_skill_inspection_decision(
        str(org["id"]),
        machine_id=old_machine_id,
        source_id="claude",
        name="demo-skill",
        package_sha256="a" * 64,
        rule_set_version="rules-test",
        decision="dismiss",
        decided_by="test",
    )
    assert created

    token2, _ = connector_svc.issue_enrollment(store, org["id"], None)
    second = connector_svc.enroll_with_token(
        store,
        token2,
        machine={"name": "desktop-x", "os": "windows", "fingerprint": "fp-reuse"},
    )
    assert second is not None
    new_connector, _new_credential = second
    new_machine_id = str(new_connector["machine_id"])

    # 행 계승 — 같은 머신 id를 유지하고 데이터는 전부 살아있다.
    assert new_machine_id == old_machine_id
    machines = store.list_machines(org["id"])
    assert [str(m["id"]) for m in machines] == [old_machine_id]
    assert machines[0]["fingerprint"] == "fp-reuse"
    assert store.get_client_installation(str(old_installation["id"])) is not None
    surviving_korean = store.latest_local_korean(
        str(org["id"]), machine_id=old_machine_id, source_id="claude", name="demo-skill",
        config_version="test-v1",
    )
    assert surviving_korean is not None
    assert str(surviving_korean["id"]) == str(korean_row["id"])
    surviving_decisions = store.list_skill_inspection_decisions(str(org["id"]))
    assert any(str(d["id"]) == str(decision["id"]) for d in surviving_decisions)

    # credential 회전 — 이전 커넥터는 폐기, 새 커넥터만 활성.
    assert store.get_connector(str(old_connector["id"]))["revoked_at"] is not None
    assert store.get_connector(str(new_connector["id"]))["revoked_at"] is None

    audits = [
        row
        for row in store.list_audit_logs(str(org["id"]))
        if row["action"] == "machine_reused_on_enroll"
    ]
    assert len(audits) == 1
    details = audits[0]["redacted_details"]
    if isinstance(details, str):
        details = json.loads(details)
    assert details["machine_id"] == old_machine_id
    assert details["revoked_connectors"] >= 1
    assert "fp-reuse" not in json.dumps(details)


def test_enroll_insert_race_reuses_winner_and_revokes(store: Store, monkeypatch) -> None:
    """create_machine이 UNIQUE 경합으로 실패하면 승자 행을 재사용하고
    폐기·감사 경로를 탄다 — 마지막 커밋만 살아있는 credential이 된다."""
    org = _org(store)
    token1, _ = connector_svc.issue_enrollment(store, org["id"], None)
    first = connector_svc.enroll_with_token(
        store, token1, machine={"name": "race-pc", "os": "linux", "fingerprint": "fp-race2"}
    )
    assert first is not None
    winner_connector, _ = first
    winner_machine_id = str(winner_connector["machine_id"])

    # 두 번째 등록에서 fingerprint 조회가 아무것도 못 보고(경합 시나리오)
    # create_machine만 IntegrityError로 실패하는 상황을 흉내낸다.

    def boom(*args, **kwargs):
        raise sqlite3.IntegrityError("UNIQUE constraint failed")

    monkeypatch.setattr(
        "agentcenter.services.connectors._machines_matching_fingerprint",
        lambda s, o, f: [],
    )
    monkeypatch.setattr(store, "create_machine", boom)

    token2, _ = connector_svc.issue_enrollment(store, org["id"], None)
    second = connector_svc.enroll_with_token(
        store, token2, machine={"name": "race-pc", "os": "linux", "fingerprint": "fp-race2"}
    )
    assert second is not None
    loser_connector, _ = second

    # 같은 머신 행 — 승자 credential은 폐기, 패자의 새 credential만 활성.
    assert str(loser_connector["machine_id"]) == winner_machine_id
    assert store.get_connector(str(winner_connector["id"]))["revoked_at"] is not None
    assert store.get_connector(str(loser_connector["id"]))["revoked_at"] is None
    audits = [
        row for row in store.list_audit_logs(str(org["id"]))
        if row["action"] == "machine_reused_on_enroll"
    ]
    assert any("insert_race" in str(row.get("reason") or "") for row in audits)


def test_enroll_reuses_oldest_of_legacy_duplicate_fingerprint_rows(store: Store) -> None:
    """UNIQUE 도입 전에 생긴 같은 fingerprint 중복 행은 가장 오래된 행을
    계승하고 나머지만 정리한다 — 중복 머신은 남지 않는다."""
    if getattr(store, "_pg", False):
        pytest.skip("SQLite legacy duplicate simulation")
    with store.tx() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_machines_fingerprint_uid")
    org = _org(store)
    first = store.create_machine(str(org["id"]), "desktop-x", fingerprint="fp-dup")
    second = store.create_machine(str(org["id"]), "desktop-x-copy", fingerprint="fp-dup")

    token, _ = connector_svc.issue_enrollment(store, org["id"], None)
    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "desktop-x", "os": "windows", "fingerprint": "fp-dup"},
    )

    assert result is not None
    machine_id = str(result[0]["machine_id"])
    assert machine_id == str(first["id"])
    assert store.get_machine(str(first["id"])) is not None
    assert store.get_machine(str(second["id"])) is None
    machines = store.list_machines(org["id"])
    assert [str(m["id"]) for m in machines] == [str(first["id"])]


def test_enroll_same_hostname_without_fingerprint_does_not_replace(store: Store) -> None:
    """hostname만 같고 fingerprint가 없으면 다른 장치일 수 있으므로 절대 합치지 않는다."""
    org = _org(store)
    machine_ids: list[str] = []
    for _ in range(2):
        token, _ = connector_svc.issue_enrollment(store, org["id"], None)
        result = connector_svc.enroll_with_token(
            store, token, machine={"name": "common-name", "os": "linux"}
        )
        assert result is not None
        machine_ids.append(str(result[0]["machine_id"]))

    assert machine_ids[0] != machine_ids[1]
    assert len(store.list_machines(org["id"])) == 2
    assert store.get_machine(machine_ids[0]) is not None
    assert store.get_machine(machine_ids[1]) is not None


def test_enroll_reuses_legacy_machine_identified_by_reported_fingerprint(store: Store) -> None:
    """machine.fingerprint가 비어 있는 레거시 행도 credential-bound 상태 보고의
    fingerprint가 일치하면 같은 장치로 계승한다. hostname만 같은 다른 행은 남는다."""
    org = _org(store)
    legacy = store.create_machine(str(org["id"]), "desktop-x", os="windows", fingerprint="")
    legacy_connector = store.create_connector(
        str(org["id"]), str(legacy["id"]), hash_token("legacy-credential")
    )
    updated = store.update_connector_status(
        str(legacy_connector["id"]),
        "0.2.0",
        {},
        "2026-01-01T00:00:00+00:00",
        reported_fingerprint="fp-reported",
    )
    assert updated is not None
    unrelated = store.create_machine(str(org["id"]), "desktop-x", os="windows", fingerprint="")
    contradictory = store.create_machine(
        str(org["id"]), "other-pc", os="windows", fingerprint="fp-other"
    )
    contradictory_connector = store.create_connector(
        str(org["id"]), str(contradictory["id"]), hash_token("contradictory-credential")
    )
    assert (
        store.update_connector_status(
            str(contradictory_connector["id"]),
            "0.2.0",
            {},
            "2026-01-01T00:00:00+00:00",
            reported_fingerprint="fp-reported",
        )
        is not None
    )

    token, _ = connector_svc.issue_enrollment(store, org["id"], None)
    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "desktop-x", "os": "windows", "fingerprint": "fp-reported"},
    )

    assert result is not None
    new_machine_id = str(result[0]["machine_id"])
    # 레거시 행 계승 — 같은 id를 유지하고 데이터를 보존한다.
    assert new_machine_id == str(legacy["id"])
    reused_row = store.get_machine(str(legacy["id"]))
    assert reused_row is not None
    # 계승과 함께 증명된 fingerprint가 채워져 UNIQUE 인덱스의 보호를 받는다.
    assert reused_row["fingerprint"] == "fp-reported"
    assert store.get_machine(str(unrelated["id"])) is not None
    # machine.fingerprint가 다른 값으로 이미 바인딩된 행은 과거 상태 보고가 뒤집지 못한다.
    assert store.get_machine(str(contradictory["id"])) is not None
    machines = store.list_machines(org["id"])
    assert len(machines) == 3
    assert new_machine_id in {str(m["id"]) for m in machines}


def test_enroll_fingerprint_invalid_type_rejected(store: Store) -> None:
    """fingerprint가 문자열이 아니면 422 상당 EnrollMachineError."""
    org = _org(store)
    token, _ = connector_svc.issue_enrollment(store, org["id"], None)
    with pytest.raises(EnrollMachineError) as ei:
        connector_svc.enroll_with_token(
            store,
            token,
            machine={"name": "x", "os": "linux", "fingerprint": 123},
        )
    assert ei.value.field == "machine.fingerprint"


def test_enroll_unbound_token_missing_machine_fails_and_keeps_token(
    store: Store,
) -> None:
    """machine 누락 → EnrollMachineError(field=machine.name), 토큰 미소비."""
    org = _org(store)
    token, enrollment = connector_svc.issue_enrollment(store, org["id"], None)

    with pytest.raises(EnrollMachineError) as ei:
        connector_svc.enroll_with_token(store, token)
    assert ei.value.field == "machine.name"

    # 검증 실패는 tx 롤백 — 토큰이 소비되지 않아 수정 후 재시도 가능
    row = store._conn.execute(
        "SELECT consumed_at FROM connector_enrollments WHERE id=?",
        (enrollment["id"],),
    ).fetchone()
    assert row["consumed_at"] is None
    result = connector_svc.enroll_with_token(
        store, token, machine={"name": "retry-pc", "os": "linux"}
    )
    assert result is not None


def test_enroll_unbound_token_invalid_machine_payloads(store: Store) -> None:
    """name/os 검증 규칙 — 길이·타입·제어문자."""
    org = _org(store)

    def fresh_token() -> str:
        return connector_svc.issue_enrollment(store, org["id"], None)[0]

    cases = [
        ({"os": "linux"}, "machine.name"),  # name 누락
        ({"name": "", "os": "linux"}, "machine.name"),  # 빈 이름
        ({"name": "   ", "os": "linux"}, "machine.name"),  # 공백만
        ({"name": "x" * 129, "os": "linux"}, "machine.name"),  # 129자
        ({"name": 123, "os": "linux"}, "machine.name"),  # 비문자열
        ({"name": "pc"}, "machine.os"),  # os 누락
        ({"name": "pc", "os": "x" * 65}, "machine.os"),  # os 65자
        ({"name": "pc", "os": 42}, "machine.os"),  # os 비문자열
        ("not-a-dict", "machine"),  # machine 비객체
    ]
    for machine, field in cases:
        with pytest.raises(EnrollMachineError) as ei:
            connector_svc.enroll_with_token(store, fresh_token(), machine=machine)
        assert ei.value.field == field, f"machine={machine!r} → {ei.value.field}"


def test_enroll_unbound_token_strips_control_chars(store: Store) -> None:
    """제어문자는 제거된다 — name/os에 섞여도 정제 후 저장."""
    org = _org(store)
    token, _row = connector_svc.issue_enrollment(store, org["id"], None)
    result = connector_svc.enroll_with_token(
        store, token, machine={"name": "my\x00-pc\n", "os": "mac\x7fOS"}
    )
    assert result is not None
    connector, _cred = result
    machine = store.get_machine(str(connector["machine_id"]))
    assert machine is not None
    assert machine["name"] == "my-pc"
    assert machine["os"] == "macOS"


def test_enroll_unbound_token_name_collision_gets_suffix(store: Store) -> None:
    """같은 org에 동명 머신이 있으면 '<name>-<random6>' 접미."""
    org = _org(store)
    store.create_machine(org["id"], "dup-pc", os="linux")
    token, _row = connector_svc.issue_enrollment(store, org["id"], None)
    result = connector_svc.enroll_with_token(
        store, token, machine={"name": "dup-pc", "os": "linux"}
    )
    assert result is not None
    connector, _cred = result
    machine = store.get_machine(str(connector["machine_id"]))
    assert machine is not None
    assert machine["name"] != "dup-pc"
    assert machine["name"].startswith("dup-pc-")
    assert len(machine["name"].rsplit("-", 1)[-1]) == 6


def test_enroll_bound_token_ignores_machine_payload(store: Store) -> None:
    """바인딩 토큰은 machine 필드를 완전히 무시 — 기존 흐름 회귀."""
    org = _org(store)
    bound = store.create_machine(org["id"], "bound-m")
    token, _row = connector_svc.issue_enrollment(store, org["id"], bound["id"])
    # machine이 누락돼도·잘못돼도 바인딩 토큰은 기존 머신에 결합된다
    result = connector_svc.enroll_with_token(store, token, machine={"bogus": 1})
    assert result is not None
    connector, _cred = result
    assert connector["machine_id"] == bound["id"]
    # 자동 생성 머신은 생기지 않는다
    assert store.get_machine_by_name(org["id"], "bogus") is None


# ---------- API 레벨: 실제 라우트 계약 ----------


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "agentcenter.db"),
        store=store,
    )
    yield store, app
    store.close()


def _operator_session(store: Store, *, org_name: str = "OrgApi", sub: str = "op-api"):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return org, user, token


def test_api_unbound_enrollment_full_flow(api_env) -> None:
    """machine_id 생략 발급 → enroll machine 자동 생성 → 계약 응답 형태."""
    store, app = api_env
    org, _user, sess = _operator_session(store)
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        # 1) machine_id 없이 발급 → 201, machine_id=null
        r = c.post("/api/v1/connector-enrollments", json={})
        assert r.status_code == 201
        issued = r.json()
        assert issued["machine_id"] is None
        assert issued["token"]
        assert issued["enrollment_id"]
        assert issued["expires_at"]

        # 2) enroll — machine{name,os} + 위조 org 주장(본문 최상위)
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {"name": "home-pc", "os": "Windows 11"},
                "organization_id": "org-forged",
            },
        )
        assert r.status_code == 201
        enrolled = r.json()
        # 계약 응답 필드 그대로
        assert set(enrolled) == {
            "connector_id",
            "machine_id",
            "organization_id",
            "credential",
            "recovery_epoch",
            "cross_org_match_count",
        }
        assert enrolled["cross_org_match_count"] == 0
        assert enrolled["organization_id"] == str(org["id"])
        machine = store.get_machine(str(enrolled["machine_id"]))
        assert machine is not None
        assert machine["name"] == "home-pc"
        assert machine["os"] == "Windows 11"
        assert machine["organization_id"] == str(org["id"])


def test_api_enroll_unbound_missing_machine_422(api_env) -> None:
    """미바인딩 토큰에 machine 누락 → 422 validation_failed(field=machine.name)."""
    store, app = api_env
    _org_row, _user, sess = _operator_session(store, org_name="Org422", sub="op-422")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        issued = c.post("/api/v1/connector-enrollments", json={}).json()
        r = c.post("/api/v1/connectors/enroll", json={"token": issued["token"]})
        assert r.status_code == 422
        err = r.json()["error"]
        assert err["code"] == "validation_failed"
        assert err["details"]["field"] == "machine.name"
        # 토큰 미소비 — 같은 토큰으로 올바른 페이로드 재시도 성공
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {"name": "fixed-pc", "os": "linux"},
            },
        )
        assert r.status_code == 201


def test_api_enroll_unbound_invalid_machine_422(api_env) -> None:
    """machine.os 초과 → 422 field=machine.os."""
    store, app = api_env
    _org_row, _user, sess = _operator_session(store, org_name="OrgOs", sub="op-os")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        issued = c.post("/api/v1/connector-enrollments", json={}).json()
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                "machine": {"name": "pc", "os": "x" * 65},
            },
        )
        assert r.status_code == 422
        assert r.json()["error"]["details"]["field"] == "machine.os"


def test_api_bound_enrollment_unchanged(api_env) -> None:
    """바인딩 토큰 회귀 — machine_id 제공 발급 + enroll은 기존 머신에 결합,
    machine 페이로드는 무시된다."""
    store, app = api_env
    org, _user, sess = _operator_session(store, org_name="OrgBound", sub="op-bound")
    machine = store.create_machine(str(org["id"]), "bound-edge")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post("/api/v1/connector-enrollments", json={"machine_id": machine["id"]})
        assert r.status_code == 201
        issued = r.json()
        assert issued["machine_id"] == machine["id"]

        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["token"],
                # 바인딩 토큰은 이 필드를 무시 — 없어도·있어도 동일 머신
                "machine": {"name": "ignored", "os": "ignored"},
            },
        )
        assert r.status_code == 201
        enrolled = r.json()
        assert enrolled["machine_id"] == machine["id"]
        assert enrolled["organization_id"] == str(org["id"])
        # 자동 생성 머신이 생기지 않았다
        assert store.get_machine_by_name(str(org["id"]), "ignored") is None


# ---------- install_keys: 조직 단위 재사용 enroll 키 ----------


def test_install_key_enroll_is_reusable(store: Store) -> None:
    """설치 키는 소비되지 않는다 — 같은 키로 여러 머신 enroll 가능."""
    org = _org(store)
    key, row = connector_svc.issue_install_key(store, org["id"], label="fleet")
    assert key.startswith("acik_")
    assert row["expires_at"] is None  # ttl_days=None → 무기한
    assert row["key_hash"] == hash_token(key)

    r1 = connector_svc.enroll_with_token(store, key, machine={"name": "edge-1", "os": "linux"})
    r2 = connector_svc.enroll_with_token(store, key, machine={"name": "edge-2", "os": "linux"})
    assert r1 is not None and r2 is not None
    assert r1[0]["machine_id"] != r2[0]["machine_id"]
    # last_used_at이 기록된다
    keys = store.list_install_keys(str(org["id"]))
    assert keys[0]["last_used_at"] is not None


def test_install_key_owner_and_fingerprint_replacement_rules(store: Store) -> None:
    org = _org(store)
    user = store.upsert_oidc_user("https://idp.test", "owner-a")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    key, _ = connector_svc.issue_install_key(store, str(org["id"]), created_by=f"user:{user['id']}")
    first = connector_svc.enroll_with_token(
        store, key, machine={"name": "pc", "os": "linux", "fingerprint": "fp-owner"}
    )
    assert first is not None
    mid = str(first[0]["machine_id"])
    assert store.get_machine(mid)["owner_user_id"] == str(user["id"])

    # 머신 재등록은 관리자 지정 소유자를 덮어쓰지 않는다.
    other = store.upsert_oidc_user("https://idp.test", "owner-b")
    store.ensure_membership(str(org["id"]), str(other["id"]), role="operator")
    other_key, _ = connector_svc.issue_install_key(
        store, str(org["id"]), created_by=f"user:{other['id']}"
    )
    with pytest.raises(EnrollMachineError):
        connector_svc.enroll_with_token(
            store, other_key, machine={"name": "pc", "os": "linux", "fingerprint": "fp-owner"}
        )
    assert store.get_machine(mid)["owner_user_id"] == str(user["id"])

    api_key, _ = connector_svc.issue_install_key(store, str(org["id"]), created_by="api_key")
    unowned = connector_svc.enroll_with_token(
        store, api_key, machine={"name": "api-pc", "os": "linux"}
    )
    assert unowned is not None
    assert store.get_machine(str(unowned[0]["machine_id"]))["owner_user_id"] == ""


def test_install_key_reuses_ownerless_legacy_fingerprint(store: Store) -> None:
    """owner 도입 전 등록된 fingerprint는 사용자 키 재등록에서 행을 계승하고
    그 소유자가 기록된다 — 운영 중이던 머신이 422로 막히지 않는다."""
    org = _org(store)
    legacy = store.create_machine(
        str(org["id"]), "legacy-pc", os="windows", fingerprint="fp-legacy", owner_user_id=""
    )
    user = store.upsert_oidc_user("https://idp.test", "legacy-owner")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    key, _ = connector_svc.issue_install_key(store, str(org["id"]), created_by=f"user:{user['id']}")

    result = connector_svc.enroll_with_token(
        store, key, machine={"name": "legacy-pc", "os": "windows", "fingerprint": "fp-legacy"}
    )

    assert result is not None
    new_machine_id = str(result[0]["machine_id"])
    assert new_machine_id == str(legacy["id"])
    assert store.get_machine(str(legacy["id"])) is not None
    assert store.get_machine(new_machine_id)["owner_user_id"] == str(user["id"])


def test_owner_claim_tolerates_same_owner_claim_race(store: Store) -> None:
    """동시 재등록에서 다른 요청이 같은 소유자를 먼저 기록해도 충돌이 아니다."""
    org = _org(store)
    legacy = store.create_machine(
        str(org["id"]), "legacy-pc", os="windows", fingerprint="fp-race", owner_user_id=""
    )
    user = store.upsert_oidc_user("https://idp.test", "race-owner")
    stale = store.get_machine(str(legacy["id"]))
    assert stale is not None

    # 선행 요청이 같은 owner로 claim을 커밋해 stale version의 CAS를 실패시킨다.
    won = store.update_machine(
        str(legacy["id"]),
        expected_version=int(stale["version"]),
        owner_user_id=str(user["id"]),
    )
    assert won is not None

    reused = connector_svc._reuse_machine_for_owner(store, stale, str(user["id"]))
    assert reused["owner_user_id"] == str(user["id"])


def test_install_key_missing_machine_keeps_key_usable(store: Store) -> None:
    """machine 페이로드 검증 실패 → EnrollMachineError, 키는 폐기되지 않는다."""
    org = _org(store)
    key, _row = connector_svc.issue_install_key(store, org["id"])
    with pytest.raises(EnrollMachineError):
        connector_svc.enroll_with_token(store, key, machine=None)
    # 롤백으로 last_used_at도 기록되지 않는다
    assert store.list_install_keys(str(org["id"]))[0]["last_used_at"] is None
    # 수정 후 같은 키로 재시도 성공
    result = connector_svc.enroll_with_token(store, key, machine={"name": "ok", "os": "macOS"})
    assert result is not None


def test_install_key_revoked_and_expired_rejected(store: Store) -> None:
    """폐기·만료 키는 enroll 불가 — 일회용 토큰과 동일하게 None 반환."""
    org = _org(store)
    key, row = connector_svc.issue_install_key(store, org["id"])
    assert store.revoke_install_key(str(row["id"])) is True
    assert connector_svc.enroll_with_token(store, key, machine={"name": "x", "os": "y"}) is None

    key2, row2 = connector_svc.issue_install_key(store, org["id"], ttl_days=1)
    # expires_at을 과거로 되돌려 만료 시뮬레이션
    store._conn.execute(
        "UPDATE install_keys SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (str(row2["id"]),),
    )
    store._conn.commit()
    assert connector_svc.enroll_with_token(store, key2, machine={"name": "x", "os": "y"}) is None


def test_install_key_revocation_cascades_derived_connector_credentials(store: Store) -> None:
    """키 폐기는 그 키로 발급된 활성 credential을 함께 회수한다.

    머신 행은 조직의 인벤토리·이력 자산이므로 남기고 credential만 죽인다.
    다른 경로(일회용 enrollment/직접 생성)의 credential은 회수 대상이 아니다."""
    org = _org(store)
    key, key_row = connector_svc.issue_install_key(store, org["id"])
    enrolled = connector_svc.enroll_with_token(
        store, key, machine={"name": "edge-revoke", "os": "linux"}
    )
    assert enrolled is not None
    connector, credential = enrolled
    machine_id = str(connector["machine_id"])
    assert store.get_connector_by_credential(hash_token(credential)) is not None

    unrelated_machine = store.create_machine(str(org["id"]), "manual-pc")
    unrelated = store.create_connector(
        str(org["id"]), str(unrelated_machine["id"]), hash_token("manual-credential")
    )

    revoked = connector_svc.revoke_install_key(store, str(org["id"]), str(key_row["id"]))

    assert revoked is not None
    assert store.get_connector_by_credential(hash_token(credential)) is None
    assert store.get_connector(str(connector["id"]))["revoked_at"] is not None
    assert store.get_machine(machine_id) is not None
    assert store.get_connector_by_credential(hash_token("manual-credential")) is not None
    assert store.get_connector(str(unrelated["id"]))["revoked_at"] is None


def test_install_key_ttl_validation(store: Store) -> None:
    org = _org(store)
    with pytest.raises(ValueError):
        connector_svc.issue_install_key(store, org["id"], ttl_days=0)
    with pytest.raises(ValueError):
        connector_svc.issue_install_key(store, org["id"], ttl_days=99999)
    # 유효 TTL은 expires_at이 설정된다
    _k, row = connector_svc.issue_install_key(store, org["id"], ttl_days=30)
    assert row["expires_at"] is not None


def test_install_key_enroll_uses_key_org(store: Store) -> None:
    """설치 키 enroll의 org는 키의 organization_id — machine 주장 불신."""
    org = _org(store, "OrgKey")
    _other = _org(store, "OrgOther")
    key, _row = connector_svc.issue_install_key(store, org["id"])
    result = connector_svc.enroll_with_token(store, key, machine={"name": "m", "os": "linux"})
    assert result is not None
    connector, _cred = result
    assert connector["organization_id"] == str(org["id"])


def test_api_install_key_full_flow(api_env) -> None:
    """API: 발급 → 목록(hash 미노출) → enroll 재사용 → 폐기 후 401."""
    store, app = api_env
    org, _user, sess = _operator_session(store, org_name="OrgKeyApi", sub="op-key")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post("/api/v1/install-keys", json={"label": "fleet-a"})
        assert r.status_code == 201
        issued = r.json()
        assert issued["key"].startswith("acik_")
        assert issued["expires_at"] is None

        # 목록 — key_hash가 노출되지 않는다
        r = c.get("/api/v1/install-keys")
        assert r.status_code == 200
        items = r.json()["items"]
        assert len(items) == 1
        assert "key_hash" not in items[0]
        assert items[0]["label"] == "fleet-a"

        # 같은 키로 두 번 enroll — 각각 다른 머신/connector
        for name in ("edge-a", "edge-b"):
            r = c.post(
                "/api/v1/connectors/enroll",
                json={
                    "token": issued["key"],
                    "machine": {"name": name, "os": "linux"},
                },
            )
            assert r.status_code == 201, r.text
            assert r.json()["machine_name"] if "machine_name" in r.json() else True

        # 폐기 → enroll 401. 감사에는 연쇄 회수된 connector 수를 남긴다.
        r = c.post(f"/api/v1/install-keys/{issued['install_key_id']}/revoke")
        assert r.status_code == 200
        audits = [
            row
            for row in store.list_audit_logs(str(org["id"]))
            if row["action"] == "install_key_revoked"
        ]
        assert len(audits) == 1
        details = audits[0]["redacted_details"]
        if isinstance(details, str):
            details = json.loads(details)
        assert details["cascaded_connectors"] == 2
        r = c.post(
            "/api/v1/connectors/enroll",
            json={
                "token": issued["key"],
                "machine": {"name": "edge-c", "os": "linux"},
            },
        )
        assert r.status_code == 401


def test_operator_assigns_existing_machine_owner(api_env) -> None:
    store, app = api_env
    org, _operator, token = _operator_session(store, org_name="OwnerApi", sub="owner-op")
    owner = store.upsert_oidc_user("https://idp.test", "assigned-owner")
    store.ensure_membership(str(org["id"]), str(owner["id"]), role="viewer")
    foreign = store.upsert_oidc_user("https://idp.test", "foreign-owner")
    other_org = store.create_organization("OtherOwnerOrg")
    store.ensure_membership(str(other_org["id"]), str(foreign["id"]), role="viewer")
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, token)
        created = client.post(
            "/api/v1/machines",
            json={"name": "old-pc"},
            headers={"Idempotency-Key": "owner-create"},
        )
        assert created.status_code == 201, created.text
        mid = created.json()["id"]
        assert store.get_machine(mid)["owner_user_id"] == ""
        rejected = client.patch(
            f"/api/v1/machines/{mid}",
            json={"expected_version": 1, "owner_user_id": str(foreign["id"])},
            headers={"Idempotency-Key": "owner-reject"},
        )
        assert rejected.status_code == 404
        assigned = client.patch(
            f"/api/v1/machines/{mid}",
            json={"expected_version": 1, "owner_user_id": str(owner["id"])},
            headers={"Idempotency-Key": "owner-assign"},
        )
        assert assigned.status_code == 200, assigned.text
        assert store.get_machine(mid)["owner_user_id"] == str(owner["id"])
        cleared = client.patch(
            f"/api/v1/machines/{mid}",
            json={"expected_version": 2, "owner_user_id": ""},
            headers={"Idempotency-Key": "owner-clear"},
        )
        assert cleared.status_code == 200, cleared.text
        assert store.get_machine(mid)["owner_user_id"] == ""


def test_install_key_max_uses_exhaustion(store: Store) -> None:
    """max_uses 상한 — N회 성공 후 claim이 원자적으로 실패한다."""
    org = _org(store)
    key, row = connector_svc.issue_install_key(store, org["id"], max_uses=2)
    machine = {"name": "m", "os": "linux"}
    assert connector_svc.enroll_with_token(store, key, machine=machine) is not None
    assert connector_svc.enroll_with_token(store, key, machine=machine) is not None
    assert connector_svc.enroll_with_token(store, key, machine=machine) is None
    # use_count는 성공한 claim만큼만 증가 (실패 시 롤백/조건 불일치)
    keys = store.list_install_keys(str(org["id"]))
    assert keys[0]["use_count"] == 2
    assert keys[0]["max_uses"] == 2


def test_install_key_connector_records_key_id(store: Store) -> None:
    """설치 키 enroll의 connector에는 install_key_id가 기록된다 —
    키 폐기 시 파생 credential 추적 근거."""
    org = _org(store)
    key, row = connector_svc.issue_install_key(store, org["id"])
    result = connector_svc.enroll_with_token(store, key, machine={"name": "m", "os": "linux"})
    assert result is not None
    connector, _cred = result
    assert connector["install_key_id"] == str(row["id"])
    # 일회용 토큰 enroll은 ''
    token, _r = connector_svc.issue_enrollment(store, org["id"], None)
    result2 = connector_svc.enroll_with_token(store, token, machine={"name": "m2", "os": "linux"})
    assert result2 is not None
    assert result2[0]["install_key_id"] == ""


def test_api_enroll_rate_limit_only_counts_failures(api_env) -> None:
    """실패한 enroll만 rate limit에 카운트 — 유효 설치 키는 무제한 통과,
    무효 토큰은 IP당 30회/분 후 429."""
    store, app = api_env
    _org_row, _user, sess = _operator_session(store, org_name="OrgRl", sub="op-rl")
    key, _row = connector_svc.issue_install_key(store, _org_row["id"])
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        # 무효 토큰 30회 → 401, 31회째 → 429
        for i in range(30):
            r = c.post("/api/v1/connectors/enroll", json={"token": "bogus"})
            assert r.status_code == 401, (i, r.status_code)
        r = c.post("/api/v1/connectors/enroll", json={"token": "bogus"})
        assert r.status_code == 429
        # 유효 설치 키 enroll은 rate limit과 무관하게 성공해야 한다
        r = c.post(
            "/api/v1/connectors/enroll",
            json={"token": key, "machine": {"name": "ok", "os": "linux"}},
        )
        assert r.status_code == 201, r.text


def test_api_install_key_rejects_non_integer_fields(api_env) -> None:
    """ttl_days/max_uses에 bool·float·문자열 → 422 (int() 암묵 변환 금지)."""
    store, app = api_env
    _org_row, _user, sess = _operator_session(store, org_name="OrgInt", sub="op-int")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        for field in ("ttl_days", "max_uses"):
            for bad in (True, 1.9, "10"):
                r = c.post("/api/v1/install-keys", json={field: bad})
                assert r.status_code == 422, (field, bad, r.status_code)
                assert r.json()["error"]["details"]["field"] == field
        # 정상 정수는 통과
        r = c.post("/api/v1/install-keys", json={"ttl_days": 30, "max_uses": 5})
        assert r.status_code == 201
