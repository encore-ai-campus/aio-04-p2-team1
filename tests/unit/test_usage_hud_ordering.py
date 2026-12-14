"""spec 011 T004 — Ordering.swift/ProviderVisibility.swift/Sparkline.swift
포팅 단위 테스트."""

from __future__ import annotations

import pytest

from agentcenter.services.usage_hud.ordering import (
    ProviderFamilies,
    ProviderVisibility,
    RowOrdering,
    SparklineSeries,
)

# ---------- ProviderFamilies ----------


def test_google_family_members() -> None:
    assert ProviderFamilies.google.id == "google"
    assert ProviderFamilies.google.billing_provider == "antigravity"
    assert ProviderFamilies.google.key == "group:google"
    assert "gemini" in ProviderFamilies.google.members
    assert "vertex" in ProviderFamilies.google.members


def test_family_of_base_and_profile() -> None:
    assert ProviderFamilies.family("gemini") is ProviderFamilies.google
    assert ProviderFamilies.family("gemini@work") is ProviderFamilies.google
    assert ProviderFamilies.family("vertex") is ProviderFamilies.google
    assert ProviderFamilies.family("claude") is None
    assert ProviderFamilies.family("claude@work") is None


def test_unit_key() -> None:
    assert RowOrdering.unit_key("gemini") == "group:google"
    assert RowOrdering.unit_key("antigravity@personal") == "group:google"
    assert RowOrdering.unit_key("claude") == "claude"
    assert RowOrdering.unit_key("codex@work") == "codex@work"


# ---------- RowOrdering.sort ----------


def test_sort_custom_order_wins() -> None:
    ids = ["claude", "codex", "gemini"]
    out = RowOrdering.sort(ids, ["claude", "codex", "gemini"], ["codex", "claude", "gemini"])
    assert out == ["codex", "claude", "gemini"]


def test_sort_default_order_without_custom() -> None:
    ids = ["gemini", "codex", "claude"]
    out = RowOrdering.sort(ids, ["claude", "codex", "gemini"], [])
    # claude(0) < codex(1) < google 그룹(gemini가 default 2번)
    assert out == ["claude", "codex", "gemini"]


def test_sort_unknown_ids_keep_default_tail() -> None:
    # default_order에 없는 id는 Int.max → 뒤로.
    ids = ["zzz", "claude"]
    out = RowOrdering.sort(ids, ["claude"], [])
    assert out == ["claude", "zzz"]


def test_sort_family_members_inside_group() -> None:
    # 같은 그룹 안에서는 members 기본 순서(antigravity < gemini < ...).
    ids = ["gemini", "antigravity", "claude"]
    default = ["claude", "gemini", "antigravity"]
    out = RowOrdering.sort(ids, default, [])
    # claude unit_default=0, google unit_default=min(gemini=1, antigravity=2)=1
    assert out == ["claude", "antigravity", "gemini"]


def test_sort_group_key_in_custom() -> None:
    # custom에 "group:google"가 있으면 그룹 전체가 그 위치로 간다.
    ids = ["claude", "gemini", "antigravity"]
    default = ["claude", "gemini", "antigravity"]
    out = RowOrdering.sort(ids, default, ["group:google", "claude"])
    assert out == ["antigravity", "gemini", "claude"]


def test_sort_name_tiebreak() -> None:
    # custom·default 모두에 없는 두 행은 이름순.
    ids = ["bbb", "aaa"]
    out = RowOrdering.sort(ids, [], [], name=lambda x: x.upper())
    assert out == ["aaa", "bbb"]


def test_sort_does_not_mutate_input() -> None:
    ids = ["b", "a"]
    RowOrdering.sort(ids, [], [])
    assert ids == ["b", "a"]


def test_sort_permutation_invariant() -> None:
    """비교자는 추이적이어야 한다 — 같은 집합의 모든 입력 순열에 같은
    정렬 결과가 나와야 한다(행 이름을 단위 비교에 쓰던 Swift 원본 결함의
    회귀 방지)."""
    import itertools

    ids = ["antigravity", "gemini", "x"]
    names = {"antigravity": "Zed", "gemini": "Alpha", "x": "Mike"}
    default = ["x", "gemini", "antigravity"]
    results = {
        tuple(RowOrdering.sort(list(p), default, [], name=lambda i: names[i]))
        for p in itertools.permutations(ids)
    }
    assert len(results) == 1
    # x는 default 0번, google 그룹은 멤버 최솟값(gemini=1) → x가 먼저.
    # 그룹 안은 members 순서(antigravity < gemini).
    assert results.pop() == ("x", "antigravity", "gemini")


