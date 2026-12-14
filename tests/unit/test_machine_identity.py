"""machine-identity-v1 — enrollment 중복 머신 tombstone/retirement 계약 테스트."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import connectors as connector_svc
from agentcenter.services.inventory import current_inventory_items, ingest_snapshot
from agentcenter.services.personal_install import ConsentError, start_install
from agentcenter.services.usage_hud.providers import build_providers_view
from agentcenter.store.db import Store

OLD_TS = "2020-01-01T00:00:00+00:00"
FP = "fp-machine-identity"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def _org(store: Store, name: str = "Org") -> dict:
    return store.create_organization(name)


def _user(store: Store, sub: str = "machine-user") -> dict:
    return store.upsert_oidc_user("https://idp.test", sub, display_name=sub)


def _operator(store: Store, org: dict, user: dict) -> None:
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")


def _operator_session(store: Store, org: dict, user: dict) -> str:
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return token


def _make_old(store: Store, machine_id: str, connector_id: str = "") -> None:
    with store.tx() as db:
        db.execute(
            "UPDATE machines SET created_at=?, updated_at=? WHERE id=?",
            (OLD_TS, OLD_TS, machine_id),
        )
        if connector_id:
            db.execute(
                "UPDATE connectors SET created_at=?, updated_at=?, last_seen_at=NULL,"
                " collector_status_at=NULL, runtime_observed_at=NULL WHERE id=?",
                (OLD_TS, OLD_TS, connector_id),
            )


def _audit_details(row: dict) -> dict:
    details = row["redacted_details"]
    return json.loads(details) if isinstance(details, str) else details


def test_retire_machine_tombstone_preserves_data_and_allows_reenrollment(store: Store) -> None:
    """retire는 hard delete가 아니다 — 업무 데이터가 남고 live 조회에서만 사라진다."""
    org = _org(store)
    machine = store.create_machine(str(org["id"]), "old-pc", fingerprint=FP)
    connector = store.create_connector(str(org["id"]), str(machine["id"]), hash_token("cred"))
    enrollment = store.create_connector_enrollment(
        str(org["id"]), str(machine["id"]), hash_token("bound-token")
    )
    installation = store.create_client_installation(
        str(org["id"]), machine_id=str(machine["id"]), client_name="claude"
    )

    result = store.retire_machine(
        str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
    )
    again = store.retire_machine(
        str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
    )

    assert result is not None
    assert again == {"revoked_connectors": 0, "consumed_enrollments": 0, "already_retired": True}
    assert result["revoked_connectors"] == 1
    assert result["consumed_enrollments"] == 1
    assert store.get_machine(str(machine["id"])) is None
    tombstone = store.get_machine_including_retired(str(machine["id"]))
    assert tombstone is not None
    assert tombstone["retired_at"] is not None
    assert tombstone["retirement_reason"] == "stale_duplicate_reenroll"
    assert tombstone["replaced_by_machine_id"] == "winner"
    assert not store.sync_machine_name(str(machine["id"]), "renamed")
    assert (
        store.update_machine(
            str(machine["id"]), expected_version=int(tombstone["version"]), name="renamed"
        )
        is None
    )
    assert store.get_connector(str(connector["id"]))["revoked_at"] is not None
    assert store.get_connector_by_credential(hash_token("cred")) is None
    row = store._conn.execute(
        "SELECT consumed_at FROM connector_enrollments WHERE id=?", (enrollment["id"],)
    ).fetchone()
    assert row["consumed_at"] is not None
    # hard delete였다면 사라졌을 머신 스코프 데이터가 tombstone에서는 남는다.
    assert store.get_client_installation(str(installation["id"])) is not None

    # tombstone은 active fingerprint UNIQUE를 막지 않는다 — 같은 장치의 재등록은
    # 새 live 행을 만들 수 있다.
    replacement = store.create_machine(str(org["id"]), "new-pc", fingerprint=FP)
    assert store.get_machine(str(replacement["id"])) is not None


def test_retired_machine_personal_install_consent_fails_closed(store: Store) -> None:
    """이미 발급된 개인 설치 동의도 retire 뒤에는 live 머신 재검증을 통과하지 못한다."""
    org = _org(store)
    user = _user(store)
    machine = store.create_machine(
        str(org["id"]), "personal-pc", fingerprint=FP, owner_user_id=str(user["id"])
    )
    consent = store.create_personal_install_consent(
        organization_id=str(org["id"]),
        user_id=str(user["id"]),
        machine_id=str(machine["id"]),
        skill_source_id="claude",
        planned_folder_name="safe-skill",
        asset_version_id="version-1",
        package_sha256="a" * 64,
        scan_report_id="scan-1",
        risk="low",
        completeness="complete",
        license_state="mit",
        acknowledged_at="2026-01-01T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
    )

    retired = store.retire_machine(
        str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
    )

    assert retired is not None
    with pytest.raises(ConsentError) as excinfo:
        start_install(
            store,
            SimpleNamespace(personal_skill_install=True),
            organization_id=str(org["id"]),
            user_id=str(user["id"]),
            consent_id=str(consent["id"]),
        )
    assert excinfo.value.status == 403
    assert excinfo.value.code == "machine_out_of_scope"


def test_same_org_legacy_duplicate_is_tombstoned_not_hard_deleted(store: Store) -> None:
    """UNIQUE 이전 중복 행은 승자만 live로 남고 패자 데이터는 tombstone에 보존된다."""
    if getattr(store, "_pg", False):
        pytest.skip("SQLite legacy duplicate simulation")
    with store.tx() as db:
        db.execute("DROP INDEX IF EXISTS idx_machines_fingerprint_uid")
    org = _org(store)
    first = store.create_machine(str(org["id"]), "desktop-x", fingerprint=FP)
    second = store.create_machine(str(org["id"]), "desktop-x-copy", fingerprint=FP)
    with store.tx() as db:
        # winner 규칙은 created_at 우선이다 — coarse clock에서 같은 타임스탬프가
        # 찍혀 id 순으로 갈리는 테스트 flake를 막기 위해 명시적으로 둔다.
        db.execute(
            "UPDATE machines SET created_at=? WHERE id=?",
            ("2020-01-01T00:00:00+00:00", first["id"]),
        )
        db.execute(
            "UPDATE machines SET created_at=? WHERE id=?",
            ("2020-01-02T00:00:00+00:00", second["id"]),
        )
    installation = store.create_client_installation(
        str(org["id"]), machine_id=str(second["id"]), client_name="claude"
    )
    loser_conn = store.create_connector(str(org["id"]), str(second["id"]), "hash-loser")

    token, _ = connector_svc.issue_enrollment(store, str(org["id"]), None)
    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "desktop-x", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert str(result[0]["machine_id"]) == str(first["id"])
    assert store.get_machine(str(first["id"])) is not None
    assert store.get_machine(str(second["id"])) is None
    tombstone = store.get_machine_including_retired(str(second["id"]))
    assert tombstone is not None
    assert tombstone["retirement_reason"] == "stale_duplicate_reenroll"
    assert tombstone["replaced_by_machine_id"] == str(first["id"])
    assert store.get_client_installation(str(installation["id"])) is not None
    assert [str(m["id"]) for m in store.list_machines(str(org["id"]))] == [str(first["id"])]
    # tombstone의 커넥터는 retirement와 같은 트랜잭션에서 폐기된다 — 큐잉된
    # 작업이 실행되지 않도록 차단하는 핵심 부수효과.
    loser_row = store._conn.execute(
        "SELECT revoked_at FROM connectors WHERE id=?", (str(loser_conn["id"]),)
    ).fetchone()
    assert loser_row is not None and loser_row["revoked_at"]

    audits = [
        row
        for row in store.list_audit_logs(str(org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]
    assert len(audits) == 1
    details = _audit_details(audits[0])
    assert details["machine_id"] == str(second["id"])
    assert details["replaced_by_machine_id"] == str(first["id"])
    assert details["scope"] == "same_org"
    assert details["fingerprint_sha256"] == hashlib.sha256(FP.encode()).hexdigest()
    assert FP not in json.dumps(details)


def test_cross_org_stale_duplicate_retires_only_under_operator_control(store: Store) -> None:
    """같은 사용자 양쪽 operator + 소유자 일치/없음 + 7일 비활성이면 cross-org retire."""
    source_org = _org(store, "SourceOrg")
    target_org = _org(store, "TargetOrg")
    user = _user(store)
    _operator(store, source_org, user)
    _operator(store, target_org, user)
    foreign = store.create_machine(
        str(source_org["id"]), "shared-pc", fingerprint=FP, owner_user_id=str(user["id"])
    )
    foreign_connector = store.create_connector(
        str(source_org["id"]), str(foreign["id"]), hash_token("foreign-cred")
    )
    installation = store.create_client_installation(
        str(source_org["id"]), machine_id=str(foreign["id"]), client_name="claude"
    )
    _make_old(store, str(foreign["id"]), str(foreign_connector["id"]))

    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    winner_id = str(result[0]["machine_id"])
    assert store.get_machine(winner_id) is not None
    assert store.get_machine(str(foreign["id"])) is None
    tombstone = store.get_machine_including_retired(str(foreign["id"]))
    assert tombstone is not None
    assert tombstone["replaced_by_machine_id"] == winner_id
    assert store.get_connector(str(foreign_connector["id"]))["revoked_at"] is not None
    assert store.get_client_installation(str(installation["id"])) is not None

    audits = [
        row
        for row in store.list_audit_logs(str(source_org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]
    assert len(audits) == 1
    assert audits[0]["actor_type"] == "user"
    assert audits[0]["actor_id"] == str(user["id"])
    details = _audit_details(audits[0])
    assert details["machine_id"] == str(foreign["id"])
    assert details["scope"] == "cross_org"
    assert details["enrollment_kind"] == "install_key"
    # cross-org 감사는 상대 테넌트의 내부 식별자를 남기지 않는다 — raw winner/
    # target org/enrollment id는 tombstone 내부 복구 필드와 분리된 비공개 값이다.
    assert "replaced_by_machine_id" not in details
    assert "target_organization_id" not in details
    assert "enrollment_id" not in details
    assert winner_id not in json.dumps(details)
    assert str(target_org["id"]) not in json.dumps(details)
    assert details["revoked_connectors"] == 1
    assert details["fingerprint_sha256"] == hashlib.sha256(FP.encode()).hexdigest()
    assert FP not in json.dumps(details)


def test_bound_enrollment_token_ignores_fingerprint_and_does_not_retire(store: Store) -> None:
    """machine_id에 바인딩된 일회용 토큰은 machine payload/fingerprint를 무시한다."""
    source_org, target_org, user, foreign, foreign_connector = _cross_org_base(store)
    bound = store.create_machine(str(target_org["id"]), "bound-target", fingerprint="")
    token, _token_row = connector_svc.issue_enrollment(
        store,
        str(target_org["id"]),
        str(bound["id"]),
        created_by=f"user:{user['id']}",
    )

    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "forged", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert str(result[0]["machine_id"]) == str(bound["id"])
    assert store.get_machine(str(foreign["id"])) is not None
    assert store.get_connector(str(foreign_connector["id"]))["revoked_at"] is None
    assert not [
        row
        for row in store.list_audit_logs(str(source_org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]


def test_enroll_after_tombstone_creates_new_live_machine_in_same_org(store: Store) -> None:
    """부분 UNIQUE 아래 tombstone은 같은 조직의 실제 재등록을 막지 않는다."""
    source_org, target_org, user, foreign, _foreign_connector = _cross_org_base(store)
    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    first = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )
    assert first is not None
    assert store.get_machine(str(foreign["id"])) is None

    source_key, _source_key_row = connector_svc.issue_install_key(
        store, str(source_org["id"]), created_by=f"user:{user['id']}"
    )
    second = connector_svc.enroll_with_token(
        store,
        source_key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert second is not None
    replacement_id = str(second[0]["machine_id"])
    assert replacement_id != str(foreign["id"])
    replacement = store.get_machine(replacement_id)
    assert replacement is not None
    assert replacement["organization_id"] == str(source_org["id"])
    assert replacement["fingerprint"] == FP


def test_cross_org_one_time_token_uses_connector_enrollment_audit_context(store: Store) -> None:
    """일회용 미바인딩 토큰도 같은 cross-org 정책·감사 컨텍스트를 탄다."""
    source_org, target_org, user, foreign, _connector = _cross_org_base(store)
    token, _token_row = connector_svc.issue_enrollment(
        store, str(target_org["id"]), None, created_by=f"user:{user['id']}"
    )

    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert store.get_machine(str(foreign["id"])) is None
    audits = [
        row
        for row in store.list_audit_logs(str(source_org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]
    assert len(audits) == 1
    details = _audit_details(audits[0])
    assert details["enrollment_kind"] == "connector_enrollment"
    assert "enrollment_id" not in details


def test_cross_org_retirement_rolls_back_with_enrollment_on_audit_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """retire와 enroll은 한 트랜잭션이다 — 감사 쓰기 실패면 winner/tombstone 모두 롤백."""
    source_org, target_org, user, foreign, foreign_connector = _cross_org_base(store)
    original_audit = store.audit

    def failing_audit(organization_id, actor_type, actor_id, action, details=None, **kwargs):
        if action == "machine_retired_on_enroll":
            raise RuntimeError("audit write failed")
        return original_audit(organization_id, actor_type, actor_id, action, details, **kwargs)

    monkeypatch.setattr(store, "audit", failing_audit)
    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )

    with pytest.raises(RuntimeError, match="audit write failed"):
        connector_svc.enroll_with_token(
            store,
            key,
            machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
        )

    assert store.get_machine(str(foreign["id"])) is not None
    assert store.get_connector(str(foreign_connector["id"]))["revoked_at"] is None
    assert store.list_machines(str(target_org["id"])) == []


def test_cross_org_ownerless_stale_duplicate_can_be_retired(store: Store) -> None:
    """ownerless(조직 공유/레거시) 행은 양쪽 operator 통제 아래서 retire 가능하다."""
    source_org, target_org, user, foreign, _connector = _cross_org_base(store)
    with store.tx() as db:
        db.execute("UPDATE machines SET owner_user_id='' WHERE id=?", (str(foreign["id"]),))

    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert store.get_machine(str(foreign["id"])) is None
    tombstone = store.get_machine_including_retired(str(foreign["id"]))
    assert tombstone is not None


def test_cross_org_legacy_reported_fingerprint_is_accepted_evidence(store: Store) -> None:
    """machines.fingerprint가 빈 레거시라도 credential-bound reported fp면 매칭한다."""
    source_org = _org(store, "SourceOrg")
    target_org = _org(store, "TargetOrg")
    user = _user(store)
    _operator(store, source_org, user)
    _operator(store, target_org, user)
    foreign = store.create_machine(
        str(source_org["id"]), "legacy-pc", fingerprint="", owner_user_id=""
    )
    connector = store.create_connector(
        str(source_org["id"]), str(foreign["id"]), hash_token("foreign-cred")
    )
    assert (
        store.update_connector_status(
            str(connector["id"]),
            "0.2.0",
            {},
            "2026-01-01T00:00:00+00:00",
            reported_fingerprint=FP,
        )
        is not None
    )
    _make_old(store, str(foreign["id"]), str(connector["id"]))

    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "legacy-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    tombstone = store.get_machine_including_retired(str(foreign["id"]))
    assert tombstone is not None
    audits = [
        row
        for row in store.list_audit_logs(str(source_org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]
    assert len(audits) == 1
    assert _audit_details(audits[0])["evidence"] == "legacy_credential_reported_fingerprint"


def _cross_org_base(store: Store, *, actor_in_source: bool = True):
    source_org = _org(store, "SourceOrg")
    target_org = _org(store, "TargetOrg")
    user = _user(store)
    if actor_in_source:
        _operator(store, source_org, user)
    _operator(store, target_org, user)
    foreign = store.create_machine(
        str(source_org["id"]), "shared-pc", fingerprint=FP, owner_user_id=str(user["id"])
    )
    connector = store.create_connector(
        str(source_org["id"]), str(foreign["id"]), hash_token("foreign-cred")
    )
    _make_old(store, str(foreign["id"]), str(connector["id"]))
    return source_org, target_org, user, foreign, connector


@pytest.mark.parametrize(
    "case",
    [
        "recent_connector",
        "recent_machine",
        "foreign_not_operator",
        "foreign_viewer_not_operator",
        "target_viewer_not_operator",
        "owner_mismatch",
        "api_key_actor",
        "foreign_org_suspended",
        "target_org_suspended",
        "future_machine_timestamp",
        "malformed_machine_timestamp",
    ],
)
def test_cross_org_duplicate_is_left_untouched_when_any_guard_fails(
    store: Store, case: str
) -> None:
    """cross-org는 조건 하나라도 부족하면 조용히 손대지 않는다(실패 closed)."""
    actor_in_source = case != "foreign_not_operator"
    source_org, target_org, user, foreign, connector = _cross_org_base(
        store, actor_in_source=actor_in_source
    )
    if case == "recent_connector":
        with store.tx() as db:
            db.execute(
                "UPDATE connectors SET last_seen_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                " WHERE id=?",
                (connector["id"],),
            )
    elif case == "recent_machine":
        with store.tx() as db:
            db.execute(
                "UPDATE machines SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                (foreign["id"],),
            )
    elif case == "foreign_viewer_not_operator":
        with store.tx() as db:
            db.execute(
                "UPDATE memberships SET role='viewer' WHERE organization_id=? AND user_id=?",
                (str(source_org["id"]), str(user["id"])),
            )
    elif case == "target_viewer_not_operator":
        with store.tx() as db:
            db.execute(
                "UPDATE memberships SET role='viewer' WHERE organization_id=? AND user_id=?",
                (str(target_org["id"]), str(user["id"])),
            )
    elif case == "owner_mismatch":
        other = _user(store, "other-owner")
        with store.tx() as db:
            db.execute(
                "UPDATE machines SET owner_user_id=? WHERE id=?",
                (str(other["id"]), str(foreign["id"])),
            )
    elif case == "foreign_org_suspended":
        with store.tx() as db:
            db.execute(
                "UPDATE organizations SET status='suspended' WHERE id=?",
                (str(source_org["id"]),),
            )
    elif case == "target_org_suspended":
        with store.tx() as db:
            db.execute(
                "UPDATE organizations SET status='suspended' WHERE id=?",
                (str(target_org["id"]),),
            )
    elif case == "future_machine_timestamp":
        with store.tx() as db:
            db.execute(
                "UPDATE machines SET updated_at=? WHERE id=?",
                ("2999-01-01T00:00:00+00:00", str(foreign["id"])),
            )
    elif case == "malformed_machine_timestamp":
        with store.tx() as db:
            db.execute(
                "UPDATE machines SET updated_at=? WHERE id=?",
                ("not-a-timestamp", str(foreign["id"])),
            )

    created_by = "api_key" if case == "api_key_actor" else f"user:{user['id']}"
    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=created_by
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert store.get_machine(str(foreign["id"])) is not None
    assert store.get_connector(str(connector["id"]))["revoked_at"] is None
    audits = [
        row
        for row in store.list_audit_logs(str(source_org["id"]))
        if row["action"] == "machine_retired_on_enroll"
    ]
    assert audits == []


@pytest.mark.parametrize(
    "activity", ["inventory", "event", "skill_sync", "usage", "skill_op", "skill_action"]
)
def test_cross_org_recent_machine_scoped_activity_prevents_retirement(
    store: Store, activity: str
) -> None:
    """heartbeat만 오래돼도 다른 수집 경로가 최근이면 stale가 아니다."""
    source_org, target_org, user, foreign, connector = _cross_org_base(store)
    now = datetime.now(UTC).isoformat()
    if activity == "inventory":
        ingest_snapshot(
            store,
            organization_id=str(source_org["id"]),
            machine_id=str(foreign["id"]),
            entries=[{"native_id": "skill:recent"}],
        )
    elif activity == "event":
        store.insert_event(
            organization_id=str(source_org["id"]),
            connector_id=str(connector["id"]),
            event_id="recent-event",
            type="run_started",
            occurred_at=now,
            received_at=now,
        )
    elif activity == "skill_sync":
        store.replace_source_skills(
            str(source_org["id"]),
            machine_id=str(foreign["id"]),
            connector_id=str(connector["id"]),
            source_id="claude",
            path="skills",
            reachable=True,
            skills_rows=[{"name": "recent", "relpath": "recent", "enabled": True}],
            synced_at=now,
        )
    elif activity == "usage":
        store.upsert_usage_snapshot(
            str(source_org["id"]),
            connector_id=str(connector["id"]),
            machine_id=str(foreign["id"]),
            provider_instance="claude",
            provider_id="claude",
            state="loading",
        )
    elif activity == "skill_op":
        op = store.create_skill_op(
            str(source_org["id"]), machine_id=str(foreign["id"]), op="read_skill"
        )
        with store.tx() as db:
            db.execute("UPDATE skill_ops SET claimed_at=? WHERE id=?", (now, op["id"]))
    elif activity == "skill_action":
        action = store.create_skill_action(
            str(source_org["id"]),
            connector_id=str(connector["id"]),
            machine_id=str(foreign["id"]),
            repo_full_name="octo/repo",
            action="pin",
        )
        assert action is not None
        with store.tx() as db:
            db.execute("UPDATE skill_actions SET claimed_at=? WHERE id=?", (now, action["id"]))

    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    assert store.get_machine(str(foreign["id"])) is not None
    assert store.get_connector(str(connector["id"]))["revoked_at"] is None


def test_cross_org_machine_locks_follow_global_org_machine_order(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PG FOR UPDATE 후보는 enroll 조직과 무관하게 (org,machine) 전역 순서를 지킨다."""
    target_org = _org(store, "TargetOrg")
    user = _user(store)
    _operator(store, target_org, user)
    foreign_rows = []
    for label in ("SourceA", "SourceB"):
        source_org = _org(store, label)
        _operator(store, source_org, user)
        foreign = store.create_machine(
            str(source_org["id"]), f"{label}-pc", fingerprint=FP, owner_user_id=str(user["id"])
        )
        connector = store.create_connector(
            str(source_org["id"]), str(foreign["id"]), hash_token(f"{label}-cred")
        )
        _make_old(store, str(foreign["id"]), str(connector["id"]))
        foreign_rows.append(foreign)

    original_lock = store.get_machine_for_update
    lock_calls: list[tuple[str, str]] = []

    def spy_lock(machine_id: str):
        row = original_lock(machine_id)
        if row is not None:
            lock_calls.append((str(row["organization_id"]), str(row["id"])))
        return row

    monkeypatch.setattr(store, "get_machine_for_update", spy_lock)
    key, _key_row = connector_svc.issue_install_key(
        store, str(target_org["id"]), created_by=f"user:{user['id']}"
    )
    result = connector_svc.enroll_with_token(
        store,
        key,
        machine={"name": "shared-pc", "os": "windows", "fingerprint": FP},
    )

    assert result is not None
    foreign_ids = {str(row["id"]) for row in foreign_rows}
    first_locks: list[tuple[str, str]] = []
    seen: set[str] = set()
    for org_id, machine_id in lock_calls:
        if machine_id in foreign_ids and machine_id not in seen:
            first_locks.append((org_id, machine_id))
            seen.add(machine_id)
    assert first_locks == sorted(first_locks)
    assert len(first_locks) == len(foreign_ids)


