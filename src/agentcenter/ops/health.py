"""health 보조 로직 — /health/live·/health/ready 계약 검증 지원 (T008).

16 §7: live는 프로세스 생존만, ready는 DB/schema·필수 저장소 준비를
"최소 정보"로 반환한다. 실제 엔드포인트는 api/routers/core.py에 있고
이 모듈은 ready 판정의 검사 함수만 제공한다 — 내부 host·비밀·
stack·예외 메시지를 응답에 넣지 않는다.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger("agentcenter.ops.health")


def db_ready(store: Any) -> bool:
    """DB 연결 + 핵심 스키마 존재 확인 — SELECT 1과 organizations 조회.

    organizations 테이블이 없으면 migration 미적용으로 간주한다
    (빈 DB에 연결만 성공한 상태를 ready로 보고하지 않는다).
    machine_retirement가 실패한 채 서빙하면 live-only UNIQUE 재구축이
    없어 tombstone 재등록이 깨질 수 있으므로 실제 컬럼·인덱스를 확인한다."""
    try:
        store._conn.execute("SELECT 1").fetchone()
        store._conn.execute("SELECT 1 FROM organizations LIMIT 1").fetchone()
        # bookkeeping 행이 아니라 실제 스키마를 본다 — schema_migrations의
        # version 충돌로 기록만 누락된 DB를 영구 not_ready로 만들지 않고,
        # 반대로 기록만 있고 인덱스가 깨진 상태는 준비 실패로 본다.
        store._conn.execute(
            "SELECT retired_at, retirement_reason, replaced_by_machine_id FROM machines LIMIT 0"
        ).fetchone()
        if getattr(store, "_pg", False):
            row = store._conn.execute(
                "SELECT indexdef AS sql FROM pg_indexes"
                " WHERE indexname='idx_machines_fingerprint_uid'"
            ).fetchone()
        else:
            row = store._conn.execute(
                "SELECT sql FROM sqlite_master"
                " WHERE type='index' AND name='idx_machines_fingerprint_uid'"
            ).fetchone()
        sql = str(row["sql"] or "") if row is not None else ""
        return "retired_at IS NULL" in sql and "fingerprint" in sql
    except Exception as e:
        logger.warning("health db_ready failed: %s", type(e).__name__)
        return False


def artifact_root_ready(settings: Any) -> bool:
    """artifact 저장 루트 준비 — 디렉터리 존재 + 쓰기 가능 여부.

    실제 blob 쓰기 시험은 하지 않는다(비용·부수효과) — 디렉터리
    생성·권한 확인만 한다. 실패해도 예외를 밖으로 던지지 않고
    False를 반환해 ready 판정에 쓰인다."""
    root = getattr(settings, "artifact_root", None)
    if root is None:
        return False
    try:
        p = Path(root)
        p.mkdir(parents=True, exist_ok=True)
        # 쓰기 가능성은 임시 파일 생성/삭제로만 확인한다.
        fd, tmp = tempfile.mkstemp(prefix=".health-", dir=str(p))
        try:
            os.close(fd)
        finally:
            os.unlink(tmp)
        return True
    except OSError as e:
        logger.warning("health artifact_root not ready: %s", type(e).__name__)
        return False


def ready(store: Any, settings: Any) -> bool:
    """종합 readiness — DB/schema와 artifact 저장소가 모두 준비됐을 때만 True."""
    return db_ready(store) and artifact_root_ready(settings)