# ---------- moved / dropIndex / merge ----------


@pytest.mark.parametrize(
    ("keys", "key", "idx", "expected"),
    [
        (["a", "b", "c"], "a", 2, ["b", "c", "a"]),
        (["a", "b", "c"], "c", 0, ["c", "a", "b"]),
        (["a", "b", "c"], "b", 99, ["a", "c", "b"]),  # 클램프
        (["a", "b", "c"], "b", -5, ["b", "a", "c"]),  # 클램프
        (["a", "b"], "zzz", 0, ["a", "b"]),  # 없는 키 → 원본
    ],
)
def test_moved(keys: list[str], key: str, idx: int, expected: list[str]) -> None:
    assert RowOrdering.moved(keys, key, idx) == expected


def test_drop_index() -> None:
    assert RowOrdering.drop_index(5.0, [1.0, 3.0, 7.0, 9.0]) == 2
    assert RowOrdering.drop_index(0.0, [1.0, 2.0]) == 0
    assert RowOrdering.drop_index(100.0, [1.0, 2.0]) == 2


def test_merge_keeps_other_scopes() -> None:
    custom = ["x", "a", "b", "y"]
    out = RowOrdering.merge(custom, ["b", "a"])
    assert out == ["b", "a", "x", "y"]


# ---------- ProviderVisibility ----------


def test_visible_filters_hidden() -> None:
    assert ProviderVisibility.visible(["a", "b", "c"], {"b"}) == ["a", "c"]


def test_hiding_showing_roundtrip() -> None:
    hidden: set[str] = set()
    hidden = ProviderVisibility.hiding("claude", hidden)
    assert hidden == {"claude"}
    hidden = ProviderVisibility.showing("claude", hidden)
    assert hidden == set()


def test_visible_members() -> None:
    members = ["antigravity", "gemini", "vertex"]
    assert ProviderVisibility.visible_members(members, {"gemini"}) == [
        "antigravity",
        "vertex",
    ]
    assert ProviderVisibility.visible_members(members, set(members)) == []


# ---------- SparklineSeries ----------


@pytest.mark.parametrize(
    ("label", "seconds", "expected"),
    [
        ("7D", None, True),
        ("Weekly", None, True),
        ("주간", None, True),
        ("WEEKLY LIMIT", None, True),
        ("5H", None, False),
        ("PRO", 6 * 86_400, True),
        ("PRO", 7 * 86_400, True),
        ("PRO", 8 * 86_400, True),
        ("PRO", 5 * 86_400, False),
        ("PRO", 9 * 86_400, False),
        ("PRO", None, False),
        ("1D", 86_400, False),
    ],
)
def test_is_weekly(label: str, seconds: float | None, expected: bool) -> None:
    assert SparklineSeries.is_weekly(label, seconds) is expected


def test_downsample_passthrough() -> None:
    values = [float(i) for i in range(10)]
    assert SparklineSeries.downsample(values, cap=28) == values
    assert SparklineSeries.downsample(values, cap=10) == values
    assert SparklineSeries.downsample(values, cap=2) == values  # cap<=2 → 원본


def test_downsample_preserves_endpoints_and_length() -> None:
    values = [float(i * i) for i in range(100)]
    out = SparklineSeries.downsample(values, cap=28)
    assert len(out) == 28
    assert out[0] == values[0]
    assert out[-1] == values[-1]
    # i=1 → round(1*99/27)=round(3.667)=4 → values[4]=16
    assert out[1] == values[4]


def test_downsample_half_boundary_rounds_away_from_zero() -> None:
    # len=7, cap=5 → i*last/(cap-1): 1.5, 3.0, 4.5 → Swift round()와 동일하게
    # .5는 0에서 멀어지는 쪽(2, 3, 5)으로 간다.
    values = [float(i) for i in range(7)]
    out = SparklineSeries.downsample(values, cap=5)
    assert out == [values[0], values[2], values[3], values[5], values[6]]


def test_normalize_linear() -> None:
    out = SparklineSeries.normalize([0.0, 5.0, 10.0])
    assert out == [0.0, 0.5, 1.0]


def test_normalize_flat_is_midline() -> None:
    assert SparklineSeries.normalize([7.0, 7.0, 7.0]) == [0.5, 0.5, 0.5]


def test_normalize_single_and_empty() -> None:
    assert SparklineSeries.normalize([3.0]) == [0.5]
    assert SparklineSeries.normalize([]) == []
