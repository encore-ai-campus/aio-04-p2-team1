# mypy: disable-error-code="attr-defined"
"""UsageMixin — usage_records 저장소 (spec 005, 07_DB §7).

observability 패키지 분할의 일부 — 사용량 적재·run/기간 조회 차원 조인."""
from __future__ import annotations

from typing import Any

from ..util import _iso, _now
from ._common import _new_id


class UsageMixin:
    # ---- usage_records ----

    def insert_usage_record(
        self,
        *,
        organization_id: str,
        run_id: str,
        event_id: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_tokens: int | None = None,
        estimated_cost: str | None = None,
        currency: str = "",
        pricing_version: str = "",
        evidence: str = "unknown",
        response_model: str | None = None,
    ) -> dict[str, Any] | None:
        """사용량 기록 — UNIQUE(run_id,event_id)로 재투영 중복을 차단.

        미수집 토큰은 None 그대로 저장한다(0으로 변환 금지 — null≠0)."""
        uid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO usage_records(id,organization_id,run_id,"
                "event_id,input_tokens,output_tokens,cached_tokens,"
                "estimated_cost,currency,pricing_version,evidence,created_at,response_model)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    organization_id,
                    run_id,
                    event_id,
                    input_tokens,
                    output_tokens,
                    cached_tokens,
                    estimated_cost,
                    currency,
                    pricing_version,
                    evidence,
                    now,
                    response_model,
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        row = self._conn.execute(
            "SELECT * FROM usage_records WHERE id=?", (uid,)
        ).fetchone()
        return dict(row) if row else None

    def list_usage_for_run(
        self, organization_id: str, run_id: str
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT u.* FROM usage_records u LEFT JOIN events e"
            " ON e.id=u.event_id AND e.organization_id=u.organization_id"
            " WHERE u.organization_id=? AND u.run_id=?"
            " ORDER BY u.created_at ASC, e.receive_cursor ASC, u.id ASC",
            (organization_id, run_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_usage_since(
        self, organization_id: str, since_iso: str
    ) -> list[dict[str, Any]]:
        """since_iso(UTC ISO) 이후 사용량 레코드 + AI/모델 차원.

        usage_records.run_id는 내부 runs.id — LEFT JOIN으로
        agents.client_name/provider_family와 runs의 모델을 붙인다.
        run이 해석되지 않은 레코드도 행이 유지되고 차원은 ''가 된다.
        usage_records는 org 범위가 넓어 행 수가 커질 수 있으므로
        호출부가 기간을 제한한다(기본 90일)."""
        rows = self._conn.execute(
            "SELECT u.run_id,u.event_id,u.input_tokens,u.output_tokens,"
            "u.cached_tokens,u.estimated_cost,u.currency,u.evidence,"
            "u.created_at,"
            "COALESCE(NULLIF(a.client_name,''),NULLIF(a.provider_family,''),'')"
            " AS provider_key,"
            "COALESCE(NULLIF(a.display_name,''),NULLIF(a.client_name,''),"
            "NULLIF(a.provider_family,''),'') AS provider_label,"
            "COALESCE(a.provider_family,'') AS provider_family,"
            "COALESCE(u.response_model,NULLIF(r.response_model,''),NULLIF(r.requested_model,''),"
            "NULLIF(a.model_label,''),'') AS model_key"
            " FROM usage_records u"
            " LEFT JOIN runs r ON r.id=u.run_id"
            "  AND r.organization_id=u.organization_id"
            " LEFT JOIN agent_sessions s ON s.id=r.session_id"
            "  AND s.organization_id=u.organization_id"
            " LEFT JOIN agents a ON a.id=s.agent_id"
            "  AND a.organization_id=u.organization_id"
            " WHERE u.organization_id=? AND u.created_at>=?"
            " ORDER BY u.created_at ASC",
            (organization_id, since_iso),
        ).fetchall()
        return [dict(r) for r in rows]
