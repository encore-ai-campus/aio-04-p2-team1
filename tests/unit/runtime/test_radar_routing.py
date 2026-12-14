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
    assert msgs[-1]["content"] == "조회 결과를 확인했습니다."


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


def test_mixed_search_comparison_fallback_is_server_built_and_scoped() -> None:
    from types import SimpleNamespace

    cards = {
        "repo": {"kind": "radar_repo", "repo": "synthetic/skills-pack"},
        "comparison": {"kind": "candidate_comparison", "repo": "synthetic/skills-pack",
                       "classification": "same_package", "folder_name": "lint",
                       "local_target": {"machine_id": "m1"}},
    }
    ctx = SimpleNamespace(
        radar_results=[{"status": "completed", "query": "lint"}],
        cards=SimpleNamespace(cards=cards), actor="user:alice", org="org",
        store=SimpleNamespace(get_machine=lambda _id: {
            "name": "alice-pc", "organization_id": "org", "owner_user_id": "alice"}),
    )
    evidence = ["[radar_search] result", "[skill_compare_own] result"]
    task = "레이더에서 lint 관련 스킬 찾아줘"
    answer = ag._radar_comparison_fallback(ctx, evidence, task)
    assert answer is not None and "synthetic/skills-pack" in answer
    assert "설치할 수 있다고 확인된 목록이 아닙니다" in answer
    assert "확인된 검색과 비교 결과만" in answer
    assert ag._radar_comparison_fallback(
        ctx, evidence + ["[monitor_runs_own] result"], task
    ) is None
    cards["comparison"]["repo"] = "different/repo"
    assert ag._radar_comparison_fallback(ctx, evidence, task) is None
    cards["comparison"]["repo"] = "synthetic/skills-pack"
    for other_task in ("몇 개야?", "토큰 사용량 알려줘"):
        assert ag._radar_comparison_fallback(ctx, evidence, other_task) is None
    assert "동일 패키지" in answer and "alice-pc" in answer
    ctx.radar_results = [{"status": "error"}]
    assert ag._radar_comparison_fallback(ctx, evidence, task) is None
    ctx.radar_results = [{"status": "completed", "query": "lint"}]
    del cards["comparison"]
    partial = ag._radar_comparison_fallback(ctx, evidence, task)
    assert partial is not None and "확인된 검색 결과만" in partial
    natural = ag._radar_comparison_fallback(
        ctx, ["[radar_search] result", "[skill_install_target_own] result"],
        "린트 스킬 설치하고 싶어")
    assert natural is not None and "설치할 후보를 고른 뒤" in natural
    assert "synthetic/skills-pack" in natural


def test_comparison_fallback_accepts_catalog_only_candidates() -> None:
    from types import SimpleNamespace

    cards = {
        "catalog": {"kind": "catalog_candidate", "repo": "synthetic/catalog-only",
                    "name": "lint"},
        "comparison": {"kind": "candidate_comparison", "repo": "synthetic/catalog-only",
                       "classification": "same_package", "folder_name": "lint",
                       "local_target": {"machine_id": "m1"}},
    }
    ctx = SimpleNamespace(
        radar_results=[{"status": "completed", "query": "lint"}],
        cards=SimpleNamespace(cards=cards), actor="user:alice", org="org",
        store=SimpleNamespace(get_machine=lambda _id: {
            "name": "alice-pc", "organization_id": "org", "owner_user_id": "alice"}),
    )
    evidence = ["[radar_search] result", "[skill_compare_own] result"]
    task = "레이더에서 lint 관련 스킬 찾아줘"
    answer = ag._radar_comparison_fallback(ctx, evidence, task)
    assert answer is not None
    assert "synthetic/catalog-only: lint — 동일 패키지 (기기 alice-pc)" in answer
    for repo in ("different/repo", ""):
        cards["comparison"]["repo"] = repo
        assert ag._radar_comparison_fallback(ctx, evidence, task) is None
    cards["comparison"]["repo"] = "synthetic/catalog-only"
    cards["catalog"]["repo"] = None
    assert ag._radar_comparison_fallback(ctx, evidence, task) is None


