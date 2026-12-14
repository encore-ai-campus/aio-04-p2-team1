"""runtime 컨트롤 플레인 서비스 단위 테스트 — cancel/resume의 원자 상태 전이(CAS).

resume은 waiting_approval→queued 전이를 원자 CAS로 걸고, 이긴 호출부만 job을
enqueue해야 한다(이전 구현은 enqueue 후 CAS 결과를 폐기해 동시 resume 시 job이
두 번 쌓이고, cancel은 terminal 레이스에서 거짓 성공을 반환했다).
"""

from __future__ import annotations

import pytest

from agentcenter.runtime import service as svc
from agentcenter.runtime.service import RuntimeServiceError

ORG = "org-1"


class FakeStore:
    """cancel/resume 테스트용 더미 스토어.

    - ``get_run``은 현재 상태를 반영한다.
    - ``cas_run_status``는 원자 expected-status CAS다. ``cas_ok``를 주면 고정
      결과를 반환해 resume 레이스에서 진 상황을 시뮬레이션한다.
    - ``update_run_status``는 상태를 적용하지만 ``update_result``를 주면 그 행을
      그대로 반환해 terminal 상태 레이스로 전이가 차단된 상황을 시뮬레이션한다.
    """

    def __init__(
        self,
        status: str = "waiting_approval",
        *,
        cas_ok: bool | None = None,
        update_result: dict | None = None,
    ) -> None:
        self.runs = {
            "run-1": {
                "id": "run-1",
                "organization_id": ORG,
                "status": status,
                "session_id": "sess-1",
            }
        }
        self.jobs: list[dict] = []
        self.audits: list = []
        self.cas_ok = cas_ok
        self.update_result = update_result

    def get_run(self, run_id: str):
        run = self.runs.get(run_id)
        return dict(run) if run else None

    def cas_run_status(self, run_id: str, *, from_status: str, to_status: str) -> bool:
        if self.cas_ok is not None:
            return self.cas_ok
        run = self.runs.get(run_id)
        if run and run["status"] == from_status:
            run["status"] = to_status
            return True
        return False

    def create_job(self, kind: str, *, organization_id: str, resource_id: str):
        job = {
            "id": f"job-{len(self.jobs) + 1}",
            "kind": kind,
            "organization_id": organization_id,
            "resource_id": resource_id,
        }
        self.jobs.append(job)
        return job

    def update_run_status(self, run_id: str, status: str):
        if self.update_result is not None:
            return dict(self.update_result)
        run = self.runs.get(run_id)
        if run:
            run["status"] = status
        return dict(self.runs.get(run_id) or {})

    def audit(self, *args, **kwargs):
        self.audits.append((args, kwargs))
        return {"id": "audit-1"}


def test_error_code_maps_to_http_status():
    # _svc_error가 code→HTTP status로 매핑하려면 예외가 .status를 들고 있어야 한다.
    assert RuntimeServiceError("not_found", "x").status == 404
    assert RuntimeServiceError("invalid_state", "x").status == 409
    assert RuntimeServiceError("conflict", "x").status == 409
    assert RuntimeServiceError("agent_disabled", "x").status == 409
    assert RuntimeServiceError("validation", "x").status == 422
    assert RuntimeServiceError("internal", "x").status == 500
    assert RuntimeServiceError("brand_new_code", "x").status == 500


def test_resume_rejected_and_no_job_when_status_cas_loses_race():
    # CAS가 실패(다른 호출부가 이미 전이)하면 enqueue 없이 conflict로 거부해야 한다.
    store = FakeStore("waiting_approval", cas_ok=False)
    with pytest.raises(RuntimeServiceError) as excinfo:
        svc.resume_run(store, ORG, "run-1", actor="tester")
    assert excinfo.value.code == "conflict"
    assert store.jobs == []


def test_resume_from_waiting_approval_enqueues_exactly_one_job():
    store = FakeStore("waiting_approval")
    result = svc.resume_run(store, ORG, "run-1", actor="tester")
    assert result["status"] == "queued"
    assert len(store.jobs) == 1
    assert store.runs["run-1"]["status"] == "queued"


def test_second_resume_is_rejected_and_does_not_duplicate_job():
    store = FakeStore("waiting_approval")
    svc.resume_run(store, ORG, "run-1", actor="tester")
    with pytest.raises(RuntimeServiceError):
        svc.resume_run(store, ORG, "run-1", actor="tester")
    assert len(store.jobs) == 1


def test_cancel_blocked_by_terminal_status_reports_changed_false():
    # 검사 시점엔 cancellable이었지만, 상태 갱신 전에 worker가 완료해 전이가 차단된
    # 레이스 — 거짓 성공(changed:True)이 아니라 실제 상태와 changed:False를 반환.
    store = FakeStore("running", update_result={"id": "run-1", "status": "completed"})
    result = svc.cancel_run(store, ORG, "run-1", actor="tester")
    assert result["changed"] is False
    assert result["status"] == "completed"

# ---- 2026-12-11 세션 메시지는 저장 순번(seq) 순 — 같은 시각 저장분이 뒤집히지 않는다 ----


def test_session_messages_follow_seq_when_created_at_ties(monkeypatch) -> None:
    same = "2026-12-11T06:00:00.000000+00:00"
    rows = [  # 같은 시각, id는 seq와 반대 순서(무작위 UUID에서 생기는 경우)
        {"id": "z-call", "seq": 1, "created_at": same, "role": "assistant", "content": ""},
        {"id": "m-tool", "seq": 2, "created_at": same, "role": "tool", "content": "r"},
        {"id": "a-final", "seq": 3, "created_at": same, "role": "assistant", "content": "답"},
    ]
    monkeypatch.setattr(svc, "get_session", lambda *a, **k: {"id": "s"})
    monkeypatch.setattr(svc.storeio, "load_runtime_messages", lambda *a, **k: list(reversed(rows)))
    out = svc.list_session_messages(object(), ORG, "s", limit=10)
    assert [r["id"] for r in out] == ["z-call", "m-tool", "a-final"]
    assert out[-1]["content"] == "답"
    # 커서(마지막 항목의 created_at·id)는 그 메시지 다음부터 이어진다.
    first = svc.list_session_messages(object(), ORG, "s", limit=1)
    cursor = (first[-1]["created_at"], first[-1]["id"])
    rest = svc.list_session_messages(object(), ORG, "s", limit=10, cursor=cursor)
    assert [r["id"] for r in rest] == ["m-tool", "a-final"]


def test_unknown_cursor_falls_back_to_key_comparison() -> None:
    rows = [
        {"id": "a", "seq": 1, "created_at": "2026-12-11T01:00:00+00:00"},
        {"id": "b", "seq": 2, "created_at": "2026-12-11T02:00:00+00:00"},
    ]
    out = svc._page_by_seq(rows, limit=10, cursor=("2026-12-11T01:30:00+00:00", "gone"))
    assert [r["id"] for r in out] == ["b"]
