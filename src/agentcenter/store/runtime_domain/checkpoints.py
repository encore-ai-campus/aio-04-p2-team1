# mypy: disable-error-code="attr-defined"
"""RuntimeCheckpointsStoreMixin — LangGraph checkpoints (migration 11).

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
runtime_checkpoints / runtime_checkpoint_writes 섹션."""

from __future__ import annotations

from typing import Any

from ._common import _clamp_limit, _iso, _now


class RuntimeCheckpointsStoreMixin:
    # ---- LangGraph checkpoints (migration 11) ----

    def put_runtime_checkpoint(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        parent_checkpoint_id: str,
        organization_id: str,
        run_id: str,
        step: int,
        metadata_json: str,
        checkpoint_type: str,
        checkpoint_data: bytes,
        channel_versions_json: str,
    ) -> None:
        """체크포인트 upsert — (thread_id, checkpoint_ns, checkpoint_id) 자연키.

        checkpoint_data는 serializer(dumps_typed)의 본문 바이트. sqlite는
        bytes를 BLOB에, psycopg는 bytes를 BYTEA에 그대로 바인딩한다.
        동일 키 재호출은 본문/메타만 갱신하고 created_at은 최초 값을
        보존한다(재시도 멱등)."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO runtime_checkpoints ("
                "thread_id, checkpoint_ns, checkpoint_id,"
                " parent_checkpoint_id, organization_id, run_id, step,"
                " metadata, checkpoint_type, checkpoint_data,"
                " channel_versions, created_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id)"
                " DO UPDATE SET"
                " parent_checkpoint_id=excluded.parent_checkpoint_id,"
                " organization_id=excluded.organization_id,"
                " run_id=excluded.run_id,"
                " step=excluded.step,"
                " metadata=excluded.metadata,"
                " checkpoint_type=excluded.checkpoint_type,"
                " checkpoint_data=excluded.checkpoint_data,"
                " channel_versions=excluded.channel_versions",
                (
                    thread_id,
                    checkpoint_ns,
                    checkpoint_id,
                    parent_checkpoint_id,
                    organization_id,
                    run_id,
                    int(step),
                    metadata_json,
                    checkpoint_type,
                    checkpoint_data,
                    channel_versions_json,
                    _iso(_now()),
                ),
            )

    def get_runtime_checkpoint(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        checkpoint_id: str = "",
    ) -> dict[str, Any] | None:
        """단일 체크포인트 조회. checkpoint_id가 빈 값이면 ns 내 최신 1건.

        '최신'은 checkpoint_id 문자열 DESC — LangGraph 체크포인트 id는
        시간순으로 증가하는 UUIDv6/타임스탬프 포맷이라 문자열 정렬이
        곧 시간순이다(기본 구현과 동일 가정)."""
        if checkpoint_id:
            row = self._conn.execute(
                "SELECT * FROM runtime_checkpoints"
                " WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?",
                (thread_id, checkpoint_ns, checkpoint_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM runtime_checkpoints"
                " WHERE thread_id=? AND checkpoint_ns=?"
                " ORDER BY checkpoint_id DESC LIMIT 1",
                (thread_id, checkpoint_ns),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_runtime_checkpoints(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        before_checkpoint_id: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """ns 내 체크포인트 목록 — checkpoint_id DESC(최신순).

        before_checkpoint_id가 있으면 그보다 오래된 것만 반환한다
        (LangGraph list(before=...)의 배타 경계)."""
        sql = "SELECT * FROM runtime_checkpoints WHERE thread_id=? AND checkpoint_ns=?"
        params: list[Any] = [thread_id, checkpoint_ns]
        if before_checkpoint_id:
            sql += " AND checkpoint_id < ?"
            params.append(before_checkpoint_id)
        sql += " ORDER BY checkpoint_id DESC LIMIT ?"
        params.append(_clamp_limit(limit, default=100, maximum=1000))
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def put_runtime_checkpoint_write(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        task_id: str,
        idx: int,
        channel: str,
        value_type: str,
        value_data: bytes,
        task_path: str = "",
    ) -> None:
        """pending write upsert — (task_id, idx) 기준 갱신(중복 행 없음)."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO runtime_checkpoint_writes ("
                "thread_id, checkpoint_ns, checkpoint_id, task_id, idx,"
                " channel, value_type, value_data, task_path"
                ") VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)"
                " DO UPDATE SET"
                " channel=excluded.channel,"
                " value_type=excluded.value_type,"
                " value_data=excluded.value_data,"
                " task_path=excluded.task_path",
                (
                    thread_id,
                    checkpoint_ns,
                    checkpoint_id,
                    task_id,
                    int(idx),
                    channel,
                    value_type,
                    value_data,
                    task_path,
                ),
            )

    def list_runtime_checkpoint_writes(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
    ) -> list[dict[str, Any]]:
        """체크포인트의 pending writes — idx ASC. 정렬 최종 책임은
        호출부(checkpoint.py)가 writes_sort_key로 진다."""
        rows = self._conn.execute(
            "SELECT * FROM runtime_checkpoint_writes"
            " WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?"
            " ORDER BY idx ASC, task_id ASC",
            (thread_id, checkpoint_ns, checkpoint_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def purge_runtime_checkpoints(
        self, *, thread_prefix: str, before_iso: str, limit: int = 500
    ) -> int:
        """thread_prefix로 시작하고 before_iso보다 오래된 체크포인트 스레드를 지운다(보관 기한).
        반환: 지운 스레드 수. 한 번에 limit개까지만 — 나머지는 다음 주기에 지운다."""
        rows = self._conn.execute(
            "SELECT DISTINCT thread_id FROM runtime_checkpoints"
            " WHERE thread_id LIKE ? AND created_at < ? LIMIT ?",
            (thread_prefix.replace("%", "") + "%", before_iso, int(limit)),
        ).fetchall()
        threads = [str(r["thread_id"] if isinstance(r, dict) else r[0]) for r in rows]
        for thread_id in threads:
            self.delete_runtime_thread(thread_id)
        return len(threads)

    def delete_runtime_thread(self, thread_id: str) -> None:
        """스레드의 체크포인트+와이트 전부 삭제(와이트 먼저 — FK 없음)."""
        with self.tx() as c:
            c.execute(
                "DELETE FROM runtime_checkpoint_writes WHERE thread_id=?",
                (thread_id,),
            )
            c.execute(
                "DELETE FROM runtime_checkpoints WHERE thread_id=?",
                (thread_id,),
            )
