"""통합 로컬 수집기(pc_collector) 데몬 — spec 009 US2~US4.

개인PC에 설치되는 단일 수집 프로세스. 서버 주도 config 채널(US2)을
폴링·검증·영속화하고, 변경 시 소스 스레드/스킬 액션 루프에 hot-reload로
반영한다. US4에서 ``SOURCE_REGISTRY``에 5개 도구 엔진
(claude/codex/gemini/devin/local_agent — 전용 수집기와 동일
CollectorEngine 서브클래스)을 등록해 config.sources.<tool> 플래그로
개별 enable/disable한다. 상태 스냅샷은 StatusReporter가
``POST /connectors/self/status``로 주기 보고한다(US3/T025).

구조(research R1 — 소스별 CollectorEngine 인스턴스를 데몬 스레드로 실행):

- ``PcConfigClient``: GET /connectors/self/config 폴링(기본 300초) +
  로컬 재검증 + state 영속화 + version 변경 콜백.
- ``SourceManager``: SOURCE_REGISTRY의 각 엔진을 ``engine.run(stop_event)``
  스레드로 기동. config.sources.<name>=false이면 stop_event로 정지,
  poll/heartbeat_seconds 변경 시 스레드를 재기동한다. 엔진 크래시는
  지수 백오프(최대 5회)로 재기동하고 계속 실패하면 error 상태로 보고한다.
  엔진 스레드는 전부 비-메인 스레드이므로 CollectorEngine.run()의 signal
  등록 가드와 충돌하지 않는다. 각 엔진의 state는
  ``<state_dir>/<tool>.json``으로 분리한다(research R2 — 전용 수집기의
  state와 seq 기준선을 공유하지 않는다).
- ``SkillActionLoop``: config.skill_actions.enabled가 켜진 동안
  SkillActionRunner.poll_once를 주기 실행. 내장 local_agent 엔진의 자체
  폴링은 꺼져 있어 이 루프가 유일한 폴러다. 전용 local_agent_collector와
  공존 시 같은 credential로 양쪽이 폴링할 수 있으나 서버 claim CAS가
  중복 실행을 조정한다(T032).
- ``StatusReporter``: ``AGENTCENTER_PC_STATUS_SECONDS``(기본 60초) 주기로
  소스별 state/sessions/last_error + skill_actions 큐 요약을
  POST /connectors/self/status로 보고 — contracts/collector-status.md.
- heartbeat: config.heartbeat_seconds 주기로 POST /heartbeats.

실행::

    uv run python connector/pc_collector.py
    python -m connector.pc_collector
    python -m connector.pc_collector --status   # env 없이 마지막 상태 리포트
    python -m connector.pc_collector --once     # config 1회 조회 후 종료

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: AGENTCENTER_PC_COLLECTOR_ENV(env 파일),
AGENTCENTER_PC_STATE_DIR(기본 ~/.agentcenter/pc-collector/state),
AGENTCENTER_PC_CONFIG_DIR(기본 state dir와 동일 — pc-config.json 위치),
AGENTCENTER_PC_CONFIG_SECONDS(기본 300), AGENTCENTER_CONFIG_DISABLED=1
(config 채널 비활성 — pc_config.py 참조),
AGENTCENTER_PC_SKILL_ACTION_SECONDS(기본 60, 0 이하이면 스킬 액션 루프 해제),
AGENTCENTER_PC_STATUS_SECONDS(기본 60, 상태 보고 주기),
AGENTCENTER_PC_AGENT_VERSION(기본 패키지 버전 0.1.0 — status 보고용),
AGENTCENTER_PC_HOST_LABEL(host_label 보고값 — 미설정 시 hostname),
AGENTCENTER_USAGE_HUD_SECONDS(usage HUD 보고 주기, 기본 180),
AGENTCENTER_USAGE_HUD_DIR(usage HUD 상태 디렉터리, 기본 ~/.agentcenter/usage-hud).
소스 데이터 디렉터리는 전용 수집기와 같은 env(CLAUDE_PROJECTS_DIR,
CODEX_SESSIONS_DIR, GEMINI_CONVERSATIONS_DIR, DEVIN_DATA_DIR)를 공유한다.

로그에는 토큰·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    # `python connector/pc_collector.py` 직접 실행 대비 — 리포 루트를
    # sys.path에 추가해 `connector.*` 임포트를 가능하게 한다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connector.collector_common import (
    CollectorHTTP,
    _env_float,
    acquire_instance_lock,
    load_env_file,
)
from connector.conversation_sync import ConversationSync, ConversationSyncLoop, upload_enabled
from connector.local_agent_collector import (
    LocalAgentCollector,
    LocalSource,
    default_sources,
)
from connector.pc_config import (
    KNOWN_SOURCES,
    PcConfigClient,
    config_disabled,
    default_config,
    load_persisted_document,
    normalize_config,
)
from connector.pc_config import (
    config_poll_seconds as env_config_poll_seconds,
)
from connector.phosphor.collector import UsageHudCollector
from connector.skill_actions import SkillActionRunner
from connector.source_registry import TOOL_SPECS, collector_class

logger = logging.getLogger("agentcenter.pc_collector")

DEFAULT_STATE_DIR = Path.home() / ".agentcenter" / "pc-collector" / "state"
ENV_FILE_ENV = "AGENTCENTER_PC_COLLECTOR_ENV"
STATE_DIR_ENV = "AGENTCENTER_PC_STATE_DIR"
CONFIG_DIR_ENV = "AGENTCENTER_PC_CONFIG_DIR"
SKILL_ACTION_SECONDS_ENV = "AGENTCENTER_PC_SKILL_ACTION_SECONDS"
DEFAULT_SKILL_ACTION_SECONDS = 60.0
USER_AGENT = "agentcenter-pc-collector/0.1"

# status 보고용 에이전트 버전 — pyproject.toml의 version과 수동 동기화.
# connector는 agentcenter 패키지를 import하지 않는 독립 배포 단위라
# 상수로 둔다(AGENTCENTER_PC_AGENT_VERSION env로 override 가능).
AGENT_VERSION = "0.1.0"
AGENT_VERSION_ENV = "AGENTCENTER_PC_AGENT_VERSION"
HOST_LABEL_ENV = "AGENTCENTER_PC_HOST_LABEL"
STATUS_SECONDS_ENV = "AGENTCENTER_PC_STATUS_SECONDS"
DEFAULT_STATUS_SECONDS = 60.0
STATUS_FILENAME = "pc-status.json"
# --status가 읽는 로컬 스냅샷 기록 주기(초).
STATUS_FILE_SECONDS = 30.0

# 엔진 크래시 재기동 정책 — 지수 백오프(2^n 초, 상한 30초), 5회 초과 시
# 해당 소스를 error 상태로 보고하고 스레드를 종료한다(T030).
MAX_CRASH_RESTARTS = 5
CRASH_BACKOFF_CAP_SECONDS = 30.0
# hot-reload 시 이전 엔진 스레드의 종료 대기 상한(초) — 초과하면 새 엔진을
# 띄우지 않고 지연 재기동 watcher에 맡긴다(상태 파일 이중 쓰기 방지).
STOP_JOIN_SECONDS = 10.0


# ---------------------------------------------------------------------------
# 소스 엔진 레지스트리 — US4: 5종 내장
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineSpec:
    """소스 엔진 1종의 등록 명세.

    ``name``은 config.sources 키이자 KNOWN_SOURCES 중 하나다(서버 계약의
    소스 키 — local_agent는 언더스코어, 엔진의 tool 식별자 "local-agent"와
    다르다). ``factory``는 keyword 인자(http, base_url, token, state_path,
    data_dir, poll_seconds, heartbeat_seconds)를 받아
    ``run(stop_event=threading.Event)``를 지원하는 엔진 인스턴스(통상
    CollectorEngine 서브클래스)를 반환해야 한다.

    ``state_path``는 ``<state_root>/<name>.json`` — 소스별 state 분리
    (research R2: seq 기준선 공유 금지). ``data_dir_env``/``data_dir_default``
    은 소스 데이터 디렉터리 해석용 — env가 있으면 env 우선, 없으면
    기본값을 쓴다(전용 수집기와 같은 env를 공유한다). ``env_prefix``는
    전용 수집기의 env 네임스페이스를 기록하는 메타데이터(디버깅·문서용)."""

    name: str  # config.sources 키 — KNOWN_SOURCES 중 하나
    factory: Callable[..., Any]
    engine_cls: type | None = None  # 등록된 CollectorEngine 서브클래스(표시·테스트용)
    data_dir_env: str = ""
    data_dir_default: Callable[[], Path] | None = None
    env_prefix: str = ""


def _local_agent_pc_sources() -> list[LocalSource]:
    """pc_collector 내장 local_agent 엔진의 세션 스캔 소스 목록.

    claude/codex/gemini/devin은 전용 CollectorEngine이 각각 담당하므로
    local_agent에서는 제외한다 — 같은 머신에서 두 경로가 같은 세션을
    스캔하면 event_id가 달라(내부 키 ``<tool>:<external>`` vs external)
    서버 dedupe가 흡수하지 못해 이벤트가 이중 기록된다. 남는 소스는
    전용 수집기가 없는 opencode/goose/crush/omp + 프로세스 스캔 + 호스트
    세션(local:host:<hostname>)이다. sources.<tool>을 개별로 끄면 해당
    도구 세션은 수집되지 않는다(통합 수집기 전환 전까지의 알려진 제약 —
    quickstart 마이그레이션 가이드 참조)."""
    dedicated = set(TOOL_SPECS)
    return [s for s in default_sources() if s.name not in dedicated]


def _make_engine_factory(
    engine_cls: type,
    *,
    is_local_agent: bool = False,
) -> Callable[..., Any]:
    """SOURCE_REGISTRY용 factory 클로저 생성.

    local_agent 엔진만 추가 kwarg(sources/skill_action_interval)가 필요 —
    skill_action_interval=0으로 엔진 내부 폴링을 끄고 SkillActionLoop에
    위임한다(config.skill_actions.enabled가 유일한 스위치가 되도록).
    전용 local_agent_collector와의 공존 시 같은 credential로 양쪽이
    skill-actions를 폴링할 수 있으나 서버 claim CAS가 중복 실행을
    조정한다(T032)."""

    def factory(
        *,
        http: Any,
        base_url: str,
        token: str,
        state_path: Path,
        data_dir: Path,
        poll_seconds: float,
        heartbeat_seconds: float,
        **_kw: Any,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "base_url": base_url,
            "token": token,
            "data_dir": data_dir,
            "state_path": state_path,
            "poll_seconds": poll_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "http": http,
        }
        if is_local_agent:
            kwargs["sources"] = _local_agent_pc_sources()
            kwargs["skill_action_interval"] = 0.0
        return engine_cls(**kwargs)

    return factory


SOURCE_REGISTRY: dict[str, EngineSpec] = {
    spec.name: spec
    for spec in (
        # 도구 4개는 source_registry 표에서 엔진 클래스와 설정 이름을 가져온다.
        *(
            EngineSpec(
                name=t.name,
                factory=_make_engine_factory(collector_class(t)),
                engine_cls=collector_class(t),
                data_dir_env=t.env_dir,
                data_dir_default=t.default_dir,
                env_prefix=t.env_prefix,
            )
            for t in TOOL_SPECS.values()
        ),
        EngineSpec(
            name="local_agent",
            factory=_make_engine_factory(LocalAgentCollector, is_local_agent=True),
            engine_cls=LocalAgentCollector,
            data_dir_default=lambda: Path.home(),
            env_prefix="AGENTCENTER_LOCAL",
        ),
    )
}

# SourceManager가 순회하는 레지스트리 — 테스트는 monkeypatch로 교체한다.
# SOURCE_REGISTRY의 삽입 순서(claude→local_agent)를 유지한다.
ENGINE_REGISTRY: list[EngineSpec] = list(SOURCE_REGISTRY.values())


# ---------------------------------------------------------------------------
# SourceManager — config.sources 기반 엔진 스레드 enable/disable·재기동
# ---------------------------------------------------------------------------


@dataclass
class _SourceThread:
    """실행 중인 소스 엔진 스레드 1개분의 상태."""

    name: str
    stop_event: threading.Event
    thread: threading.Thread | None = None
    engine: Any = None
    last_error: str = ""
    # "active" | "error" — 크래시 재기동 한도 초과 시 error로 고정된다.
    state: str = "active"
    crashes: int = 0
    # 재기동용으로 보관하는 최근 적용 설정 — 크래시 후 새 엔진을 같은
    # poll/heartbeat로 다시 만든다.
    poll_seconds: float = 0.0
    heartbeat_seconds: float = 0.0


def _resolve_data_dir(spec: EngineSpec) -> Path | None:
    """소스 데이터 디렉터리 — spec.data_dir_env env가 있으면 우선."""
    if spec.data_dir_env:
        raw = os.environ.get(spec.data_dir_env, "").strip()
        if raw:
            return Path(raw).expanduser()
    if spec.data_dir_default is not None:
        return spec.data_dir_default()
    return None


def _instrument_cycle(engine: Any) -> None:
    """engine.cycle()을 감싸 마지막 성공 시각을 engine.last_cycle_at에 기록.

    --status와 status 스냅샷이 "마지막 cycle 시각"을 보여주기 위한
    계측이다 — CollectorEngine 본체는 수정하지 않고 인스턴스 속성만
    추가한다(비-엔진 객체는 getattr 가드로 건너뛴다)."""
    orig = getattr(engine, "cycle", None)
    if not callable(orig):
        return

    def _timed_cycle() -> Any:
        counts = orig()
        try:
            engine.last_cycle_at = time.time()
        except Exception as e:  # 계측 실패가 수집을 죽이면 안 된다
            logger.debug("cycle instrumentation failed: %s", e)
        return counts

    try:
        engine.cycle = _timed_cycle  # type: ignore[attr-defined]
    except Exception as e:
        logger.debug("cycle instrumentation install failed: %s", e)


class SourceManager:
    """ENGINE_REGISTRY 엔진들의 라이프사이클 관리자.

    ``apply_config(document)``는 config 문서({version, config})를 받아
    sources 활성 맵·poll/heartbeat 주기를 반영한다 — 변경이 있으면 해당
    엔진 스레드를 stop_event로 정지시키고 새 설정으로 재기동한다
    (hot-reload). 엔진 스레드는 daemon이고 run()은 stop_event를 존중해야
    한다(CollectorEngine.run(stop_event=...) 계약).

    엔진 스레드 내부에서 run()이 예외로 죽으면 지수 백오프(2^n초, 상한
    30초)로 새 엔진을 만들어 재기동한다 — ``MAX_CRASH_RESTARTS``회
    초과 시 해당 소스를 error 상태로 고정하고 스레드를 종료한다. 크래시
    원인은 ``last_error``에 마스킹 없이(256자 절단) 보관해 status
    reporter가 보고한다."""

    def __init__(
        self,
        http: Any,
        state_root: Path,
        *,
        base_url: str = "",
        token: str = "",
    ) -> None:
        self._http = http
        self._base_url = base_url
        self._token = token
        self._state_root = Path(state_root)
        self._sources: dict[str, _SourceThread] = {}
        self._lock = threading.Lock()
        # 마지막으로 적용한 config 문서 — 종료 실패 엔진의 지연 재기동이
        # 같은 설정으로 apply_config를 재호출할 때 사용한다.
        self._last_document: dict[str, Any] = {}

    def apply_config(self, document: dict[str, Any]) -> None:
        self._last_document = document if isinstance(document, dict) else {}
        config = document.get("config") if isinstance(document, dict) else None
        config = config if isinstance(config, dict) else default_config()
        normalized = normalize_config(config)
        sources = normalized["sources"]
        poll = float(normalized["poll_seconds"])
        heartbeat = float(normalized["heartbeat_seconds"])
        with self._lock:
            running = set(self._sources)
            for spec in ENGINE_REGISTRY:
                enabled = bool(sources.get(spec.name, False))
                entry = self._sources.get(spec.name)
                # poll/heartbeat 속성이 없는 엔진은 getattr 기본값으로
                # "변경 없음" 취급 — 무의미한 재기동 churn을 막는다.
                # (CollectorEngine은 두 속성을 public하게 노출한다.)
                needs_restart = (
                    entry is None
                    or entry.thread is None
                    or not entry.thread.is_alive()
                    or getattr(entry.engine, "poll_seconds", poll) != poll
                    or getattr(entry.engine, "heartbeat_seconds", heartbeat) != heartbeat
                )
                if enabled and needs_restart:
                    self._restart(spec, poll=poll, heartbeat=heartbeat)
                elif not enabled and entry is not None:
                    self._sources.pop(spec.name, None)
                    self._stop_entry(entry)
            # 레지스트리에서 빠진 소스(버전 다운그레이드 등)도 정지시킨다.
            for name in running - {s.name for s in ENGINE_REGISTRY}:
                entry = self._sources.pop(name, None)
                if entry is not None:
                    self._stop_entry(entry)

    def _make_engine(
        self, spec: EngineSpec, *, poll: float, heartbeat: float
    ) -> tuple[Any, Path] | None:
        """spec.factory로 엔진 1개 생성 — 실패 시 (None, state_path).

        state_path는 ``<state_root>/<name>.json`` — 소스별 분리
        (research R2). data_dir은 spec의 env/기본값에서 해석한다."""
        state_path = self._state_root / f"{spec.name}.json"
        try:
            engine = spec.factory(
                http=self._http,
                base_url=self._base_url,
                token=self._token,
                state_path=state_path,
                data_dir=_resolve_data_dir(spec),
                poll_seconds=poll,
                heartbeat_seconds=heartbeat,
            )
        except Exception as e:
            logger.error("source %s engine init failed: %s", spec.name, e)
            return None
        _instrument_cycle(engine)
        return engine, state_path

    def _restart(self, spec: EngineSpec, *, poll: float, heartbeat: float) -> None:
        """기존 스레드 정지 후 새 설정으로 재기동 — 호출부가 lock 보유.

        이전 엔진이 정지 시간 내에 끝나지 않으면 새 엔진을 시작하지 않는다
        — 두 엔진이 같은 state 파일을 동시에 갱신하는 것을 막기 위함이다.
        이 경우 entry를 error로 표시해 _sources에 남기고, 이전 스레드가
        실제로 죽은 뒤 watcher가 apply_config를 재호출해 재기동한다."""
        old = self._sources.pop(spec.name, None)
        if old is not None:
            self._stop_entry(old)
            if old.thread is not None and old.thread.is_alive():
                old.state = "error"
                old.last_error = "previous engine did not stop in time"
                self._sources[spec.name] = old
                logger.error(
                    "source %s previous engine still running — restart deferred",
                    spec.name,
                )
                self._watch_and_reapply(old)
                return
        made = self._make_engine(spec, poll=poll, heartbeat=heartbeat)
        if made is None:
            return
        engine, _state_path = made
        stop_event = threading.Event()
        entry = _SourceThread(
            name=spec.name,
            stop_event=stop_event,
            engine=engine,
            poll_seconds=poll,
            heartbeat_seconds=heartbeat,
        )

        def _target() -> None:
            # 크래시 재기동 루프 — run()이 예외로 반환하면 백오프 후 새
            # 엔진을 만들어 다시 실행한다. stop_event는 대기 중에도
            # 즉시 종료를 보장한다.
            while not stop_event.is_set():
                eng = entry.engine
                if eng is None:
                    remade = self._make_engine(
                        spec, poll=entry.poll_seconds, heartbeat=entry.heartbeat_seconds
                    )
                    if remade is None:
                        entry.state = "error"
                        entry.last_error = "engine init failed"
                        return
                    eng = remade[0]
                    entry.engine = eng
                try:
                    eng.run(stop_event=stop_event)
                except Exception as e:  # 엔진 크래시가 데몬을 죽이지 않게
                    entry.crashes += 1
                    entry.last_error = str(e)[:256]
                    entry.state = "active"
                    if entry.crashes > MAX_CRASH_RESTARTS:
                        entry.state = "error"
                        logger.error(
                            "source %s crashed %d times — marked error: %s",
                            spec.name,
                            entry.crashes,
                            e,
                        )
                        return
                    delay = min(2.0**entry.crashes, CRASH_BACKOFF_CAP_SECONDS)
                    logger.warning(
                        "source %s crashed (attempt %d/%d): %s — restart in %.0fs",
                        spec.name,
                        entry.crashes,
                        MAX_CRASH_RESTARTS,
                        e,
                        delay,
                    )
                    # 다음 루프에서 새 엔진을 만든다 — 크래시한 인스턴스의
                    # 내부 상태가 오염됐을 수 있어 재사용하지 않는다.
                    entry.engine = None
                    if stop_event.wait(delay):
                        return
                    continue
                # run()이 stop_event 없이 반환 — 비정상 종료로 간주해
                # 동일 백오프 정책을 적용한다(무한 즉시 재기동 방지).
                if stop_event.is_set():
                    return
                entry.crashes += 1
                entry.last_error = "engine run() returned unexpectedly"
                if entry.crashes > MAX_CRASH_RESTARTS:
                    entry.state = "error"
                    logger.error("source %s run() kept returning — marked error", spec.name)
                    return
                entry.engine = None
                if stop_event.wait(min(2.0**entry.crashes, CRASH_BACKOFF_CAP_SECONDS)):
                    return

        thread = threading.Thread(target=_target, name=f"pc-src-{spec.name}", daemon=True)
        entry.thread = thread
        self._sources[spec.name] = entry
        thread.start()
        logger.info("source %s started (poll=%ss heartbeat=%ss)", spec.name, poll, heartbeat)

    @staticmethod
    def _stop_entry(entry: _SourceThread) -> None:
        entry.stop_event.set()
        if entry.thread is not None:
            entry.thread.join(timeout=STOP_JOIN_SECONDS)
            if entry.thread.is_alive():
                logger.warning("source %s did not stop within 10s", entry.name)

    def _watch_and_reapply(self, entry: _SourceThread) -> None:
        """종료 지연 엔진의 사후 재기동 — 이전 스레드가 죽으면 마지막
        적용 config로 apply_config를 재호출한다(새 스레드, daemon).

        stop_event는 이미 설정돼 있으므로 이전 엔진은 자연 종료한다.
        재호출 시 needs_restart가 dead thread를 감지해 새 엔진을 띄운다.
        이전 스레드가 죽지 않으면(데몬 행) watcher도 영구 대기 — 프로세스
        종료 시 daemon 스레드라 함께 정리된다."""
        thread = entry.thread
        if thread is None:
            return

        def _wait_then_reapply() -> None:
            thread.join()
            try:
                self.apply_config(self._last_document)
            except Exception as e:  # 재기동 실패가 watcher를 죽이지 않게
                logger.error("source %s deferred restart failed: %s", entry.name, e)

        threading.Thread(
            target=_wait_then_reapply, name=f"pc-watch-{entry.name}", daemon=True
        ).start()

    def stop_all(self) -> None:
        with self._lock:
            for entry in list(self._sources.values()):
                self._stop_entry(entry)
            self._sources.clear()

    def _session_count(self, engine: Any) -> int | None:
        """엔진 state의 추적 세션 수 — state/세션 정보를 못 읽으면 None."""
        state = getattr(engine, "state", None)
        sessions = getattr(state, "sessions", None)
        if isinstance(sessions, dict):
            return len(sessions)
        return None

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """status reporter(US3)·--status용 소스별 상태 스냅샷.

        ENGINE_REGISTRY 전체를 반환한다 — 실행 중이 아닌 소스는
        ``state="disabled"``(config가 껐거나 아직 미적용)로 보고한다.
        ``sessions``/``last_cycle_at``은 엔진이 살아 있을 때만 채운다
        (미수집 시 null — 0으로 변환하지 않는다)."""
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for spec in ENGINE_REGISTRY:
                entry = self._sources.get(spec.name)
                if entry is None:
                    out[spec.name] = {
                        "state": "disabled",
                        "sessions": None,
                        "last_error": None,
                        "last_cycle_at": None,
                    }
                    continue
                alive = entry.thread is not None and entry.thread.is_alive()
                state = entry.state if entry.state == "error" else ("active" if alive else "error")
                engine = entry.engine
                out[spec.name] = {
                    "state": state,
                    "sessions": self._session_count(engine) if alive else None,
                    "last_error": entry.last_error or None,
                    "last_cycle_at": getattr(engine, "last_cycle_at", None) if alive else None,
                }
            return out


# ---------------------------------------------------------------------------
# SkillActionLoop — config.skill_actions.enabled 연동 폴링 스레드
# ---------------------------------------------------------------------------


class SkillActionLoop:
    """SkillActionRunner 폴링을 감싸는 enable/disable 가능한 데몬 스레드.

    enabled=False면 poll_once를 건너뛴다 — 서버 큐는 유지되고 다음 활성
    주기에 재개된다(config 계약: skill_actions.enabled=false면 폴링 중단)."""

    def __init__(self, http: Any, interval_seconds: float) -> None:
        self._runner = SkillActionRunner(http)
        self._interval = max(1.0, interval_seconds)
        self._enabled = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_error(self) -> str:
        return self._last_error

    def queue_summary(self) -> dict[str, Any]:
        """status reporter용 skill_actions 큐 요약 — contracts/collector-status.md.

        ``pending``은 마지막 poll_once가 관측한 서버 큐 깊이(미폴링·
        조회 실패 시 None — 0이 아니다). ``running``은 클라이언트가
        알 수 없는 값이라 항상 None으로 보고한다."""
        return {
            "pending": getattr(self._runner, "last_pending", None),
            "running": None,
            "last_error": self._last_error or None,
        }

    def set_enabled(self, enabled: bool) -> None:
        if enabled != self._enabled:
            logger.info("skill_actions %s", "enabled" if enabled else "disabled")
        self._enabled = enabled

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pc-skill-actions", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        # 첫 폴링은 즉시 — 기동 지연 없이 queued 액션을 회수한다.
        next_poll = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if self._enabled and now >= next_poll:
                try:
                    self._runner.poll_once()
                    self._last_error = ""
                except Exception as e:
                    self._last_error = str(e)[:256]
                    logger.warning("skill action poll failed: %s", e)
                next_poll = time.monotonic() + self._interval
            self._stop.wait(1.0)


# ---------------------------------------------------------------------------
# StatusReporter — POST /connectors/self/status 주기 보고 (US3/T025)
# ---------------------------------------------------------------------------


class StatusReporter:
    """수집기 상태 스냅샷을 서버에 주기 보고하는 데몬 스레드.

    contracts/collector-status.md 페이로드를 만든다 — ``reported_at``은
    서버가 수신 시각으로 기록하므로 보내지 않는다. POST 실패 시 다음
    주기에 재시도한다(최신 스냅샷 덮어쓰기라 이력 손실 없음)."""

    STATUS_PATH = "/api/v1/connectors/self/status"

    def __init__(
        self,
        http: Any,
        *,
        sources: SourceManager,
        skill_loop: SkillActionLoop,
        interval_seconds: float | None = None,
        agent_version: str | None = None,
        host_label: str | None = None,
    ) -> None:
        self._http = http
        self._sources = sources
        self._skill = skill_loop
        self._interval = (
            interval_seconds
            if interval_seconds is not None
            else _env_float(STATUS_SECONDS_ENV, DEFAULT_STATUS_SECONDS)
        )
        self._agent_version = (
            agent_version or os.environ.get(AGENT_VERSION_ENV, "").strip() or AGENT_VERSION
        )
        self._host_label = (
            host_label or os.environ.get(HOST_LABEL_ENV, "").strip() or socket.gethostname()
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    def build_payload(self) -> dict[str, Any]:
        """contracts/collector-status.md 요청 본문 — 토큰·민감값 없음."""
        snap = self._sources.snapshot()
        sources_out: dict[str, Any] = {}
        for name in KNOWN_SOURCES:
            entry = snap.get(name) or {}
            sources_out[name] = {
                "state": entry.get("state") or "unknown",
                "sessions": entry.get("sessions"),
                "last_error": entry.get("last_error"),
            }
        return {
            "agent": "pc-collector",
            "agent_version": self._agent_version,
            "sources": sources_out,
            "skill_actions": self._skill.queue_summary(),
            "host_label": self._host_label,
        }

    def report_once(self) -> bool:
        """status 1회 POST — 성공(2xx)이면 True. 실패는 다음 주기에 재시도."""
        payload = self.build_payload()
        try:
            status, _data = self._http.post_json(self.STATUS_PATH, payload)
        except Exception as e:
            self._last_error = str(e)[:256]
            logger.warning("collector status report failed: %s", e)
            return False
        if 200 <= status < 300:
            self._last_error = ""
            return True
        self._last_error = f"HTTP {status}"
        logger.warning("collector status report HTTP %d", status)
        return False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pc-status-reporter", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        # 기동 직후 1회 보고 — 서버가 빠르게 최신 상태를 얻도록 한다.
        next_report = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_report:
                try:
                    self.report_once()
                except Exception as e:  # 보고 실패가 데몬을 죽이지 않게
                    logger.warning("collector status report error: %s", e)
                next_report = time.monotonic() + max(5.0, self._interval)
            self._stop.wait(1.0)


# ---------------------------------------------------------------------------
# PcCollector — config 채널 + 소스/스킬/heartbeat/status 감독 루프
# ---------------------------------------------------------------------------


class PcCollector:
    """통합 수집기 본체 — config 폴링 루프와 stop_event 기반 종료."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        state_dir: Path,
        config_dir: Path | None = None,
        config_poll_seconds: float | None = None,
        skill_action_seconds: float | None = None,
        http: Any = None,
        sources: SourceManager | None = None,
        skill_loop: SkillActionLoop | None = None,
        status_reporter: StatusReporter | None = None,
        usage_hud: UsageHudCollector | None = None,
        conversation_loop: ConversationSyncLoop | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._stop = threading.Event()
        self._state_dir = Path(state_dir)
        self.http = http or CollectorHTTP(base_url, token, user_agent=USER_AGENT)
        self.config = PcConfigClient(
            self.http,
            config_dir=config_dir or self._state_dir,
            on_change=self._on_config_change,
        )
        self.sources = sources or SourceManager(
            self.http,
            self._state_dir,
            base_url=base_url,
            token=token,
        )
        skill_interval = (
            skill_action_seconds
            if skill_action_seconds is not None
            else _env_float(SKILL_ACTION_SECONDS_ENV, DEFAULT_SKILL_ACTION_SECONDS)
        )
        self.skill = skill_loop or SkillActionLoop(self.http, skill_interval)
        self.status = status_reporter or StatusReporter(
            self.http, sources=self.sources, skill_loop=self.skill
        )
        # spec 011 — usage HUD 쿼터 리포터. CollectorEngine이 아닌 독립
        # 스레드(StatusReporter와 같은 패턴). config.usage_hud.enabled로
        # on/off, 기본 활성.
        self.usage_hud = usage_hud or UsageHudCollector(self.http)
        # 1209-SV03 — 대화 턴 전송. 대화 본문이 PC를 떠나므로 기본은 꺼짐이고
        # AGENTCENTER_CONV_UPLOAD=1일 때만 켠다(주입된 loop는 테스트용).
        self.conversations = conversation_loop or (
            ConversationSyncLoop(ConversationSync(self.http, self._state_dir))
            if upload_enabled()
            else None
        )
        self._config_poll = (
            config_poll_seconds if config_poll_seconds is not None else env_config_poll_seconds()
        )
        # StatusReporter와 동일 규칙 — min_agent_version 게이트 비교용.
        self._agent_version = os.environ.get(AGENT_VERSION_ENV, "").strip() or AGENT_VERSION
        self._heartbeat_seconds = float(default_config()["heartbeat_seconds"])
        self._last_heartbeat = 0.0
        self._last_status_write = 0.0
        self._last_v2_check = 0.0

    @property
    def stop_event(self) -> threading.Event:
        return self._stop

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _version_tuple(value: str) -> tuple[int, ...] | None:
        """ "x.y.z" 형태 버전 문자열 → 비교용 int 튜플. 파싱 불가면 None."""
        parts = value.strip().lstrip("v").split(".")
        try:
            return tuple(int(p) for p in parts[:3])
        except (TypeError, ValueError):
            return None

    def _agent_version_supported(self, config: dict[str, Any]) -> bool:
        """config.min_agent_version 게이트 — 구버전 에이전트는 소스 수집과
        스킬 액션을 적용하지 않는다(서버가 내려보낸 최소 버전 미달 시).

        heartbeat는 계속해 서버가 "구버전으로 살아있음"을 볼 수 있게 한다.
        비교 불가 버전 문자열은 게이트를 적용하지 않는다(fail-open —
        잘못된 설정 하나로 전 수집이 멈추는 것보다 낫다)."""
        min_ver = str(config.get("min_agent_version") or "").strip()
        want = self._version_tuple(min_ver)
        have = self._version_tuple(self._agent_version)
        if want is None or have is None:
            return True
        n = max(len(want), len(have))
        return have + (0,) * (n - len(have)) >= want + (0,) * (n - len(want))

    def _on_config_change(self, document: dict[str, Any]) -> None:
        """config 변경 콜백 — 소스 스레드·스킬 루프·heartbeat 주기 재적용."""
        config = document.get("config") or {}
        self._heartbeat_seconds = float(config.get("heartbeat_seconds") or 60)
        if not self._agent_version_supported(config):
            logger.error(
                "agent version %s below config min_agent_version %s — "
                "sources and skill actions stay unapplied",
                self._agent_version,
                config.get("min_agent_version"),
            )
            return
        skill_cfg = config.get("skill_actions") or {}
        self.skill.set_enabled(bool(skill_cfg.get("enabled", True)))
        hud_cfg = config.get("usage_hud") or {}
        self.usage_hud.set_enabled(bool(hud_cfg.get("enabled", True)))
        self.sources.apply_config(document)

    def _apply_current_config(self) -> None:
        """기동 시점의 마지막 정상 config(영속본 포함)를 즉시 반영한다."""
        self._on_config_change(self.config.current)

    def _maybe_heartbeat(self) -> None:
        now = self._clock()
        if now - self._last_heartbeat >= self._heartbeat_seconds:
            if self.http.post_heartbeat():
                self._last_heartbeat = now

    def run(self) -> None:
        """메인 루프 — config 폴링·heartbeat·stop_event 감독.

        SIGINT/SIGTERM은 main()이 메인 스레드에서 stop_event에 연결한다 —
        CollectorEngine.run()의 signal 등록 가드(메인 스레드 전용)와
        충돌하지 않도록 엔진은 전부 워커 스레드다."""
        logger.info(
            "pc_collector starting: base=%s state_dir=%s config_poll=%ss heartbeat=%ss",
            _safe_host(self.http.base_url),
            self._state_dir,
            self._config_poll,
            self._heartbeat_seconds,
        )
        self._apply_current_config()
        self.skill.start()
        self.status.start()
        self.usage_hud.start()
        if self.conversations is not None:
            self.conversations.start()
        self._write_status_file()
        # 기동 직후 1회 config 조회 — 영속본보다 최신 서버값을 우선 적용.
        self.config.fetch_once()
        next_config = self._clock() + self._config_poll
        while not self._stop.is_set():
            now = self._clock()
            if now >= next_config:
                self.config.fetch_once()
                next_config = now + self._config_poll
            try:
                self._maybe_heartbeat()
            except Exception as e:
                logger.warning("heartbeat failed: %s", e)
            # v2(Rust) 수집기가 나중에 떴을 때 대비한 주기적 재감지 —
            # 감지되면 정상 종료하고, launchd 재기동 시 main()의 대기
            # 게이트에서 v2가 끝날 때까지 standby한다(중복 수집 방지).
            if now - self._last_v2_check >= V2_RECHECK_SECONDS:
                self._last_v2_check = now
                if _v2_collector_running():
                    logger.warning("v2 collector detected — pc_collector yielding")
                    # return이 아니라 stop 이벤트 — 루프 탈출 후 아래
                    # 종료 블록(status.stop/sources.stop_all)이 실행되어
                    # 워커 스레드가 정상 정리된다.
                    self._stop.set()
            # --status(별도 프로세스)가 읽는 로컬 스냅샷 — 30초 주기.
            if now - self._last_status_write >= STATUS_FILE_SECONDS:
                self._write_status_file()
            self._stop.wait(1.0)
        logger.info("pc_collector stopping")
        self._write_status_file()
        self.status.stop()
        self.usage_hud.stop()
        if self.conversations is not None:
            self.conversations.stop()
        self.skill.stop()
        self.sources.stop_all()
        logger.info("pc_collector stopped")

    def _write_status_file(self) -> None:
        """--status용 로컬 상태 스냅샷을 state_dir/pc-status.json에 기록.

        tmp+rename으로 원자적 저장 — --status가 읽는 시점에 반쯤 쓰인
        JSON을 만나지 않게 한다. 실패해도 수집 루프는 계속된다."""
        self._last_status_write = self._clock()
        doc = {
            "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "config_version": self.config.current.get("version"),
            "sources": self.sources.snapshot(),
            "skill_actions": self.skill.queue_summary(),
            "status_reporter_error": self.status.last_error or None,
            "usage_hud": {
                "enabled": self.usage_hud.enabled,
                "last_error": self.usage_hud.last_error or None,
            },
        }
        path = self._state_dir / STATUS_FILENAME
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("status file write failed: %s", e)


