"""연결된 레이더의 미연결 오안내 차단과 검색 주제 되묻기."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentcenter.runtime import assistant_graph as ag
from agentcenter.runtime import assistant_spec as spec
from agentcenter.runtime import radar_routing as rr
from agentcenter.runtime import skill_cards as sc
from agentcenter.store.db import Store

from .test_assistant_graph import _run, _verdict
from .test_skill_cards import _graph_world

QUESTION = "설치할 수 있는 스킬 보여줘"
UNCONNECTED = spec.BOUNDARY_NOTICES[0] + " 스킬레이더 화면을 이용해 주세요."


@pytest.fixture(name="store")
def _store(tmp_path: Path):
    s = Store(tmp_path / "routing.db")
    yield s
    s.close()


def _search(query: str) -> dict:
    return {"content": "", "tool_calls": [{"name": "radar_search", "arguments": {"query": query}}]}


def _called(events: list[dict]) -> list[str]:
    return [e["payload"].get("tool") for e in events if e["type"] == "runtime.tool_call"]


@pytest.mark.parametrize(
    ("question", "topicless"),
    [
        (QUESTION, True),
        ("쓸 만한 스킬 찾아줘", True),
        ("설치할 만한 스킬 추천해줘", True),
        ("레이더에서 스킬 찾아줘", True),
        ("설치된 스킬 보여줘", False),
        ("내 PC 스킬 보여줘", False),
        ("lint 관련 스킬 찾아줘", False),
        ("레이더에서 lint 관련 스킬 찾아줘", False),
        ("코드 리뷰에 쓸 만한 스킬 추천해줘", False),
        ("내 설치 상태 알려줘", False),
        ("오늘 토큰 사용량 알려줘", False),
    ],
)
def test_topicless_discovery(question: str, topicless: bool) -> None:
    assert rr.is_topicless_discovery(question) is topicless


@pytest.mark.parametrize(
    ("text", "claims"),
    [
        (UNCONNECTED, True),
        ("레이더 검색은 아직 연결되어 있지 않아요.", True),
        ("스킬 레이더는 미연결 상태입니다.", True),
        ("의미 검색은 연결되지 않았습니다.", False),
        ("레이더의 의미 검색은 연결되지 않았습니다.", False),
        ("레이더 검색 결과는 없습니다.", False),
    ],
)
def test_unconnected_claim(text: str, claims: bool) -> None:
    assert rr.claims_radar_unconnected(text) is claims


def test_topicless_question_asks_back_without_model_tools_or_cards(
    store: Store, monkeypatch
) -> None:
    d = _graph_world(store)
    provider, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task=QUESTION, responses=[UNCONNECTED]
    )
    assert run["status"] == "completed" and msgs[-1]["content"] == rr.CLARIFY_ANSWER
    assert provider.calls == [] and _called(events) == []
    assert not [e for e in events if e["type"] == sc.EVENT_TYPE]


def test_short_reply_after_asking_searches_the_topic(store: Store, monkeypatch) -> None:
    d = _graph_world(store)
    _run(store, d, monkeypatch, who="viewer", task=QUESTION, responses=["-"])
    _p, _r, events, _m = _run(
        store, d, monkeypatch, who="viewer", task="lint 관련",
        responses=[_search("lint"), "조회 결과입니다."], session_id=d["last_session"],
    )  # fmt: skip
    assert _called(events) == ["radar_search"]


@pytest.mark.parametrize("verdict", [_verdict(), RuntimeError("timeout"), ValueError("json")])
def test_false_unconnected_draft_never_ships(store: Store, monkeypatch, verdict) -> None:
    d = _graph_world(store)
    drafts = [UNCONNECTED, spec.BOUNDARY_NOTICES[0] + " 그리고 lint는 설치 가능합니다."]
    _p, run, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="레이더에서 lint 관련 스킬 찾아줘",
        responses=[*drafts, UNCONNECTED, UNCONNECTED], verdicts=[verdict],
    )  # fmt: skip
    assert run["status"] == "completed"
    assert msgs[-1]["content"] == rr.FALLBACK_ANSWER


def test_correction_leads_to_the_search(store: Store, monkeypatch) -> None:
    d = _graph_world(store)
    _p, _r, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="레이더에서 lint 관련 스킬 찾아줘",
        responses=[UNCONNECTED, _search("lint"), "조회 결과를 확인했습니다."],
        verdicts=[_verdict()],
    )  # fmt: skip
    assert _called(events) == ["radar_search"]
    assert "'lint' 키워드" in msgs[-1]["content"] or "조회할 수" in msgs[-1]["content"] or (
        "수집기" in msgs[-1]["content"]
    )


def test_generic_query_is_not_a_search(store: Store, monkeypatch) -> None:
    d = _graph_world(store)
    _p, _r, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="스킬 목록 더",
        responses=[_search("스킬"), "전체 목록입니다."], verdicts=[_verdict()],
    )  # fmt: skip
    assert msgs[-1]["content"] == rr.CLARIFY_ANSWER
    assert not [e for e in events if e["type"] == sc.EVENT_TYPE]


def test_old_wrong_answer_is_not_sent_back_to_the_model(store: Store, monkeypatch) -> None:
    d = _graph_world(store)
    monkeypatch.setattr(ag, "_contradicts_binding", lambda *_a: False)  # 수정 전 저장 답을 재현
    _run(store, d, monkeypatch, who="viewer", task="레이더 연결됐어?", responses=[UNCONNECTED])
    monkeypatch.undo()
    provider, _r, _e, _m = _run(
        store, d, monkeypatch, who="viewer", task="lint 스킬 찾아줘",
        responses=[_search("lint"), "결과입니다."], session_id=d["last_session"],
    )  # fmt: skip
    sent = [
        str(m.get("content")) for m in provider.calls[0]["messages"] if m["role"] == "assistant"
    ]
    assert sent and not any(rr.claims_radar_unconnected(text) for text in sent)


def test_search_only_answer_never_calls_candidates_installable(
    store: Store, monkeypatch
) -> None:
    d = _graph_world(store)
    _p, _r, _e, msgs = _run(
        store, d, monkeypatch, who="viewer", task="lint 스킬 찾아줘",
        responses=[_search("lint"), "lint는 지금 설치할 수 있습니다."], verdicts=[_verdict()],
    )  # fmt: skip
    assert "지금 설치할 수 있습니다" not in msgs[-1]["content"]


@pytest.mark.parametrize(
    ("results", "cards", "expected"),
    [
        ([{"status": "completed", "query": "lint"}], [], "찾지 못했습니다"),
        ([{"status": "collector_required", "reason": "collector_offline"}], [], "오프라인"),
        ([{"status": "error"}], [], "지금은 레이더를 조회할 수 없습니다"),
        (
            [{"status": "completed", "query": "lint"}],
            [{"kind": "radar_repo", "repo": "a/b"}],
            "설치할 수 있다고 확인된 목록이 아닙니다",
        ),
    ],
)
def test_search_answer_distinguishes_outcomes(results, cards, expected) -> None:
    out = rr.search_answer(results, cards, other_cards=False)
    assert expected in out and "연결되지 않" not in out


def test_notice_with_an_added_claim_is_verified() -> None:
    assert ag._is_plain_notice(spec.BOUNDARY_NOTICES[2] + " " + spec.NOTICE_FOLLOW_UPS[1])
    assert not ag._is_plain_notice(spec.BOUNDARY_NOTICES[2] + " 모두 완료됐습니다.")


def test_generic_query_after_a_real_search_does_not_ask_back(store: Store, monkeypatch) -> None:
    """주제로 검색한 뒤 모델이 검색어를 "skill"로 줄여도 용도를 되묻지 않는다(격리 실제 모델)."""
    d = _graph_world(store)
    _p, _r, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="lint 스킬 자세히 알려줘",
        responses=[_search("lint"), _search("skill"), "조회 결과입니다."], verdicts=[_verdict()],
    )  # fmt: skip
    assert _called(events) == ["radar_search", "radar_search"]
    assert msgs[-1]["content"] != rr.CLARIFY_ANSWER
