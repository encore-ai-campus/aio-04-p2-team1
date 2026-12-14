"""PG 방언 래퍼(_PGConn)의 executemany 패러티 + usage_hud 보고 경로 회귀.

RevStore F1: usage_hud.add_quota_samples가 sqlite3 커서의 executemany를
호출하는데 _PGConn에는 execute/close만 있어 PG 백엔드에서 AttributeError
→ 사용량 보고 500. 실제 psycopg 없이 fake 연결로 경로를 태워 고정한다.
"""

from __future__ import annotations

from typing import Any

import pytest

# store 패키지를 먼저 로드해야 usage_hud.store_mixins 순환 import가 풀린다.
import agentcenter.store  # noqa: F401
from agentcenter.services.usage_hud.store_mixins import UsageHudStoreMixin
from agentcenter.store import pg_dialect as pgd

ORG = "org-1"
CONN = "conn-1"


class _FakeTx:
    def __enter__(self) -> _FakeTx:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class _FakePGConn:
    """psycopg Connection 대역 — execute/transaction/close만 제공.

    수정 전 _PGConn이 노출하던 표면과 같은 최소 fake라, 래퍼에 executemany가
    없으면 호출부가 그대로 AttributeError로 실패한다.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.closed = False

    def execute(self, sql: str, params: Any = ()) -> _FakePGConn:
        self.calls.append((sql, params))
        return self

    def transaction(self) -> _FakeTx:
        return _FakeTx()

    def close(self) -> None:
        self.closed = True


def _pg_conn(monkeypatch: pytest.MonkeyPatch) -> tuple[pgd._PGConn, _FakePGConn]:
    fake = _FakePGConn()
    monkeypatch.setattr(pgd, "_resolve_ipv4_hostaddr", lambda dsn: None)
    monkeypatch.setattr(pgd.psycopg, "connect", lambda *a, **k: fake)
    return pgd._PGConn("postgresql://user@localhost:5432/db"), fake


class _MixinHost(UsageHudStoreMixin):
    """UsageHudStoreMixin만 얹은 최소 호스트 — tx는 _PGConn 자체를 반환."""

    def __init__(self, conn: pgd._PGConn) -> None:
        self._conn = conn

    def tx(self, *, immediate: bool = False) -> Any:
        return self._conn


def test_pg_executemany_inserts_every_row_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, fake = _pg_conn(monkeypatch)

    conn.executemany(
        "INSERT INTO t(a,b) VALUES(?,?)",
        [(1, "x"), (2, "y"), (3, "z")],
    )

    assert [c[1] for c in fake.calls] == [(1, "x"), (2, "y"), (3, "z")]
    # SQLite 방언은 행마다 동일하게 PG 방언으로 변환된다
    assert all(c[0] == "INSERT INTO t(a,b) VALUES(%s,%s)" for c in fake.calls)


def test_pg_executemany_empty_sequence_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, fake = _pg_conn(monkeypatch)

    conn.executemany("INSERT INTO t(a) VALUES(?)", [])

    assert fake.calls == []


def test_add_quota_samples_runs_all_rows_through_pg_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, fake = _pg_conn(monkeypatch)
    host = _MixinHost(conn)
    samples = [
        {
            "window_label": "5h",
            "sampled_at": "2026-01-01T01:00:00+00:00",
            "used_percent": 10.5,
        },
        {
            "window_label": "7d",
            "sampled_at": "2026-01-01T02:00:00+00:00",
            "used_percent": 42.0,
            "resets_at": "2026-01-08T00:00:00+00:00",
            "window_seconds": 604800,
        },
    ]

    assert host.add_quota_samples(ORG, CONN, "claude", samples) == 2

    inserts = [c for c in fake.calls if c[0].startswith("INSERT INTO usage_quota_samples")]
    assert len(inserts) == 2
    assert "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)" in inserts[0][0]
    # 실행 순서·파라미터 값(멱등 PK 구성 포함)이 그대로 보존된다
    assert inserts[0][1][:5] == (ORG, CONN, "claude", "5h", "2026-01-01T01:00:00+00:00")
    assert inserts[0][1][5] == 10.5
    assert inserts[1][1][:5] == (ORG, CONN, "claude", "7d", "2026-01-01T02:00:00+00:00")
    assert inserts[1][1][5:] == (42.0, "2026-01-08T00:00:00+00:00", 604800)

    deletes = [c for c in fake.calls if c[0].startswith("DELETE FROM usage_quota_samples")]
    assert len(deletes) == 1
    assert deletes[0][1][:3] == (ORG, CONN, "claude")


def test_add_quota_samples_empty_batch_touches_nothing_on_pg_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, fake = _pg_conn(monkeypatch)
    host = _MixinHost(conn)

    assert host.add_quota_samples(ORG, CONN, "claude", []) == 0
    assert fake.calls == []


def test_pg_translate_escapes_literal_percent_without_double_escaping() -> None:
    """spec 013 T009 — 리터럴 '%'는 '%%'로 이스케이프하되 이미 '%%'인 쌍은
    그대로 둔다. 이전 구현은 모든 '%'를 두 배로 해 '%%'→'%%%%'가 됐고,
    psycopg가 '%' 두 개로 복원해 이스케이프가 깨졌다."""
    from agentcenter.store.pg_dialect import _pg_translate

    # bare % → %%
    assert _pg_translate("SELECT * FROM t WHERE a='100%'") == (
        "SELECT * FROM t WHERE a='100%%'"
    )
    # 이미 %% → 유지(이중 이스케이프 금지)
    assert _pg_translate("SELECT * FROM t WHERE a='%%'") == (
        "SELECT * FROM t WHERE a='%%'"
    )
    # 혼합 + ? 플레이스홀더 변환
    assert _pg_translate("SELECT * FROM t WHERE a='%' AND b=? AND c='%%'") == (
        "SELECT * FROM t WHERE a='%%' AND b=%s AND c='%%'"
    )
    # %%% = 이스케이프 쌍 + bare % → %%%% (psycopg가 %% 두 개로 복원)
    assert _pg_translate("SELECT '%%%'") == "SELECT '%%%%'"
