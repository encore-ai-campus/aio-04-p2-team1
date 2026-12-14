"""connector.phosphor 공용 브리지 — 커넥터 코어(models/catalog/http/shell/keychain)
와 sources.native.single()을 우선 사용하고, 아직 머지되지 않은 브랜치에서도
모듈이 standalone으로 동작하도록 최소 호환 구현으로 폴백한다.

폴백 구현은 phosphor-hud 원본과 커넥터 코어 포팅본(sources/native.py,
catalog.py, models.py)의 의미를 그대로 따른다 — 실제 모듈이 보이면 항상
실제 모듈이 우선한다.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HOME = Path.home()

# 에러 문자열에 섞여 들어올 수 있는 비밀값 패턴 — 보고/로그에 원문 금지.
# \b로 "monkey=…" 같은 일반 단어는 건드리지 않는다.
_SECRET_RE = re.compile(
    r"(?i)(bearer\s+|\b(?:api[-_]?key|access[-_]?token|auth[-_]?token|token|key|"
    r"secret|password)\s*[:=]\s*)[\"']?[^\s\"',;)}]+"
    r"|\b(?:sk|xox[a-z])-[A-Za-z0-9_-]{8,}"
    r"|\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{8,}"
)


def safe_error(e: BaseException | str | None, *, limit: int = 300) -> str:
    """예외 메시지에서 비밀값을 지운다 — state_message/note에 그대로 쓰지 말 것."""
    msg = _SECRET_RE.sub(lambda m: (m.group(1) or "") + "***", "" if e is None else str(e))
    return msg[:limit]


def _try_import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except Exception:
        return None


_models = _try_import("connector.phosphor.models")
_catalog = _try_import("connector.phosphor.catalog")
_http = _try_import("connector.phosphor.http")
_shell = _try_import("connector.phosphor.shell")
_keychain = _try_import("connector.phosphor.keychain")
_native = _try_import("connector.phosphor.sources.native")
_authrefresh = _try_import("connector.phosphor.authrefresh")

HAVE_CORE = _models is not None and _catalog is not None


# ---------------------------------------------------------------------------
# Fallback: models.py 최소 호환본
# ---------------------------------------------------------------------------


def num(value: Any) -> float | None:
    """Swift num(_:) — 숫자/숫자 문자열만 Double로. bool 제외."""
    if _models is not None:
        return _models.num(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _parse_iso(s: str) -> datetime | None:
    text = s.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    m = re.search(r"\.\d{7,}(?=[+-]|$)", text)
    if m:
        text = text[: m.start()] + "." + m.group(0)[1:7] + text[m.end() :]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def date_value(value: Any) -> datetime | None:
    """Swift Fmt.date(_:) — epoch 초/밀리초 또는 ISO 문자열 → aware datetime."""
    if _models is not None:
        return _models.date_value(value)
    if isinstance(value, str):
        n = num(value)
        if n is not None:
            return _epoch(n)
        return _parse_iso(value)
    n = num(value)
    if n is None or n <= 0:
        return None
    return _epoch(n)


def _epoch(n: float) -> datetime:
    return datetime.fromtimestamp(n / 1000 if n > 10_000_000_000 else n, UTC)


def iso_date_only(value: Any) -> datetime | None:
    """ScreenReadings.date — "YYYY-MM-DD"는 로컬 자정, 아니면 date_value."""
    if isinstance(value, str) and len(value) == 10:
        try:
            y, m, d = (int(p) for p in value.split("-"))
            # 로컬 자정 aware — now(aware)와 비교 가능해야 한다.
            return datetime(y, m, d).astimezone()
        except ValueError:
            return None
    return date_value(value)


def expand_tilde(path: str) -> str:
    if _models is not None:
        return _models.expand_tilde(path)
    return os.path.expanduser(path)


def read_json_file(path: Any) -> dict[str, Any] | None:
    if _models is not None:
        return _models.read_json_file(path)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def atomic_write_json(path: Path, obj: Any) -> None:
    """임시 파일에 쓰고 os.replace — 부분 쓰기 상태파일 방지.

    mkstemp로 만든 고유 이름 + O_EXCL이라 심볼릭 링크 선점 공격이 안 통한다."""
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def fmt_compact(v: float) -> str:
    if _models is not None:
        return _models.fmt_compact(v)
    a = abs(v)

    def f(x: float, suffix: str) -> str:
        t = f"{x:.0f}" if x >= 100 else f"{x:.1f}"
        if t.endswith(".0"):
            t = t[:-2]
        return t + suffix

    if a >= 1e9:
        return f(v / 1e9, "B")
    if a >= 1e6:
        return f(v / 1e6, "M")
    if a >= 1e4:
        return f(v / 1e3, "K")
    if a == round(a):
        return str(int(v))
    return f"{v:.1f}"


def fmt_amount(v: float, unit: str, *, bare: bool = False) -> str:
    if _models is not None:
        return _models.fmt_amount(v, unit, bare=bare)
    u = unit.strip()
    if u.lower() in ("usd", "$"):
        if v >= 10_000:
            return "$" + fmt_compact(v)
        if v >= 1000:
            return "$" + f"{v:,.0f}"
        return f"${v:.2f}"
    n = fmt_compact(v)
    return n if bare or not u else f"{n} {u}"


def money(v: float, currency: str) -> str:
    """Fmt.money 포팅 — "$200"/"₩290,000" 형태(통화 코드별 간단 포맷)."""
    sym = {"USD": "$", "KRW": "₩", "EUR": "€", "JPY": "¥"}.get(currency.upper(), currency + " ")
    if currency.upper() == "KRW":
        return f"₩{v:,.0f}"
    if v == round(v):
        return f"{sym}{v:,.0f}"
    return f"{sym}{v:,.2f}"


def short_date(d: datetime) -> str:
    """Fmt.shortDate — "Dec 27 14:32" 형태."""
    return d.strftime("%b %d %H:%M")


# ---------------------------------------------------------------------------
# Fallback: ProviderError / ProviderInfo / Measure / UsageWindow / ProviderSnapshot
# ---------------------------------------------------------------------------


class ProviderError(Exception):
    """소스 오류 — kind가 스냅샷 state로 매핑된다(Swift ProviderError.state)."""

    def __init__(self, kind: str, message: str = "") -> None:
        self.kind = kind  # not_configured | expired | idle | http | parse
        self.message = message or kind
        super().__init__(self.message)

    @classmethod
    def not_configured(cls, message: str) -> ProviderError:
        return cls("not_configured", message)

    @classmethod
    def expired(cls, message: str = "login expired") -> ProviderError:
        return cls("expired", message)

    @classmethod
    def idle(cls, message: str) -> ProviderError:
        return cls("idle", message)

    @classmethod
    def http(cls, code: int) -> ProviderError:
        return cls("http", f"HTTP {code}")

    @classmethod
    def parse(cls, message: str) -> ProviderError:
        return cls("parse", message)

    @property
    def description(self) -> str:
        if self.kind == "http":
            return self.message or "HTTP error"
        if self.kind == "parse":
            return f"parse: {self.message}"
        return self.message

    @property
    def state(self) -> tuple[str, str | None]:
        if self.kind == "not_configured":
            return ("unavailable", self.message)
        if self.kind == "idle":
            return ("idle", self.message)
        return ("error", self.description)


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    name: str
    monogram: str
    color_hex: str
    category: str = ""

    @classmethod
    def lookup(
        cls, provider_id: str, name: str | None = None, color_hex: str | None = None
    ) -> ProviderInfo:
        cat = provider_catalog()
        if "@" in provider_id:
            base_id, _, profile = provider_id.partition("@")
            base = cat.get(base_id.lower())
            if base is not None:
                return cls(
                    id=provider_id,
                    name=name or f"{base.name} · {profile}",
                    monogram=base.monogram,
                    color_hex=color_hex or base.color_hex,
                )
        known = cat.get(provider_id.lower())
        if known is not None:
            return cls(
                id=known.id,
                name=name or known.name,
                monogram=known.monogram,
                color_hex=color_hex or known.color_hex,
            )
        display = name or provider_id.capitalize()
        palette = ["#F59E0B", "#22D3EE", "#A3E635", "#F472B6", "#60A5FA", "#C084FC"]
        idx = sum(ord(c) for c in provider_id) % len(palette)
        return cls(
            id=provider_id, name=display, monogram=display[:2], color_hex=color_hex or palette[idx]
        )


@dataclass(frozen=True)
class Measure:
    kind: str  # "quota" | "balance" | "meter"
    left: float | None = None
    total: float | None = None
    unit: str = ""
    used: float | None = None

    @staticmethod
    def quota() -> Measure:
        return Measure("quota")

    @staticmethod
    def balance(left: float, total: float | None, unit: str) -> Measure:
        return Measure("balance", left=left, total=total, unit=unit)

    @staticmethod
    def meter(used: float, unit: str) -> Measure:
        return Measure("meter", used=used, unit=unit)


@dataclass
class UsageWindow:
    label: str
    used_percent: float = 0.0
    resets_at: datetime | None = None
    window_seconds: float | None = None
    active_session: bool = True
    measure: Measure = field(default_factory=Measure.quota)
    detail: str | None = None
    tags: list[str] = field(default_factory=list)

    @property
    def amount_text(self) -> str | None:
        m = self.measure
        if m.kind == "balance":
            left = m.left or 0.0
            if m.total is not None and m.total > 0:
                return (
                    f"{fmt_amount(left, m.unit, bare=True)} of {fmt_amount(m.total, m.unit)} left"
                )
            return f"{fmt_amount(left, m.unit)} left"
        if m.kind == "meter":
            return fmt_amount(m.used or 0.0, m.unit or "")
        return None

    @classmethod
    def balance_window(
        cls,
        label: str,
        left: float,
        total: float | None,
        unit: str,
        *,
        resets_at: datetime | None = None,
        window_seconds: float | None = None,
    ) -> UsageWindow:
        used = 0.0
        if total is not None and total > 0:
            used = min(100.0, max(0.0, (total - left) / total * 100))
        return cls(
            label=label,
            used_percent=used,
            resets_at=resets_at,
            window_seconds=window_seconds,
            measure=Measure.balance(left, total, unit),
        )

    @classmethod
    def meter_window(
        cls,
        label: str,
        used: float,
        unit: str,
        *,
        resets_at: datetime | None = None,
        window_seconds: float | None = None,
    ) -> UsageWindow:
        return cls(
            label=label,
            used_percent=0.0,
            resets_at=resets_at,
            window_seconds=window_seconds,
            measure=Measure.meter(used, unit),
        )

    def to_dict(self) -> dict[str, Any]:
        m = self.measure
        out: dict[str, Any] = {
            "label": self.label,
            "kind": m.kind,
            "used_percent": round(self.used_percent, 4),
            "resets_at": self.resets_at.isoformat() if self.resets_at else None,
            "window_seconds": self.window_seconds,
            "active_session": self.active_session,
            "detail": self.detail,
            "tags": list(self.tags),
        }
        if m.kind == "balance":
            out.update(left=m.left, total=m.total, unit=m.unit)
        elif m.kind == "meter":
            out.update(used=m.used, unit=m.unit)
        return out


@dataclass
class ProviderSnapshot:
    info: ProviderInfo
    state: str = "loading"  # loading | ok | idle | unavailable | error
    state_message: str | None = None
    windows: list[UsageWindow] = field(default_factory=list)
    plan: str | None = None
    plan_override: str | None = None
    stale_note: str | None = None
    updated_at: datetime | None = None

    @property
    def effective_plan(self) -> str | None:
        return self.plan_override or self.plan

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.info.id,
            "provider": self.info.id.split("@", 1)[0],
            "state": self.state,
            "state_message": self.state_message,
            "plan": self.effective_plan,
            "windows": [w.to_dict() for w in self.windows],
            "stale_note": self.stale_note,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


def _bind(name: str, fallback: Any) -> Any:
    """실제 models 심볼이 있으면 그것, 없으면 폴백."""
    if _models is not None and hasattr(_models, name):
        return getattr(_models, name)
    return fallback


ProviderError_ = ProviderError  # 타입 힌트용 별칭
ProviderInfo_ = ProviderInfo
Measure_ = Measure
UsageWindow_ = UsageWindow
ProviderSnapshot_ = ProviderSnapshot

if _models is not None:
    ProviderError = _models.ProviderError  # type: ignore[misc]
    ProviderInfo = _models.ProviderInfo  # type: ignore[misc]
    Measure = _models.Measure  # type: ignore[misc]
    UsageWindow = _models.UsageWindow  # type: ignore[misc]
    ProviderSnapshot = _models.ProviderSnapshot  # type: ignore[misc]


def single(info: Any, body: Any) -> list[Any]:
    """Swift UsageSource.single — ProviderError→state 매핑 래퍼(동기)."""
    if _native is not None and hasattr(_native, "single"):
        snaps = _native.single(info, body)
        # 실제 core 모듈 경로도 state_message에 비밀값이 섞일 수 있다
        # (HTTP 오류 본문·예외 문자열) — 보고 전에 한 번 더 스크럽한다.
        for s in snaps:
            if getattr(s, "state_message", None):
                s.state_message = safe_error(s.state_message, limit=200)
        return snaps
    now = datetime.now(UTC)
    PE = ProviderError if _models is not None else ProviderError_
    PS = ProviderSnapshot if _models is not None else ProviderSnapshot_
    try:
        windows, plan = body()
        return [PS(info=info, state="ok", windows=windows, plan=plan, updated_at=now)]
    except PE as e:
        state, msg = e.state
        return [
            PS(info=info, state=state, state_message=safe_error(msg, limit=200), updated_at=now)
        ]
    except Exception as e:  # 소스 버그가 collector를 죽이지 않게
        return [
            PS(info=info, state="error", state_message=safe_error(e, limit=200), updated_at=now)
        ]


def provider_info(provider_id: str) -> Any:
    """ProviderInfo.lookup — models 있으면 실제 클래스."""
    PI = ProviderInfo if _models is not None else ProviderInfo_
    return PI.lookup(provider_id)


# ---------------------------------------------------------------------------
# Fallback: catalog.py 최소 호환본(전체 ProviderSpec 테이블 포함)
# ---------------------------------------------------------------------------


class _DS:
    """DataSource 문자열 상수 — StrEnum과 str 비교/멤버십 모두 동작."""

    LIVE_QUOTA = "liveQuota"
    LOCAL_LOGS = "localLogs"
    API_KEY = "apiKey"
    LOCAL_SERVER = "localServer"
    BILLING_SCREEN = "billingScreen"


DataSource = _DS


class _PC:
    SUBSCRIPTION = "subscription"
    API = "api"
    EDITOR = "editor"
    CLI = "cli"
    LOCAL = "local"


ProviderCategory = _PC


@dataclass(frozen=True)
class Detection:
    binaries: tuple[str, ...] = ()
    apps: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    name: str
    monogram: str
    color_hex: str
    category: str
    sources: frozenset
    detect: Detection = field(default_factory=Detection)
    status: Any = None
    billing_url: str | None = None
    api_key_env: str | None = None

    @property
    def keychain_service(self) -> str:
        return f"Phosphor: {self.id}"

    @property
    def screen_only(self) -> bool:
        return self.sources == frozenset({_DS.BILLING_SCREEN})


def _ext_dirs(ext: str) -> tuple[str, ...]:
    hosts = ("Code", "Code - Insiders", "Cursor", "Windsurf", "VSCodium", "Kiro")
    return tuple(f"Library/Application Support/{h}/User/globalStorage/{ext}" for h in hosts)


def _spec(
    id: str,
    name: str,
    mono: str,
    color: str,
    cat: str,
    sources: set[str] | frozenset[str],
    binaries: tuple[str, ...] = (),
    apps: tuple[str, ...] = (),
    paths: tuple[str, ...] = (),
    billing_url: str | None = None,
    api_key_env: str | None = None,
) -> ProviderSpec:
    return ProviderSpec(
        id=id,
        name=name,
        monogram=mono,
        color_hex=color,
        category=cat,
        sources=frozenset(sources),
        detect=Detection(binaries=binaries, apps=apps, paths=paths),
        billing_url=billing_url,
        api_key_env=api_key_env,
    )


_LQ_LOGS_SCREEN = frozenset({_DS.LIVE_QUOTA, _DS.LOCAL_LOGS, _DS.BILLING_SCREEN})
_LQ_SCREEN = frozenset({_DS.LIVE_QUOTA, _DS.BILLING_SCREEN})
_SCREEN = frozenset({_DS.BILLING_SCREEN})
_API_KEY = frozenset({_DS.API_KEY})
_LOGS = frozenset({_DS.LOCAL_LOGS})
_LOCAL = frozenset({_DS.LOCAL_SERVER})

_FALLBACK_CATALOG: tuple[ProviderSpec, ...] = (
    _spec(
        "claude",
        "Claude Code",
        "C",
        "#D97757",
        _PC.SUBSCRIPTION,
        _LQ_LOGS_SCREEN,
        ("claude",),
        paths=(".claude",),
        billing_url="https://claude.ai/settings/billing",
    ),
    _spec(
        "codex",
        "Codex",
        "Cx",
        "#10A37F",
        _PC.SUBSCRIPTION,
        _LQ_LOGS_SCREEN,
        ("codex",),
        paths=(".codex",),
        billing_url="https://chatgpt.com/#settings/Subscription",
    ),
    _spec(
        "antigravity",
        "Antigravity",
        "A",
        "#34A853",
        _PC.SUBSCRIPTION,
        _LQ_SCREEN,
        ("agy",),
        apps=("Antigravity.app",),
        paths=(".gemini/antigravity",),
        billing_url="https://one.google.com/settings",
    ),
    _spec(
        "grok",
        "Grok CLI",
        "X",
        "#E5E7EB",
        _PC.SUBSCRIPTION,
        _LQ_SCREEN,
        ("grok",),
        paths=(".grok",),
        billing_url="https://grok.com/?_s=billing",
    ),
    _spec(
        "grokbot", "Grok Bot", "GB", "#7DD3FC", _PC.SUBSCRIPTION, _LQ_SCREEN, apps=("Grok Bot.app",)
    ),
    _spec(
        "copilot",
        "Copilot",
        "Co",
        "#8B5CF6",
        _PC.SUBSCRIPTION,
        _LQ_SCREEN,
        paths=(".config/github-copilot",),
        billing_url="https://github.com/settings/copilot",
    ),
    _spec(
        "muse",
        "Muse Code",
        "M",
        "#0866FF",
        _PC.SUBSCRIPTION,
        _LQ_SCREEN,
        ("muse",),
        paths=(".config/muse",),
    ),
    _spec(
        "cursor",
        "Cursor",
        "Cu",
        "#9CA3AF",
        _PC.EDITOR,
        _SCREEN,
        ("cursor-agent", "cursor"),
        apps=("Cursor.app",),
        billing_url="https://cursor.com/dashboard?tab=billing",
    ),
    _spec(
        "warp",
        "Warp",
        "W",
        "#01A4FF",
        _PC.EDITOR,
        _SCREEN,
        apps=("Warp.app",),
        paths=(".warp",),
        billing_url="https://app.warp.dev/settings/billing",
    ),
    _spec(
        "jetbrains",
        "JetBrains AI",
        "JB",
        "#FE2857",
        _PC.EDITOR,
        _SCREEN,
        apps=(
            "IntelliJ IDEA.app",
            "IntelliJ IDEA Ultimate.app",
            "PyCharm.app",
            "WebStorm.app",
            "GoLand.app",
            "RustRover.app",
            "CLion.app",
            "Rider.app",
            "PhpStorm.app",
            "DataGrip.app",
            "Android Studio.app",
        ),
        paths=("Library/Application Support/JetBrains",),
        billing_url="https://account.jetbrains.com/licenses",
    ),
    _spec(
        "zed",
        "Zed",
        "Z",
        "#084CCF",
        _PC.EDITOR,
        _SCREEN,
        ("zed",),
        apps=("Zed.app",),
        paths=(".config/zed",),
        billing_url="https://zed.dev/account",
    ),
    _spec(
        "amp",
        "Amp",
        "Am",
        "#EF4444",
        _PC.CLI,
        _SCREEN,
        ("amp",),
        paths=(".config/amp", ".local/share/amp"),
        billing_url="https://ampcode.com/settings",
    ),
    _spec(
        "kimi",
        "Kimi Code",
        "K",
        "#6366F1",
        _PC.CLI,
        _SCREEN,
        ("kimi",),
        paths=(".kimi-code", ".kimi"),
    ),
    _spec(
        "droid",
        "Droid",
        "Dr",
        "#F97316",
        _PC.CLI,
        _SCREEN,
        ("droid",),
        paths=(".factory",),
        billing_url="https://app.factory.ai/settings/billing",
    ),
    _spec(
        "opencode",
        "OpenCode",
        "Oc",
        "#A3A3A3",
        _PC.CLI,
        _SCREEN,
        ("opencode",),
        paths=(".local/share/opencode",),
    ),
    _spec(
        "aider", "Aider", "Ai", "#14B8A6", _PC.CLI, _SCREEN, ("aider",), paths=(".aider.conf.yml",)
    ),
    _spec(
        "gemini-app",
        "Gemini app (web)",
        "Gw",
        "#8AB4F8",
        _PC.SUBSCRIPTION,
        _SCREEN,
        billing_url="https://gemini.google.com/app",
    ),
    _spec(
        "google-ai-credits",
        "Google AI credits (Flow/Whisk/Veo)",
        "Gc",
        "#FBBC04",
        _PC.SUBSCRIPTION,
        _SCREEN,
        billing_url="https://one.google.com/settings",
    ),
    _spec(
        "gemini-api",
        "Gemini API (AI Studio)",
        "Gk",
        "#1A73E8",
        _PC.API,
        _API_KEY,
        billing_url="https://aistudio.google.com/usage",
        api_key_env="GEMINI_API_KEY",
    ),
    _spec(
        "vertex",
        "Vertex AI (gcloud)",
        "Vx",
        "#4285F4",
        _PC.API,
        _SCREEN,
        ("gcloud",),
        paths=(".config/gcloud/configurations",),
        billing_url="https://console.cloud.google.com/billing",
    ),
    _spec(
        "gemini", "Gemini CLI", "G", "#4796E3", _PC.CLI, _LOGS, ("gemini",), paths=(".gemini/tmp",)
    ),
    _spec(
        "cline",
        "Cline",
        "Cl",
        "#F5F5F5",
        _PC.EDITOR,
        _LOGS,
        paths=_ext_dirs("saoudrizwan.claude-dev"),
    ),
    _spec(
        "roo",
        "Roo Code",
        "Ro",
        "#FACC15",
        _PC.EDITOR,
        _LOGS,
        paths=_ext_dirs("rooveterinaryinc.roo-cline"),
    ),
    _spec(
        "openrouter",
        "OpenRouter",
        "OR",
        "#94A3B8",
        _PC.API,
        _API_KEY,
        api_key_env="OPENROUTER_API_KEY",
    ),
    _spec(
        "openai-api",
        "OpenAI API",
        "OA",
        "#74AA9C",
        _PC.API,
        _API_KEY,
        api_key_env="OPENAI_ADMIN_KEY",
    ),
    _spec(
        "anthropic-api",
        "Anthropic API",
        "An",
        "#CC785C",
        _PC.API,
        _API_KEY,
        api_key_env="ANTHROPIC_ADMIN_KEY",
    ),
    _spec(
        "lmstudio",
        "LM Studio",
        "LM",
        "#6D28D9",
        _PC.LOCAL,
        _LOCAL,
        ("lms",),
        apps=("LM Studio.app",),
        paths=(".lmstudio",),
    ),
)

_FALLBACK_BY_ID: dict[str, ProviderSpec] = {s.id: s for s in _FALLBACK_CATALOG}


def catalog_specs() -> tuple[Any, ...]:
    """전체 ProviderSpec 시퀀스 — 실제 catalog.PROVIDER_CATALOG 우선."""
    if _catalog is not None and hasattr(_catalog, "PROVIDER_CATALOG"):
        return tuple(_catalog.PROVIDER_CATALOG)
    return _FALLBACK_CATALOG


def catalog_by_id() -> dict[str, Any]:
    return {s.id: s for s in catalog_specs()}


def catalog_spec(provider_id: str) -> Any:
    """catalog.spec(id) — ProviderCatalog.spec 포팅."""
    if _catalog is not None and hasattr(_catalog, "spec"):
        return _catalog.spec(provider_id)
    return _FALLBACK_BY_ID.get(provider_id.lower())


def provider_catalog() -> dict[str, Any]:
    """ProviderInfo 카탈로그(id→info) — models.ProviderInfo.catalog()."""
    PI = ProviderInfo if _models is not None else ProviderInfo_
    if hasattr(PI, "catalog"):
        return PI.catalog()
    out: dict[str, Any] = {}
    for pid, name, mono, color in [
        ("claude", "Claude Code", "C", "#D97757"),
        ("codex", "Codex", "Cx", "#10A37F"),
        ("gemini", "Gemini CLI", "G", "#4796E3"),
        ("cursor", "Cursor", "Cu", "#9CA3AF"),
        ("copilot", "Copilot", "Co", "#8B5CF6"),
        ("grok", "Grok CLI", "X", "#E5E7EB"),
        ("grokbot", "Grok Bot", "GB", "#7DD3FC"),
        ("perplexity", "Perplexity", "P", "#20B8CD"),
        ("muse", "Muse Code", "M", "#0866FF"),
        ("kimi", "Kimi", "K", "#6366F1"),
        ("z.ai", "z.ai", "Z", "#3B82F6"),
        ("openrouter", "OpenRouter", "OR", "#94A3B8"),
        ("minimax", "MiniMax", "Mm", "#F43F5E"),
        ("deepseek", "DeepSeek", "D", "#4D6BFE"),
        ("mistral", "Mistral", "Mi", "#FA520F"),
        ("warp", "Warp", "W", "#01A4FF"),
        ("antigravity", "Antigravity", "A", "#34A853"),
        ("factory", "Droid", "Dr", "#F97316"),
        ("amp", "Amp", "Am", "#EF4444"),
    ]:
        out[pid] = PI(id=pid, name=name, monogram=mono, color_hex=color)
    for s in catalog_specs():
        out.setdefault(
            s.id,
            PI(
                id=s.id,
                name=s.name,
                monogram=s.monogram,
                color_hex=s.color_hex,
                category=str(s.category),
            ),
        )
    return out


# ---------------------------------------------------------------------------
# Fallback: Detector / ProviderSelection
# ---------------------------------------------------------------------------


class _FileProbe:
    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def is_executable(self, path: str) -> bool:
        return os.path.isfile(path) and os.access(path, os.X_OK)


class Detector:
    """설치 감지 — PATH 바이너리 + 앱 디렉터리 + 홈 상대 경로(catalog.Detector 동일 규칙)."""

    def __init__(
        self, home: str | Path | None = None, environment_path: str | None = None, probe: Any = None
    ) -> None:
        self.home = str(home) if home is not None else str(HOME)
        self.probe = probe or _FileProbe()
        env_path = environment_path if environment_path is not None else os.environ.get("PATH", "")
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
        self.search_path = list(dict.fromkeys(d for d in dirs if d))
        self.app_dirs = ["/Applications", f"{self.home}/Applications", "/Applications/Setapp"]

    def evidence(self, provider_spec: Any) -> str | None:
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

    def detected(self, specs: Any = None) -> dict[str, str]:
        out: dict[str, str] = {}
        for s in catalog_specs() if specs is None else specs:
            ev = self.evidence(s)
            if ev is not None:
                out[s.id] = ev
        return out


class ProviderSelection:
    @staticmethod
    def enabled(
        catalog: Any, detected: set[str] | frozenset[str], overrides: dict[str, bool] | None = None
    ) -> list[str]:
        overrides = overrides or {}
        return [s.id for s in catalog if overrides.get(s.id, s.id in detected)]


if _catalog is not None:
    if hasattr(_catalog, "Detector"):
        Detector = _catalog.Detector  # type: ignore[misc]
    if hasattr(_catalog, "ProviderSelection"):
        ProviderSelection = _catalog.ProviderSelection  # type: ignore[misc]
    if hasattr(_catalog, "DataSource"):
        DataSource = _catalog.DataSource  # type: ignore[misc]
    if hasattr(_catalog, "ProviderCategory"):
        ProviderCategory = _catalog.ProviderCategory  # type: ignore[misc]


def has_source(spec: Any, name: str) -> bool:
    """spec.sources 멤버십 — StrEnum/문자열 양쪽 대응."""
    return any(str(s) == name or getattr(s, "value", s) == name for s in spec.sources)


# ---------------------------------------------------------------------------
# Fallback: shell.py / http.py / keychain.py
# ---------------------------------------------------------------------------

_PATH_PREFIX = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


def _shell_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = ":".join(_PATH_PREFIX) + ":" + env.get("PATH", "")
    if extra:
        env.update(extra)
    return env


def shell_run(
    path: str,
    args: list[str],
    *,
    timeout: float = 20.0,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> str:
    """shell.run — stdout(트림) 반환, 실패는 ProviderError.not_configured."""
    if _shell is not None:
        return _shell.run(path, args, timeout=timeout, env=env, cwd=cwd)
    PE = ProviderError if _models is not None else ProviderError_
    try:
        proc = subprocess.run(  # noqa: S603 — path는 which()가 정한 로컬 경로
            [path, *args],
            capture_output=True,
            timeout=timeout,
            env=_shell_env(env),
            cwd=str(cwd) if cwd is not None else None,
            check=False,
        )
    except FileNotFoundError:
        raise PE.not_configured(f"cannot run {path}") from None
    except subprocess.TimeoutExpired:
        raise PE.not_configured(f"{Path(path).name} timed out") from None
    except OSError as e:
        raise PE.not_configured(f"cannot run {path}: {e}") from None
    if proc.returncode != 0:
        raise PE.not_configured(f"{Path(path).name} exited {proc.returncode}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def shell_which(
    name: str, extra: list[str] | tuple[str, ...] = (), *, home: Path | None = None
) -> str | None:
    """shell.which — extra 후보 + 고정 설치 경로 + PATH 순 탐색."""
    if _shell is not None:
        return _shell.which(name, list(extra))
    home = home or HOME
    candidates = list(extra) + [
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
        f"{home}/.homebrew/bin/{name}",
        f"{home}/.local/bin/{name}",
        f"{home}/bin/{name}",
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return shutil.which(name)


HTTP_TIMEOUT = 15.0


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = HTTP_TIMEOUT,
    max_bytes: int = 8 * 1024 * 1024,
) -> tuple[int, bytes]:
    """http.request — (status, body). 실제 http 모듈 우선."""
    if _http is not None and hasattr(_http, "request"):
        return _http.request(method, url, headers=headers, body=body, timeout=timeout)
    hdrs = {"Accept": "application/json", "User-Agent": "phosphor-hud/0.2"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        raw = b""
        try:
            raw = e.read(max_bytes + 1) if e.fp else b""
        except Exception:
            raw = b""
        return e.code, raw


def http_json_get(
    url: str, *, headers: dict[str, str] | None = None, timeout: float = HTTP_TIMEOUT
) -> dict[str, Any]:
    """http.json_get — dict 본문만, 오류는 ProviderError."""
    if _http is not None and hasattr(_http, "json_get"):
        return _http.json_get(url, headers=headers, timeout=timeout)
    PE = ProviderError if _models is not None else ProviderError_
    status, raw = http_request("GET", url, headers=headers, timeout=timeout)
    if status in (401, 403):
        raise PE.expired("login expired")
    if not 200 <= status < 300:
        raise PE.http(status)
    try:
        obj = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PE.parse("not an object") from None
    if not isinstance(obj, dict):
        raise PE.parse("not an object")
    return obj


def api_key(spec: Any) -> str | None:
    """keychain.api_key — env(apiKeyEnv) 우선, 없으면 `Phosphor: <id>` 키체인."""
    if _keychain is not None and hasattr(_keychain, "api_key"):
        return _keychain.api_key(spec)
    if getattr(spec, "api_key_env", None):
        v = os.environ.get(spec.api_key_env, "").strip()
        if v:
            return v
    return _security_find(spec.keychain_service, reveal=True)


def api_key_exists(spec: Any) -> bool:
    """keychain.api_key_exists — env 또는 키체인 존재."""
    if _keychain is not None and hasattr(_keychain, "api_key_exists"):
        return _keychain.api_key_exists(spec)
    if getattr(spec, "api_key_env", None) and os.environ.get(spec.api_key_env, "").strip():
        return True
    return _security_find(spec.keychain_service, reveal=False) is not None


def how_to(spec: Any) -> str:
    """keychain.how_to — 안내 문구."""
    if _keychain is not None and hasattr(_keychain, "how_to"):
        return _keychain.how_to(spec)
    env_part = f"${spec.api_key_env} or " if getattr(spec, "api_key_env", None) else ""
    return f'Set {env_part}Keychain item "{spec.keychain_service}"'


def _security_find(service: str, *, reveal: bool, timeout: float = 5.0) -> str | None:
    """`security find-generic-password` — 비-macOS는 None(절대 dump-keychain 안 함)."""
    import platform

    if platform.system() != "Darwin":
        return None
    args = ["find-generic-password", "-s", service]
    if reveal:
        args.append("-w")
    try:
        out = shell_run("/usr/bin/security", args, timeout=timeout)
    except Exception:
        return None
    return out or None


# ---------------------------------------------------------------------------
# authrefresh 지연 접근 — accounts.py의 codex 계정 정보용
# ---------------------------------------------------------------------------


def authrefresh() -> Any:
    """connector.phosphor.authrefresh 모듈(실패 시 None)."""
    return (
        _authrefresh if _authrefresh is not None else _try_import("connector.phosphor.authrefresh")
    )


def codex_access(home: Path | str, *, force: bool = False) -> Any:
    """AuthRefresh().codex_access(home=...) → Access(token, account_id).

    authrefresh 모듈이 없으면 auth.json의 access_token을 그대로 읽는다
    (갱신 없이 — 만료 시 호출부가 API 오류를 처리)."""
    mod = authrefresh()
    if mod is not None and hasattr(mod, "AuthRefresh"):
        return mod.AuthRefresh().codex_access(home=Path(home), force=force)
    auth = read_json_file(Path(home) / "auth.json")
    tokens = (auth or {}).get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    token = tokens.get("access_token")
    if not isinstance(token, str) or not token:
        PE = ProviderError if _models is not None else ProviderError_
        raise PE.not_configured("Codex not logged in with ChatGPT")
    account = tokens.get("account_id")
    return _Access(token=token, account_id=account if isinstance(account, str) else None)


@dataclass
class _Access:
    token: str
    account_id: str | None = None