def _safe_host(base_url: str) -> str:
    """로그용 base_url — scheme://host:port만 남기고 경로·자격증명 제거."""
    try:
        p = urllib.parse.urlsplit(base_url)
        host = p.hostname or ""
        if p.port:
            host = f"{host}:{p.port}"
        return f"{p.scheme}://{host}" if p.scheme else host
    except ValueError:
        return "(invalid-url)"


# ---------------------------------------------------------------------------
# --status / --once / main
# ---------------------------------------------------------------------------


def _state_dir() -> Path:
    raw = os.environ.get(STATE_DIR_ENV)
    return Path(raw).expanduser() if raw else DEFAULT_STATE_DIR


def _config_dir() -> Path:
    raw = os.environ.get(CONFIG_DIR_ENV)
    return Path(raw).expanduser() if raw else _state_dir()


def _print_status() -> int:
    """--status 본체 — env 없이 동작, 토큰·credential은 절대 출력하지 않는다."""
    state_dir = _state_dir()
    config_dir = _config_dir()
    base_url = os.environ.get("AGENTCENTER_BASE_URL", "").strip()
    token_set = bool(os.environ.get("AGENTCENTER_CONNECTOR_TOKEN", "").strip())
    doc = load_persisted_document(config_dir)
    if doc is None:
        doc = {"version": 0, "config": default_config(), "updated_at": None}
    config = doc["config"]
    sources = config.get("sources") or {}
    print("pc-collector status")
    server = _safe_host(base_url) if base_url else "(AGENTCENTER_BASE_URL not set)"
    print(f"  server:        {server}")
    print(f"  credential:    {'set' if token_set else 'not set'}")
    print(f"  registered:    {'yes' if token_set else 'no (run install/enroll first)'}")
    print(f"  state_dir:     {state_dir}")
    print(f"  config_dir:    {config_dir}")
    print(f"  config_version:{doc.get('version', 0)}")
    print(f"  updated_at:    {doc.get('updated_at') or '-'}")
    print(
        "  sources:       "
        + ", ".join(f"{k}={'on' if sources.get(k) else 'off'}" for k in KNOWN_SOURCES)
    )
    print(
        f"  poll/heartbeat:{config.get('poll_seconds')}s/{config.get('heartbeat_seconds')}s "
        f"skill_actions={'on' if (config.get('skill_actions') or {}).get('enabled') else 'off'}"
    )
    print(f"  config_channel:{'disabled' if config_disabled() else 'enabled'}")
    # 실행 중 데몬이 30초 주기로 기록한 로컬 스냅샷 — 없으면 미실행.
    status_path = state_dir / STATUS_FILENAME
    runtime = _load_status_snapshot(status_path)
    if runtime is None:
        print("  runtime:       no snapshot (daemon not running or never wrote one)")
    else:
        print(f"  snapshot_at:   {runtime.get('written_at') or '-'}")
        sources_rt = runtime.get("sources") or {}
        for name in KNOWN_SOURCES:
            entry = sources_rt.get(name) or {}
            state = entry.get("state") or "unknown"
            sessions = entry.get("sessions")
            sess = "-" if sessions is None else str(sessions)
            last_cycle = entry.get("last_cycle_at")
            cycle = _fmt_epoch(last_cycle) if isinstance(last_cycle, (int, float)) else "-"
            err = entry.get("last_error")
            line = f"    {name:<12} {state:<8} sessions={sess:<4} last_cycle={cycle}"
            if err:
                line += f" error={str(err)[:80]}"
            print(line)
        skill = runtime.get("skill_actions") or {}
        pending = skill.get("pending")
        print(
            "  skill_actions: "
            f"pending={'-' if pending is None else pending} "
            f"last_error={skill.get('last_error') or '-'}"
        )
        rep_err = runtime.get("status_reporter_error")
        if rep_err:
            print(f"  reporter_error:{str(rep_err)[:120]}")
    # 인스턴스 락 점유 여부 — 별도 프로세스라 획득 성공 시 "미실행".
    lock_fh = acquire_instance_lock(state_dir / "pc_collector.lock", "pc-collector")
    if lock_fh is None:
        print("  running:       yes (another instance holds the lock)")
    else:
        lock_fh.close()
        print("  running:       no")
    return 0


