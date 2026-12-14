#!/usr/bin/env python3
"""관제 이벤트 보존 기간 purge — ops 수동/cron 실행 (spec 005, 07_DB §10).

`observability_event_retention_days`(기본 30일)보다 오래된 events.received_at
행을 삭제한다. API 서버에 상주 워커가 없으므로 ops 스크립트로 제공한다 —
cron/systemd timer로 주기 실행을 권장한다(예: 매일 1회).

receive_cursor는 삭제 후에도 재사용되지 않는 서버 전역 단조 카운터이므로
SSE Last-Event-ID 의미는 유지된다 — 삭제 구간의 커서는
min_receive_cursor 전진으로 410 cursor_expired가 되어 클라이언트가
GET /events 스냅샷으로 재동기화하는 정상 retention 경로를 탄다.
usage_records·runs·agent_sessions는 삭제하지 않는다 — Run 이력과
사용량 집계는 이벤트 원문보다 오래 보존한다.

사용:
    uv run python scripts/purge_observability_events.py                 # 기본 data/agentcenter.db
    uv run python scripts/purge_observability_events.py --db postgres://user:pass@host/db
    uv run python scripts/purge_observability_events.py --retention-days 7 --dry-run
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

from agentcenter.config import Settings
from agentcenter.store.db import Store


def main() -> None:
    parser = argparse.ArgumentParser(
        description="관제 events 보존 기간 purge (spec 005 ops)"
    )
    parser.add_argument(
        "--db",
        default="data/agentcenter.db",
        help="SQLite 경로 또는 postgres(ql):// DSN (기본: data/agentcenter.db)",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="보존 일수 — 생략 시 Settings.observability_event_retention_days",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="삭제하지 않고 대상 행 수만 보고",
    )
    args = parser.parse_args()

    # retention 기본값은 Settings(env AGENTCENTER_OBSERVABILITY_EVENT_*)에서
    # 읽되, DB 접속은 --db 인자가 직접 결정한다(dev_fixtures.py와 동일).
    settings = Settings()
    retention_days = (
        args.retention_days
        if args.retention_days is not None
        else int(settings.observability_event_retention_days)
    )
    if retention_days < 1:
        parser.error("--retention-days must be >= 1")

    cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()

    store = Store(args.db)
    try:
        if args.dry_run:
            row = store._conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE received_at<?", (cutoff,)
            ).fetchone()
            count = int(row["c"] if isinstance(row, dict) else row[0])
            print(f"dry-run: {count} events rows older than {cutoff} (retention={retention_days}d)")
            return
        deleted = store.purge_events_older_than(cutoff)
        print(
            f"purged {deleted} events rows older than {cutoff} "
            f"(retention={retention_days}d)"
        )
    finally:
        store.close()


if __name__ == "__main__":
    main()