def test_failed_draft_keeps_catalog_only_comparison(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {
        "status": "completed", "query": "lint", "radar": {"items": []},
        "catalog": {"status": "completed", "items": [
            {"name": "lint", "asset_id": "asset-1", "version_id": "version-1",
             "source_ref": "a" * 40, "repo": "synthetic/catalog-only"},
        ]},
    }
    own_machine = next(m for m in store.list_machines(d["oid"], limit=1000)
                       if m.get("owner_user_id") == d["viewer"].removeprefix("user:"))
    comparison = {
        "status": "completed", "repo": "synthetic/catalog-only", "machine_id": own_machine["id"],
        "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
        "classification": "same_package"}],
    }
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/catalog-only", "machine_id": "m1"}},
    ]}  # fmt: skip
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="레이더에서 lint 관련 스킬 찾아줘",
        responses=[calls, "근거 없는 주장", "근거 없는 주장"],
        verdicts=[_verdict("unsupported_claim", "r1.items: 결과에 없는 항목입니다")],
    )
    assert run["status"] == "completed"
    assert "synthetic/catalog-only: lint — 동일 패키지" in msgs[-1]["content"]
    assert "근거 없는 주장" not in msgs[-1]["content"]
    assert any(e["payload"].get("category") == "server_search_fallback" for e in events)
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert bundle["status"] == "attached" and bundle["cards"]


def test_asset_repo_comes_from_the_github_import_url() -> None:
    from types import SimpleNamespace

    from agentcenter.runtime import skill_tools

    def repo(upstream: str, source_url: str = "") -> str | None:
        fake = SimpleNamespace(
            get_asset=lambda _id: {"upstream_id": upstream, "source_id": "s1"},
            get_source=lambda _id: {"source_url": source_url},
        )
        return skill_tools._asset_repo(fake, "a1")

    assert repo("https://github.com/org/pack#skill=skills/lint") == "org/pack"
    assert repo("", "https://github.com/org/my.repo.git") == "org/my.repo"
    assert repo("", "https://example.com/x.zip") is None


def test_failed_mixed_draft_uses_only_server_results(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {
        "status": "completed", "query": "lint",
        "radar": {"items": [{"repo": "synthetic/skills-pack"}]},
        "catalog": {"status": "completed", "items": []},
    }
    own_machine = next(m for m in store.list_machines(d["oid"], limit=1000)
                       if m.get("owner_user_id") == d["viewer"].removeprefix("user:"))
    comparison = {
        "status": "completed", "repo": "synthetic/skills-pack", "machine_id": own_machine["id"],
        "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
        "classification": "same_package"}],
    }
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/skills-pack", "machine_id": "m1"}},
    ]}  # fmt: skip
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="레이더에서 lint 관련 스킬 찾아줘",
        responses=[calls, "근거 없는 주장", "근거 없는 주장"],
        verdicts=[_verdict("unsupported_claim", "r1.items: 결과에 없는 항목입니다")],
    )
    assert run["status"] == "completed"
    assert "synthetic/skills-pack" in msgs[-1]["content"]
    assert "근거 없는 주장" not in msgs[-1]["content"]
    assert "확인된 검색과 비교 결과만" in msgs[-1]["content"]
    assert any(e["payload"].get("category") == "server_search_fallback" for e in events)
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert bundle["status"] == "attached"
    assert {card["kind"] for card in bundle["cards"]} == {"radar_repo", "candidate_comparison"}


def test_radar_asset_id_is_not_used_as_machine_id(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {
        "status": "completed", "query": "lint", "radar": {"items": []},
        "catalog": {"status": "completed", "items": [
            {"name": "lint", "asset_id": "asset-1", "version_id": "version-1"},
        ]},
    }
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    def unexpected(*_args):
        pytest.fail("asset ID must not be sent to machine comparison")
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", unexpected)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/skills-pack", "machine_id": "asset-1"}},
    ]}
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="lint 후보를 내 기기와 비교해줘",
        responses=[calls, "비교할 기기를 선택해 주세요."], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    assert "기기를 선택" in msgs[-1]["content"]
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert bundle["status"] == "attached"
    assert any(n["status"] == "machine_required" for n in bundle["notices"])
    assert all(n["status"] != "machine_not_found" for n in bundle["notices"])


def test_asset_guard_does_not_override_real_machine_ids(store: Store) -> None:
    from types import SimpleNamespace

    org = str(store.create_organization("collision")["id"])
    machine = store.create_machine(org, "pc")
    machine_id = str(machine["id"])
    ctx = SimpleNamespace(store=store, radar_results=[{
        "catalog": {"items": [{"asset_id": machine_id, "version_id": "version-1",
                               "source_ref": "a" * 40}]},
    }])
    assert not ag._is_radar_asset_id_as_machine(
        ctx, "skill_compare_own", {"machine_id": machine_id}
    )
    assert ag._is_radar_asset_id_as_machine(ctx, "skill_compare_own", {"machine_id": "version-1"})
    assert ag._is_radar_asset_id_as_machine(ctx, "skill_compare_own", {"machine_id": "a" * 40})
    assert not ag._is_radar_asset_id_as_machine(ctx, "skill_list_own", {"machine_id": "version-1"})


