"""pc_config 단위 테스트 — config 클라이언트 검증·영속화·fail-safe.

contracts/collector-config.md §수집기 측 동작 검증:
- 로컬 스키마 재검증(필드별 기본값 대체, 범위 클램프)
- 마지막 정상본 pc-config.json 영속화·재기동 복원
- fetch/파싱 실패 시 마지막 정상본 유지
- version 변경 감지 → on_change 콜백
- AGENTCENTER_CONFIG_DISABLED=1 채널 비활성
"""

from __future__ import annotations

import json

import connector.pc_config as pc


class FakeHTTP:
    """get_json만 구현하는 CollectorHTTP 호환 fake — 응답 큐 방식."""

    def __init__(self, responses: list[object]):
        self._responses = list(responses)
        self.calls: list[str] = []

    def get_json(self, path: str):
        self.calls.append(path)
        if not self._responses:
            return None
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _server_doc(version: int = 1, **config_over) -> dict:
    config = pc.default_config()
    config.update(config_over)
    return {"version": version, "config": config, "updated_at": "2026-12-04T07:00:00Z"}


# ---------------------------------------------------------------------------
# normalize_config — 필드별 검증·클램프·기본값
# ---------------------------------------------------------------------------


def test_normalize_defaults_on_garbage():
    cfg = pc.normalize_config(None)
    assert cfg["poll_seconds"] == 30
    assert cfg["heartbeat_seconds"] == 60
    assert all(cfg["sources"].values())
    assert pc.normalize_config("not-a-dict") == cfg


def test_normalize_clamps_and_drops_unknown():
    cfg = pc.normalize_config(
        {
            "poll_seconds": 99999,
            "heartbeat_seconds": 1,
            "sources": {"claude": False, "unknown_tool": True, "codex": "yes"},
            "skill_actions": {"enabled": False},
            "mystery": 1,
        }
    )
    assert cfg["poll_seconds"] == 3600
    assert cfg["heartbeat_seconds"] == 10
    assert cfg["sources"]["claude"] is False
    assert cfg["sources"]["codex"] is True  # 비-bool → 기본값
    assert "unknown_tool" not in cfg["sources"]
    assert cfg["skill_actions"] == {"enabled": False}
    assert "mystery" not in cfg


# ---------------------------------------------------------------------------
# fetch_once — 적용·영속화·변경 감지
# ---------------------------------------------------------------------------


def test_fetch_once_applies_and_persists(tmp_path):
    http = FakeHTTP([_server_doc(3, poll_seconds=45)])
    changes: list[dict] = []
    client = pc.PcConfigClient(http, config_dir=tmp_path, on_change=changes.append)
    assert client.fetch_once() is True
    assert client.current["version"] == 3
    assert client.current["config"]["poll_seconds"] == 45
    assert len(changes) == 1
    # 영속본 존재 — 재기동 복원 경로
    persisted = pc.load_persisted_document(tmp_path)
    assert persisted is not None
    assert persisted["version"] == 3
    assert persisted["config"]["poll_seconds"] == 45
    # 동일 version+내용 재조회는 변경 아님
    http._responses.append(_server_doc(3, poll_seconds=45))
    assert client.fetch_once() is False
    assert len(changes) == 1


def test_fetch_once_version_bump_triggers_callback(tmp_path):
    http = FakeHTTP([_server_doc(1), _server_doc(2, sources={"claude": False})])
    changes: list[dict] = []
    client = pc.PcConfigClient(http, config_dir=tmp_path, on_change=changes.append)
    assert client.fetch_once() is True
    assert client.fetch_once() is True
    assert len(changes) == 2
    assert client.current["config"]["sources"]["claude"] is False


def test_fetch_failure_keeps_last_good(tmp_path):
    good = _server_doc(5, poll_seconds=77)
    http = FakeHTTP([good, None, {"config": "broken"}, {"version": 6}])
    client = pc.PcConfigClient(http, config_dir=tmp_path)
    assert client.fetch_once() is True
    # 네트워크 실패(None) → 마지막 정상본 유지
    assert client.fetch_once() is False
    assert client.current["version"] == 5
    # 문서 전체 깨짐(config 비객체) → 유지
    assert client.fetch_once() is False
    assert client.current["config"]["poll_seconds"] == 77
    # config 키 자체가 없는 응답 → 유지
    assert client.fetch_once() is False
    assert client.current["version"] == 5


