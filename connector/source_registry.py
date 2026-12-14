"""도구(소스) 정의 단일 표 — 전용 수집기 클래스·어댑터·``main()``을 이 표에서 만든다.

배경: 도구마다 (1) 어댑터 클래스 (2) 전용 수집기 클래스와 ``main()``
(3) ``local_agent_collector`` 소스 표 (4) ``pc_collector`` 등록이 같은 정보를
따로 들고 있어, 도구를 하나 추가할 때마다 여러 곳을 맞춰야 했다. 이 모듈은
도구 정의를 :class:`ToolSpec` 한 줄로 모으고, 나머지는 거기서 생성한다.

새 도구를 추가하는 방법 — 스캐너 함수를 만들고 :data:`TOOL_SPECS`에 한 줄을 더한다.
모델은 로그의 문자열을 그대로 쓰므로 모델 추가에는 코드가 필요 없다.

스캐너는 ``"모듈:함수"`` 문자열로 가리킨다(실제 사용 시점에 불러온다). 그래서
이 모듈이 각 도구 모듈을 가져오지 않아 순환 import가 생기지 않고, 도구 모듈이
이 모듈의 ``run_main``을 가져다 쓸 수 있다.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from connector.adapters.devin import DevinAdapter
from connector.collector_common import (
    CollectorEngine,
    SessionSnapshot,
    _env_float,
    _env_int,
    acquire_instance_lock,
    load_env_file,
)

logger = logging.getLogger("agentcenter.source_registry")

REPO_ROOT = Path(__file__).resolve().parents[1]

COLLECTOR_LOG_MAX_BYTES = 5 * 1024 * 1024
COLLECTOR_LOG_BACKUP_COUNT = 3


def rotating_log_handler(path: str | Path) -> RotatingFileHandler:
    """Windows 수집기 로그: 고정 파일에 덧붙이고 크기 초과 시 3세대 보관."""
    log_path = Path(path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    return RotatingFileHandler(
        log_path,
        maxBytes=COLLECTOR_LOG_MAX_BYTES,
        backupCount=COLLECTOR_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )


@dataclass(frozen=True)
class MainDefaults:
    """``main()``이 환경변수가 없을 때 쓰는 플랫폼별 기본값(없으면 None)."""

    log_handlers: list[logging.Handler] | None = None
    env_file: str | None = None
    state_path: Path | None = None


@dataclass(frozen=True)
class ToolSpec:
    """도구 하나의 정의 — 서버 identity, 원본 위치, 스캐너, 실행 설정."""

    name: str  # 내부 이름(세션 키 접두사·락 이름): claude|codex|gemini|devin
    class_name: str  # 생성하는 수집기 클래스 이름(기존 이름 유지)
    client_name: str
    provider_family: str
    surface: str
    evidence: str
    scanner_ref: str  # "모듈:함수"
    env_dir: str  # 원본 폴더를 지정하는 환경변수
    default_dir: Callable[[], Path]
    env_prefix: str  # CLAUDE → CLAUDE_STATE_PATH / _POLL_SECONDS / ...
    connector_env: str  # 단독 실행용 env 파일 경로 환경변수
    default_state: Callable[[], Path]
    # 세션별로 분류된 client_name 중 payload에 그대로 싣는 값(없으면 기본값 고정).
    allowed_client_names: frozenset[str] = frozenset()
    session_cls: type = SessionSnapshot
    main_defaults: Callable[[], MainDefaults] | None = field(default=None)
    runtime_clients: tuple[str, ...] = ()
    runtime_classifier_ref: str = ""
    runtime_linux_classifier_ref: str = ""

    @property
    def event_prefix(self) -> str:
        return f"{self.name}-"

    def scanner(self) -> Callable[..., Any]:
        """``scanner_ref``가 가리키는 스캔 함수를 불러온다."""
        module, _, func = self.scanner_ref.partition(":")
        return getattr(importlib.import_module(module), func)


def _codex_main_defaults() -> MainDefaults:
    """Windows Codex 데모 설치의 기본값(로그 파일·env 파일·상태 위치)."""
    if os.name != "nt":
        return MainDefaults()
    log_dir = REPO_ROOT / "logs" / "local-demo"
    log_dir.mkdir(parents=True, exist_ok=True)
    return MainDefaults(
        log_handlers=[
            rotating_log_handler(log_dir / "windows_codex_collector.log")
        ],
        env_file=str(REPO_ROOT / "data" / "local-demo" / "secrets" / "windows_codex.env"),
        state_path=REPO_ROOT / "data" / "local-demo" / "windows-codex" / "state.json",
    )


TOOL_SPECS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            name="claude",
            class_name="ClaudeCodeCollector",
            client_name="claude-unknown",
            provider_family="anthropic",
            surface="unknown",
            evidence="claude-local",
            scanner_ref="connector.scanners.claude:scan_claude",
            env_dir="CLAUDE_PROJECTS_DIR",
            default_dir=lambda: Path.home() / ".claude" / "projects",
            env_prefix="CLAUDE",
            connector_env="AGENTCENTER_CLAUDE_CONNECTOR_ENV",
            default_state=lambda: Path.home() / ".agentcenter-claude-collector" / "state.json",
            allowed_client_names=frozenset({
                "claude-code", "claude-desktop", "claude-unknown", "claude-conflict",
            }),
            runtime_clients=("claude-code", "claude-desktop"),
            runtime_classifier_ref="connector.scanners.claude:classify_claude_processes",
            runtime_linux_classifier_ref="connector.scanners.claude:classify_claude_linux_processes",
        ),
        ToolSpec(
            name="codex",
            class_name="CodexCollector",
            client_name="codex",
            provider_family="openai",
            surface="codex-cli",
            evidence="codex-cli",
            scanner_ref="connector.scanners.codex:scan_codex",
            env_dir="CODEX_SESSIONS_DIR",
            default_dir=lambda: Path.home() / ".codex" / "sessions",
            env_prefix="CODEX",
            connector_env="AGENTCENTER_CODEX_CONNECTOR_ENV",
            default_state=lambda: Path.home() / ".agentcenter-codex-collector" / "state.json",
            allowed_client_names=frozenset({"codex", "codex-desktop", "codex-unknown"}),
            main_defaults=_codex_main_defaults,
            runtime_clients=("codex", "codex-desktop"),
            runtime_classifier_ref="connector.scanners.codex:classify_codex_processes",
            runtime_linux_classifier_ref="connector.scanners.codex:classify_codex_linux_processes",
        ),
        ToolSpec(
            name="gemini",
            class_name="GeminiCollector",
            client_name="antigravity",
            provider_family="google",
            surface="antigravity-cli",
            evidence="antigravity-cli",
            scanner_ref="connector.scanners.gemini:scan_gemini_all",
            env_dir="GEMINI_CONVERSATIONS_DIR",
            default_dir=lambda: Path.home() / ".gemini" / "antigravity-cli" / "conversations",
            env_prefix="GEMINI",
            connector_env="AGENTCENTER_GEMINI_CONNECTOR_ENV",
            default_state=lambda: Path.home() / ".agentcenter-gemini-collector" / "state.json",
            allowed_client_names=frozenset({"antigravity", "antigravity-desktop"}),
            runtime_clients=("antigravity", "antigravity-desktop"),
            runtime_classifier_ref="connector.scanners.gemini:classify_antigravity_processes",
            runtime_linux_classifier_ref="connector.scanners.gemini:classify_antigravity_linux_processes",
        ),
        ToolSpec(
            name="devin",
            class_name="DevinCollector",
            client_name="devin",
            provider_family="cognition",
            surface="devin-cli",
            evidence="devin-cli",
            scanner_ref="connector.devin_collector:scan_devin",
            env_dir="DEVIN_DATA_DIR",
            default_dir=lambda: Path.home() / ".local" / "share" / "devin" / "cli",
            env_prefix="DEVIN",
            connector_env="AGENTCENTER_DEVIN_CONNECTOR_ENV",
            default_state=lambda: (
                Path.home() / ".local" / "share" / "agentcenter-devin-collector" / "state.json"
            ),
        ),
    )
}


# ---------------------------------------------------------------------------
# 생성 — 어댑터 · 수집기 클래스
# ---------------------------------------------------------------------------

def observe_runtime() -> dict[str, str]:
    """OS별 프로세스 목록을 한 번 읽고 도구 표의 판별기로 나눠 관측한다."""
    specs = [spec for spec in TOOL_SPECS.values() if spec.runtime_classifier_ref]
    result = {client: "unknown" for spec in specs for client in spec.runtime_clients}
    if sys.platform not in {"win32", "linux"}:
        return result
    from connector import process_snapshot

    try:
        if sys.platform == "win32":
            processes = process_snapshot.read_windows_processes()
            complete = True
        else:
            processes, complete = process_snapshot.read_linux_processes()
    except OSError:
        return result
    for spec in specs:
        ref = (spec.runtime_classifier_ref if sys.platform == "win32"
               else spec.runtime_linux_classifier_ref)
        if not ref:
            continue
        module, _, func = ref.partition(":")
        try:
            states = getattr(importlib.import_module(module), func)(processes, complete=complete)
            for client in spec.runtime_clients:
                value = states.get(client)
                if value in {"running", "stopped", "unknown"}:
                    result[client] = value
        except (OSError, ImportError, AttributeError, TypeError, ValueError):
            logger.warning("runtime classification unavailable: %s", spec.name)
    return result


_adapter_cache: dict[str, type] = {}
_collector_cache: dict[str, type] = {}


def adapter_class(spec: ToolSpec) -> type:
    """봉투 변환 어댑터 — ``DevinAdapter`` 계약에 도구별 client_name 규칙만 더한다."""
    cached = _adapter_cache.get(spec.name)
    if cached is not None:
        return cached
    allowed = spec.allowed_client_names

    def normalize(self: DevinAdapter, record: dict[str, Any]) -> dict[str, Any]:
        event = DevinAdapter.normalize(self, record)
        client_name = record.get("client_name")
        # 수집기가 세션별로 분류한 값(데스크톱/CLI 등)은 허용 목록 안에서만 유지한다.
        if isinstance(client_name, str) and client_name in allowed:
            event["payload"]["client_name"] = client_name
        return event

    namespace: dict[str, Any] = {"client_name": spec.client_name, "__doc__": spec.name}
    if allowed:
        namespace["normalize"] = normalize
    cls = type(f"{spec.class_name[:-9]}Adapter", (DevinAdapter,), namespace)
    _adapter_cache[spec.name] = cls
    return cls


_MODEL_PROVIDER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic"),
    ("anthropic/", "anthropic"),
    ("gpt-", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("codex", "openai"),
    ("openai/", "openai"),
    ("gemini", "google"),
    ("google/", "google"),
    ("devin", "cognition"),
)


def infer_model_provider(model: str | None) -> str | None:
    """모델명 접두사로 실제 모델 제공자(anthropic/openai/google/cognition)를 판별한다."""
    raw = (model or "").strip().lower()
    if not raw:
        return None
    for prefix, provider in _MODEL_PROVIDER_PREFIXES:
        if raw.startswith(prefix):
            return provider
    return None


def collector_class(spec: ToolSpec) -> type[CollectorEngine]:
    """도구 하나를 스캔해 events/batch로 보내는 수집기 클래스를 만든다."""
    cached = _collector_cache.get(spec.name)
    if cached is not None:
        return cached

    def _scan_sessions(self: CollectorEngine, now: float) -> list[SessionSnapshot]:
        return spec.scanner()(self.data_dir, now, max_sessions=self.max_sessions)

    cls = type(
        spec.class_name,
        (CollectorEngine,),
        {
            "__doc__": f"{spec.name} 스캔 결과를 diff해 events/batch로 emit한다(표에서 생성).",
            "__module__": __name__,
            "tool": spec.name,
            "client_name": spec.client_name,
            "provider_family": spec.provider_family,
            "surface": spec.surface,
            "evidence": spec.evidence,
            "event_prefix": spec.event_prefix,
            "session_cls": spec.session_cls,
            "adapter_cls": adapter_class(spec),
            "_scan_sessions": _scan_sessions,
        },
    )
    _collector_cache[spec.name] = cls
    return cls


# ---------------------------------------------------------------------------
# 단독 실행 — 도구 공통 main()
# ---------------------------------------------------------------------------


def run_main(name: str) -> int:
    """``python -m connector.<tool>_collector`` 공통 진입점.

    종료 코드: 2 = base url/token 없음, 3 = 같은 상태 파일을 쓰는 수집기가 이미 실행 중."""
    spec = TOOL_SPECS[name]
    defaults = spec.main_defaults() if spec.main_defaults else MainDefaults()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=defaults.log_handlers,
    )
    env_file = os.environ.get(spec.connector_env) or defaults.env_file
    if env_file:
        load_env_file(Path(env_file))
    base_url = os.environ.get("AGENTCENTER_BASE_URL", "").strip()
    token = os.environ.get("AGENTCENTER_CONNECTOR_TOKEN", "").strip()
    if not base_url or not token:
        logger.error("AGENTCENTER_BASE_URL and AGENTCENTER_CONNECTOR_TOKEN are required")
        return 2
    data_dir = Path(os.environ.get(spec.env_dir) or spec.default_dir())
    state_path = Path(
        os.environ.get(f"{spec.env_prefix}_STATE_PATH")
        or defaults.state_path
        or spec.default_state()
    )
    # 단일 인스턴스 보장 — 같은 state 파일을 쓰는 두 수집기가 동시에 돌면
    # seq/토탈 기준선이 서로를 덮어쓴다. 락은 프로세스 수명 동안 유지한다.
    lock_fh = acquire_instance_lock(state_path.with_name(state_path.name + ".lock"), spec.name)
    if lock_fh is None:
        return 3
    collector = collector_class(spec)(
        base_url=base_url,
        token=token,
        data_dir=data_dir,
        state_path=state_path,
        poll_seconds=_env_float(f"{spec.env_prefix}_POLL_SECONDS", 30.0),
        heartbeat_seconds=_env_float(f"{spec.env_prefix}_HEARTBEAT_SECONDS", 60.0),
        max_sessions=_env_int(f"{spec.env_prefix}_MAX_SESSIONS", 50),
    )
    collector.run()
    return 0


if __name__ == "__main__":
    # python -m connector.source_registry <tool>
    sys.exit(run_main(sys.argv[1] if len(sys.argv) > 1 else "claude"))