def test_fingerprint_enroll_takes_pg_serialization_lock_hook(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fingerprint enroll은 row lock 전에 backend 직렬화 hook을 호출한다."""
    calls: list[str] = []
    original = Store.lock_machine_fingerprint_for_enrollment

    def spy(self: Store, fingerprint: str) -> None:
        calls.append(fingerprint)
        original(self, fingerprint)

    monkeypatch.setattr(Store, "lock_machine_fingerprint_for_enrollment", spy)
    org = _org(store)
    token, _row = connector_svc.issue_enrollment(store, str(org["id"]), None)

    result = connector_svc.enroll_with_token(
        store,
        token,
        machine={"name": "serialize-pc", "os": "linux", "fingerprint": FP},
    )

    assert result is not None
    assert calls == [FP]


def test_device_code_completion_also_retires_cross_org_stale_duplicate(store: Store) -> None:
    """device-code 승인 완료 경로도 같은 retirement 훅을 탄다."""
    source_org, target_org, user, foreign, _connector = _cross_org_base(store)
    started = connector_svc.start_device_enrollment(store, "shared-pc", "windows", FP)
    connector_svc.approve_device_enrollment(
        store, started["user_code"], str(target_org["id"]), f"user:{user['id']}"
    )

    issued = connector_svc.poll_device_enrollment(store, started["device_code"])

    assert issued["status"] == "approved"
    assert store.get_machine(str(foreign["id"])) is None
    tombstone = store.get_machine_including_retired(str(foreign["id"]))
    assert tombstone is not None
    assert tombstone["replaced_by_machine_id"] == str(issued["machine_id"])


def test_unbound_user_token_assigns_enrollment_user_as_owner(store: Store) -> None:
    """일회용 미바인딩 토큰도 발급 사용자가 owner가 된다 — ownerless 중복 판정의 기준."""
    org = _org(store)
    user = _user(store)
    _operator(store, org, user)
    token, _row = connector_svc.issue_enrollment(
        store, str(org["id"]), None, created_by=f"user:{user['id']}"
    )

    result = connector_svc.enroll_with_token(
        store, token, machine={"name": "pc", "os": "linux", "fingerprint": FP}
    )

    assert result is not None
    machine = store.get_machine(str(result[0]["machine_id"]))
    assert machine is not None
    assert machine["owner_user_id"] == str(user["id"])


def test_retired_machine_hidden_from_live_inventory_skills_usage_and_radar(store: Store) -> None:
    """tombstone 데이터는 보존하되 현재 fleet/인벤토리/스킬/usage/radar 표면에서는 숨긴다."""
    org = _org(store)
    machine = store.create_machine(str(org["id"]), "ghost-pc", fingerprint=FP)
    connector = store.create_connector(str(org["id"]), str(machine["id"]), hash_token("cred"))
    ingest_snapshot(
        store,
        organization_id=str(org["id"]),
        machine_id=str(machine["id"]),
        entries=[{"native_id": "skill:demo"}],
    )
    store.replace_source_skills(
        str(org["id"]),
        machine_id=str(machine["id"]),
        connector_id=str(connector["id"]),
        source_id="claude",
        path="skills",
        reachable=True,
        skills_rows=[{"name": "demo", "relpath": "demo", "enabled": True}],
        synced_at="2026-01-01T00:00:00+00:00",
    )
    store.upsert_usage_snapshot(
        str(org["id"]),
        connector_id=str(connector["id"]),
        machine_id=str(machine["id"]),
        provider_instance="claude",
        provider_id="claude",
        state="loading",
    )
    queued_op = store.create_skill_op(
        str(org["id"]), machine_id=str(machine["id"]), op="read_skill"
    )
    agent = store.create_agent(
        str(org["id"]), machine_id=str(machine["id"]), client_name="claude-code"
    )
    assert current_inventory_items(store, str(org["id"]))
    assert store.list_skills(str(org["id"]))
    assert store.list_agents(str(org["id"]))
    assert build_providers_view(store, organization_id=str(org["id"]), user_id="u")["providers"]
    assert store.count_pending_skill_ops(str(org["id"])) == 1

    result = store.retire_machine(
        str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
    )

    assert result is not None
    assert current_inventory_items(store, str(org["id"])) == []
    assert store.list_skills(str(org["id"])) == []
    assert store.list_skill_sources(str(org["id"])) == []
    assert store.skill_source_counts(str(org["id"])) == []
    assert store.list_org_machine_connectors(str(org["id"])) == []
    assert store.list_agents(str(org["id"])) == []
    assert (
        build_providers_view(store, organization_id=str(org["id"]), user_id="u")["providers"] == []
    )
    assert store.count_pending_skill_ops(str(org["id"])) == 0
    # 저장소 이력 자체는 남는다 — 숨김은 live 읽기 계약이지 파괴가 아니다.
    assert store.list_inventory_snapshots(str(org["id"])) != []
    assert store.list_usage_snapshots(str(org["id"])) != []
    assert store.get_skill_op(str(queued_op["id"])) is not None
    assert store.get_agent(str(agent["id"])) is not None


def test_tombstoned_machine_history_filters_remain_queryable(
    store: Store, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """live 머신 상세는 숨겨도 events/skill_ops 같은 이력 필터는 tombstone id를 받는다."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    org = _org(store)
    user = _user(store)
    _operator(store, org, user)
    session = _operator_session(store, org, user)
    machine = store.create_machine(str(org["id"]), "history-pc", fingerprint=FP)
    connector = store.create_connector(str(org["id"]), str(machine["id"]), hash_token("cred"))
    now = datetime.now(UTC).isoformat()
    store.insert_event(
        organization_id=str(org["id"]),
        connector_id=str(connector["id"]),
        event_id="history-event",
        type="run_started",
        occurred_at=now,
        received_at=now,
    )
    store.create_skill_op(str(org["id"]), machine_id=str(machine["id"]), op="read_skill")
    ingest_snapshot(
        store,
        organization_id=str(org["id"]),
        machine_id=str(machine["id"]),
        entries=[{"native_id": "skill:history"}],
    )
    store.retire_machine(
        str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
    )
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "t.db"),
        store=store,
    )

    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, session)
        events = client.get("/api/v1/events", params={"machine_id": str(machine["id"])})
        history = client.get("/api/v1/skills/history", params={"machine_id": str(machine["id"])})
        inventory = client.get("/api/v1/inventory", params={"machine_id": str(machine["id"])})
        live_machine = client.get(f"/api/v1/machines/{machine['id']}")
        op_create = client.post(
            "/api/v1/skills/ops",
            json={"machine_id": str(machine["id"]), "op": "read_skill", "payload": {}},
        )
        heartbeat = client.post(
            "/api/v1/heartbeats",
            headers={"Authorization": "Bearer cred"},
            json={},
        )

    assert events.status_code == 200
    assert [row["event_id"] for row in events.json()["items"]] == ["history-event"]
    assert history.status_code == 200
    assert [row["op"] for row in history.json()["items"]] == ["read_skill"]
    assert inventory.status_code == 200
    assert [row["native_id"] for row in inventory.json()["items"]] == ["skill:history"]
    assert live_machine.status_code == 404
    # retired machine은 새 op 대상이 될 수 없다. 정확한 4xx는 machine 검증과
    # owner-authz 게이트의 순서에 따라 달라질 수 있지만 큐잉은 절대 안 된다.
    assert op_create.status_code in {403, 404, 422}
    # 폐기된 credential은 500이 아니라 인증 거부다(정확한 코드는 인증 미들웨어 계약에 따른다).
    assert heartbeat.status_code in {401, 403}