def test_resolved_asset_id_mistake_does_not_leave_stale_notice(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {"status": "completed", "query": "lint", "radar": {"items": []},
              "catalog": {"status": "completed", "items": [
                  {"name": "lint", "asset_id": "asset-1", "version_id": "version-1"}]}}
    comparison = {"status": "completed", "repo": "synthetic/skills-pack", "machine_id": "m1",
                  "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
                  "classification": "same_package"}]}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/skills-pack", "machine_id": "asset-1"}},
    ]}
    corrected = {"content": "", "tool_calls": [{"name": "skill_compare_own", "arguments": {
        "repo": "synthetic/skills-pack", "machine_id": "m1"}}]}
    _p, run, events, _msgs = _run(
        store, d, monkeypatch, who="viewer", task="lint 후보를 내 기기와 비교해줘",
        responses=[calls, corrected, "비교 결과입니다."], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert any(c["kind"] == "candidate_comparison" for c in bundle["cards"])
    assert all(n["status"] != "machine_required" for n in bundle["notices"])


def test_mixed_verified_count_answer_is_not_replaced(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {"status": "completed", "query": "lint",
              "radar": {"items": [{"repo": "synthetic/skills-pack"}]},
              "catalog": {"status": "completed", "items": []}}
    comparison = {"status": "completed", "repo": "synthetic/skills-pack", "machine_id": "m1",
                  "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
                  "classification": "same_package"}]}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/skills-pack", "machine_id": "m1"}},
    ]}
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="내 기기에 lint 스킬이 몇 개야?",
        responses=[calls, "설치된 스킬은 1개입니다."], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    assert msgs[-1]["content"] == "설치된 스킬은 1개입니다."
    assert not any(e["payload"].get("category") == "server_search_fallback" for e in events)


def test_radar_only_verified_count_is_not_replaced(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    search = {"status": "completed", "query": "lint",
              "radar": {"items": [{"repo": "synthetic/skills-pack"}]},
              "catalog": {"status": "completed", "items": []}}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="레이더에서 lint 스킬은 몇 개야?",
        responses=[_search("lint"), "후보 저장소는 1개입니다."], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    assert msgs[-1]["content"] == "후보 저장소는 1개입니다."
    assert not any(e["payload"].get("category") == "server_search" for e in events)


def test_radar_only_rejected_draft_uses_server_answer(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools
    d = _graph_world(store)
    search = {"status": "completed", "query": "code review", "radar": {"items": [
        {"repo": "synthetic/repo-a"}]}, "catalog": {"status": "completed", "items": []}}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task="코드 리뷰에 쓸 만한 스킬 추천해줘",
        responses=[_search("code review"), "레이더에서 synthetic/repo-a를 찾았습니다."],
        verdicts=[_verdict("unsupported_claim", "근거 부족")],
    )
    assert run["status"] == "completed" and "synthetic/repo-a" in msgs[-1]["content"]
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert bundle["status"] == "attached"


@pytest.mark.parametrize("task", [
    "레이더에서 lint 관련 스킬 찾아줘. 그리고 설치된 스킬 개수도 알려줘",
    "레이더에서 lint 관련 스킬 찾아서 내 기기와 비교해줘 그리고 개수 알려줘",
    "내 기기와 비교해줘",
])
def test_multi_part_radar_request_keeps_partial_answer(
    store: Store, monkeypatch, task: str
) -> None:
    from agentcenter.runtime import skill_tools
    d = _graph_world(store)
    machine = next(m for m in store.list_machines(d["oid"], limit=1000)
                   if m.get("owner_user_id") == d["viewer"].removeprefix("user:"))
    search = {"status": "completed", "query": "lint", "radar": {"items": [
        {"repo": "synthetic/repo-a"}]}, "catalog": {"status": "completed", "items": []}}
    comparison = {"status": "completed", "repo": "synthetic/repo-a", "machine_id": machine["id"],
                  "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
                  "classification": "same_package"}]}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/repo-a", "machine_id": machine["id"]}},
    ]}
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task=task,
        responses=[calls, "거짓 초안", "거짓 초안"],
        verdicts=[_verdict("unsupported_claim", "없는 근거")],
    )
    assert run["status"] == "completed"
    assert "확인된 검색과 비교 결과만" in msgs[-1]["content"]
    assert "동일 패키지" in msgs[-1]["content"] and "ga-pc" in msgs[-1]["content"]
    assert any(e["payload"].get("category") == "server_search_fallback" for e in events)


