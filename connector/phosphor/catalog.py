"""프로바이더 카탈로그 데이터 모델 — phosphor PhosphorCore/Catalog.swift 포팅.

ProviderSpec(정적 정의)·Detection(설치 감지 규칙)·Detector(실행)·
ProviderSelection(enabled 계산)만 둔다 — ProviderInfo/UsageWindow 등 UI
모델은 models.py에 있다(catalog는 models를 import하지 않는다).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

HOME = Path.home()


class DataSource(StrEnum):
    """프로바이더 숫자의 출처 — liveQuota/localLogs/apiKey/localServer/billingScreen."""

    LIVE_QUOTA = "liveQuota"
    LOCAL_LOGS = "localLogs"
    API_KEY = "apiKey"
    LOCAL_SERVER = "localServer"
    BILLING_SCREEN = "billingScreen"


class ProviderCategory(StrEnum):
    SUBSCRIPTION = "subscription"
    API = "api"
    EDITOR = "editor"
    CLI = "cli"
    LOCAL = "local"


class StatusFeed(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GITHUB = "github"
    XAI = "xai"
    GOOGLE_CLOUD = "googleCloud"


@dataclass(frozen=True)
class Detection:
    """설치 판정 규칙 — PATH 바이너리, 앱 번들, 홈 상대 경로 중 하나라도 맞으면 설치."""

    binaries: tuple[str, ...] = ()
    apps: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()  # 홈 디렉터리 상대 경로


@dataclass(frozen=True)
class StatusRef:
    """공개 상태 페이지 매핑 — feed + 해당 컴포넌트/인시던트 키워드."""

    feed: StatusFeed
    components: tuple[str, ...] = ()
    incident_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderSpec:
    """카탈로그 1행 — id/name/monogram/colorHex/category/sources/detect/status."""

    id: str
    name: str
    monogram: str
    color_hex: str
    category: ProviderCategory
    sources: frozenset[DataSource]
    detect: Detection = field(default_factory=Detection)
    status: StatusRef | None = None
    billing_url: str | None = None
    api_key_env: str | None = None

    @property
    def keychain_service(self) -> str:
        """`security add-generic-password -s "Phosphor: <id>" -a default -w`."""
        return f"Phosphor: {self.id}"

    @property
    def screen_only(self) -> bool:
        return self.sources == frozenset({DataSource.BILLING_SCREEN})


def _d(*binaries: str, apps: tuple[str, ...] = (), paths: tuple[str, ...] = ()) -> Detection:
    return Detection(binaries=tuple(binaries), apps=apps, paths=paths)


def _s(
    id: str,
    name: str,
    monogram: str,
    color: str,
    category: ProviderCategory,
    sources: set[DataSource] | frozenset[DataSource],
    detect: Detection,
    status: StatusRef | None = None,
    billing_url: str | None = None,
    api_key_env: str | None = None,
) -> ProviderSpec:
    return ProviderSpec(
        id=id,
        name=name,
        monogram=monogram,
        color_hex=color,
        category=category,
        sources=frozenset(sources),
        detect=detect,
        status=status,
        billing_url=billing_url,
        api_key_env=api_key_env,
    )


_VSCODE_HOSTS = ("Code", "Code - Insiders", "Cursor", "Windsurf", "VSCodium", "Kiro")


def _extension_dirs(ext: str) -> tuple[str, ...]:
    return tuple(
        f"Library/Application Support/{host}/User/globalStorage/{ext}" for host in _VSCODE_HOSTS
    )


_LQ_LOGS_SCREEN = {DataSource.LIVE_QUOTA, DataSource.LOCAL_LOGS, DataSource.BILLING_SCREEN}
_LQ_SCREEN = {DataSource.LIVE_QUOTA, DataSource.BILLING_SCREEN}
_SCREEN = {DataSource.BILLING_SCREEN}

_PROVIDER_CATALOG: tuple[ProviderSpec, ...] = (
    # Native live-quota providers
    _s(
        "claude", "Claude Code", "C", "#D97757", ProviderCategory.SUBSCRIPTION,
        _LQ_LOGS_SCREEN,
        _d("claude", paths=(".claude",)),
        StatusRef(StatusFeed.ANTHROPIC, ("Claude Code",), ("Claude Code",)),
        billing_url="https://claude.ai/settings/billing",
    ),
    _s(
        "codex", "Codex", "Cx", "#10A37F", ProviderCategory.SUBSCRIPTION,
        _LQ_LOGS_SCREEN,
        _d("codex", paths=(".codex",)),
        StatusRef(StatusFeed.OPENAI, ("Codex",), ("Codex",)),
        billing_url="https://chatgpt.com/#settings/Subscription",
    ),
    _s(
        "antigravity", "Antigravity", "A", "#34A853", ProviderCategory.SUBSCRIPTION,
        _LQ_SCREEN,
        _d("agy", apps=("Antigravity.app",), paths=(".gemini/antigravity",)),
        StatusRef(StatusFeed.GOOGLE_CLOUD, ("Gemini",)),
        billing_url="https://one.google.com/settings",
    ),
    _s(
        "grok", "Grok CLI", "X", "#E5E7EB", ProviderCategory.SUBSCRIPTION,
        _LQ_SCREEN,
        _d("grok", paths=(".grok",)),
        StatusRef(StatusFeed.XAI, ("Grok Build and Cursor: CLI",)),
        billing_url="https://grok.com/?_s=billing",
    ),
    _s(
        "grokbot", "Grok Bot", "GB", "#7DD3FC", ProviderCategory.SUBSCRIPTION,
        _LQ_SCREEN,
        _d(apps=("Grok Bot.app",)),
        StatusRef(StatusFeed.XAI, ("Grok Bot",)),
    ),
    _s(
        "copilot", "Copilot", "Co", "#8B5CF6", ProviderCategory.SUBSCRIPTION,
        _LQ_SCREEN,
        _d(paths=(".config/github-copilot",)),
        StatusRef(StatusFeed.GITHUB, ("Copilot",)),
        billing_url="https://github.com/settings/copilot",
    ),
    _s(
        "muse", "Muse Code", "M", "#0866FF", ProviderCategory.SUBSCRIPTION,
        _LQ_SCREEN,
        _d("muse", paths=(".config/muse",)),
    ),
    # Subscriptions/editors without a public usage API
    _s(
        "cursor", "Cursor", "Cu", "#9CA3AF", ProviderCategory.EDITOR, _SCREEN,
        _d("cursor-agent", "cursor", apps=("Cursor.app",)),
        StatusRef(StatusFeed.XAI, ("Grok Build and Cursor:", "IDE")),
        billing_url="https://cursor.com/dashboard?tab=billing",
    ),
    _s(
        "warp", "Warp", "W", "#01A4FF", ProviderCategory.EDITOR, _SCREEN,
        _d(apps=("Warp.app",), paths=(".warp",)),
        billing_url="https://app.warp.dev/settings/billing",
    ),
    _s(
        "jetbrains", "JetBrains AI", "JB", "#FE2857", ProviderCategory.EDITOR, _SCREEN,
        _d(
            apps=(
                "IntelliJ IDEA.app", "IntelliJ IDEA Ultimate.app", "PyCharm.app",
                "WebStorm.app", "GoLand.app", "RustRover.app", "CLion.app", "Rider.app",
                "PhpStorm.app", "DataGrip.app", "Android Studio.app",
            ),
            paths=("Library/Application Support/JetBrains",),
        ),
        billing_url="https://account.jetbrains.com/licenses",
    ),
    _s(
        "zed", "Zed", "Z", "#084CCF", ProviderCategory.EDITOR, _SCREEN,
        _d("zed", apps=("Zed.app",), paths=(".config/zed",)),
        billing_url="https://zed.dev/account",
    ),
    _s(
        "amp", "Amp", "Am", "#EF4444", ProviderCategory.CLI, _SCREEN,
        _d("amp", paths=(".config/amp", ".local/share/amp")),
        billing_url="https://ampcode.com/settings",
    ),
    _s(
        "kimi", "Kimi Code", "K", "#6366F1", ProviderCategory.CLI, _SCREEN,
        _d("kimi", paths=(".kimi-code", ".kimi")),
    ),
    _s(
        "droid", "Droid", "Dr", "#F97316", ProviderCategory.CLI, _SCREEN,
        _d("droid", paths=(".factory",)),
        billing_url="https://app.factory.ai/settings/billing",
    ),
    _s(
        "opencode", "OpenCode", "Oc", "#A3A3A3", ProviderCategory.CLI, _SCREEN,
        _d("opencode", paths=(".local/share/opencode",)),
    ),
    _s(
        "aider", "Aider", "Ai", "#14B8A6", ProviderCategory.CLI, _SCREEN,
        _d("aider", paths=(".aider.conf.yml",)),
    ),
    # Google AI surfaces that agy /usage does NOT cover
    _s(
        "gemini-app", "Gemini app (web)", "Gw", "#8AB4F8", ProviderCategory.SUBSCRIPTION,
        _SCREEN, _d(),
        StatusRef(StatusFeed.GOOGLE_CLOUD, ("Gemini app", "Gemini")),
        billing_url="https://gemini.google.com/app",
    ),
    _s(
        "google-ai-credits", "Google AI credits (Flow/Whisk/Veo)", "Gc", "#FBBC04",
        ProviderCategory.SUBSCRIPTION, _SCREEN, _d(),
        billing_url="https://one.google.com/settings",
    ),
    _s(
        "gemini-api", "Gemini API (AI Studio)", "Gk", "#1A73E8", ProviderCategory.API,
        {DataSource.API_KEY}, _d(),
        StatusRef(StatusFeed.GOOGLE_CLOUD, ("Gemini API", "Generative Language", "AI Studio")),
        billing_url="https://aistudio.google.com/usage",
        api_key_env="GEMINI_API_KEY",
    ),
    _s(
        "vertex", "Vertex AI (gcloud)", "Vx", "#4285F4", ProviderCategory.API, _SCREEN,
        _d("gcloud", paths=(".config/gcloud/configurations",)),
        StatusRef(StatusFeed.GOOGLE_CLOUD, ("Vertex",)),
        billing_url="https://console.cloud.google.com/billing",
    ),
    # Local session logs with token counts
    _s(
        "gemini", "Gemini CLI", "G", "#4796E3", ProviderCategory.CLI,
        {DataSource.LOCAL_LOGS},
        _d("gemini", paths=(".gemini/tmp",)),
        StatusRef(StatusFeed.GOOGLE_CLOUD, ("Gemini",)),
    ),
    _s(
        "cline", "Cline", "Cl", "#F5F5F5", ProviderCategory.EDITOR,
        {DataSource.LOCAL_LOGS},
        _d(paths=_extension_dirs("saoudrizwan.claude-dev")),
    ),
    _s(
        "roo", "Roo Code", "Ro", "#FACC15", ProviderCategory.EDITOR,
        {DataSource.LOCAL_LOGS},
        _d(paths=_extension_dirs("rooveterinaryinc.roo-cline")),
    ),
    # API keys
    _s(
        "openrouter", "OpenRouter", "OR", "#94A3B8", ProviderCategory.API,
        {DataSource.API_KEY}, _d(), api_key_env="OPENROUTER_API_KEY",
    ),
    _s(
        "openai-api", "OpenAI API", "OA", "#74AA9C", ProviderCategory.API,
        {DataSource.API_KEY}, _d(),
        StatusRef(StatusFeed.OPENAI, ("Chat Completions", "Responses")),
        api_key_env="OPENAI_ADMIN_KEY",
    ),
    _s(
        "anthropic-api", "Anthropic API", "An", "#CC785C", ProviderCategory.API,
        {DataSource.API_KEY}, _d(),
        StatusRef(StatusFeed.ANTHROPIC, ("Claude API",)),
        api_key_env="ANTHROPIC_ADMIN_KEY",
    ),
    # Devin — 사용량 API 없음, 설치 감지 + 빌링 화면 안내만.
    _s(
        "devin", "Devin", "Dv", "#4F46E5", ProviderCategory.SUBSCRIPTION, _SCREEN,
        _d("devin", paths=(".config/devin", ".local/share/devin")),
        billing_url="https://app.devin.ai/settings/billing",
    ),
    _s(
        "lmstudio", "LM Studio", "LM", "#6D28D9", ProviderCategory.LOCAL,
        {DataSource.LOCAL_SERVER},
        _d("lms", apps=("LM Studio.app",), paths=(".lmstudio",)),
    ),
)

PROVIDER_CATALOG: tuple[ProviderSpec, ...] = _PROVIDER_CATALOG
BY_ID: dict[str, ProviderSpec] = {s.id: s for s in PROVIDER_CATALOG}


def spec(provider_id: str) -> ProviderSpec | None:
    return BY_ID.get(provider_id.lower())


class FileProbe(Protocol):
    """Detector가 파일시스템에 묻는 최소 인터페이스 — 테스트는 fake로 교체."""

    def exists(self, path: str) -> bool: ...
    def is_executable(self, path: str) -> bool: ...


class LocalFileProbe:
    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def is_executable(self, path: str) -> bool:
        return os.path.isfile(path) and os.access(path, os.X_OK)


class Detector:
    """설치 감지 — PATH 바이너리 + 앱 디렉터리 + 홈 상대 경로.

    GUI 앱은 PATH가 빈약하므로 /opt/homebrew/bin 등 고정 경로와 사용자
    설치 디렉터리를 항상 검색한다(Swift Detector와 동일 규칙)."""

    def __init__(
        self,
        home: str | Path | None = None,
        environment_path: str | None = None,
        probe: FileProbe | None = None,
    ) -> None:
        self.home = str(home) if home is not None else str(HOME)
        self.probe = probe or LocalFileProbe()
        env_path = (
            environment_path
            if environment_path is not None
            else os.environ.get("PATH", "")
        )
        dirs = [d for d in env_path.split(os.pathsep) if d]
        dirs += [
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            f"{self.home}/.local/bin",
            f"{self.home}/.bun/bin",
            f"{self.home}/.npm-global/bin",
            f"{self.home}/.cargo/bin",
            f"{self.home}/bin",
        ]
        seen: set[str] = set()
        self.search_path = []
        for d in dirs:
            if d and d not in seen:
                seen.add(d)
                self.search_path.append(d)
        self.app_dirs = ["/Applications", f"{self.home}/Applications", "/Applications/Setapp"]

    def evidence(self, provider_spec: ProviderSpec) -> str | None:
        """spec이 설치됐다는 첫 증거 문자열("bin x"/"app X.app"/"~/path")."""
        for b in provider_spec.detect.binaries:
            if any(self.probe.is_executable(f"{d}/{b}") for d in self.search_path):
                return f"bin {b}"
        for a in provider_spec.detect.apps:
            if any(self.probe.exists(f"{d}/{a}") for d in self.app_dirs):
                return f"app {a}"
        for p in provider_spec.detect.paths:
            if self.probe.exists(f"{self.home}/{p}"):
                return f"~/{p}"
        return None

    def detected(
        self,
        specs: list[ProviderSpec] | tuple[ProviderSpec, ...] | None = None,
    ) -> dict[str, str]:
        out: dict[str, str] = {}
        for s in PROVIDER_CATALOG if specs is None else specs:
            ev = self.evidence(s)
            if ev is not None:
                out[s.id] = ev
        return out


class ProviderSelection:
    """활성 프로바이더 계산 — 사용자 override가 우선, 없으면 detected 기준."""

    @staticmethod
    def enabled(
        catalog: list[ProviderSpec] | tuple[ProviderSpec, ...],
        detected: set[str] | frozenset[str],
        overrides: dict[str, bool] | None = None,
    ) -> list[str]:
        overrides = overrides or {}
        return [
            s.id
            for s in catalog
            if overrides.get(s.id, s.id in detected)
        ]
