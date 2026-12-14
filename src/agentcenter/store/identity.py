# mypy: disable-error-code="attr-defined"
"""IdentityStoreMixin — 계정·조직·머신·커넥터 foundation CRUD.

07_DB_설계서 §3 테이블(users/organizations/memberships/projects/machines/
client_installations/connectors/connector_enrollments/capability_records)과
웹 세션(auth_sessions)을 다룬다. 카탈로그·변경·관제 도메인 CRUD는
기능 구현 단계에서 추가한다.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, cast

from .util import _dt, _iso, _loads_list, _now

# 멤버십 역할 — 06_API §1 "운영자·설치 승인자·조회자"
MEMBER_ROLES = ("operator", "approver", "viewer")

# 전역 관리자 계정 — 이 이메일로 '최초 생성'된 사용자만 role='admin'을 받는다.
# 정책: 역할은 불변 OIDC subject에 귀속된다. IdP에서 이메일이 바뀌어도 admin은
# 유지하고, 반대로 member가 이 주소로 이메일을 바꿔 admin이 되는 승격 경로는 없다.
# upsert_oidc_user는 role을 갱신하지 않는다(아래 주석).
ADMIN_EMAIL = "dokaeby@gmail.com"

# 세션 last_seen_at 갱신 최소 간격 — 요청마다 쓰지 않도록 스로틀
_SESSION_TOUCH_INTERVAL_SEC = 300


def _new_id() -> str:
    return uuid.uuid4().hex


class IdentityStoreMixin:
    # ---- organizations ----

    @staticmethod
    def _org_json(r: Any) -> dict[str, Any]:
        return {
            "id": r["id"],
            "name": r["name"],
            "status": r["status"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def create_organization(self, name: str, status: str = "active") -> dict[str, Any]:
        oid = _new_id()
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            c.execute(
                "INSERT INTO organizations(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                (oid, name, status, now, now),
            )
        row = self.get_organization(oid)
        assert row is not None
        return row

    def create_personal_org_if_absent(
        self, user_id: str, name: str, role: str = "operator"
    ) -> dict[str, Any] | None:
        """사용자 첫 활성 멤버십이 없을 때만 개인 조직을 만든다.

        SQLite는 BEGIN IMMEDIATE, PostgreSQL은 사용자 단위 advisory lock으로
        같은 신원의 동시 최초 로그인 중복 생성을 막는다."""
        oid = _new_id()
        now = cast(str, _iso(_now()))
        with self.tx(immediate=True) as c:
            if self._pg:
                c.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (user_id,))
            exists = c.execute(
                "SELECT 1 FROM memberships WHERE user_id=? AND status='active' LIMIT 1",
                (user_id,),
            ).fetchone()
            if exists is not None:
                return None
            c.execute(
                "INSERT INTO organizations(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                (oid, name, "active", now, now),
            )
            c.execute(
                "INSERT INTO memberships(organization_id,user_id,role,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?)",
                (oid, user_id, role, "active", now, now),
            )
        return self.get_organization(oid)

    def get_organization(self, oid: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM organizations WHERE id=?", (oid,)).fetchone()
        return self._org_json(r) if r else None

    def list_organizations(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM organizations ORDER BY created_at ASC").fetchall()
        return [self._org_json(r) for r in rows]

    # ---- users (OIDC 신원) ----

    @staticmethod
    def _user_json(r: Any) -> dict[str, Any]:
        return {
            "id": r["id"],
            "oidc_issuer": r["oidc_issuer"],
            "oidc_subject": r["oidc_subject"],
            "display_name": r["display_name"],
            "email": r["email"],
            "role": r["role"] if "role" in r.keys() else "member",
            "created_at": r["created_at"],
        }

    def get_user_by_oidc(self, issuer: str, subject: str) -> dict[str, Any] | None:
        """(oidc_issuer, oidc_subject) → 사용자. UNIQUE 제약과 동일 키."""
        r = self._conn.execute(
            "SELECT * FROM users WHERE oidc_issuer=? AND oidc_subject=?",
            (issuer, subject),
        ).fetchone()
        return self._user_json(r) if r else None

    def get_user_by_id(self, uid: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return self._user_json(r) if r else None

    def create_user(
        self,
        issuer: str,
        subject: str,
        display_name: str = "",
        email: str = "",
    ) -> dict[str, Any] | None:
        """OIDC 신원으로 신규 사용자 생성. (issuer,sub) 중복 시 None."""
        uid = _new_id()
        now = cast(str, _iso(_now()))
        role = "admin" if email.lower() == ADMIN_EMAIL else "member"
        try:
            with self.tx() as c:
                c.execute(
                    "INSERT INTO users(id,oidc_issuer,oidc_subject,display_name,email,role,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (uid, issuer, subject, display_name, email.lower(), role, now, now),
                )
        except self._integrity_errors:
            return None
        return self.get_user_by_oidc(issuer, subject)

    def upsert_oidc_user(
        self, issuer: str, subject: str, display_name: str = "", email: str = ""
    ) -> dict[str, Any]:
        """OIDC 로그인 JIT 프로비저닝 — 있으면 표시 정보만 갱신, 없으면 생성."""
        user = self.get_user_by_oidc(issuer, subject)
        if user is not None:
            # IdP 측 이름/이메일 변경을 반영하되 빈 값으로 기존 값을 지우지 않는다.
            # 역할은 subject에 귀속 — 이메일 변경으로 role을 재계산하지 않는다.
            # (admin 유지, member→admin 승격 경로 없음 — ADMIN_EMAIL 주석 참조)
            name = display_name or user["display_name"]
            mail = (email or user["email"]).lower()
            if name != user["display_name"] or mail != user["email"]:
                with self.tx() as c:
                    c.execute(
                        "UPDATE users SET display_name=?, email=?, updated_at=? WHERE id=?",
                        (name, mail, _iso(_now()), user["id"]),
                    )
                refreshed = self.get_user_by_id(user["id"])
                if refreshed is not None:
                    return refreshed
            return user
        created = self.create_user(issuer, subject, display_name, email)
        if created is None:
            # 동시 생성 경합 — 상대가 먼저 넣었으면 재조회한다.
            raced = self.get_user_by_oidc(issuer, subject)
            if raced is not None:
                return raced
            raise RuntimeError("user upsert failed")
        return created

    # ---- memberships ----

    @staticmethod
    def _membership_json(r: Any) -> dict[str, Any]:
        return {
            "organization_id": r["organization_id"],
            "user_id": r["user_id"],
            "role": r["role"],
            "status": r["status"],
            "created_at": r["created_at"],
        }

    def get_membership(self, organization_id: str, user_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM memberships WHERE organization_id=? AND user_id=?",
            (organization_id, user_id),
        ).fetchone()
        return self._membership_json(r) if r else None

    def list_org_members(self, organization_id: str) -> list[dict[str, Any]]:
        """조직의 active 멤버 + 사용자 표시 정보 — 관제 사용자 필터용."""
        rows = self._conn.execute(
            "SELECT m.user_id AS user_id, m.role AS role,"
            " u.display_name AS display_name, u.email AS email"
            " FROM memberships m JOIN users u ON u.id = m.user_id"
            " WHERE m.organization_id=? AND m.status='active'"
            " ORDER BY u.display_name ASC, m.user_id ASC",
            (organization_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_org_user_ids_by_email(self, organization_id: str, email: str) -> list[str]:
        """현재 조직 active 멤버 중 이메일이 일치하는 사용자 id.
        이메일은 소문자 정규화·trim 후 비교한다 — 최대 2건(모호성 감지용)."""
        rows = self._conn.execute(
            "SELECT u.id FROM users u JOIN memberships m ON m.user_id = u.id"
            " WHERE m.organization_id=? AND m.status='active' AND u.email=?"
            " ORDER BY u.id LIMIT 2",
            (organization_id, email.strip().lower()),
        ).fetchall()
        return [str(r["id"]) for r in rows]

    def list_user_memberships(self, user_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM memberships WHERE user_id=? AND status='active' ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
        return [self._membership_json(r) for r in rows]

    def ensure_membership(
        self, organization_id: str, user_id: str, role: str = "viewer"
    ) -> dict[str, Any]:
        """멤버십 보장 — 없으면 생성, 있으면 기존 행 반환(역할은 바꾸지 않음)."""
        existing = self.get_membership(organization_id, user_id)
        if existing is not None:
            return existing
        if role not in MEMBER_ROLES:
            role = "viewer"
        now = cast(str, _iso(_now()))
        try:
            with self.tx() as c:
                c.execute(
                    "INSERT INTO memberships(organization_id,user_id,role,status,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (organization_id, user_id, role, "active", now, now),
                )
        except self._integrity_errors:
            pass  # 동시 생성 경합 — 아래 재조회로 수렴
        row = self.get_membership(organization_id, user_id)
        assert row is not None
        return row

    # ---- projects / machines (스키마만 — CRUD는 기능 단계에서 확장) ----

    def create_project(self, organization_id: str, name: str) -> dict[str, Any]:
        pid = _new_id()
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            c.execute(
                "INSERT INTO projects(id,organization_id,name,status,version,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (pid, organization_id, name, "active", 1, now, now),
            )
        row = self._conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return dict(r) if r else None

    def list_projects(
        self,
        organization_id: str,
        *,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """프로젝트 목록 — created_at,id ASC keyset 페이지(06 §응답 규약).

        cursor는 라우터가 pagination.cursor_decode로 푼 (created_at,id) 튜플.
        라우터는 has_more 판정용 +1 피크를 위해 limit+1을 넘긴다 — 클램프
        상한은 페이지 크기(200)가 아니라 피크 포함 최대치여야 한다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM projects WHERE organization_id=? AND status='active'"
        params: list[Any] = [organization_id]
        if cursor is not None:
            ts, pid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, pid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def update_project(
        self,
        project_id: str,
        *,
        expected_version: int,
        name: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        """프로젝트 갱신 — version CAS. 충돌 시 None."""
        now = cast(str, _iso(_now()))
        sets = ["version=version+1", "updated_at=?"]
        params: list[Any] = [now]
        if name is not None:
            sets.append("name=?")
            params.append(name)
        if status is not None:
            sets.append("status=?")
            params.append(status)
        params += [project_id, expected_version]
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE projects SET {', '.join(sets)} WHERE id=? AND version=?",  # noqa: S608 — sets는 고정 컬럼명만 포함, 값은 전부 바인딩
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_project(project_id)

    def create_machine(
        self,
        organization_id: str,
        name: str,
        os: str = "",
        os_version: str = "",
        device_type: str = "desktop",
        project_scope: list[str] | None = None,
        fingerprint: str = "",
        owner_user_id: str = "",
    ) -> dict[str, Any]:
        mid = _new_id()
        now = cast(str, _iso(_now()))
        import json

        with self.tx() as c:
            c.execute(
                "INSERT INTO machines(id,organization_id,name,os,os_version,device_type,"
                "project_scope,fingerprint,owner_user_id,version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    organization_id,
                    name,
                    os,
                    os_version,
                    device_type,
                    json.dumps(project_scope or []),
                    fingerprint,
                    owner_user_id,
                    1,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM machines WHERE id=?", (mid,)).fetchone()
        assert row is not None
        out = dict(row)
        out["project_scope"] = _loads_list(out.get("project_scope") or "[]")
        return out

    def get_machine(self, machine_id: str) -> dict[str, Any] | None:
        """live 머신 조회 — tombstone은 공개·운영 경로에서 존재하지 않는 것처럼 숨긴다."""
        r = self._conn.execute(
            "SELECT * FROM machines WHERE id=? AND retired_at IS NULL",
            (machine_id,),
        ).fetchone()
        if not r:
            return None
        out = dict(r)
        out["project_scope"] = _loads_list(out.get("project_scope") or "[]")
        return out

    def get_machine_including_retired(self, machine_id: str) -> dict[str, Any] | None:
        """tombstone 포함 조회 — retirement 감사·내부 복구·이력 보존 확인 전용."""
        r = self._conn.execute("SELECT * FROM machines WHERE id=?", (machine_id,)).fetchone()
        if not r:
            return None
        out = dict(r)
        out["project_scope"] = _loads_list(out.get("project_scope") or "[]")
        return out

    def sync_machine_name(self, machine_id: str, name: str) -> bool:
        """하트비트 보고 호스트명으로 머신 이름 갱신 — 다를 때만 쓴다.

        heartbeat는 초당 수건 올 수 있어 CAS 재시도 없이 단일 조건부 UPDATE로
        처리한다 — 자동 동기화의 last-writer-wins는 수동 PATCH와 충돌해도
        다음 하트비트가 수렴시킨다."""
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            # version은 사용자 편집 CAS 전용이라 올리지 않는다 — 자동 동기화가
            # 진행 중인 수동 PATCH를 409로 깨면 안 된다.
            cur = c.execute(
                "UPDATE machines SET name=?, updated_at=?"
                " WHERE id=? AND name<>? AND retired_at IS NULL",
                (name, now, machine_id, name),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    @staticmethod
    def _consume_machine_enrollments_tx(c: Any, machine_id: str, now: str) -> int:
        cur = c.execute(
            "UPDATE connector_enrollments SET consumed_at=?"
            " WHERE machine_id=? AND consumed_at IS NULL",
            (now, machine_id),
        )
        return int(getattr(cur, "rowcount", 0) or 0)

    @staticmethod
    def _revoke_machine_connectors_tx(c: Any, machine_id: str, now: str) -> int:
        cur = c.execute(
            "UPDATE connectors SET revoked_at=?, updated_at=?"
            " WHERE machine_id=? AND revoked_at IS NULL",
            (now, now, machine_id),
        )
        return int(getattr(cur, "rowcount", 0) or 0)

    def delete_machine(self, machine_id: str) -> dict[str, int] | None:
        """머신과 머신 스코프 상태를 한 트랜잭션으로 삭제한다.

        커넥터·등록 토큰은 폐기/소비 흔적으로 남기고, 관제·운영 감사 이력은
        보존한다(행 삭제가 과거를 지우지 않는다). 커넥터 키의 최신 usage
        캐시는 머신 상태이므로 함께 지우고, token/alert 이력은 남긴다.
        반환은 폐기/소비 건수, 대상 머신이 없으면 None."""
        now = cast(str, _iso(_now()))
        with self.tx(immediate=True) as c:
            cur = c.execute("DELETE FROM machines WHERE id=?", (machine_id,))
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            connector_ids = [
                str(r["id"])
                for r in c.execute(
                    "SELECT id FROM connectors WHERE machine_id=?", (machine_id,)
                ).fetchall()
            ]
            revoked = self._revoke_machine_connectors_tx(c, machine_id, now)
            consumed = self._consume_machine_enrollments_tx(c, machine_id, now)
            for connector_id in connector_ids:
                for sql in (
                    "DELETE FROM usage_accounts WHERE connector_id=?",
                    "DELETE FROM usage_billing_screens WHERE connector_id=?",
                    "DELETE FROM usage_devstats WHERE connector_id=?",
                    "DELETE FROM usage_alert_memory WHERE connector_id=?",
                    "DELETE FROM usage_quota_samples WHERE connector_id=?",
                    "DELETE FROM usage_provider_snapshots WHERE connector_id=?",
                ):
                    c.execute(sql, (connector_id,))
            c.execute(
                "DELETE FROM installed_assets WHERE snapshot_id IN"
                " (SELECT id FROM inventory_snapshots WHERE machine_id=?)",
                (machine_id,),
            )
            for sql in (
                "DELETE FROM client_installations WHERE machine_id=?",
                "DELETE FROM personal_install_consents WHERE machine_id=?",
                "DELETE FROM inventory_snapshots WHERE machine_id=?",
                "DELETE FROM skill_actions WHERE machine_id=?",
                "DELETE FROM skill_sources WHERE machine_id=?",
                "DELETE FROM skills WHERE machine_id=?",
                "DELETE FROM skill_inspection_decisions WHERE machine_id=?",
                "DELETE FROM local_skill_korean_content WHERE machine_id=?",
                "DELETE FROM skill_ops WHERE machine_id=?",
                "DELETE FROM usage_provider_snapshots WHERE machine_id=?",
            ):
                c.execute(sql, (machine_id,))
        return {"revoked_connectors": revoked, "consumed_enrollments": consumed}

    def retire_machine(
        self,
        machine_id: str,
        *,
        reason: str,
        replaced_by_machine_id: str = "",
    ) -> dict[str, Any] | None:
        """머신을 non-destructive tombstone으로 retire한다.

        머신 행과 인벤토리·스킬·운영 이력은 남기고 live 조회에서만 숨긴다.
        활성 credential과 미소비 등록 토큰은 같은 트랜잭션에서 폐기·소비해
        retire 이후에도 구 세대 수집기가 계속 살아 있는 split-brain을 막는다.
        반환은 폐기/소비 건수와 already_retired 여부, 대상이 없으면 None."""
        now = cast(str, _iso(_now()))
        with self.tx(immediate=True) as c:
            sql = "SELECT * FROM machines WHERE id=?"
            if self._pg:
                sql += " FOR UPDATE"
            row = c.execute(sql, (machine_id,)).fetchone()
            if row is None:
                return None
            if row["retired_at"]:
                return {
                    "revoked_connectors": 0,
                    "consumed_enrollments": 0,
                    "already_retired": True,
                }
            cur = c.execute(
                "UPDATE machines SET retired_at=?, retirement_reason=?,"
                " replaced_by_machine_id=?, version=version+1, updated_at=?"
                " WHERE id=? AND retired_at IS NULL",
                (now, reason, replaced_by_machine_id, now, machine_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return {
                    "revoked_connectors": 0,
                    "consumed_enrollments": 0,
                    "already_retired": True,
                }
            revoked = self._revoke_machine_connectors_tx(c, machine_id, now)
            consumed = self._consume_machine_enrollments_tx(c, machine_id, now)
        return {
            "revoked_connectors": revoked,
            "consumed_enrollments": consumed,
            "already_retired": False,
        }

    def consume_machine_enrollments(self, machine_id: str) -> int:
        """머신에 바인딩된 미소비 등록 토큰 전부 소비 처리 — 삭제·retire된
        머신에 새 커넥터 자격증명이 발급되는 경로를 끊는다."""
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            return self._consume_machine_enrollments_tx(c, machine_id, now)

    def revoke_machine_connectors(self, machine_id: str) -> int:
        """머신의 활성 커넥터 전부 폐기 — 폐기된 자격증명 수 반환."""
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            return self._revoke_machine_connectors_tx(c, machine_id, now)

    def list_machines(
        self,
        organization_id: str,
        *,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """머신 목록 — created_at,id ASC keyset 페이지."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM machines WHERE organization_id=? AND retired_at IS NULL"
        params: list[Any] = [organization_id]
        if cursor is not None:
            ts, mid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, mid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows[:n]:
            d = dict(r)
            d["project_scope"] = _loads_list(d.get("project_scope") or "[]")
            out.append(d)
        return out

    def get_machine_by_name(self, organization_id: str, name: str) -> dict[str, Any] | None:
        """조직 내 같은 이름의 머신 조회 — 자동 등록 이름 충돌 접미 판정용.

        machines.name에는 UNIQUE 제약이 없다(표시명일 뿐 식별자는 id) —
        이 조회는 "같은 표시명이 이미 있는가"만 답한다."""
        r = self._conn.execute(
            "SELECT * FROM machines WHERE organization_id=? AND name=? AND retired_at IS NULL",
            (organization_id, name),
        ).fetchone()
        if not r:
            return None
        out = dict(r)
        out["project_scope"] = _loads_list(out.get("project_scope") or "[]")
        return out

    def get_machine_by_fingerprint(
        self, organization_id: str, fingerprint: str
    ) -> dict[str, Any] | None:
        """조직 내 같은 하드웨어 fingerprint의 머신 — 동시 enroll 경합의 승자 조회용."""
        r = self._conn.execute(
            "SELECT * FROM machines WHERE organization_id=? AND fingerprint=?"
            " AND fingerprint<>'' AND retired_at IS NULL",
            (organization_id, fingerprint),
        ).fetchone()
        if not r:
            return None
        out = dict(r)
        out["project_scope"] = _loads_list(out.get("project_scope") or "[]")
        return out

    def list_machines_by_fingerprint(
        self, organization_id: str, fingerprint: str
    ) -> list[dict[str, Any]]:
        """조직 내 같은 fingerprint의 머신들 — 레거시 중복 정리용.

        정상 DB는 부분 UNIQUE로 최대 1행이지만, 운영 DB에 인덱스 생성보다
        먼저 중복이 생긴 경우를 위해 결정적 순서로 모두 반환한다."""
        rows = self._conn.execute(
            "SELECT * FROM machines WHERE organization_id=? AND fingerprint=?"
            " AND fingerprint<>'' AND retired_at IS NULL ORDER BY created_at ASC, id ASC",
            (organization_id, fingerprint),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["project_scope"] = _loads_list(d.get("project_scope") or "[]")
            out.append(d)
        return out

    def list_legacy_machines_by_reported_fingerprint(
        self, organization_id: str, fingerprint: str
    ) -> list[dict[str, Any]]:
        """머신 행에는 fingerprint가 없지만 credential-bound 상태 보고가
        그 fingerprint를 증명하는 레거시 머신들.

        machines.fingerprint가 이미 다른 값으로 채워진 행은 제외한다 —
        최초 등록/백필된 강한 바인딩을 과거 상태 보고가 뒤집지 못하게 한다.
        철회된 connector의 보고도 포함한다 — 철회는 자격증명 수명주기일 뿐
        그 credential이 과거 해당 machine에 바인딩됐다는 사실을 지우지 않는다."""
        rows = self._conn.execute(
            "SELECT m.*"
            " FROM machines m"
            " JOIN connectors c ON c.machine_id=m.id"
            " AND c.organization_id=m.organization_id"
            " WHERE m.organization_id=? AND m.fingerprint='' AND m.retired_at IS NULL"
            " AND c.reported_fingerprint=?"
            " AND c.reported_fingerprint<>''"
            " ORDER BY m.created_at ASC, m.id ASC",
            (organization_id, fingerprint),
        ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            machine_id = str(r["id"])
            if machine_id in seen:
                continue
            seen.add(machine_id)
            d = dict(r)
            d["project_scope"] = _loads_list(d.get("project_scope") or "[]")
            out.append(d)
        return out

    def list_machines_by_fingerprint_all_orgs(self, fingerprint: str) -> list[dict[str, Any]]:
        """모든 조직의 live direct-fingerprint 머신 — enrollment cross-org 정리 전용.

        조직 경계를 넘는 내부 조회이므로 API/라우터에서는 사용하지 않는다.
        반환 rows만으로 어느 조직이 일치했는지 외부에 드러내서는 안 된다."""
        rows = self._conn.execute(
            "SELECT * FROM machines WHERE fingerprint=? AND fingerprint<>'' AND retired_at IS NULL"
            " ORDER BY created_at ASC, id ASC",
            (fingerprint,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["project_scope"] = _loads_list(d.get("project_scope") or "[]")
            out.append(d)
        return out

    def list_legacy_machines_by_reported_fingerprint_all_orgs(
        self, fingerprint: str
    ) -> list[dict[str, Any]]:
        """모든 조직의 credential-bound legacy fingerprint 머신 — cross-org 정리 전용."""
        rows = self._conn.execute(
            "SELECT m.*"
            " FROM machines m"
            " JOIN connectors c ON c.machine_id=m.id"
            " AND c.organization_id=m.organization_id"
            " WHERE m.fingerprint='' AND m.retired_at IS NULL"
            " AND c.reported_fingerprint=?"
            " AND c.reported_fingerprint<>''"
            " ORDER BY m.created_at ASC, m.id ASC",
            (fingerprint,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            machine_id = str(r["id"])
            if machine_id in seen:
                continue
            seen.add(machine_id)
            d = dict(r)
            d["project_scope"] = _loads_list(d.get("project_scope") or "[]")
            out.append(d)
        return out

    def get_machine_for_update(self, machine_id: str) -> dict[str, Any] | None:
        """tx 내 machine 행 잠금 조회 — 반드시 store.tx() 안에서 호출.

        PG는 SELECT ... FOR UPDATE로 행 락을 잡아 같은 머신에 대한 동시
        재등록의 credential 폐기·발급을 직렬화한다 — 후행 tx는 선행 커밋을
        기다린 뒤 최신 커넥터 집합을 보고 폐기하므로 살아있는 credential이
        1개로 수렴한다. SQLite는 FOR UPDATE가 없어 일반 SELECT로 충분하다 —
        tx(immediate=True)의 쓰기 잠금이 같은 직렬화 역할을 한다
        (get_command_for_update와 동일 패턴)."""
        sql = "SELECT * FROM machines WHERE id=? AND retired_at IS NULL"
        if getattr(self, "_pg", False):
            sql += " FOR UPDATE"
        r = self._conn.execute(sql, (machine_id,)).fetchone()
        return dict(r) if r else None

    def backfill_machine_fingerprint(
        self, organization_id: str, machine_id: str, fingerprint: str
    ) -> bool:
        """fingerprint=''인 머신에만 fingerprint를 채운다 — 커넥터 상태
        보고처럼 credential이 machine_id를 증명하는 경로 전용.

        이미 값이 있으면 절대 덮어쓰지 않는다 — 다른 머신의 fingerprint를
        탈취해 dedup 매칭을 오염시키는 경로를 차단한다."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE machines SET fingerprint=?, updated_at=?"
                " WHERE id=? AND organization_id=? AND fingerprint='' AND retired_at IS NULL",
                (fingerprint, _iso(_now()), machine_id, organization_id),
            )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def update_machine(
        self,
        machine_id: str,
        *,
        expected_version: int,
        name: str | None = None,
        os: str | None = None,
        os_version: str | None = None,
        device_type: str | None = None,
        project_scope: list[str] | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        """머신 갱신 — version CAS. 충돌·미존재 시 None(호출부가 구분)."""
        import json

        now = cast(str, _iso(_now()))
        sets = ["version=version+1", "updated_at=?"]
        params: list[Any] = [now]
        for col, val in (
            ("name", name),
            ("os", os),
            ("os_version", os_version),
            ("device_type", device_type),
        ):
            if val is not None:
                sets.append(f"{col}=?")
                params.append(val)
        if project_scope is not None:
            sets.append("project_scope=?")
            params.append(json.dumps(project_scope))
        if owner_user_id is not None:
            sets.append("owner_user_id=?")
            params.append(owner_user_id)
        params += [machine_id, expected_version]
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE machines SET {', '.join(sets)} WHERE id=? AND version=?"  # noqa: S608 — sets는 고정 컬럼명만 포함, 값은 전부 바인딩
                " AND retired_at IS NULL",
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_machine(machine_id)

    def lock_machine_fingerprint_for_enrollment(self, fingerprint: str) -> None:
        """같은 fingerprint enroll 경합을 트랜잭션 종료까지 직렬화한다(PG).

        SQLite는 enroll 최외곽 `BEGIN IMMEDIATE`가 이미 쓰기 트랜잭션을
        직렬화하므로 no-op이다. PG에서는 row lock 순서만으로 insert-race
        winner까지 완전히 정렬하기 어려우므로, enrollment hot path 한정의
        advisory xact lock을 fingerprint 해시에 건다. collision은 같은
        fingerprint가 아닌 enroll끼리 드물게 직렬화될 뿐 정합성에는 영향이
        없다. 호출부는 반드시 최외곽 tx 안에서 호출해야 한다 — autocommit
        경로에서는 xact lock이 즉시 해제돼 의미가 없다."""
        if self._pg and fingerprint:
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                (f"machine-fingerprint:{fingerprint}",),
            )

    def machine_has_activity_since(
        self, organization_id: str, machine_id: str, cutoff_iso: str
    ) -> bool:
        """machine-scoped 수집 활동이 cutoff 이후 하나라도 있으면 True.

        cross-org stale 판정 전용 내부 조회다. heartbeat만 끊기고 인벤토리/
        이벤트/스킬/usage/skill action 보고가 계속되는 수집기를 비활성으로
        오인하지 않게 커넥터 시각 외의 서버 수신 증거도 함께 본다. 조직 경계를 넘는 API
        표면에서는 사용하지 않는다."""
        queries = (
            (
                "SELECT 1 FROM inventory_snapshots"
                " WHERE organization_id=? AND machine_id=? AND received_at>? LIMIT 1",
                (organization_id, machine_id, cutoff_iso),
            ),
            (
                "SELECT 1 FROM skill_sources"
                " WHERE organization_id=? AND machine_id=? AND synced_at>? LIMIT 1",
                (organization_id, machine_id, cutoff_iso),
            ),
            (
                "SELECT 1 FROM usage_provider_snapshots"
                " WHERE organization_id=? AND machine_id=? AND updated_at>? LIMIT 1",
                (organization_id, machine_id, cutoff_iso),
            ),
            (
                "SELECT 1 FROM events e"
                " JOIN connectors c ON c.id=e.connector_id"
                " AND c.organization_id=e.organization_id"
                " WHERE c.organization_id=? AND c.machine_id=? AND e.received_at>? LIMIT 1",
                (organization_id, machine_id, cutoff_iso),
            ),
            (
                "SELECT 1 FROM skill_ops"
                " WHERE organization_id=? AND machine_id=?"
                " AND (claimed_at>? OR finished_at>?) LIMIT 1",
                (organization_id, machine_id, cutoff_iso, cutoff_iso),
            ),
            (
                "SELECT 1 FROM skill_actions"
                " WHERE organization_id=? AND machine_id=?"
                " AND (claimed_at>? OR finished_at>?) LIMIT 1",
                (organization_id, machine_id, cutoff_iso, cutoff_iso),
            ),
        )
        for sql, params in queries:
            if self._conn.execute(sql, params).fetchone() is not None:
                return True
        return False

    # ---- connectors / connector_enrollments ----

    def create_connector_enrollment(
        self,
        organization_id: str,
        machine_id: str | None,
        token_hash: str,
        ttl_minutes: int = 10,
        created_by: str = "",
    ) -> dict[str, Any]:
        """일회용 등록 토큰 행 생성 — token_hash만 저장(원문 미보관).

        machine_id=None이면 미바인딩 토큰 — enroll 시 서버가 머신 행을
        자동 생성한다(spec 009, contracts/self-enroll.md)."""
        eid = _new_id()
        now = _now()
        exp = now + timedelta(minutes=ttl_minutes)
        with self.tx() as c:
            c.execute(
                "INSERT INTO connector_enrollments(id,organization_id,machine_id,"
                "token_hash,expires_at,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                (eid, organization_id, machine_id, token_hash, _iso(exp), created_by, _iso(now)),
            )
        row = self._conn.execute(
            "SELECT * FROM connector_enrollments WHERE id=?", (eid,)
        ).fetchone()
        assert row is not None
        return dict(row)

    def consume_connector_enrollment(self, token_hash: str) -> dict[str, Any] | None:
        """등록 토큰 원자 소비 — CAS: 미소비·미만료 행만 consumed_at을 찍는다.

        반환: 소비된 행 dict, 실패(없음/만료/이미 소비) 시 None.
        consumed_at IS NULL 조건이 한 번만 소비를 보장한다."""
        now_iso = _iso(_now())
        with self.tx(immediate=True) as c:
            row = c.execute(
                "SELECT * FROM connector_enrollments WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            exp = _dt(row["expires_at"])
            if exp is None or exp <= _now() or row["consumed_at"]:
                return None
            cur = c.execute(
                "UPDATE connector_enrollments SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
                (now_iso, row["id"]),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            fresh = c.execute(
                "SELECT * FROM connector_enrollments WHERE id=?", (row["id"],)
            ).fetchone()
            return dict(fresh) if fresh else None

    # ---------- install_keys (조직 단위 재사용 enroll 키) ----------

    def create_install_key(
        self,
        organization_id: str,
        key_hash: str,
        label: str = "",
        created_by: str = "",
        expires_at: datetime | None = None,
        max_uses: int | None = None,
    ) -> dict[str, Any]:
        """설치 키 행 생성 — key_hash만 저장(원문 미보관).

        expires_at=None이면 무기한, max_uses=None이면 사용 횟수 무제한.
        일회용 토큰과 달리 소비되지 않고 revoked_at/expires_at/
        max_uses로만 무효화된다."""
        kid = _new_id()
        now = _now()
        with self.tx() as c:
            c.execute(
                "INSERT INTO install_keys(id,organization_id,key_hash,label,"
                "created_by,created_at,expires_at,max_uses) VALUES(?,?,?,?,?,?,?,?)",
                (
                    kid,
                    organization_id,
                    key_hash,
                    label,
                    created_by,
                    _iso(now),
                    _iso(expires_at),
                    max_uses,
                ),
            )
        row = self._conn.execute("SELECT * FROM install_keys WHERE id=?", (kid,)).fetchone()
        assert row is not None
        return dict(row)

    def claim_install_key(self, key_hash: str) -> dict[str, Any] | None:
        """설치 키 사용 claim — 유효하면 use_count+1·last_used_at 갱신 후 행 반환.

        revoked·만료·max_uses 초과는 조건부 UPDATE가 원자적으로 걸러낸다 —
        SELECT 후 별도 UPDATE는 revoke와 경합해 폐기 직후에도 enroll이
        성공할 수 있다. 반드시 store.tx() 안에서 호출해 machine 생성·
        credential 발급 실패 시 claim도 롤백된다."""
        now_iso = _iso(_now())
        r = self._conn.execute(
            "UPDATE install_keys SET use_count=use_count+1, last_used_at=? "
            "WHERE key_hash=? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at>?) "
            "AND (max_uses IS NULL OR use_count<max_uses) "
            "RETURNING *",
            (now_iso, key_hash, now_iso),
        ).fetchone()
        return dict(r) if r else None

    def list_install_keys(self, organization_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM install_keys WHERE organization_id=? ORDER BY created_at DESC",
            (organization_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def revoke_install_key_cascade(self, key_id: str) -> tuple[bool, int]:
        """설치 키와 그 파생 connector credential을 같은 트랜잭션에서 폐기한다.

        반환은 (키 행이 이번 호출에서 새로 폐기됐는지, 이번 호출에서 폐기된
        connector 수). 키가 이미 폐기돼 있어도 파생 connector 정리는 다시
        실행한다 — cascade 도입 전 DB나 부분 운영 조작으로 남은 credential을
        폐기 호출의 멱등 재시도로 회수할 수 있게 하기 위함이다."""
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            key_cur = c.execute(
                "UPDATE install_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (now, key_id),
            )
            connector_cur = c.execute(
                "UPDATE connectors SET revoked_at=?, updated_at=?"
                " WHERE install_key_id=? AND install_key_id<>'' AND revoked_at IS NULL",
                (now, now, key_id),
            )
            return (
                int(getattr(key_cur, "rowcount", 0) or 0) > 0,
                int(getattr(connector_cur, "rowcount", 0) or 0),
            )

    def revoke_install_key(self, key_id: str) -> bool:
        """설치 키 폐기 — revoked_at IS NULL 조건으로 한 번만 갱신."""
        revoked, _cascaded = self.revoke_install_key_cascade(key_id)
        return revoked

    # ---------- device_enrollments (디바이스 코드 등록) ----------

    def create_device_enrollment(
        self,
        device_code_hash: str,
        user_code: str,
        machine_name: str,
        machine_os: str,
        fingerprint: str,
        ttl_seconds: int = 600,
    ) -> dict[str, Any]:
        """디바이스 코드 등록 행 생성 — device_code는 해시만 저장한다.

        status='pending'으로 시작하고 expires_at(기본 10분)이 지나면
        서비스가 lazy하게 expired로 전이한다."""
        did = _new_id()
        now = _now()
        exp = now + timedelta(seconds=ttl_seconds)
        with self.tx() as c:
            c.execute(
                "INSERT INTO device_enrollments(id,device_code_hash,user_code,"
                "machine_name,machine_os,fingerprint,status,expires_at,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    did,
                    device_code_hash,
                    user_code,
                    machine_name,
                    machine_os,
                    fingerprint,
                    "pending",
                    _iso(exp),
                    _iso(now),
                ),
            )
        row = self._conn.execute("SELECT * FROM device_enrollments WHERE id=?", (did,)).fetchone()
        assert row is not None
        return dict(row)

    def get_device_enrollment_by_device_code(self, device_code_hash: str) -> dict[str, Any] | None:
        """device_code 해시 → 등록 행. 만료 전이는 호출부가 판단한다."""
        r = self._conn.execute(
            "SELECT * FROM device_enrollments WHERE device_code_hash=?",
            (device_code_hash,),
        ).fetchone()
        return dict(r) if r else None

    def get_device_enrollment_by_user_code(self, user_code: str) -> dict[str, Any] | None:
        """user_code(정규화된 XXXX-XXXX) → 등록 행."""
        r = self._conn.execute(
            "SELECT * FROM device_enrollments WHERE user_code=?",
            (user_code,),
        ).fetchone()
        return dict(r) if r else None

    def expire_device_enrollment(self, enrollment_id: str) -> bool:
        """pending/approved 행이 만료 시각을 지났으면 expired로 전이 — CAS.

        승인 후 TTL 안에 소비되지 않은 코드도 만료로 마감한다."""
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE device_enrollments SET status='expired'"
                " WHERE id=? AND status IN ('pending','approved') AND expires_at<=?",
                (enrollment_id, now_iso),
            )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def approve_device_enrollment(
        self, enrollment_id: str, organization_id: str, approved_by: str
    ) -> dict[str, Any] | None:
        """pending·미만료 행을 approved로 승인 — CAS.

        승인은 요청자의 조직·principal에 결합한다(클라이언트 주장 무시).
        이미 승인/소비/만료됐거나 만료 시각을 지났으면 None."""
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE device_enrollments SET status='approved',"
                " organization_id=?, approved_by=?, approved_at=?"
                " WHERE id=? AND status='pending' AND expires_at>?",
                (organization_id, approved_by, now_iso, enrollment_id, now_iso),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            fresh = c.execute(
                "SELECT * FROM device_enrollments WHERE id=?", (enrollment_id,)
            ).fetchone()
            return dict(fresh) if fresh else None

    def consume_device_enrollment(
        self, enrollment_id: str, connector_id: str | None = None
    ) -> bool:
        """approved·미만료 행을 consumed로 전이 — 단일 소비 CAS.

        서비스가 machine/connector 생성을 같은 tx로 묶은 뒤 호출한다 —
        커밋 전 실패하면 credential도 발급되지 않고 상태도 남는다.
        connector_id는 소비와 같은 UPDATE로 기록해 응답 유실 후 멱등
        재폴링의 근거가 된다."""
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE device_enrollments SET status='consumed', consumed_at=?,"
                " connector_id=?"
                " WHERE id=? AND status='approved' AND expires_at>?",
                (now_iso, connector_id, enrollment_id, now_iso),
            )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def create_connector(
        self,
        organization_id: str,
        machine_id: str,
        credential_hash: str,
        recovery_epoch: str = "",
        install_key_id: str = "",
    ) -> dict[str, Any]:
        """커넥터 생성 — credential_hash만 저장(자격증명 원문 금지).

        install_key_id: 조직 설치 키로 enroll된 경우 그 키 id — 키 폐기
        시 파생 credential을 추적·선별 회수하는 근거."""
        cid = _new_id()
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            c.execute(
                "INSERT INTO connectors(id,organization_id,machine_id,credential_hash,"
                "recovery_epoch,version,install_key_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    organization_id,
                    machine_id,
                    credential_hash,
                    recovery_epoch,
                    1,
                    install_key_id,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM connectors WHERE id=?", (cid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_connector_by_credential(self, credential_hash: str) -> dict[str, Any] | None:
        """Bearer 자격증명 해시 → 유효 커넥터. revoked_at이 있으면 None."""
        r = self._conn.execute(
            "SELECT * FROM connectors WHERE credential_hash=? AND revoked_at IS NULL",
            (credential_hash,),
        ).fetchone()
        return dict(r) if r else None

    def get_connector(self, connector_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM connectors WHERE id=?", (connector_id,)).fetchone()
        return dict(r) if r else None

    def revoke_connector(self, connector_id: str) -> bool:
        """커넥터 자격증명 철회 — 대기 명령 차단·감사는 호출부 책임."""
        now = cast(str, _iso(_now()))
        with self.tx() as c:
            cur = c.execute(
                "UPDATE connectors SET revoked_at=?, updated_at=?"
                " WHERE id=? AND revoked_at IS NULL",
                (now, now, connector_id),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    def touch_connector_seen(self, connector_id: str) -> None:
        """heartbeat 수신 시각 갱신 — last_seen_at만 바꾼다."""
        with self.tx() as c:
            c.execute(
                "UPDATE connectors SET last_seen_at=?, updated_at=? WHERE id=?",
                (_iso(_now()), _iso(_now()), connector_id),
            )

    # ---- auth_sessions ----

    def create_session(
        self, user_id: str, token_hash: str, ttl_days: int = 30, org_id: str = ""
    ) -> None:
        """세션 생성 — id는 토큰의 SHA-256 해시(원문 토큰은 저장하지 않음).
        org_id는 세션의 현재 조직 컨텍스트."""
        now = _now()
        exp = now + timedelta(days=ttl_days)
        with self.tx() as c:
            c.execute(
                "INSERT INTO auth_sessions(id,user_id,created_at,expires_at,last_seen_at,"
                "current_org_id) VALUES(?,?,?,?,?,?)",
                (token_hash, user_id, _iso(now), _iso(exp), _iso(now), org_id),
            )

    def set_session_org(self, token_hash: str, org_id: str) -> bool:
        """세션의 현재 조직 전환 — 반환: 갱신 성공 여부."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE auth_sessions SET current_org_id=? WHERE id=? AND revoked_at IS NULL",
                (org_id, token_hash),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    def get_session_user(self, token_hash: str, idle_days: int = 0) -> dict[str, Any] | None:
        """유효 세션의 사용자 반환. 만료/폐기/유휴만료 세션은 None.

        idle_days>0이면 마지막 활동(last_seen_at, 미기록 시 세션 생성 시각) 기준
        유휴 시간을 검사한다. 통과한 세션은 5분 이상 지난 경우에만 last_seen_at을
        갱신해 요청당 쓰기를 제한한다."""
        r = self._conn.execute(
            "SELECT u.id, u.oidc_issuer, u.oidc_subject, u.display_name, u.email,"
            " u.role, u.created_at AS user_created_at,"
            " s.expires_at, s.created_at AS sess_created_at, s.last_seen_at,"
            " s.current_org_id"
            " FROM auth_sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.id=? AND s.revoked_at IS NULL",
            (token_hash,),
        ).fetchone()
        if not r:
            return None
        now = _now()
        exp = _dt(r["expires_at"])
        if exp is None or exp <= now:
            return None
        if idle_days > 0:
            last = _dt(r["last_seen_at"]) or _dt(r["sess_created_at"])
            if last is not None and last + timedelta(days=idle_days) <= now:
                return None
            prev = _dt(r["last_seen_at"])
            if prev is None or (now - prev).total_seconds() >= _SESSION_TOUCH_INTERVAL_SEC:
                with self.tx() as c:
                    c.execute(
                        "UPDATE auth_sessions SET last_seen_at=? WHERE id=?",
                        (_iso(now), token_hash),
                    )
        return {
            "id": r["id"],
            "oidc_issuer": r["oidc_issuer"],
            "oidc_subject": r["oidc_subject"],
            "display_name": r["display_name"],
            "email": r["email"],
            "role": r["role"] if "role" in r.keys() else "member",
            "created_at": r["user_created_at"],
            "current_org_id": r["current_org_id"],
        }

    def revoke_session(self, token_hash: str) -> None:
        """세션 폐기 — logout."""
        with self.tx() as c:
            c.execute(
                "UPDATE auth_sessions SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (_iso(_now()), token_hash),
            )

    def revoke_user_sessions(self, user_id: str) -> int:
        """사용자의 모든 유효 세션 폐기 — 탈퇴/차단 시 사용."""
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                (now_iso, user_id),
            )
        return int(getattr(cur, "rowcount", 0) or 0)

    def enforce_session_limit(self, user_id: str, max_sessions: int) -> int:
        """동시 세션 상한 — 유효 세션이 max_sessions를 넘으면 가장 오래된
        것부터 폐기한다. max_sessions<=0이면 무제한(0 반환)."""
        if max_sessions <= 0:
            return 0
        now_iso = _iso(_now())
        with self.tx() as c:
            rows = c.execute(
                "SELECT id FROM auth_sessions WHERE user_id=? AND revoked_at IS NULL"
                " AND expires_at>? ORDER BY created_at ASC",
                (user_id, now_iso),
            ).fetchall()
            excess = [r["id"] for r in rows[: max(0, len(rows) - max_sessions)]]
            for sid in excess:
                c.execute(
                    "UPDATE auth_sessions SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                    (now_iso, sid),
                )
            return len(excess)
