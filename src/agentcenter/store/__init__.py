"""agentcenter 저장소 계층 — SQLite/PostgreSQL 공용 Store.

- schema_sqlite.py / schema_pg.py — 신규 DB용 CREATE TABLE 스키마
- pg_dialect.py — SQLite 방언 → PostgreSQL 변환 + 연결 래퍼
- migrations.py — 기존 DB 컬럼/인덱스 보강 (MigrationStoreMixin)
- db.py — Store 클래스 조합 + 커넥션/트랜잭션 생명주기
- identity.py / platform.py — foundation 도메인 mixin
"""

from .db import Store, StoreClosedError

__all__ = ["Store", "StoreClosedError"]
