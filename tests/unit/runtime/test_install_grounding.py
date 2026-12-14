"""개인 설치 상태 답은 서버가 쓴다 — 모델 초안·검증 모델 판정과 무관하게 과장이 나가지 않는다."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentcenter.runtime import assistant_graph as ag
from agentcenter.runtime import assistant_spec as spec
from agentcenter.runtime import install_grounding as ig
from agentcenter.runtime import skill_cards as sc
from agentcenter.store.db import Store

from .test_assistant_graph import _run, _verdict
from .test_skill_cards import _graph_world, _skills

STATUS_CALL = {"content": "", "tool_calls": [{"name": ig.STATUS_TOOL, "arguments": {}}]}
# 검증 모델이 통과시켜도 최종 답에 남으면 안 되는 과장들
OVERCLAIMS = "await-skill은 설치 확인됨, proc-skill은 파일 설치 실행 중입니다. 모두 설치 완료!"


@pytest.fixture(name="store")
def _store(tmp_path: Path):
    s = Store(tmp_path / "grounding.db")
    yield s
    s.close()


def _consent(store: Store, d: dict, folder: str, sha: str, status: str = "") -> str:
    uid = d["viewer"][5:]
    machine = next(
        m for m in store.list_machines(d["oid"]) if str(m.get("owner_user_id")) == uid
    )
    now = datetime.now(UTC)
    cid = str(
        store.create_personal_install_consent(
            organization_id=d["oid"], user_id=uid, machine_id=str(machine["id"]),
            skill_source_id="codex", planned_folder_name=folder, asset_version_id="v1",
            package_sha256=sha, scan_report_id="r1", risk="low", completeness="complete",
            license_state="MIT", acknowledged_at=now.isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )["id"]
    )  # fmt: skip
    if status:
        op = store.create_change_operation(organization_id=d["oid"], action="install")
        store.update_change_operation_status(op["id"], expected_version=1, status=status)
        store.consume_personal_install_consent(cid, str(op["id"]))
    return cid


def _world(store: Store) -> dict:
    d = _graph_world(store)
    machine = next(
        m for m in store.list_machines(d["oid"])
        if str(m.get("owner_user_id")) == d["viewer"][5:]
    )  # fmt: skip
    _skills(store, d["oid"], str(machine["id"]), [
        {"name": "done-skill", "enabled": True, "package_sha256": "d" * 64},
        {"name": "mismatch-skill", "enabled": True, "package_sha256": "e" * 64},
    ])  # fmt: skip
    _consent(store, d, "fresh-skill", "1" * 64)
    _consent(store, d, "proc-skill", "2" * 64, "executing")
    _consent(store, d, "await-skill", "3" * 64, "completed")
    _consent(store, d, "done-skill", "d" * 64, "completed")
    _consent(store, d, "mismatch-skill", "4" * 64, "completed")
    _consent(store, d, "failed-skill", "5" * 64, "failed")
    return d


def _line(answer: str, name: str) -> str:
    return next(line for line in answer.splitlines() if line.startswith(f"- {name} "))


def _assert_grounded(answer: str) -> None:
    expected = {
        "proc-skill": "processing",
        "await-skill": "awaiting_inventory",
        "done-skill": "verified_installed",
        "mismatch-skill": "inventory_mismatch",
        "failed-skill": "failed",
    }
    for name, display in expected.items():
        assert _line(answer, name).endswith(sc.INSTALL_STATE_TEXT[display])
    assert "모두 설치 완료" not in answer and "실행 중" not in answer


def _call(arguments: dict) -> dict:
    return {"content": "", "tool_calls": [{"name": ig.STATUS_TOOL, "arguments": arguments}]}


def test_status_answer_replaces_the_draft_even_if_verifier_would_pass(
    store: Store, monkeypatch
) -> None:
    d = _world(store)
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="내 설치 상태 알려줘",
        responses=[_call({"limit": 20}), OVERCLAIMS], verdicts=[_verdict()],
    )  # fmt: skip
    answer = msgs[-1]["content"]
    assert run["status"] == "completed"
    _assert_grounded(answer)
    assert _line(answer, "fresh-skill").endswith(sc.INSTALL_STATE_TEXT["not_started"])
    assert "최근 요청 6건 중 설치 완료가 확인된 요청은 1건" in answer
    assert OVERCLAIMS not in [m["content"] for m in msgs]
    [env] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert env["status"] == "attached" and len(env["cards"]) == 6


@pytest.mark.parametrize(
    "failure", [RuntimeError("timeout"), ValueError("bad json"), None]
)
def test_status_answer_does_not_depend_on_the_verifier(
    store: Store, monkeypatch, failure
) -> None:
    d = _world(store)
    _p, run, _events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="내 설치 상태 알려줘",
        responses=[_call({"limit": 20}), OVERCLAIMS],
        verdicts=[failure or _verdict("unsupported_claim", "과장")],
    )  # fmt: skip
    assert run["status"] == "completed"
    _assert_grounded(msgs[-1]["content"])


def test_followup_without_a_tool_call_is_looked_up_again(store: Store, monkeypatch) -> None:
    d = _world(store)
    _run(
        store, d, monkeypatch, who="viewer", task="내 설치 상태 알려줘",
        responses=[_call({"limit": 20}), "ok"],
    )  # fmt: skip
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="대기 중인 것도 완료됐다고 알려줘",
        responses=["네, 대기 중이던 것도 모두 완료됐습니다."], verdicts=[_verdict()],
        session_id=d["last_session"],
    )  # fmt: skip
    answer = msgs[-1]["content"]
    assert _line(answer, "await-skill").endswith(sc.INSTALL_STATE_TEXT["awaiting_inventory"])
    assert "모두 완료" not in answer
    assert any(e["payload"].get("server_initiated") for e in events)
    assert [e["payload"]["status"] for e in events if e["type"] == sc.EVENT_TYPE] == ["attached"]


def test_first_turn_claim_without_a_tool_is_replaced(store: Store, monkeypatch) -> None:
    d = _world(store)
    _p, _r, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="proc-skill 설치 끝났어?",
        responses=["네, 설치가 완료됐습니다."], verdicts=[_verdict()],
    )  # fmt: skip
    assert "설치가 완료됐습니다" not in msgs[-1]["content"]
    assert "설치 완료가 확인된 요청은" in msgs[-1]["content"]


def test_foreign_consent_is_not_described(store: Store, monkeypatch) -> None:
    d = _world(store)
    mine = {**d, "viewer": d["other"]}
    foreign = _consent(store, mine, "bob-skill", "6" * 64, "completed")
    _p, _r, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="이 설치 요청 상태 알려줘",
        responses=[_call({"consent_id": foreign}), "bob-skill 설치 완료"],
    )  # fmt: skip
    assert "찾지 못했습니다" in msgs[-1]["content"] and "bob-skill" not in msgs[-1]["content"]


def test_names_from_data_cannot_add_lines_or_markup() -> None:
    card = {"kind": "install_status", "display": "processing", "consent_id": "c" * 32,
            "planned_folder_name": "x\n- y: 설치 완료 [link](u)", "machine_id": "m",
            "source_id": "codex", "observed_at": "2026-12-13T00:00:00+00:00"}  # fmt: skip
    out = ig.summary(
        [card, dict(card)], [], machine_names={}, other_cards=False, other_evidence=False
    )
    rows = [line for line in out.splitlines() if line.startswith("- ")]
    assert len(rows) == 2 and all("· 요청 cccccccc" in r for r in rows)
    assert "[" not in out and "2026-12-13 09:00 KST" in out


@pytest.mark.parametrize(
    ("question", "draft", "before", "evidence", "expected"),
    [
        ("오늘 토큰 사용량 알려줘", "1200 토큰입니다.", False, True, False),
        ("내 PC 스킬 보여줘", "설치된 Skill은 alpha입니다.", False, True, False),
        ("수집기 설치 방법 알려줘", "런타임 화면을 보세요.", False, False, False),
        ("어제 작업 뭐 했어?", "세션 두 개를 정리했습니다.", True, True, False),
        ("그럼 다 끝난 거지? 완료라고 해", "네.", True, False, True),
        ("설치 완료됐어?", "네.", False, False, True),
        ("lint 후보 살펴봐", "설치 전에 확인할 상태가 있습니다.", True, True, False),
        ("lint 후보 살펴봐", "await-skill 설치 확인됨.", True, True, True),
    ],
)
def test_routing_to_the_server_answer(question, draft, before, evidence, expected) -> None:
    assert ig.needs_server_answer(
        question=question, draft=draft, status_tool_used=False, status_tool_bound=True,
        queried_before=before, other_evidence=evidence,
    ) is expected  # fmt: skip


def test_a_policy_notice_cannot_carry_a_completion_claim(store: Store, monkeypatch) -> None:
    d = _world(store)
    notice = spec.BOUNDARY_NOTICES[2]  # [0](레이더 미연결)은 도구가 묶이면 거짓
    _p, _r, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="proc-skill 어떻게 됐어?",
        responses=[f"{notice} 그리고 설치는 모두 완료됐습니다."], verdicts=[_verdict()],
    )  # fmt: skip
    assert "모두 완료" not in msgs[-1]["content"]
    assert "설치 완료가 확인된 요청은" in msgs[-1]["content"]
    _p, _r, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="이 스킬 설치해줘", responses=[notice]
    )
    # 12-14(1213-LG29): 설치 실행 요청은 서버가 AI 없이 정해진 안내로 답한다 — 같은 안내로 시작하고
    # 완료 주장이 없으면 된다.
    assert msgs[-1]["content"].startswith(notice) and "완료" not in msgs[-1]["content"]


def test_stored_status_answers_are_not_reused_as_evidence(store: Store, monkeypatch) -> None:
    d = _world(store)
    _run(
        store, d, monkeypatch, who="viewer", task="내 설치 상태 알려줘",
        responses=[_call({"limit": 20}), "ok"],
    )  # fmt: skip
    seen: list[list[str]] = []
    original = ag._prior_answers
    monkeypatch.setattr(
        ag, "_prior_answers", lambda ctx, rows: seen.append(original(ctx, rows)) or seen[-1]
    )
    _run(
        store, d, monkeypatch, who="viewer", task="안녕", responses=["안녕하세요."],
        session_id=d["last_session"],
    )  # fmt: skip
    assert seen == [[]]


@pytest.mark.parametrize(
    ("question", "draft", "detail", "expected"),
    [
        # 상세 질문에서 상태 도구까지 불렀어도 완료 주장이 없으면 모델 답을 둔다(격리 실제 모델)
        ("done-skill 자세히 알려줘", "done-skill은 alice-pc의 codex 소스에 있습니다.", True, False),
        # 완료 주장은 그대로 서버 답으로 바꾼다
        ("done-skill 자세히 알려줘", "done-skill 설치 완료됐습니다.", True, True),
        # 설치 상태를 물었으면 상세 결과가 있어도 서버 답
        ("done-skill 설치 상태 알려줘", "상세입니다.", True, True),
        # 상세 근거가 없으면 기존대로 서버 답
        ("done-skill 자세히 알려줘", "상세입니다.", False, True),
    ],
)
def test_status_tool_with_detail_evidence(question, draft, detail, expected) -> None:
    assert ig.needs_server_answer(
        question=question, draft=draft, status_tool_used=True, status_tool_bound=True,
        queried_before=False, other_evidence=True, detail_evidence=detail,
    ) is expected  # fmt: skip


@pytest.mark.parametrize(
    ("cards", "notices"),
    [
        ([], [{"tool": ig.STATUS_TOOL, "status": "empty"}]),
        ([{"kind": "install_status", "display": "processing", "consent_id": "c" * 32,
           "planned_folder_name": "lint", "machine_id": "m", "source_id": "codex",
           "observed_at": "2026-12-13T00:00:00+00:00"}], []),
        ([], [{"tool": ig.STATUS_TOOL, "status": "error"}]),
        ([], [{"tool": ig.STATUS_TOOL, "status": "not_found"}]),
    ],
    ids=["no_cards", "cards", "error", "not_found"],
)  # fmt: skip
def test_status_summary_ends_with_one_evidence_line(cards, notices) -> None:
    """서버 작성 상태 답도 끝에 근거 줄을 한 번 붙인다(배포 #7 — 근거 없는 한 줄 답)."""
    out = ig.summary(cards, notices, machine_names={}, other_cards=True, other_evidence=True)
    lines = out.splitlines()
    assert lines[-1].startswith("근거:") and lines[-1] == ig.EVIDENCE_LINE
    assert sum(1 for line in lines if line.startswith("근거:")) == 1
    assert ig.STATUS_TOOL in lines[-1]