def test_server_notice_literals_stay_in_sync() -> None:
    from agentcenter.runtime import install_grounding
    root = Path(__file__).resolve().parents[3]
    ui = (root / "web/src/components/AgentChatbot.tsx").read_text(encoding="utf-8")
    for path, notice in [
        (Path(rr.__file__), "검색은 키워드 일치이며 의미 검색은 아닙니다."),
        (Path(rr.__file__), "함께 조회한 다른 결과도 아래 카드에 있습니다."),
        (Path(install_grounding.__file__), "함께 물으신 다른 내용은 따로 다시 질문해 주세요."),
    ]:
        assert notice in path.read_text(encoding="utf-8") and notice in ui


def test_unresolved_other_repo_is_named_in_notice(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools

    d = _graph_world(store)
    machine = next(m for m in store.list_machines(d["oid"], limit=1000)
                   if m.get("owner_user_id") == d["viewer"].removeprefix("user:"))
    search = {"status": "completed", "query": "lint", "radar": {"items": [
        {"repo": "synthetic/repo-b"}]}, "catalog": {"status": "completed", "items": [
        {"name": "lint", "asset_id": "asset-1", "version_id": "v1"}]}}
    comparison = {"status": "completed", "repo": "synthetic/repo-b", "machine_id": machine["id"],
                  "candidate_count": 1, "candidates": [{"skill_path": "lint", "folder_name": "lint",
                  "classification": "same_package"}]}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/repo-a", "machine_id": "asset-1"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/repo-b", "machine_id": machine["id"]}},
    ]}
    _p, run, events, _msgs = _run(
        store, d, monkeypatch, who="viewer", task="내 기기와 비교해줘",
        responses=[calls, "비교 결과입니다."], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert any(c["kind"] == "candidate_comparison" for c in bundle["cards"])
    assert {"tool": "skill_compare_own", "status": "machine_required",
            "reason": "synthetic/repo-a"} in bundle["notices"]


def test_undetermined_comparison_cannot_be_described_as_not_installed() -> None:
    cards = [{"kind": "candidate_comparison", "classification": "undetermined"}]
    assert ag._comparison_contradiction(
        "- 설치되지 않은 스킬: table (패키지 식별값이 없어 판단 불가)", cards
    )
    assert not ag._comparison_contradiction("- table: 패키지 식별값이 없어 판단 불가", cards)
    assert not ag._comparison_contradiction(
        "- 설치되지 않은 스킬: table (패키지 식별값이 없어 판단 불가)", []
    )


def test_model_cannot_mark_undetermined_comparison_uninstalled(store: Store, monkeypatch) -> None:
    from agentcenter.runtime import skill_tools
    d = _graph_world(store)
    machine = next(m for m in store.list_machines(d["oid"], limit=1000)
                   if m.get("owner_user_id") == d["viewer"].removeprefix("user:"))
    search = {"status": "completed", "query": "lint", "radar": {"items": [
        {"repo": "synthetic/repo-a"}]}, "catalog": {"status": "completed", "items": []}}
    comparison = {"status": "completed", "repo": "synthetic/repo-a", "machine_id": machine["id"],
                  "candidate_count": 1, "candidates": [{"skill_path": "table",
                  "folder_name": "table",
                  "classification": "undetermined"}]}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: search)
    monkeypatch.setitem(skill_tools._HANDLERS, "skill_compare_own", lambda *_: comparison)
    calls = {"content": "", "tool_calls": [
        {"name": "radar_search", "arguments": {"query": "lint"}},
        {"name": "skill_compare_own", "arguments": {
            "repo": "synthetic/repo-a", "machine_id": machine["id"]}},
    ]}
    bad = "- 설치되지 않은 스킬: table (패키지 식별값이 없어 판단 불가)"
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer",
        task="레이더에서 lint 관련 스킬 찾아서 내 기기와 비교해줘",
        responses=[calls, bad, bad], verdicts=[_verdict()],
    )
    assert run["status"] == "completed"
    assert "설치되지 않은 스킬" not in msgs[-1]["content"]
    assert "판단 불가" in msgs[-1]["content"]
    assert any(e["payload"].get("category") == "server_search_fallback" for e in events)


