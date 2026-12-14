"""Ordering.swift + ProviderVisibility.swift + Sparkline.swift 포팅 (spec 011).

- ProviderFamilies: 같은 회사가 파는/과금하는 프로바이더를 하나의 그룹으로
  (Google AI 패밀리). 그룹의 plan·월 가격은 billingProvider 행에서 읽는다.
- RowOrdering: HUD 행 순서 — 사용자가 드래그한 커스텀 순서가 우선,
  나머지는 기본 순서 뒤에 이름순으로.
- ProviderVisibility: 숨긴 provider 행 필터링.
- SparklineSeries: 주간 행 판별·다운샘플·0-1 정규화.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from functools import cmp_to_key
from typing import TypeVar

T = TypeVar("T", bound=Hashable)

_INF = 1 << 60  # Swift Int.max 대용 — 정렬 키의 "목록에 없음" 값


def _base_id(provider_id: str) -> str:
    """ "codex@work" → "codex" — 프로필 인스턴스의 base id."""
    return provider_id.split("@", 1)[0]


@dataclass(frozen=True)
class ProviderFamily:
    """같은 구독으로 묶이는 프로바이더 그룹."""

    id: str
    name: str
    billing_provider: str
    members: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"group:{self.id}"


class ProviderFamilies:
    """등록된 패밀리 카탈로그 — 현재 Google AI 1종."""

    google = ProviderFamily(
        id="google",
        name="Google AI",
        billing_provider="antigravity",
        members=(
            "antigravity",
            "gemini",
            "gemini-app",
            "google-ai-credits",
            "gemini-api",
            "vertex",
        ),
    )

    all: tuple[ProviderFamily, ...] = (google,)

    @staticmethod
    def family(provider_id: str) -> ProviderFamily | None:
        """행 id("gemini" 또는 "gemini@work")의 소속 패밀리."""
        base = _base_id(provider_id)
        for f in ProviderFamilies.all:
            if base in f.members:
                return f
        return None


class RowOrdering:
    """HUD 행 정렬 — 커스텀 순서 > 기본 순서 > 이름."""

    @staticmethod
    def unit_key(provider_id: str) -> str:
        """정렬 단위 키 — 패밀리 멤버는 "group:<id>", 아니면 행 id 그대로."""
        fam = ProviderFamilies.family(provider_id)
        return fam.key if fam else provider_id

    @staticmethod
    def sort(
        ids: list[str],
        default_order: list[str],
        custom: list[str],
        *,
        name: Callable[[str], str] | None = None,
    ) -> list[str]:
        """Swift RowOrdering.sort 포팅 — 쌍별 비교자를 cmp_to_key로 재현.

        다른 정렬 단위끼리는 (custom 내 위치, 단위 기본 위치, 단위 이름, 단위 키)
        순으로, 같은 단위(패밀리 그룹) 안에서는 (custom 내 위치, 멤버 기본
        위치, 행 이름) 순으로 비교한다."""
        name_fn = name or (lambda x: x)

        def idx(lst: list[str], k: str) -> int:
            try:
                return lst.index(k)
            except ValueError:
                return _INF

        def unit_default(unit: str) -> int:
            for f in ProviderFamilies.all:
                if f.key == unit:
                    positions = [idx(default_order, m) for m in f.members]
                    return min(positions) if positions else _INF
            return idx(default_order, _base_id(unit))

        def member_default(pid: str) -> int:
            fam = ProviderFamilies.family(pid)
            if fam is None:
                return 0
            try:
                return fam.members.index(_base_id(pid))
            except ValueError:
                return _INF

        def unit_name(unit: str) -> str:
            """정렬 단위의 표시 이름 — 패밀리는 패밀리명, 단일 행은 그 행 이름.

            단위 비교 키는 반드시 "단위"의 함수여야 한다 — 행 이름을 그대로
            쓰면 같은 단위의 서로 다른 멤버가 단위 비교에서 다른 키를 가져
            비교자 추이성이 깨진다(입력 순열에 따라 결과가 달라지는 Swift
            원본 결함)."""
            for f in ProviderFamilies.all:
                if f.key == unit:
                    return f.name
            return name_fn(unit)

        def cmp(a: str, b: str) -> int:
            ua, ub = RowOrdering.unit_key(a), RowOrdering.unit_key(b)
            if ua != ub:
                # 단위 간 비교 — 모두 단위 키의 함수라 추이적이다.
                ka = (idx(custom, ua), unit_default(ua), unit_name(ua), ua)
                kb = (idx(custom, ub), unit_default(ub), unit_name(ub), ub)
            else:
                # 같은 단위(패밀리 그룹) 안 — 멤버 기본 순서 → 행 이름.
                # 4번째 원소는 타입 통일용 상수 — 동률은 안정 정렬에 맡긴다.
                ka = (idx(custom, a), member_default(a), name_fn(a), "")
                kb = (idx(custom, b), member_default(b), name_fn(b), "")
            return (ka > kb) - (ka < kb)

        return sorted(ids, key=cmp_to_key(cmp))

    @staticmethod
    def moved(keys: list[str], key: str, to_index: int) -> list[str]:
        """keys에서 key를 빼 to_index 위치(클램프)에 삽입. 없으면 원본 반환."""
        if key not in keys:
            return list(keys)
        out = [k for k in keys if k != key]
        index = max(0, min(to_index, len(out)))
        out.insert(index, key)
        return out

    @staticmethod
    def drop_index(dragged_mid: float, other_mids: Iterable[float]) -> int:
        """드래그 중 새 위치: 다른 항목 중간점이 드래그 중간점보다 위에 있는 수."""
        return sum(1 for m in other_mids if m < dragged_mid)

    @staticmethod
    def merge(custom: list[str], scope_new_order: list[str]) -> list[str]:
        """한 스코프의 새 순서를 커스텀 목록에 병합 — 다른 스코프 항목 유지."""
        s = set(scope_new_order)
        return list(scope_new_order) + [k for k in custom if k not in s]


class ProviderVisibility:
    """숨긴 provider 행 필터 — ids에서 hidden을 제외."""

    @staticmethod
    def visible(ids: Iterable[T], hidden: set[T]) -> list[T]:
        return [i for i in ids if i not in hidden]

    @staticmethod
    def hiding(provider_id: T, hidden: set[T]) -> set[T]:
        return hidden | {provider_id}

    @staticmethod
    def showing(provider_id: T, hidden: set[T]) -> set[T]:
        return hidden - {provider_id}

    @staticmethod
    def visible_members(members: list[str], hidden: set[str]) -> list[str]:
        """패밀리 멤버 개별 숨김 — 전부 숨겨지면 그룹 자체가 사라진다."""
        return ProviderVisibility.visible(members, hidden)


class SparklineSeries:
    """스파크라인용 시계열 — 주간 판별·다운샘플·정규화."""

    @staticmethod
    def is_weekly(label: str, window_seconds: float | None) -> bool:
        u = label.upper()
        if "7D" in u or "WEEK" in u or "주간" in u or "WEEKLY" in u:
            return True
        if window_seconds is not None and 6 * 86_400 <= window_seconds <= 8 * 86_400:
            return True
        return False

    @staticmethod
    def downsample(values: list[float], cap: int = 28) -> list[float]:
        """최대 cap개 포인트 — 첫·마지막 샘플은 항상 보존."""
        if cap <= 2 or len(values) <= cap:
            return list(values)
        last = len(values) - 1
        out = [values[0]]
        for i in range(1, cap - 1):
            idx = int(math.floor(i * last / (cap - 1) + 0.5))  # Swift round() 포팅
            out.append(values[min(last, max(1, idx))])
        out.append(values[last])
        return out

    @staticmethod
    def normalize(values: list[float]) -> list[float]:
        """0-1 매핑 — 단일/상수 시리즈는 0.5 평탄선(제자리 표시)."""
        pts = SparklineSeries.downsample(values)
        if not pts:
            return []
        lo = min(pts)
        hi = max(pts)
        if len(pts) == 1 or hi - lo < 1e-9:
            return [0.5] * len(pts)
        return [(v - lo) / (hi - lo) for v in pts]
