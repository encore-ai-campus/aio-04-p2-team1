# mypy: disable-error-code="attr-defined"
"""Observability 공통 — 상수·id 생성·전역 카운터·connector 조회.

observability 패키지 분할의 일부. 여러 mixin이 공유하는 모듈 상수와
`_UNSET` 센티널, 그리고 어느 한 도메인에 속하지 않는 foundation 테이블
조회(domain_counters/connectors)를 담는다.
"""

from __future__ import annotations

import uuid
from typing import Any

from ..util import _iso, _now

# runs.status 9종 enum — services/run_projection.py의 RUN_STATUSES와 동일 값.
# 여기에도 두는 이유: store 계층의 terminal 가드 SQL이 독립적으로 enum을
# 알아야 하기 때문(서비스 계층 상수 변경이 DB 가드를 무력화하지 않도록
# 의도적 중복 — 변경 시 양쪽을 함께 갱신할 것).
TERMINAL_RUN_STATUSES = ("completed", "failed", "cancelled")
RUN_STATUS_CHECK = (
    "unknown",
    "idle",
    "queued",
    "running",
    "waiting_input",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
)

# PATCH/UPDATE에서 "변경하지 않음"과 "NULL로 설정"을 구분하기 위한 센티널.
_UNSET: Any = object()


def _new_id() -> str:
    return uuid.uuid4().hex



class CommonStoreMixin:
    # ---- domain_counters (전역 단조 카운터 — receive_cursor용) ----

    _EVENTS_CURSOR_COUNTER = "events.receive_cursor"

    def _bump_domain_counter(self, conn: Any, name: str) -> int:
        """이미 열린 트랜잭션에서 카운터를 1 증가 — 호출자 트랜잭션에 묶인다.

        INSERT OR IGNORE로 행을 보장한 뒤 value=value+1 ... RETURNING으로
        새 값을 읽는다. SQLite/PostgreSQL 모두 RETURNING을 지원하며,
        동시 호출은 행 잠금에서 직렬화돼 중복 값을 반환하지 않는다."""
        now_iso = _iso(_now())
        conn.execute(
            "INSERT OR IGNORE INTO domain_counters(name,value,updated_at)"
            " VALUES(?,?,?)",
            (name, 0, now_iso),
        )
        row = conn.execute(
            "UPDATE domain_counters SET value=value+1, updated_at=?"
            " WHERE name=? RETURNING value",
            (now_iso, name),
        ).fetchone()
        assert row is not None
        return int(row["value"] if isinstance(row, dict) else row[0])

    def next_domain_counter(self, name: str) -> int:
        """단조 증가 카운터의 다음 값 — 자체 트랜잭션으로 즉시 커밋.

        커밋 시점이 호출자 작업과 무관한 카운터 전용 경로다. DB 행과
        커서를 함께 커밋해야 하는 경우(events.receive_cursor)는
        `_bump_domain_counter`를 호출자 트랜잭션 안에서 쓴다."""
        with self.tx(immediate=True) as c:
            return self._bump_domain_counter(c, name)

    # ---- connectors (foundation 테이블 — 관제 조회용 읽기) ----

    def list_connectors_for_machine(
        self, organization_id: str, machine_id: str
    ) -> list[dict[str, Any]]:
        """머신의 connector 행들 — 재등록 이력이 있을 수 있어 복수 반환.

        호출부는 revoked_at 없는 최신 행을 우선 선택한다."""
        rows = self._conn.execute(
            "SELECT * FROM connectors WHERE organization_id=? AND machine_id=?"
            " ORDER BY created_at DESC, id DESC",
            (organization_id, machine_id),
        ).fetchall()
        return [dict(r) for r in rows]


# 자동 리뷰 스레드 판별 SQL — 별칭 s(agent_sessions)·a(agents) 기준(2026-12-13 1213-LG23).
# codex-desktop 세션 중 제목이 비고, run이 하나 이상이며, 모든 run의 모델이 codex-auto-review인
# 세션이다. 표시 전용이라 집계 쿼리에는 쓰지 않는다. SQLite·PostgreSQL 모두 되는 문법만 쓴다.
_REVIEW_THREAD_SQL = (
    "(a.client_name='codex-desktop' AND COALESCE(s.title,'')=''"
    " AND EXISTS (SELECT 1 FROM runs rv WHERE rv.organization_id=s.organization_id"
    " AND rv.session_id=s.id)"
    " AND NOT EXISTS (SELECT 1 FROM runs rv WHERE rv.organization_id=s.organization_id"
    " AND rv.session_id=s.id"
    " AND COALESCE(rv.response_model, rv.requested_model, '')<>'codex-auto-review'))"
)
