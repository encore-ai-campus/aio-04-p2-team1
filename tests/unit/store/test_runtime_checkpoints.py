"""StoreCheckpointSaver — agentcenter Store(SQLite) 위 LangGraph 체크포인트
영속 테스트 (spec 012 migration 11).

graph.py는 아직 연결하지 않는다 — saver 자체의 저장/복원 계약만 검증한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agentcenter.runtime.checkpoint import StoreCheckpointSaver
from agentcenter.store.db import Store

THREAD = "thread-1"
ORG = "org-1"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "checkpoints.db")
    yield s
    s.close()


@pytest.fixture()
def saver(store: Store) -> StoreCheckpointSaver:
    return StoreCheckpointSaver(store)


def _config(**extra: str) -> dict:
    configurable = {
        "thread_id": THREAD,
        "checkpoint_ns": "",
        "organization_id": ORG,
    }
    configurable.update(extra)
    return {"configurable": configurable}


def _checkpoint(checkpoint_id: str, *, values: dict | None = None) -> dict:
    return {
        "v": 1,
        "id": checkpoint_id,
        "ts": "2026-01-01T00:00:00+00:00",
        "channel_values": (values if values is not None else {"messages": [checkpoint_id]}),
        "channel_versions": {"messages": 1},
        "versions_seen": {},
    }


def test_put_get_tuple_roundtrip(saver: StoreCheckpointSaver) -> None:
    values = {"messages": [{"role": "user", "content": "안녕"}]}
    config = _config()
    saver.put(
        config,
        _checkpoint("cp-1", values=values),
        {"source": "input", "step": 0},
        {"messages": 1},
    )

    got = saver.get_tuple(config)
    assert got is not None
    assert got.checkpoint["id"] == "cp-1"
    assert got.checkpoint["channel_values"] == values
    assert got.checkpoint["channel_versions"] == {"messages": 1}
    assert got.metadata["source"] == "input"
    assert got.metadata["step"] == 0
    assert got.config["configurable"]["checkpoint_id"] == "cp-1"
    assert got.parent_config is None


def test_checkpoint_chain_newest_first_and_parent(saver: StoreCheckpointSaver) -> None:
    c1 = saver.put(
        _config(),
        _checkpoint("cp-1"),
        {"source": "input", "step": 0},
        {"messages": 1},
    )
    c2 = saver.put(
        c1,
        _checkpoint("cp-2"),
        {"source": "loop", "step": 1},
        {"messages": 2},
    )
    assert c1["configurable"]["checkpoint_id"] == "cp-1"
    assert c2["configurable"]["checkpoint_id"] == "cp-2"

    listed = list(saver.list(_config()))
    assert [t.checkpoint["id"] for t in listed] == ["cp-2", "cp-1"]
    assert listed[0].parent_config is not None
    assert listed[0].parent_config["configurable"]["checkpoint_id"] == "cp-1"
    assert listed[1].parent_config is None


def test_get_tuple_without_checkpoint_id_returns_latest(
    saver: StoreCheckpointSaver,
) -> None:
    c1 = saver.put(
        _config(),
        _checkpoint("cp-1"),
        {"source": "input", "step": 0},
        {"messages": 1},
    )
    saver.put(c1, _checkpoint("cp-2"), {"source": "loop", "step": 1}, {"messages": 2})

    got = saver.get_tuple(_config())
    assert got is not None
    assert got.checkpoint["id"] == "cp-2"


def test_put_writes_visible_in_pending_writes(saver: StoreCheckpointSaver) -> None:
    c1 = saver.put(
        _config(),
        _checkpoint("cp-1"),
        {"source": "input", "step": 0},
        {"messages": 1},
    )
    saver.put_writes(c1, [("messages", ["pending-value"])], task_id="task-1")

    got = saver.get_tuple(c1)
    assert got is not None
    assert got.pending_writes == [("task-1", "messages", ["pending-value"])]


def test_put_writes_same_task_and_idx_updates_without_duplicate(
    saver: StoreCheckpointSaver,
) -> None:
    c1 = saver.put(
        _config(),
        _checkpoint("cp-1"),
        {"source": "input", "step": 0},
        {"messages": 1},
    )
    saver.put_writes(c1, [("messages", ["v1"])], task_id="task-1")
    saver.put_writes(c1, [("messages", ["v2"])], task_id="task-1")

    got = saver.get_tuple(c1)
    assert got is not None
    assert got.pending_writes == [("task-1", "messages", ["v2"])]


def test_delete_thread_removes_checkpoints_and_writes(
    saver: StoreCheckpointSaver,
) -> None:
    c1 = saver.put(
        _config(),
        _checkpoint("cp-1"),
        {"source": "input", "step": 0},
        {"messages": 1},
    )
    saver.put_writes(c1, [("messages", ["pending"])], task_id="task-1")

    saver.delete_thread(THREAD)

    assert saver.get_tuple(c1) is None
    assert list(saver.list(_config())) == []


def test_real_langgraph_graph_resumes_from_store(
    saver: StoreCheckpointSaver,
) -> None:
    """실제 StateGraph를 컴파일해 2회 invoke — 체크포인트 복원으로 상태가
    누적되는지 확인한다(saver 계약의 통합 검증)."""
    from typing import TypedDict

    from langgraph.graph import START, StateGraph

    class State(TypedDict):
        count: int

    def inc(state: State) -> dict:
        return {"count": state["count"] + 1}

    builder = StateGraph(State)
    builder.add_node("inc", inc)
    builder.add_edge(START, "inc")
    graph = builder.compile(checkpointer=saver)

    cfg = {"configurable": {"thread_id": THREAD, "organization_id": ORG}}
    assert graph.invoke({"count": 0}, cfg) == {"count": 1}
    assert graph.invoke({}, cfg) == {"count": 2}

    rows = saver._store.list_runtime_checkpoints(thread_id=THREAD, checkpoint_ns="")
    assert len(rows) >= 2
    assert {r["organization_id"] for r in rows} == {ORG}