def test_readiness_fails_when_machine_retirement_index_is_missing(store: Store) -> None:
    """migration 38 실패는 error 로그만이 아니라 readiness 실패로 보여야 한다."""
    from agentcenter.ops.health import db_ready

    assert db_ready(store) is True
    with store.tx() as db:
        db.execute("DROP INDEX idx_machines_fingerprint_uid")
    assert db_ready(store) is False


def test_sqlite_cross_org_fingerprint_scans_use_lookup_indexes(tmp_path) -> None:
    """cross-org 내부 스캔은 partial lookup index를 타야 전체 테이블 scan이 아니다."""
    store = Store(tmp_path / "idx.db")
    try:
        direct_plan = store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM machines"
            " WHERE fingerprint=? AND fingerprint<>'' AND retired_at IS NULL",
            (FP,),
        ).fetchall()
        legacy_plan = store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT m.* FROM machines m"
            " JOIN connectors c ON c.machine_id=m.id"
            " AND c.organization_id=m.organization_id"
            " WHERE m.fingerprint='' AND m.retired_at IS NULL"
            " AND c.reported_fingerprint=? AND c.reported_fingerprint<>''",
            (FP,),
        ).fetchall()
    finally:
        store.close()

    assert any("idx_machines_fingerprint_live" in str(row["detail"]) for row in direct_plan)
    assert any("idx_connectors_reported_fingerprint" in str(row["detail"]) for row in legacy_plan)


