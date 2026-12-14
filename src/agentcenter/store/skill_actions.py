# mypy: disable-error-code="attr-defined"
"""SkillActionsStoreMixin — SkillRadar 스킬 액션 큐 저장소.

skill_actions 테이블은 **머신 스코프** 경량 명령 큐다 — 같은 머신의
커넥터는 누구든 폴링할 수 있고 claim CAS가 실행 배정을 원자 확정한다.
operations commands(UNIQUE(connector_id,operation_target_id)·fencing·
write_grant)와 달리 대상당 복수 행을 순서대로 처리할 수 있다.

상태 머신: queued →(claim CAS)→ running →(finish CAS)→ succeeded|failed.
취소(cancelled)는 큐에서 아직 claim되지 않은 행에만 허용한다.
claim마다 발급되는 claim_token이 fencing 토큰 — finish는 저장된
토큰과 일치할 때만 running→종료 전이를 허용한다(stale 실행자의
늦은 보고 차단). (org,machine,repo,action) 활성 중복은 부분 UNIQUE
인덱스(idx_skill_actions_active_dedupe)가 원자 차단한다.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .util import _iso, _now

_ACTIVE_STATUSES = ("queued", "running")


class SkillActionsStoreMixin:
    # ---- skill_actions ----

    def create_skill_action(
        self,
        organization_id: str,
        *,
        connector_id: str,
        machine_id: str,
        repo_full_name: str,
        action: str,
        params: dict[str, Any] | None = None,
        created_by: str = "",
    ) -> dict[str, Any] | None:
        """액션 큐잉 — status='queued'. params는 커넥터에 그대로 전달되는
        JSON 페이로드(commit_sha 등). (machine,repo,action) 활성 중복은
        부분 UNIQUE 인덱스가 원자 차단 — 경합으로 IntegrityError가 나면
        None을 반환해 호출부가 409로 매핑한다(사전체크는 라우터 책임)."""
        aid = uuid.uuid4().hex
        now = _iso(_now())
        params_json = json.dumps(params or {}, ensure_ascii=False)
        try:
            with self.tx() as c:
                c.execute(
                    "INSERT INTO skill_actions("
                    "id,organization_id,connector_id,machine_id,repo_full_name,"
                    "action,params_json,status,result_json,error,created_by,"
                    "created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,'queued','{}','',?,?,?)",
                    (
                        aid,
                        organization_id,
                        connector_id,
                        machine_id,
                        repo_full_name,
                        action,
                        params_json,
                        created_by,
                        now,
                        now,
                    ),
                )
        except self._integrity_errors:
            return None
        row = self._conn.execute("SELECT * FROM skill_actions WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_skill_action(self, action_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM skill_actions WHERE id=?", (action_id,)).fetchone()
        return dict(r) if r else None

    def list_skill_actions(
        self,
        organization_id: str,
        *,
        repo_full_name: str = "",
        machine_id: str = "",
        status: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """조직 액션 목록 — created_at DESC(최신 우선)."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=500)
        sql = "SELECT * FROM skill_actions WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if repo_full_name:
            sql += " AND repo_full_name=?"
            params.append(repo_full_name)
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n)
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def list_pending_skill_actions(
        self, organization_id: str, machine_id: str
    ) -> list[dict[str, Any]]:
        """머신 폴링 대상 — queued만, 발행 순(ASC).

        큐는 **머신 스코프**다 — 액션은 머신에 대한 작업(스킬 스캔·설치)이므로
        같은 머신의 어떤 커넥터가 폴링해도 같은 큐를 본다. 커넥터 재등록으로
        credential이 바뀌어도 큐는 그대로 따라오며, 복수 폴링자의 중복 실행은
        claim CAS가 원자적으로 막는다(패자는 409 — 정상 경합)."""
        rows = self._conn.execute(
            "SELECT * FROM skill_actions WHERE organization_id=? AND machine_id=?"
            " AND status='queued' ORDER BY created_at ASC, id ASC",
            (organization_id, machine_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def requeue_stale_skill_actions(
        self, organization_id: str, machine_id: str, *, older_than_seconds: float
    ) -> int:
        """running 상태로 claimed_at이 임계보다 오래된 행을 queued로
        되돌린다 — 실행 머신 크래시/네트워크 단절로 result 보고를 못 한
        액션이 영구 running에 갇혀 중복 큐잉을 막는 것을 방지한다.
        claim_token은 지우지 않는다 — 이전 실행자의 토큰이 남아 있어
        늦은 result 보고가 fencing에 걸리고, 다음 claim이 덮어쓴다.
        반환값은 되돌린 행 수."""
        from datetime import timedelta

        cutoff = _iso(_now() - timedelta(seconds=older_than_seconds))
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_actions SET status='queued', claimed_at=NULL,"
                " updated_at=? WHERE organization_id=? AND machine_id=?"
                " AND status='running'"
                " AND claimed_at IS NOT NULL AND claimed_at < ?",
                (_iso(_now()), organization_id, machine_id, cutoff),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    def find_active_skill_action(
        self, machine_id: str, repo_full_name: str, action: str
    ) -> dict[str, Any] | None:
        """같은 (machine,repo,action)의 queued/running 행 — 중복 큐잉 사전체크.
        부분 UNIQUE 인덱스(idx_skill_actions_active_dedupe)와 동일 키 —
        machine 기준이라 커넥터 재등록(connector_id 변경)에도 중복을 잡는다."""
        marks = ",".join("?" for _ in _ACTIVE_STATUSES)
        r = self._conn.execute(
            f"SELECT * FROM skill_actions WHERE machine_id=? AND repo_full_name=?"  # noqa: S608 — IN 절은 '?' 플레이스홀더 나열만 보간
            f" AND action=? AND status IN ({marks})"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (machine_id, repo_full_name, action, *_ACTIVE_STATUSES),
        ).fetchone()
        return dict(r) if r else None

    def claim_skill_action(
        self, action_id: str, *, organization_id: str, machine_id: str, connector_id: str
    ) -> dict[str, Any] | None:
        """queued → running 원자 CAS. 같은 (org,machine) 큐의 행만 —
        이미 running/종료된 행은 None(경합 패자 포함, 호출부가 409로 매핑).
        성공하면 connector_id를 claim한 커넥터로 옮긴다 — 이 필드는
        큐 바인딩이 아니라 **실행 배정** 기록이며, finish는 이 배정과
        claim_token fencing을 함께 요구한다."""
        now = _iso(_now())
        token = uuid.uuid4().hex
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_actions SET status='running', claimed_at=?,"
                " claim_token=?, connector_id=?, updated_at=? WHERE id=?"
                " AND organization_id=? AND machine_id=? AND status='queued'",
                (now, token, connector_id, now, action_id, organization_id, machine_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_skill_action(action_id)

    def finish_skill_action(
        self,
        action_id: str,
        *,
        organization_id: str,
        connector_id: str,
        claim_token: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any] | None:
        """running → succeeded|failed 원자 CAS. result는 JSON으로 직렬화해
        result_json에 저장한다. claim_token이 저장된 fencing 토큰과
        일치할 때만 전이한다 — stale 실행자의 늦은 보고는 None.
        이미 종료된 행의 재보고도 None(호출부가 현재 상태를 반환)."""
        if status not in ("succeeded", "failed"):
            raise ValueError(f"invalid finish status: {status}")
        now = _iso(_now())
        result_json = json.dumps(result or {}, ensure_ascii=False)
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_actions SET status=?, result_json=?, error=?,"
                " finished_at=?, updated_at=? WHERE id=? AND organization_id=?"
                " AND connector_id=? AND status='running' AND claim_token=?",
                (
                    status,
                    result_json,
                    error[:2000],
                    now,
                    now,
                    action_id,
                    organization_id,
                    connector_id,
                    claim_token,
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_skill_action(action_id)

    def cancel_skill_action(self, action_id: str, *, organization_id: str) -> dict[str, Any] | None:
        """queued 행만 취소 — running 이후는 실행 중이라 거부(None)."""
        now = _iso(_now())
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_actions SET status='cancelled', finished_at=?,"
                " updated_at=? WHERE id=? AND organization_id=? AND status='queued'",
                (now, now, action_id, organization_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_skill_action(action_id)

    def list_org_machine_connectors(
        self, organization_id: str
    ) -> list[dict[str, Any]]:
        """Machines of the organization with their connectors, newest first (radar-access-v2).

        v1의 list_owned_machine_connectors와 같은 형태지만 owner 필터가 없다 —
        조직 단위 게이트는 소유자 무관하게 조직의 모든 머신을 본다."""
        rows = self._conn.execute(
            "SELECT m.id AS machine_id, m.name AS name, c.id AS connector_id,"
            " c.revoked_at AS revoked_at, c.last_seen_at AS last_seen_at"
            " FROM machines m LEFT JOIN connectors c"
            " ON c.machine_id=m.id AND c.organization_id=m.organization_id"
            " WHERE m.organization_id=? AND m.retired_at IS NULL"
            " ORDER BY c.created_at DESC, c.id DESC",
            (organization_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- connectors (스킬 액션 대상 조회용 조직 전체 목록) ----

    def list_active_connectors(self, organization_id: str) -> list[dict[str, Any]]:
        """조직의 유효(revoked_at IS NULL) 커넥터 — machine_id DESC 최신순.

        같은 머신에 재등록 이력이 있으면 최신 행만 남긴다(호출부는
        machine_id 기준으로 묶는다)."""
        rows = self._conn.execute(
            "SELECT * FROM connectors WHERE organization_id=? AND revoked_at IS NULL"
            " ORDER BY created_at DESC, id DESC",
            (organization_id,),
        ).fetchall()
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            mid = str(d.get("machine_id") or "")
            if mid and mid in seen:
                continue
            seen.add(mid)
            out.append(d)
        return out
