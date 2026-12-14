"""pc_collector config 채널 클라이언트 — spec 009 US2.

``GET /api/v1/connectors/self/config``를 ``AGENTCENTER_PC_CONFIG_SECONDS``
(기본 300초) 주기로 폴링해 조직 config 문서를 받아 로컬 스키마로
재검증·영속화한다. contracts/collector-config.md가 유일한 스키마 기준이며
서버 측 ``src/agentcenter/services/collector_config.py``와 같은 규칙을
따른다 — connector는 별도 배포 단위라 agentcenter 패키지를 import하지
않고 규칙을 미러한다(한쪽을 바꾸면 다른 쪽도 맞출 것).

fail-safe 계약:

- 필드 단위 재검증 — 깨진 필드만 기본값으로 대체한다.
- 응답 문서 전체가 깨지면(비JSON·config 비객체) 마지막 정상본을 유지한다.
- 마지막 정상본을 ``<config_dir>/pc-config.json``에 tmp+rename으로
  원자적 영속화한다 — 서버 불능·재기동 후에도 사용한다.
- ``AGENTCENTER_CONFIG_DISABLED=1``이면 채널을 완전히 끈다 — 영속본만
  사용하고 네트워크 조회를 하지 않는다.

로그에는 토큰·응답 원문을 남기지 않는다.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("agentcenter.pc_config")

# ---- 계약 스키마 미러 (services/collector_config.py와 동일 값) ----

KNOWN_SOURCES: tuple[str, ...] = ("claude", "codex", "gemini", "devin", "local_agent")

POLL_SECONDS_MIN = 10
POLL_SECONDS_MAX = 3600
DEFAULT_POLL_SECONDS = 30
DEFAULT_HEARTBEAT_SECONDS = 60
DEFAULT_MIN_AGENT_VERSION = "0.1.0"
_MIN_AGENT_VERSION_MAX_LEN = 64

CONFIG_FILENAME = "pc-config.json"
CONFIG_PATH_ENV = "AGENTCENTER_PC_CONFIG_DIR"
CONFIG_SECONDS_ENV = "AGENTCENTER_PC_CONFIG_SECONDS"
DISABLED_ENV = "AGENTCENTER_CONFIG_DISABLED"
DEFAULT_CONFIG_SECONDS = 300.0

# version 변경·config 내용 변경 시 호출 — 인자: {"version","config","updated_at"}
ChangeCallback = Callable[[dict[str, Any]], None]


def config_disabled() -> bool:
    """AGENTCENTER_CONFIG_DISABLED=1 계열이면 True — 채널 완전 비활성."""
    return os.environ.get(DISABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def default_config() -> dict[str, Any]:
    """모든 소스 enabled인 기본 config — 영속본도 서버 응답도 없을 때."""
    return normalize_config(None)


def normalize_config(raw: Any) -> dict[str, Any]:
    """임의 입력을 계약 스키마의 정규화본으로 변환한다(필드별 fail-safe).

    서버 측 services/collector_config.normalize_config와 동일 규칙 —
    알려진 키만 취하고 범위 밖 값은 클램프, 깨진 필드는 기본값 대체."""
    src = raw if isinstance(raw, dict) else {}

    sources_raw = src.get("sources")
    sources: dict[str, bool] = {}
    for name in KNOWN_SOURCES:
        v = sources_raw.get(name) if isinstance(sources_raw, dict) else None
        sources[name] = v if isinstance(v, bool) else True

    skill_raw = src.get("skill_actions")
    skill_enabled_raw = skill_raw.get("enabled") if isinstance(skill_raw, dict) else None
    skill_actions = {"enabled": skill_enabled_raw if isinstance(skill_enabled_raw, bool) else True}

    # spec 011 — usage HUD 리포터. 서버가 키를 내려보내지 않아도 기본 활성.
    hud_raw = src.get("usage_hud")
    hud_enabled_raw = hud_raw.get("enabled") if isinstance(hud_raw, dict) else None
    usage_hud = {"enabled": hud_enabled_raw if isinstance(hud_enabled_raw, bool) else True}

    min_ver = src.get("min_agent_version")
    if not isinstance(min_ver, str) or not min_ver.strip():
        min_agent_version = DEFAULT_MIN_AGENT_VERSION
    else:
        min_agent_version = min_ver.strip()[:_MIN_AGENT_VERSION_MAX_LEN]

    return {
        "min_agent_version": min_agent_version,
        "sources": sources,
        "poll_seconds": _clamp_seconds(src.get("poll_seconds"), DEFAULT_POLL_SECONDS),
        "heartbeat_seconds": _clamp_seconds(
            src.get("heartbeat_seconds"), DEFAULT_HEARTBEAT_SECONDS
        ),
        "skill_actions": skill_actions,
        "usage_hud": usage_hud,
    }


def _clamp_seconds(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(min(POLL_SECONDS_MAX, max(POLL_SECONDS_MIN, int(value))))


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load_persisted_document(config_dir: Path) -> dict[str, Any] | None:
    """영속본 pc-config.json을 읽어 정규화된 문서로 반환 — 없거나 깨지면 None.

    --status 등 네트워크 없이 마지막 정상본을 보여주는 경로가 쓴다."""
    try:
        data = json.loads((Path(config_dir) / CONFIG_FILENAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    raw_cfg = data.get("config")
    if not isinstance(raw_cfg, dict):
        return None
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    return {
        "version": max(0, version),
        "config": normalize_config(raw_cfg),
        "updated_at": data.get("updated_at"),
        "fetched_at": data.get("fetched_at"),
    }


class PcConfigClient:
    """self/config 폴링 + 검증 + 영속화 + 변경 감지.

    ``http``는 ``CollectorHTTP`` 또는 ``get_json(path)`` 호환 객체.
    ``on_change``는 version 증가 또는 정규화 config 내용이 바뀐 최초
    적용 시 1회 호출된다(매 폴링마다가 아님)."""

    def __init__(
        self,
        http: Any,
        *,
        config_dir: Path,
        on_change: ChangeCallback | None = None,
        disabled: bool | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._dir = Path(config_dir)
        self._path = self._dir / CONFIG_FILENAME
        self._on_change = on_change
        self._clock = clock
        self._disabled = config_disabled() if disabled is None else disabled
        self._version = 0
        self._config = default_config()
        self._updated_at: str | None = None
        persisted = load_persisted_document(self._dir)
        if persisted is not None:
            self._version = int(persisted["version"])
            self._config = persisted["config"]
            self._updated_at = persisted.get("updated_at")  # type: ignore[assignment]

    @property
    def disabled(self) -> bool:
        return self._disabled

    @property
    def current(self) -> dict[str, Any]:
        """마지막 정상 config 문서 — {version, config, updated_at}."""
        return {
            "version": self._version,
            "config": self._config,
            "updated_at": self._updated_at,
        }

    def fetch_once(self) -> bool:
        """self/config 1회 조회 — 적용됐으면 True, 아니면 False.

        네트워크 실패·비200·깨진 문서는 마지막 정상본 유지 + warning 로그.
        disabled면 네트워크를 타지 않고 False를 반환한다."""
        if self._disabled:
            return False
        resp = self._http.get_json("/api/v1/connectors/self/config")
        if not isinstance(resp, dict):
            logger.warning("collector config fetch failed — keeping last known config")
            return False
        raw_cfg = resp.get("config")
        if not isinstance(raw_cfg, dict):
            # 문서 전체가 깨짐 — 부분 복구 없이 마지막 정상본 유지.
            logger.warning("collector config payload malformed — keeping last known config")
            return False
        config = normalize_config(raw_cfg)
        parsed_version = self._parse_version(resp.get("version"))
        # version이 없거나 깨졌으면 현재 값을 유지 — 내용 비교만으로 변경을
        # 감지해 version 역행(서버 미발급 시 0으로 덮어쓰기)을 막는다.
        version = parsed_version if parsed_version is not None else self._version
        changed = version != self._version or config != self._config
        if not changed:
            return False
        self._version = version
        self._config = config
        updated_at = resp.get("updated_at")
        self._updated_at = updated_at if isinstance(updated_at, str) else None
        self._persist()
        logger.info(
            "collector config updated: version=%d poll=%ss heartbeat=%ss sources=%s",
            self._version,
            config["poll_seconds"],
            config["heartbeat_seconds"],
            ",".join(k for k, v in config["sources"].items() if v) or "none",
        )
        if self._on_change is not None:
            try:
                self._on_change(self.current)
            except Exception:
                # 콜백 실패가 config 채널을 죽이면 안 된다 — 다음 주기에 재적용.
                logger.warning("config on_change callback failed", exc_info=True)
        return True

    @staticmethod
    def _parse_version(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def _persist(self) -> None:
        """마지막 정상본을 tmp+rename으로 원자적 저장한다."""
        doc = {
            "version": self._version,
            "config": self._config,
            "updated_at": self._updated_at,
            "fetched_at": _iso_now(),
        }
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("collector config persist failed: %s", e)


def config_poll_seconds() -> float:
    """AGENTCENTER_PC_CONFIG_SECONDS — config 폴링 주기(기본 300초)."""
    raw = os.environ.get(CONFIG_SECONDS_ENV)
    if not raw:
        return DEFAULT_CONFIG_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "invalid %s=%r — using default %s", CONFIG_SECONDS_ENV, raw, DEFAULT_CONFIG_SECONDS
        )
        return DEFAULT_CONFIG_SECONDS
    # 0 이하는 "매 루프 조회"가 되므로 하한을 둔다 — 서버 부하 방지.
    return max(10.0, value)
