"""LangGraph 체크포인트 영속 — agentcenter Store(sqlite/pg) 위 BaseCheckpointSaver.

graph.py의 run_graph가 이 saver를 컴파일 시 주입한다(thread_id =
f"{run_id}:{seq0}" — 재개 시도별 스레드). 체크포인트는 감사·이력용이며
재개 상태는 여전히 runtime_messages로 복원한다.

설계 한계(의도):
- channel_values를 별도 blob 테이블/버전 색인 없이 체크포인트 본문에
  함께 직렬화한다(new_versions는 무시). 체크포인트 수만큼 상태 스냅샷이
  중복 저장되므로 대화가 길면 저장량이 커진다 — 단순성 우선의 트레이드오프.
- metadata와 channel_versions는 JSON TEXT로 저장한다(필터 부분 일치를
  SQL 없이 파이썬에서 비교하기 위함). non-JSON 값은 `default=str`로
  문자열화되므로 원형 복원이 필요하면 serde 컬럼으로 확장해야 한다.
- list(config=None)(전체 스레드 열거)는 지원하지 않는다 — Store 계약에
  thread 열거 메서드가 없다. 빈 이터레이터를 반환한다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from typing import Any

from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    PendingWrite,
    RunnableConfig,
    get_checkpoint_id,
    get_checkpoint_metadata,
    writes_sort_key,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from ..store.db import Store

_PAGE_SIZE = 100
_MAX_PAGE_SIZE = 1000


def _as_bytes(value: Any) -> bytes:
    """sqlite BLOB(bytes) / psycopg BYTEA(bytes|memoryview) → bytes."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    return bytes(value)


