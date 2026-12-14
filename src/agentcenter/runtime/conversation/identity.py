"""비동기 Runtime 작업의 요청자를 런 생성자 컬럼에서 복원한다."""

from __future__ import annotations

from typing import Any


def run_actor(store: Any, organization_id: str, run_id: str) -> str:
    run = store.get_run(run_id)
    if run is None or str(run.get("organization_id") or "") != organization_id:
        return ""
    actor = str(run.get("created_by") or "")
    return actor if actor.startswith("user:") and actor[5:] else ""