def test_field_level_fallback_on_partial_bad_config(tmp_path):
    """poll_seconds만 깨지고 sources는 정상 — 필드별 대체, 문서는 적용."""
    doc = {
        "version": 2,
        "config": {
            "poll_seconds": "not-a-number",
            "sources": {"gemini": False},
        },
    }
    http = FakeHTTP([doc])
    client = pc.PcConfigClient(http, config_dir=tmp_path)
    assert client.fetch_once() is True
    cfg = client.current["config"]
    assert cfg["poll_seconds"] == 30  # 깨진 필드만 기본값
    assert cfg["sources"]["gemini"] is False
    assert cfg["sources"]["claude"] is True


def test_restart_restores_persisted_config(tmp_path):
    """서버 불능 상태 재기동 — 영속본이 마지막 정상 config로 사용된다."""
    http1 = FakeHTTP([_server_doc(7, heartbeat_seconds=120)])
    client1 = pc.PcConfigClient(http1, config_dir=tmp_path)
    client1.fetch_once()
    # 새 클라이언트(재기동 시뮬레이션) — http는 실패만 반환
    http2 = FakeHTTP([None, None])
    client2 = pc.PcConfigClient(http2, config_dir=tmp_path)
    assert client2.current["version"] == 7
    assert client2.current["config"]["heartbeat_seconds"] == 120
    assert client2.fetch_once() is False
    assert client2.current["version"] == 7


def test_corrupt_persisted_file_falls_back_to_default(tmp_path):
    (tmp_path / pc.CONFIG_FILENAME).write_text("{not json", encoding="utf-8")
    client = pc.PcConfigClient(FakeHTTP([]), config_dir=tmp_path)
    assert client.current["version"] == 0
    assert client.current["config"]["poll_seconds"] == 30
    # config가 dict가 아닌 영속본도 기본값
    (tmp_path / pc.CONFIG_FILENAME).write_text(
        json.dumps({"version": 9, "config": "bad"}), encoding="utf-8"
    )
    client2 = pc.PcConfigClient(FakeHTTP([]), config_dir=tmp_path)
    assert client2.current["version"] == 0


def test_disabled_env_skips_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv(pc.DISABLED_ENV, "1")
    http = FakeHTTP([_server_doc(3)])
    client = pc.PcConfigClient(http, config_dir=tmp_path)
    assert client.disabled is True
    assert client.fetch_once() is False
    assert http.calls == []  # 네트워크를 타지 않는다
    assert client.current["version"] == 0


def test_explicit_disabled_flag_overrides_env(tmp_path, monkeypatch):
    monkeypatch.delenv(pc.DISABLED_ENV, raising=False)
    http = FakeHTTP([_server_doc(1)])
    client = pc.PcConfigClient(http, config_dir=tmp_path, disabled=True)
    assert client.fetch_once() is False
    assert http.calls == []


def test_on_change_callback_failure_does_not_break_client(tmp_path):
    def _boom(_doc):
        raise RuntimeError("callback exploded")

    http = FakeHTTP([_server_doc(1), _server_doc(2)])
    client = pc.PcConfigClient(http, config_dir=tmp_path, on_change=_boom)
    assert client.fetch_once() is True  # 예외가 밖으로 새지 않는다
    assert client.fetch_once() is True
    assert client.current["version"] == 2


def test_config_poll_seconds_env(monkeypatch):
    monkeypatch.delenv(pc.CONFIG_SECONDS_ENV, raising=False)
    assert pc.config_poll_seconds() == 300.0
    monkeypatch.setenv(pc.CONFIG_SECONDS_ENV, "60")
    assert pc.config_poll_seconds() == 60.0
    monkeypatch.setenv(pc.CONFIG_SECONDS_ENV, "bogus")
    assert pc.config_poll_seconds() == 300.0
    monkeypatch.setenv(pc.CONFIG_SECONDS_ENV, "1")
    assert pc.config_poll_seconds() == 10.0  # 하한


def test_load_persisted_document_missing(tmp_path):
    assert pc.load_persisted_document(tmp_path) is None