def _dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads_json(text: str, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _metadata_matches(metadata: dict[str, Any], query: dict[str, Any] | None) -> bool:
    if not query:
        return True
    return all(metadata.get(key) == value for key, value in query.items())


class StoreCheckpointSaver(BaseCheckpointSaver[str]):
    """agentcenter Store 백엔드 체크포인터.

    thread_id = run_id. checkpoint_ns 기본 ''. organization_id/run_id는
    config.configurable에서 읽어 감사·조회용으로 함께 저장한다.
    """

    def __init__(
        self,
        store: Store,
        *,
        serde: Any = None,
        exclude: Iterable[str] | None = None,
    ) -> None:
        super().__init__(serde=serde or JsonPlusSerializer())
        self._store = store
        # shortcut: Store/Provider/Registry 등 런타임 의존 객체는 직렬화 대상이
        # 아니다 — 스냅샷에서 제외한다(재개는 DB 상태로 복원하므로 영향 없음).
        # 키 목록의 정본은 그래프 계층(graph_nodes.STATE_DEPENDENCY_CHANNELS)에
        # 있고, 직접 생성(테스트/도구)에는 같은 기본값을 쓴다.
        if exclude is None:
            from .graph_nodes import STATE_DEPENDENCY_CHANNELS

            exclude = STATE_DEPENDENCY_CHANNELS
        self._skip_channels = set(exclude)

    # ---- 쓰기 ----

    def _clean(self, value: Any) -> Any:
        """최상위 dict에서 런타임 의존 객체를 제거한다 — `__start__` 입력
        write처럼 상태 전체를 담는 값이 Store 직렬화를 깨뜨리기 때문."""
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if k not in self._skip_channels}
        return value

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """체크포인트 저장 — config의 체크포인트 체인(parent)·step을 보존한다.

        new_versions는 사용하지 않는다(별도 blob 색인 없음 — channel_values가
        본문에 포함된다). 반환 config는 checkpoint_id만 갱신한 사본이다.
        """
        cfg = config["configurable"]
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", "") or "")
        parent_checkpoint_id = str(cfg.get("checkpoint_id") or "")
        organization_id = str(cfg.get("organization_id") or "")
        # 계약: run_id는 configurable['run_id'], 없으면 thread_id
        # (thread는 재개 시도별로 분리되므로 run_id를 따로 받는다).
        run_id = str(cfg.get("run_id") or thread_id)

        body = dict(checkpoint)
        body["channel_values"] = {
            k: self._clean(v)
            for k, v in (checkpoint.get("channel_values") or {}).items()
            if k not in self._skip_channels
        }
        checkpoint_type, checkpoint_data = self.serde.dumps_typed(body)
        merged_metadata = get_checkpoint_metadata(config, metadata)

        self._store.put_runtime_checkpoint(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=str(checkpoint["id"]),
            parent_checkpoint_id=parent_checkpoint_id,
            organization_id=organization_id,
            run_id=run_id,
            step=int(merged_metadata.get("step") or 0),
            metadata_json=_dumps_json(merged_metadata),
            checkpoint_type=checkpoint_type,
            checkpoint_data=checkpoint_data,
            channel_versions_json=_dumps_json(checkpoint.get("channel_versions") or {}),
        )

        updated = dict(config)
        updated_configurable = dict(cfg)
        updated_configurable["checkpoint_id"] = str(checkpoint["id"])
        updated["configurable"] = updated_configurable
        return updated

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """pending write 저장 — (task_id, idx) 기준 upsert(중복 없음).

        InMemorySaver는 양수 idx 재기록을 건너뛰지만 Store 계약은
        "재호출 시 갱신"이므로 값이 덮어써진다. 특수 채널(__error__ 등)은
        WRITES_IDX_MAP의 음수 예약 idx를 쓴다.
        """
        cfg = config["configurable"]
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", "") or "")
        checkpoint_id = cfg.get("checkpoint_id")
        if not checkpoint_id:
            raise ValueError("put_writes requires configurable.checkpoint_id")
        for pos, (channel, value) in enumerate(writes):
            if channel in self._skip_channels:
                continue
            idx = WRITES_IDX_MAP.get(channel, pos)
            value_type, value_data = self.serde.dumps_typed(self._clean(value))
            self._store.put_runtime_checkpoint_write(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                checkpoint_id=str(checkpoint_id),
                task_id=task_id,
                idx=idx,
                channel=channel,
                value_type=value_type,
                value_data=value_data,
                task_path=task_path,
            )

    def delete_thread(self, thread_id: str) -> None:
        self._store.delete_runtime_thread(thread_id)

    # ---- 읽기 ----

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        cfg = config["configurable"]
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", "") or "")
        checkpoint_id = get_checkpoint_id(config) or ""
        row = self._store.get_runtime_checkpoint(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
        )
        if row is None:
            return None
        return self._row_to_tuple(row, thread_id, checkpoint_ns)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        if limit is not None and limit <= 0:
            return
        if config is None:
            # 한계: Store 계약에 thread 열거가 없어 전체 스레드 목록 불가.
            return
        cfg = config.get("configurable") or {}
        thread_id = cfg.get("thread_id")
        if not thread_id:
            return
        thread_id = str(thread_id)
        checkpoint_ns = str(cfg.get("checkpoint_ns", "") or "")

        checkpoint_id = get_checkpoint_id(config)
        if checkpoint_id:
            row = self._store.get_runtime_checkpoint(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                checkpoint_id=checkpoint_id,
            )
            if row is None:
                return
            tup = self._row_to_tuple(row, thread_id, checkpoint_ns)
            if _metadata_matches(tup.metadata, filter):
                yield tup
            return

        before_checkpoint_id = (get_checkpoint_id(before) if before else None) or ""
        page_size = (
            _PAGE_SIZE if limit is None else max(_PAGE_SIZE, min(int(limit), _MAX_PAGE_SIZE))
        )
        produced = 0
        cursor = before_checkpoint_id
        while True:
            rows = self._store.list_runtime_checkpoints(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                before_checkpoint_id=cursor,
                limit=page_size,
            )
            if not rows:
                return
            for row in rows:
                metadata = _loads_json(row["metadata"], {})
                if not _metadata_matches(metadata, filter):
                    continue
                yield self._row_to_tuple(row, thread_id, checkpoint_ns)
                produced += 1
                if limit is not None and produced >= limit:
                    return
            cursor = str(rows[-1]["checkpoint_id"])
            if len(rows) < page_size:
                return

    # ---- 내부 ----

    def _row_to_tuple(
        self, row: dict[str, Any], thread_id: str, checkpoint_ns: str
    ) -> CheckpointTuple:
        checkpoint: Checkpoint = self.serde.loads_typed(
            (row["checkpoint_type"], _as_bytes(row["checkpoint_data"]))
        )
        checkpoint.setdefault("channel_values", {})
        checkpoint_id = str(row["checkpoint_id"])
        parent_checkpoint_id = str(row["parent_checkpoint_id"] or "")
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": checkpoint_id,
                }
            },
            checkpoint=checkpoint,
            metadata=_loads_json(row["metadata"], {}),
            parent_config=(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": parent_checkpoint_id,
                    }
                }
                if parent_checkpoint_id
                else None
            ),
            pending_writes=self._load_writes(thread_id, checkpoint_ns, checkpoint_id),
        )

    def _load_writes(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[PendingWrite]:
        rows = self._store.list_runtime_checkpoint_writes(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
        )
        rows.sort(
            key=lambda r: writes_sort_key(
                str(r["task_path"] or ""), str(r["task_id"]), int(r["idx"])
            )
        )
        return [
            (
                str(r["task_id"]),
                str(r["channel"]),
                self.serde.loads_typed((r["value_type"], _as_bytes(r["value_data"]))),
            )
            for r in rows
        ]

    # ---- async 래퍼 ----
    # Store는 동기 sqlite/psycopg 인터페이스다 — async 경로에서 호출하면
    # 이벤트 루프를 블로킹한다(짧은 로컬 쿼리 전제). 진짜 async가 필요하면
    # asyncio.to_thread로 감싸는 것이 후속 단계의 일이다.

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return self.get_tuple(config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self.put_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        self.delete_thread(thread_id)


class RecordingCheckpointSaver(StoreCheckpointSaver):
    """기록 전용 체크포인터 — 저장이 실패해도 실행을 멈추지 않는다.

    어시스턴트 그래프는 재개를 체크포인트로 하지 않는다(runtime_messages로 복원). 여기서는
    실패한 답의 초안·검증 판정을 나중에 보려고 남길 뿐이므로, DB 쓰기 오류는 경고만 남기고
    답변 흐름은 그대로 둔다."""

    def put(self, config, checkpoint, metadata, new_versions):  # type: ignore[override]
        try:
            return super().put(config, checkpoint, metadata, new_versions)
        except Exception:  # noqa: BLE001 — 기록 실패가 답변을 막지 않게
            logging.getLogger(__name__).warning("assistant checkpoint put failed", exc_info=True)
            return config

    def put_writes(self, config, writes, task_id, task_path=""):  # type: ignore[override]
        try:
            super().put_writes(config, writes, task_id, task_path)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning("assistant checkpoint writes failed", exc_info=True)