def _load_status_snapshot(path: Path) -> dict[str, Any] | None:
    """pc-status.json 로컬 스냅샷 로드 — 없거나 깨지면 None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _fmt_epoch(ts: float) -> str:
    """epoch 초 → 사람이 읽는 UTC 시각(--status 표시용)."""
    try:
        return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return "-"


def _load_env() -> None:
    env_file = os.environ.get(ENV_FILE_ENV)
    if env_file:
        load_env_file(Path(env_file))


def _usage() -> str:
    return (
        "usage: python -m connector.pc_collector [--status|--once|--help]\n"
        "  --status  마지막 알려진 config/상태 요약 출력 후 종료 (env 불필요)\n"
        "  --once    config 1회 조회·적용 후 종료 (heartbeat/소스 스레드는 기동 안 함)\n"
        "  --help    이 도움말 출력"
    )


# v1/v2 상호배제 — v2(Rust agentcenter-collector)가 우선이다.
V2_STANDBY_SECONDS = 60.0
V2_RECHECK_SECONDS = 30.0
_V2_BINARY_NAMES = {"agentcenter-collector", "agentcenter-collector.exe"}


def _is_v2_run_cmdline(line: str) -> bool:
    """`ps -axo pid=,command=` 한 행이 v2 수집기 `run` 모드인지 판별.

    첫 토큰은 pid, 둘째 토큰(argv[0])의 basename이 수집기 바이너리와
    정확히 일치해야 하고 `run`이 이후 독립 인자일 때만 참이다 —
    `agentcenter-collector enroll` 같은 일회성 명령, 바이너리가 아닌
    인자로 등장하는 경우(`python helper.py agentcenter-collector run`),
    `agentcenter-collector-runner` 같은 다른 바이너리는 제외한다."""
    parts = line.split()
    if len(parts) < 3 or not parts[0].isdigit() or "run" not in parts[2:]:
        return False
    exe = parts[1].replace("\\", "/").rsplit("/", 1)[-1]
    return exe in _V2_BINARY_NAMES


def _v2_collector_running() -> bool:
    """v2 Rust 수집기 프로세스 감지 — best-effort.

    ps를 쓸 수 없는 환경에서는 False를 반환한다 — 감지 실패가 v1을
    멈추게 해서는 안 되므로 fail-open."""
    ps = shutil.which("ps")
    if not ps:
        return False
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, 읽기 전용 조회
            [ps, "-axo", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return any(_is_v2_run_cmdline(line) for line in proc.stdout.splitlines())


def _wait_for_v2_exit() -> None:
    """v2 수집기가 끝날 때까지 대기 — main() 기동 게이트용."""
    while _v2_collector_running():
        logger.warning("v2 collector active — pc_collector in standby")
        time.sleep(V2_STANDBY_SECONDS)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        print(_usage())
        return 0
    # --status는 env 검증·인스턴스 락 없이 즉시 리포트한다 — 실행 중
    # 데몬과 무관하게 진단용으로 쓸 수 있어야 한다.
    if "--status" in args:
        _load_env()
        return _print_status()
    _load_env()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    base_url = os.environ.get("AGENTCENTER_BASE_URL", "").strip()
    token = os.environ.get("AGENTCENTER_CONNECTOR_TOKEN", "").strip()
    if not base_url or not token:
        logger.error("AGENTCENTER_BASE_URL and AGENTCENTER_CONNECTOR_TOKEN are required")
        return 2
    # v2(Rust) 수집기가 실행 중이면 v1은 대기 — 인스턴스 락·스레드
    # 기동 전에 진입해 중복 수집을 원천 차단한다. v2 종료 시 자동 재개.
    # --once는 config 1회 조회 진단이라 이벤트를 emit하지 않으므로 제외.
    if "--once" not in args:
        _wait_for_v2_exit()
    state_dir = _state_dir()
    config_dir = _config_dir()
    # 단일 인스턴스 보장 — 중복 기동 시 config/스레드 상태가 갈라지지 않게.
    lock_fh = acquire_instance_lock(state_dir / "pc_collector.lock", "pc-collector")
    if lock_fh is None:
        return 3
    collector = PcCollector(
        base_url=base_url,
        token=token,
        state_dir=state_dir,
        config_dir=config_dir,
    )
    if "--once" in args:
        # 일회성 config 조회 — 데몬 기동 없이 채널 동작만 검증한다.
        # config 적용 콜백이 소스 스레드를 기동하지 않도록 apply_config를
        # 무력화한다 — 엔진 스레드가 즉시 cycle()을 돌려 실제 이벤트를
        # emit하는 것을 막기 위함이다(스레드 기동/정지 경로는 run()에서만).
        collector.sources.apply_config = lambda _document: None  # type: ignore[method-assign]
        collector.config.fetch_once()
        doc = collector.config.current
        print(
            f"config version={doc['version']} poll={doc['config']['poll_seconds']}s "
            f"heartbeat={doc['config']['heartbeat_seconds']}s"
        )
        return 0

    def _sig(_signum: int, _frame: Any) -> None:
        collector.stop()

    # signal.signal은 메인 스레드에서만 등록 가능 — 여기(main)가 메인
    # 스레드이고, 엔진 스레드는 stop_event로만 종료된다.
    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    collector.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
