"""spec 013 T008 — _rate_hit 인메모리 레이트리밋 LRU 상한 회귀.

이전 정리 로직은 1시간 idle 엔트리만 지워, 고유 key를 계속 찍는 트래픽이
_rl_hits를 무한히 키울 수 있었다. 이제 최근 사용 순 LRU로 상한(1000)을
유지하고 가장 오래된 키부터 제거한다.
"""

from __future__ import annotations

from agentcenter.api.appctx import build_app_context
from agentcenter.config import Settings


def _ctx():
    return build_app_context(store=None, settings=Settings(mode="debug"))


def test_rate_hit_evicts_least_recently_used_beyond_cap() -> None:
    ctx = _ctx()
    hit = ctx._rate_hit
    # 상한(1000)까지 채운다 — 모두 window 내 1회 hit.
    for i in range(1000):
        assert hit("scope", f"k{i}", 60.0, 100) is False
    # 1001번째 키 삽입 → 가장 오래된 키(k0)가 제거돼야 한다.
    assert hit("scope", "k1000", 60.0, 100) is False

    # k0가 제거됐다면 이번 hit은 첫 카운트 — max_hits=1에서 아직 False.
    # 제거되지 않았다면 기존 hit이 남아 limit에 걸려 True가 된다.
    assert hit("scope", "k0", 60.0, 1) is False
    # k999는 최근 사용이라 남아 있어야 한다 — 기존 1 hit이 window 내라 True.
    assert hit("scope", "k999", 60.0, 1) is True
