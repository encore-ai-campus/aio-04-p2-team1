# mypy: disable-error-code="attr-defined"
"""CollectorConfigStoreMixin — 조직 단위 로컬 수집기 설정 문서 저장소.

collector_configs 테이블은 spec 009의 org 단위 config 문서를 담는다 —
GET /connectors/self/config로 수집기가 주기 조회하고, 운영자 PUT이
version을 단조 증가시키며 갱신한다. 문서 스키마 검증·기본값 채우기는
services/collector_config.py 책임이고, 이 믹스인은 행 저장만 담당한다.
"""

from __future__ import annotations

from typing import Any

from .util import _iso, _now


class CollectorConfigStoreMixin:
    # ---- collector_configs ----

    def get_collector_config(self, organization_id: str) -> dict[str, Any] | None:
        """조직의 수집기 config 행 — 없으면 None(호출부가 기본 config 생성)."""
        r = self._conn.execute(
            "SELECT * FROM collector_configs WHERE organization_id=?",
            (organization_id,),
        ).fetchone()
        return dict(r) if r else None

    def upsert_collector_config(
        self,
        organization_id: str,
        config_json: str,
        *,
        version: int,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        """config 문서 upsert — (organization_id) PK 충돌 시 덮어쓴다.

        version은 INSERT(첫 행 생성) 시에만 사용된다 — 기존 행이 있으면
        ON CONFLICT 경로가 DB 행 잠금 아래에서 version=기존+1로 원자
        증가시키므로 동시 PUT이 같은 version을 계산할 수 없다. 반환 row의
        version이 실제 저장값이다. config_json은 이미 직렬화된 JSON
        문자열을 받는다(서비스 계층이 스키마 검증·정규화 후 전달)."""
        now = _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO collector_configs("
                "organization_id,config_json,version,updated_by,updated_at)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(organization_id) DO UPDATE SET"
                " config_json=excluded.config_json,"
                # 충돌(기존 행) 경로는 DB가 직렬화한 행 잠금 아래에서
                # version=기존+1로 원자 증가시킨다 — 동시 PUT이 같은
                # version을 계산해 한쪽 변경을 덮어쓰는 것을 막는다.
                # INSERT 경로는 호출부가 발급한 version을 그대로 쓴다.
                " version=collector_configs.version+1,"
                " updated_by=excluded.updated_by,"
                " updated_at=excluded.updated_at",
                (organization_id, config_json, version, updated_by, now),
            )
        row = self._conn.execute(
            "SELECT * FROM collector_configs WHERE organization_id=?",
            (organization_id,),
        ).fetchone()
        assert row is not None
        return dict(row)
