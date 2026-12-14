"""PostgreSQL 방언 어댑터 — agentcenter.store.db에서 분리.

SQLite 방언 SQL을 psycopg 연결로 실행하기 위한 변환 계층.
Serverless 환경의 끊긴 연결 자동 재접속도 여기서 처리한다.
(jobMate pg_dialect.py 이식 — 로직 동일, 로거명만 변경)
"""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Iterable
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

logger = logging.getLogger("agentcenter.store.pg")


_PG_DSN_PREFIXES = ("postgres://", "postgresql://")


def _is_pg_dsn(path: str) -> bool:
    # 스킴은 대소문자 무시(RFC 3986) — 'Postgres://' DSN도 PG로 인식한다.
    return path.lower().startswith(_PG_DSN_PREFIXES)


def _pg_translate(sql: str) -> str:
    """SQLite 방언 → PostgreSQL 방언 변환 (? 플레이스홀더, INSERT OR IGNORE).

    psycopg3는 쿼리 텍스트의 bare '%'를 거부한다('%s'/'%b'/'%t' 플레이스홀더와
    '%%' 이스케이프만 허용). LIKE 패턴 등 리터럴 '%'가 SQL에 있으면
    ProgrammingError가 나므로, '?'→'%s' 변환 전에 기존 '%'를 전부 '%%'로
    이스케이프한다 — psycopg가 '%%'를 '%' 하나로 되돌리므로 PG가 보는
    리터럴은 SQLite 의도와 동일하다.

    이미 '%%'로 이스케이프된 쌍은 보존한다 — 모든 '%'를 기계적으로 두 배로
    하면 '%%'→'%%%%'가 돼 psycopg가 '%' 두 개로 복원해 이스케이프가 깨진다.
    센티널은 SQL 텍스트에 나타날 수 없는 NUL을 쓴다."""
    sql = sql.replace("%%", "\x00").replace("%", "%%").replace("\x00", "%%")
    sql = sql.replace("?", "%s")
    if "INSERT OR IGNORE INTO" in sql:
        sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1)
        if " RETURNING" in sql:
            sql = sql.replace(" RETURNING", " ON CONFLICT DO NOTHING RETURNING", 1)
        elif "ON CONFLICT" not in sql:
            # 이미 ON CONFLICT가 있으면 DO NOTHING을 또 붙이지 않는다 —
            # 'ON CONFLICT ... ON CONFLICT'는 PG 문법 오류다.
            sql += " ON CONFLICT DO NOTHING"
    return sql


