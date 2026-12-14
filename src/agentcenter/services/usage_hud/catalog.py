"""ProviderCatalog/ProviderInfo/StatusRef 포팅 (spec 011).

phosphor-hud Catalog.swift + Model.swift의 서버 측 표현 — 탐지(detect)는
connector 책임이라 여기서는 카탈로그 메타데이터(id/name/monogram/color/
category/sources/status/billingURL)만 둔다. ProviderInfo.lookup의
@profile base 조회·monogram/색상 생성 규칙도 함께 포팅한다.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

# DataSource — Catalog.swift enum의 문자열 표현.
LIVE_QUOTA = "liveQuota"
LOCAL_LOGS = "localLogs"
API_KEY = "apiKey"
LOCAL_SERVER = "localServer"
BILLING_SCREEN = "billingScreen"

# ProviderRegistry.native — 자체 라이브 쿼터 소스를 가진 7종.
NATIVE_PROVIDERS = frozenset(
    {"claude", "codex", "antigravity", "grok", "grokbot", "copilot", "muse"}
)

# StatusRef.Feed — ServiceStatus.swift/StatusFeeds의 공개 피드.
FEEDS = ("anthropic", "openai", "github", "xai", "googleCloud")


@dataclass(frozen=True)
class StatusRef:
    """프로바이더를 커버하는 공개 상태 피드 + 매칭 키워드."""

    feed: str
    components: tuple[str, ...] = ()
    incident_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    name: str
    monogram: str
    color_hex: str
    category: str
    sources: frozenset[str]
    status: StatusRef | None = None
    billing_url: str | None = None

    @property
    def screen_only(self) -> bool:
        return self.sources == frozenset({BILLING_SCREEN})


# (id, name, monogram, colorHex, category, sources, status, billingURL)
# — Catalog.swift ProviderCatalog.all + Model.swift catalog list를 합친
# 서버 카탈로그. 순서는 Swift와 동일하게 유지한다(첫 항목이 우선).
_SPECS: tuple[tuple[str, str, str, str, str, frozenset[str], StatusRef | None, str | None], ...] = (
    # Model.swift catalog list (PhosphorCore all보다 우선 — uniquingKeysWith first)
    (
        "claude",
        "Claude Code",
        "C",
        "#D97757",
        "subscription",
        frozenset({LIVE_QUOTA, LOCAL_LOGS, BILLING_SCREEN}),
        StatusRef("anthropic", ("Claude Code",), ("Claude Code",)),
        "https://claude.ai/settings/billing",
    ),
    (
        "codex",
        "Codex",
        "Cx",
        "#10A37F",
        "subscription",
        frozenset({LIVE_QUOTA, LOCAL_LOGS, BILLING_SCREEN}),
        StatusRef("openai", ("Codex",), ("Codex",)),
        "https://chatgpt.com/#settings/Subscription",
    ),
    (
        "perplexity",
        "Perplexity",
        "P",
        "#20B8CD",
        "subscription",
        frozenset({BILLING_SCREEN}),
        None,
        None,
    ),
    (
        "muse",
        "Muse Code",
        "M",
        "#0866FF",
        "subscription",
        frozenset({LIVE_QUOTA, BILLING_SCREEN}),
        None,
        None,
    ),
    ("kimi", "Kimi", "K", "#6366F1", "cli", frozenset({BILLING_SCREEN}), None, None),
    ("z.ai", "z.ai", "Z", "#3B82F6", "cli", frozenset({BILLING_SCREEN}), None, None),
    ("minimax", "MiniMax", "Mm", "#F43F5E", "api", frozenset({API_KEY}), None, None),
    ("deepseek", "DeepSeek", "D", "#4D6BFE", "api", frozenset({API_KEY}), None, None),
    ("mistral", "Mistral", "Mi", "#FA520F", "api", frozenset({API_KEY}), None, None),
    (
        "factory",
        "Droid",
        "Dr",
        "#F97316",
        "cli",
        frozenset({BILLING_SCREEN}),
        None,
        "https://app.factory.ai/settings/billing",
    ),
    # ProviderCatalog.all 나머지
    (
        "antigravity",
        "Antigravity",
        "A",
        "#34A853",
        "subscription",
        frozenset({LIVE_QUOTA, BILLING_SCREEN}),
        StatusRef("googleCloud", ("Gemini",)),
        "https://one.google.com/settings",
    ),
    (
        "grok",
        "Grok CLI",
        "X",
        "#E5E7EB",
        "subscription",
        frozenset({LIVE_QUOTA, BILLING_SCREEN}),
        StatusRef("xai", ("Grok Build and Cursor: CLI",)),
        "https://grok.com/?_s=billing",
    ),
    (
        "grokbot",
        "Grok Bot",
        "GB",
        "#7DD3FC",
        "subscription",
        frozenset({LIVE_QUOTA, BILLING_SCREEN}),
        StatusRef("xai", ("Grok Bot",)),
        None,
    ),
    (
        "copilot",
        "Copilot",
        "Co",
        "#8B5CF6",
        "subscription",
        frozenset({LIVE_QUOTA, BILLING_SCREEN}),
        StatusRef("github", ("Copilot",)),
        "https://github.com/settings/copilot",
    ),
    (
        "cursor",
        "Cursor",
        "Cu",
        "#9CA3AF",
        "editor",
        frozenset({BILLING_SCREEN}),
        StatusRef("xai", ("Grok Build and Cursor:", "IDE")),
        "https://cursor.com/dashboard?tab=billing",
    ),
    (
        "warp",
        "Warp",
        "W",
        "#01A4FF",
        "editor",
        frozenset({BILLING_SCREEN}),
        None,
        "https://app.warp.dev/settings/billing",
    ),
    (
        "jetbrains",
        "JetBrains AI",
        "JB",
        "#FE2857",
        "editor",
        frozenset({BILLING_SCREEN}),
        None,
        "https://account.jetbrains.com/licenses",
    ),
    (
        "zed",
        "Zed",
        "Z",
        "#084CCF",
        "editor",
        frozenset({BILLING_SCREEN}),
        None,
        "https://zed.dev/account",
    ),
    (
        "amp",
        "Amp",
        "Am",
        "#EF4444",
        "cli",
        frozenset({BILLING_SCREEN}),
        None,
        "https://ampcode.com/settings",
    ),
    (
        "droid",
        "Droid",
        "Dr",
        "#F97316",
        "cli",
        frozenset({BILLING_SCREEN}),
        None,
        "https://app.factory.ai/settings/billing",
    ),
    ("opencode", "OpenCode", "Oc", "#A3A3A3", "cli", frozenset({BILLING_SCREEN}), None, None),
    ("aider", "Aider", "Ai", "#14B8A6", "cli", frozenset({BILLING_SCREEN}), None, None),
    (
        "gemini-app",
        "Gemini app (web)",
        "Gw",
        "#8AB4F8",
        "subscription",
        frozenset({BILLING_SCREEN}),
        StatusRef("googleCloud", ("Gemini app", "Gemini")),
        "https://gemini.google.com/app",
    ),
    (
        "google-ai-credits",
        "Google AI credits (Flow/Whisk/Veo)",
        "Gc",
        "#FBBC04",
        "subscription",
        frozenset({BILLING_SCREEN}),
        None,
        "https://one.google.com/settings",
    ),
    (
        "gemini-api",
        "Gemini API (AI Studio)",
        "Gk",
        "#1A73E8",
        "api",
        frozenset({API_KEY}),
        StatusRef("googleCloud", ("Gemini API", "Generative Language", "AI Studio")),
        "https://aistudio.google.com/usage",
    ),
    (
        "vertex",
        "Vertex AI (gcloud)",
        "Vx",
        "#4285F4",
        "api",
        frozenset({BILLING_SCREEN}),
        StatusRef("googleCloud", ("Vertex",)),
        "https://console.cloud.google.com/billing",
    ),
    (
        "gemini",
        "Gemini CLI",
        "G",
        "#4796E3",
        "cli",
        frozenset({LOCAL_LOGS}),
        StatusRef("googleCloud", ("Gemini",)),
        None,
    ),
    ("cline", "Cline", "Cl", "#F5F5F5", "editor", frozenset({LOCAL_LOGS}), None, None),
    ("roo", "Roo Code", "Ro", "#FACC15", "editor", frozenset({LOCAL_LOGS}), None, None),
    ("openrouter", "OpenRouter", "OR", "#94A3B8", "api", frozenset({API_KEY}), None, None),
    (
        "openai-api",
        "OpenAI API",
        "OA",
        "#74AA9C",
        "api",
        frozenset({API_KEY}),
        StatusRef("openai", ("Chat Completions", "Responses")),
        None,
    ),
    (
        "anthropic-api",
        "Anthropic API",
        "An",
        "#CC785C",
        "api",
        frozenset({API_KEY}),
        StatusRef("anthropic", ("Claude API",)),
        None,
    ),
    (
        "devin",
        "Devin",
        "Dv",
        "#4F46E5",
        "subscription",
        frozenset({BILLING_SCREEN}),
        None,
        "https://app.devin.ai/settings/billing",
    ),
    ("lmstudio", "LM Studio", "LM", "#6D28D9", "local", frozenset({LOCAL_SERVER}), None, None),
)


def _build() -> dict[str, ProviderSpec]:
    out: dict[str, ProviderSpec] = {}
    for pid, name, mono, color, cat, sources, status, billing in _SPECS:
        # 첫 항목 우선(Model.swift list + catalog의 중복 id는 앞쪽 유지).
        out.setdefault(
            pid,
            ProviderSpec(
                id=pid,
                name=name,
                monogram=mono,
                color_hex=color,
                category=cat,
                sources=sources,
                status=status,
                billing_url=billing,
            ),
        )
    return out


BY_ID: dict[str, ProviderSpec] = _build()

# ProviderInfo.lookup의 생성 팔레트 — Swift와 동일 순서.
_GENERATED_PALETTE = ("#F59E0B", "#22D3EE", "#A3E635", "#F472B6", "#60A5FA", "#C084FC")


# 카탈로그에서 제거된 프로바이더 — 과거 리포트가 남긴 스냅샷/계정 행이
# 조회 뷰에 계속 표시되지 않도록 한다. 커스텀 providers.json 프로바이더는
# 이 목록에 없으므로 영향 없음.
RETIRED_BASES = frozenset({"windsurf", "ollama", "kilo", "kiro"})


def is_retired(provider_id: str) -> bool:
    """instance/id의 base가 제거된 프로바이더인지."""
    return base_id(provider_id).lower() in RETIRED_BASES


def base_id(provider_id: str) -> str:
    """ "codex@work" → "codex" — 프로필 인스턴스의 base id."""
    return provider_id.split("@", 1)[0]


@dataclass(frozen=True)
class ProviderInfo:
    """모델.swift ProviderInfo — id/name/monogram/colorHex."""

    id: str
    name: str
    monogram: str
    color_hex: str
    category: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "monogram": self.monogram,
            "color_hex": self.color_hex,
            "category": self.category or None,
        }


def provider_info(provider_id: str, *, name: str | None = None) -> ProviderInfo:
    """ProviderInfo.lookup 포팅 — @profile은 base 카탈로그를 물려받고,
    미등록 id는 monogram 2자 + id 해시 팔레트 색상을 생성한다."""
    pid = provider_id.strip()
    if "@" in pid:
        base, _, profile = pid.partition("@")
        spec = BY_ID.get(base.lower())
        if spec is not None:
            return ProviderInfo(
                id=pid,
                name=name or f"{spec.name} · {profile}",
                monogram=spec.monogram,
                color_hex=spec.color_hex,
                category=spec.category,
            )
    spec = BY_ID.get(pid.lower())
    if spec is not None:
        return ProviderInfo(
            id=spec.id,
            name=name or spec.name,
            monogram=spec.monogram,
            color_hex=spec.color_hex,
            category=spec.category,
        )
    display = name or pid[:1].upper() + pid[1:]
    digest = hashlib.sha256(pid.encode("utf-8")).hexdigest()
    # Swift는 unicodeScalars 합 % palette.count — 결정적 해시로 동등 효과.
    idx = int(digest[:8], 16) % len(_GENERATED_PALETTE)
    return ProviderInfo(
        id=pid,
        name=display,
        monogram=display[:2],
        color_hex=_GENERATED_PALETTE[idx],
    )


def spec_for(provider_id: str) -> ProviderSpec | None:
    """instance/id의 base에 해당하는 카탈로그 spec."""
    return BY_ID.get(base_id(provider_id).lower())


@dataclass(frozen=True)
class DetectedInfo:
    """detected_evidence + enabled 계산 입력."""

    evidence: str = ""


def default_order() -> list[str]:
    """Store.order — 네이티브 7종의 고정 기본 순서."""
    return ["claude", "codex", "antigravity", "grok", "grokbot", "copilot", "muse"]