def test_sqlite_unique_index_ignores_retired_rows(tmp_path) -> None:
    """기존 DB 업그레이드 후 active fingerprint만 UNIQUE다."""
    path = tmp_path / "legacy.db"
    old = Store(path)
    org = _org(old)
    machine = old.create_machine(str(org["id"]), "old", fingerprint=FP)
    with old.tx() as db:
        db.execute("DELETE FROM schema_migrations WHERE name='machine_retirement'")
        db.execute("DROP INDEX IF EXISTS idx_machines_fingerprint_uid")
        db.execute("DROP INDEX IF EXISTS idx_machines_fingerprint_live")
        db.execute("ALTER TABLE machines DROP COLUMN retired_at")
        db.execute("ALTER TABLE machines DROP COLUMN retirement_reason")
        db.execute("ALTER TABLE machines DROP COLUMN replaced_by_machine_id")
    old.close()

    upgraded = Store(path)
    try:
        machine_indexes = {
            row["name"] for row in upgraded._conn.execute("PRAGMA index_list(machines)").fetchall()
        }
        connector_indexes = {
            row["name"]
            for row in upgraded._conn.execute("PRAGMA index_list(connectors)").fetchall()
        }
        assert "idx_machines_fingerprint_live" in machine_indexes
        assert "idx_connectors_reported_fingerprint" in connector_indexes
        result = upgraded.retire_machine(
            str(machine["id"]), reason="stale_duplicate_reenroll", replaced_by_machine_id="winner"
        )
        assert result is not None
        replacement = upgraded.create_machine(str(org["id"]), "new", fingerprint=FP)
        assert replacement["id"] != machine["id"]
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.create_machine(str(org["id"]), "dup", fingerprint=FP)
    finally:
        upgraded.close()
