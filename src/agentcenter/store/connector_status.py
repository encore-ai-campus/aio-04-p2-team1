# mypy: disable-error-code="attr-defined"
"""ConnectorStatusStoreMixin — 커넥터 수집기 상태 스냅샷 저장소.

spec 009 — POST /connectors/self/status가 보고하는 상태 스냅샷을
connectors 행의 agent_version/collector_status/collector_status_at
3개 컬럼에 최신값으로 덮어쓴다(append-only 아님 — collector_status_at이
신선도 기준). 머신 상세 API는 get_latest_connector_status_for_machine로
해당 머신의 가장 최근 보고 커넥터 상태를 읽는다.
"""

from __future__ import annotations

import json
from typing import Any

from .util import _iso, _now


class ConnectorStatusStoreMixin:
    def update_runtime_observations(
        self, connector_id: str, observations: dict[str, str], received_at: str
    ) -> None:
        """실행 관측은 PC 연결·수집기 자기보고와 별도로 보존한다."""
        with self.tx() as c:
            c.execute(
                "UPDATE connectors SET runtime_observations=?, runtime_observed_at=?"
                " WHERE id=? AND revoked_at IS NULL",
                (json.dumps(observations), received_at, connector_id),
            )

    # ---- connectors 수집기 상태 ----

    def update_connector_status(
        self,
        connector_id: str,
        agent_version: str | None,
        status_json: dict[str, Any],
        status_at: str,
        reported_fingerprint: str = "",
    ) -> dict[str, Any] | None:
        """커넥터의 최신 수집기 상태 스냅샷을 덮어쓴다.

        status_json은 dict로 받아 JSON 문자열로 직렬화한다 — 라우터가
        스키마 검증·화이트리스트·클램프를 끝낸 문서만 전달한다.
        status_at은 서버 수신 시각(클라이언트 주장 시각 미신뢰 — heartbeat와
        동일 원칙). reported_fingerprint는 credential로 인증된 내부 dedup
        단서이며 공개 상태 JSON에는 싣지 않는다. 비어 있는 보고가 이전
        fingerprint를 지우지 않게 비어 있을 때만 기존 값을 유지한다.
        revoked 커넥터는 갱신하지 않는다. 반환은 갱신된 connectors 행,
        대상이 없거나 철회됐으면 None."""
        payload = json.dumps(status_json, ensure_ascii=False)
        now = _iso(_now())
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE connectors SET agent_version=?, collector_status=?,"
                " collector_status_at=?,"
                " reported_fingerprint=COALESCE(NULLIF(?,''), reported_fingerprint),"
                " updated_at=?"
                " WHERE id=? AND revoked_at IS NULL",
                (agent_version, payload, status_at, reported_fingerprint, now, connector_id),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        r = self._conn.execute("SELECT * FROM connectors WHERE id=?", (connector_id,)).fetchone()
        return dict(r) if r else None

    def get_latest_connector_status_for_machine(
        self, organization_id: str, machine_id: str
    ) -> dict[str, Any] | None:
        """머신의 가장 최근 상태 보고 커넥터 행의 상태 필드를 반환한다.

        같은 머신에 커넥터가 재등록돼 복수 행이 있을 수 있으므로
        collector_status_at이 가장 최신인 유효(revoked_at IS NULL) 행을
        고른다. 아직 보고한 적 없는 행(NULL)은 PG/SQLite NULL 정렬 차이를
        피해 명시적으로 뒤로 보낸다. 반환은 id·machine_id·agent_version·
        collector_status·collector_status_at 필드 dict — 보고 이력이
        없으면 None."""
        r = self._conn.execute(
            "SELECT id, machine_id, agent_version, collector_status,"
            " collector_status_at FROM connectors"
            " WHERE organization_id=? AND machine_id=? AND revoked_at IS NULL"
            " ORDER BY (collector_status_at IS NULL) ASC,"
            " collector_status_at DESC, created_at DESC, id DESC"
            " LIMIT 1",
            (organization_id, machine_id),
        ).fetchone()
        return dict(r) if r else None
