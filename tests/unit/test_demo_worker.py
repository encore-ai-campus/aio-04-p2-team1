"""scripts/run_demo_worker.py — 데모용 한정 워커(1211-OP01)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from scripts import run_demo_worker as w

from agentcenter.runtime.storeio import RUNTIME_JOB_KIND
from agentcenter.workers.dispatcher import default_handlers


def test_handlers_are_runtime_only_without_radar():
    # 실제 기본 핸들러 맵에서 고른다 — 레이더(radar_collect)를 포함한 다른 kind는 빠져야 한다.
    all_handlers = default_handlers(None, SimpleNamespace())
    assert "radar_collect" in all_handlers  # 전제: 공식 맵에는 레이더가 있다
    selected = w.select_handlers(all_handlers, RUNTIME_JOB_KIND)
    assert set(selected) == {RUNTIME_JOB_KIND}


def test_cycle_order_is_dispatch_then_purge_embed():
    calls: list[str] = []
    handlers = {RUNTIME_JOB_KIND: lambda job: None}
    out = w.run_cycle(
        "store",
        "settings",
        handlers,
        {},
        purge=lambda s, st: calls.append(f"purge:{s}"),
        embed=lambda s, cfg, st: calls.append(f"embed:{s}:{cfg}"),
        dispatch=lambda s, h: calls.append(f"dispatch:{sorted(h)}") or {"done": 1},
    )
    # 1213-LG24: 질문(job)을 먼저 처리하고 정리·임베딩은 뒤에(간격마다 한 번)
    assert calls == [f"dispatch:['{RUNTIME_JOB_KIND}']", "purge:store", "embed:store:settings"]
    assert out == {"done": 1}


def test_cycle_shares_state_between_purge_and_embed():
    state: dict = {}
    w.run_cycle(
        None,
        None,
        {},
        state,
        purge=lambda s, st: st.__setitem__("conv_purge_at", 1.0),
        embed=lambda s, cfg, st: st.__setitem__("seen_purge", "conv_purge_at" in st),
        dispatch=lambda s, h: {},
    )
    assert state["conv_purge_at"] == 1.0 and state["seen_purge"] is True


def test_background_work_runs_at_most_once_per_interval():
    calls: list[str] = []
    state: dict = {}
    for _ in range(3):
        w.run_cycle(
            None, None, {}, state,
            purge=lambda s, st: calls.append("purge"),
            embed=lambda s, cfg, st: calls.append("embed"),
            dispatch=lambda s, h: calls.append("dispatch") or {},
        )  # fmt: skip
    assert calls.count("dispatch") == 3 and calls.count("embed") == 1


def test_search_index_prewarm_runs_at_start_then_per_interval():
    """1213-LG28 D01-A — 색인 예열은 시작 직후 한 번, 그 뒤 PREWARM_SECONDS마다."""
    calls: list[str] = []
    state: dict = {}
    for _ in range(3):
        w.run_cycle(
            None, None, {}, state,
            purge=lambda s, st: None, embed=lambda s, cfg, st: None,
            dispatch=lambda s, h: {}, prewarm=lambda s: calls.append("warm") or 10,
        )  # fmt: skip
    assert calls == ["warm"] and state["prewarm_next"] > 0


@pytest.mark.parametrize("dsn", ["data/local-demo/agentcenter_demo.db", "", "sqlite:///x.db"])
def test_rejects_non_postgres(dsn):
    with pytest.raises(SystemExit):
        w.require_postgres(dsn)


@pytest.mark.parametrize("dsn", ["postgresql://u:p@h:5432/db", "postgres://u@h/db"])
def test_accepts_postgres(dsn):
    w.require_postgres(dsn)


def test_single_instance_lock(tmp_path):
    path = tmp_path / "demo_worker.lock"
    first = w.SingleInstanceLock(path)
    second = w.SingleInstanceLock(path)
    assert first.acquire() is True
    try:
        assert second.acquire() is False
    finally:
        first.release()
    assert second.acquire() is True
    second.release()


def test_worker_kinds_and_jobs_per_kind_env(monkeypatch):
    from agentcenter.workers import daemon

    monkeypatch.delenv("AGENTCENTER_WORKER_KINDS", raising=False)
    assert daemon._worker_kinds() is None
    raw = " radar_publish_prepare , radar_korean_describe ,"
    monkeypatch.setenv("AGENTCENTER_WORKER_KINDS", raw)
    assert daemon._worker_kinds() == {"radar_publish_prepare", "radar_korean_describe"}
    monkeypatch.setenv("AGENTCENTER_WORKER_JOBS_PER_KIND", "3")
    assert daemon._jobs_per_kind() == 3
    monkeypatch.setenv("AGENTCENTER_WORKER_JOBS_PER_KIND", "zero")
    assert daemon._jobs_per_kind() == 1
