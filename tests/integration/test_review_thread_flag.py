"""1213-OB01 — 목록 응답의 is_review_thread(자동 리뷰 스레드 표시 필드)."""

from __future__ import annotations

from pathlib import Path

from agentcenter.store.db import Store


def _agent(store: Store, org: str, client: str) -> str:
    return str(store.create_agent(org, client_name=client, display_name=client)["id"])


def _session(store: Store, org: str, agent: str, ext: str, title: str, models: list[str | None]):
    sess = store.create_agent_session(org, agent_id=agent, external_session_id=ext, title=title)
    sid = str(sess["id"])
    for i, model in enumerate(models):
        store.create_run(org, session_id=sid, external_run_id=f"{ext}-r{i}", requested_model=model)
    return sid


def test_review_thread_flag_follows_rule(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    try:
        org = str(store.create_organization("o")["id"])
        codex = _agent(store, org, "codex-desktop")
        claude = _agent(store, org, "claude-desktop")
        review = "codex-auto-review"
        ids = {
            "hidden": _session(store, org, codex, "a", "", [review, review]),
            "titled": _session(store, org, codex, "b", "실제 대화", [review]),
            "mixed": _session(store, org, codex, "c", "", [review, "gpt-5"]),
            "other_tool": _session(store, org, claude, "d", "", [review]),
            "no_runs": _session(store, org, codex, "e", "", []),
        }
        flags = {r["id"]: bool(r["is_review_thread"]) for r in store.list_agent_sessions(org)}
        assert {k: flags[v] for k, v in ids.items()} == {
            "hidden": True, "titled": False, "mixed": False, "other_tool": False,
            "no_runs": False,
        }
        run_flags = {r["session_id"]: bool(r["is_review_thread"]) for r in store.list_runs(org)}
        assert run_flags[ids["hidden"]] is True
        assert run_flags[ids["titled"]] is False
        assert run_flags[ids["mixed"]] is False
    finally:
        store.close()