@pytest.mark.parametrize("task", [
    "레이더에서 lint 스킬 상태 알려줘",
    "레이더에서 lint 관련 스킬 찾아줘. 그리고 설치된 스킬 개수도 알려줘",
])
def test_rejected_radar_only_draft_keeps_candidates(store: Store, monkeypatch, task: str) -> None:
    from agentcenter.runtime import skill_tools
    d = _graph_world(store)
    result = {"status": "completed", "query": "lint", "radar": {"items": [
        {"repo": "synthetic/repo-a"}]}, "catalog": {"status": "completed", "items": []}}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: result)
    _p, run, events, msgs = _run(
        store, d, monkeypatch, who="viewer", task=task,
        responses=[_search("lint"), "레이더에서 synthetic/repo-a를 찾았습니다."],
        verdicts=[_verdict("unsupported_claim", "근거 부족")],
    )
    assert run["status"] == "completed"
    assert "synthetic/repo-a" in msgs[-1]["content"]
    assert "확인된 검색 결과만" in msgs[-1]["content"]
    assert any(e["payload"].get("category") == "server_search_fallback" for e in events)
    [bundle] = [e["payload"] for e in events if e["type"] == sc.EVENT_TYPE]
    assert bundle["status"] == "attached" and len(bundle["cards"]) == 1
    assert "다른 요청은 별도로" in " ".join(bundle["answer_notices"])


@pytest.mark.parametrize(("task", "answer"), [
    ("How many lint skills are in the radar?", "There is 1 candidate repository."),
    ("레이더에서 lint 스킬은 몇 개야?",
     "후보 저장소는 1개입니다. " + "확인된 검색 결과입니다. " * 20),
])
def test_verified_radar_count_answer_is_not_overwritten(
    store: Store, monkeypatch, task: str, answer: str
) -> None:
    from agentcenter.runtime import skill_tools
    d = _graph_world(store)
    result = {"status": "completed", "query": "lint", "radar": {"items": [
        {"repo": "synthetic/repo-a"}]}, "catalog": {"status": "completed", "items": []}}
    monkeypatch.setitem(skill_tools._HANDLERS, "radar_search", lambda *_: result)
    _p, run, events, msgs = _run(store, d, monkeypatch, who="viewer", task=task,
                                 responses=[_search("lint"), answer], verdicts=[_verdict()])
    assert run["status"] == "completed" and msgs[-1]["content"] == answer
    assert not any(e["payload"].get("category") == "server_search" for e in events)


def test_server_sentences_are_structured_without_literal_lists() -> None:
    from agentcenter.runtime import install_grounding
    card = {"display": "verified_installed", "observed_at": "2026-12-14T00:00:00+00:00",
            "planned_folder_name": "demo", "machine_id": "m", "source_id": "codex"}
    answer = install_grounding.summary([card], [], machine_names={"m": "pc"},
                                       other_cards=False, other_evidence=False)
    lines = sc.server_answer_notices(answer)
    assert "조회한 최근 요청 1건 중 설치 완료가 확인된 요청은 1건입니다." in lines
    assert any(line.startswith("동의·검사·라이선스 정보는") for line in lines)
    generated = rr.search_answer([{"status": "error"}], [], other_cards=False)
    assert "지금은 레이더를 조회할 수 없습니다. 잠시 후 다시 시도해 주세요." in (
        sc.server_answer_notices(generated)
    )
    future = "새로 추가된 서버 안내 문장입니다."
    updated = answer.replace("\n근거:", "\n" + future + "\n근거:")
    assert sc.server_answer_notices(updated)[-1] == future
    assert all(not line.startswith("-") for line in lines)


def test_undetermined_comparison_guard_handles_phrasing_without_cross_candidate_mixup() -> None:
    uncertain = {"kind": "candidate_comparison", "classification": "undetermined",
                 "folder_name": "table"}
    for text in (
        "설치되지 않은 스킬: table\n패키지 식별값이 없어 판단 불가",
        "설치본이 없고 식별값이 없어 판단 불가",
        "not present (undetermined)",
        "설치 안 됨 (판단 불가)",
    ):
        assert ag._comparison_contradiction(text, [uncertain])
    certain = {"kind": "candidate_comparison", "classification": "not_installed",
               "folder_name": "table"}
    other = {"kind": "candidate_comparison", "classification": "undetermined",
             "folder_name": "panel"}
    assert not ag._comparison_contradiction("- table: 미설치 / panel: 판단 불가", [certain, other])
    # Same folder on two machines has conflicting classifications: do not guess.
    assert not ag._comparison_contradiction("- table: 미설치", [certain, uncertain])