def _resolve_ipv4_hostaddr(dsn: str) -> str | None:
    """DSN의 host를 IPv4 주소로 해석해 hostaddr 값을 만든다.

    듀얼스택 엔드포인트는 AAAA가 먼저 반환돼 libpq가 IPv6를 먼저 시도할 수
    있다 — IPv6 egress가 없는 환경(serverless 등)에서 연결이 실패하므로
    hostaddr를 명시하면 libpq가 IPv4로만 접속한다. 해석 실패·IPv4
    부재·비호스트 DSN(유닉스 소켓)이면 None — 기존 동작 유지."""
    try:
        info = conninfo_to_dict(dsn)
    except Exception:
        return None
    # DSN이 hostaddr를 직접 지정한 경우 사용자 의도를 존중한다
    if info.get("hostaddr"):
        return None
    host = info.get("host")
    if not isinstance(host, str) or not host:
        return None
    addrs: list[str] = []
    for h in host.split(","):
        h = h.strip()
        if not h:
            continue
        try:
            infos = socket.getaddrinfo(h, None, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            return None
        if not infos:
            return None
        addrs.append(str(infos[0][4][0]))
    return ",".join(addrs) if addrs else None


class _PGConn:
    """psycopg 연결 래퍼 — Store의 sqlite3.Connection 사용 패턴을 모사.

    서버리스에서는 함수 freeze 동안 DB 측이 유휴 연결을 끊으므로,
    죽은 연결을 만나면 1회 재접속 후 재시도한다."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._reconnect_lock = threading.Lock()
        # psycopg Connection 하나를 모든 스레드가 공유한다 — 일반 읽기
        # execute()도 tx()와 같은 락으로 직렬화해야, tx 도중 다른 스레드의
        # 문장이 열린 트랜잭션에 끼어들어 미커밋 읽기/abort 전파가 일어나지
        # 않는다. RLock — tx 보유 중 같은 스레드의 execute 재진입 허용.
        self._lock = threading.RLock()
        # 중첩 tx()는 psycopg가 savepoint로 처리한다 — 단일 슬롯이면 안쪽
        # __exit__가 바깥 트랜잭션까지 닫은 것으로 오인하므로 스택으로 둔다.
        self._txs: list[Any] = []
        self._connect()

    def _connect(self) -> None:
        hostaddr = _resolve_ipv4_hostaddr(self._dsn)
        kwargs: dict[str, Any] = {
            "autocommit": True,
            "row_factory": dict_row,
            # Neon 컴퓨트가 행업 상태면 TCP는 열리지만 핸드셰이크가
            # 영원히 안 끝난다 — serverless 함수가 무한 대기하지 않도록
            # 연결 타임아웃을 둔다.
            "connect_timeout": 15,
        }
        if hostaddr:
            kwargs["hostaddr"] = hostaddr
        try:
            self._c = psycopg.connect(self._dsn, **kwargs)
        except psycopg.OperationalError:
            if not hostaddr:
                raise
            # IPv6 전용 네트워크 폴백 — hostaddr 없이 원래 주소 순서로 재시도
            self._c = psycopg.connect(
                self._dsn, autocommit=True, row_factory=dict_row, connect_timeout=15
            )

    def _reconnect(self) -> None:
        # 호출자는 반드시 self._lock을 잡고 있어야 한다 — 열린 tx가 있으면
        # 커넥션 교체가 바깥 트랜잭션을 파괴하므로 __enter__에서 걸러진다.
        with self._reconnect_lock:
            try:
                self._c.close()
            except Exception as e:
                logger.debug("pg conn close before reconnect failed: %s", e)
            self._connect()

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        # 락을 execute 단위로만 잡으면 tx() 블록 도중 다른 스레드의 읽기가
        # 끼어들 수 있으므로, __enter__가 잡은 락을 __exit__까지 보유하는
        # 구조와 결합해 커넥션 접근 전체를 직렬화한다.
        with self._lock:
            try:
                return self._c.execute(_pg_translate(sql), params)
            except psycopg.OperationalError:
                # 트랜잭션 안에서는 재시도하지 않는다 — 새 autocommit 연결로
                # 같은 문장을 다시 실행하면 부분 커밋/중복 쓰기가 생긴다.
                # 예외를 올려 tx 블록 전체가 실패하게 하고 호출자가 블록
                # 단위로 재시도한다.
                if self._txs:
                    raise
                self._reconnect()
                return self._c.execute(_pg_translate(sql), params)

    def executemany(
        self, sql: str, seq_of_params: Iterable[tuple[Any, ...] | list[Any]]
    ) -> Any:
        """sqlite3.Cursor.executemany 패러티 — 행마다 execute를 반복한다.

        psycopg 커서의 executemany를 쓰지 않는 이유: 이 래퍼는 SQL 방언
        변환과 연결 재시도(execute)를 한 곳에서 처리하므로 문장 단위 실행을
        그대로 재사용해야 동작이 갈라지지 않는다. sqlite3와 동일하게 행
        순서/값을 보존하며, 빈 시퀀스는 아무것도 실행하지 않는다(0행 삽입).
        """
        result: Any = None
        for params in seq_of_params:
            result = self.execute(sql, params)
        return result

    def __enter__(self) -> _PGConn:
        self._lock.acquire()
        try:
            tx = self._c.transaction()
            try:
                tx.__enter__()
            except psycopg.OperationalError:
                # 중첩 tx(바깥 트랜잭션 진행 중)에서는 재접속 금지 — self._c를
                # 새 커넥션으로 바꾸면 self._txs에 남은 바깥 tx가 죽은 커넥션을
                # 가리켜 바깥 트랜잭션의 원자성이 깨진다.
                if self._txs:
                    raise
                self._reconnect()
                tx = self._c.transaction()
                tx.__enter__()
            # __enter__가 성공한 트랜잭션만 스택에 올린다 — 실패 시 잔여 상태가
            # 남아 이후 execute()의 재접속 재시도가 영구 차단되는 것을 막는다.
            self._txs.append(tx)
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        try:
            tx = self._txs.pop()
            return tx.__exit__(exc_type, exc, tb)
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            self._c.close()
