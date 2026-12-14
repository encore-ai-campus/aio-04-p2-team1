"""네이티브 프로바이더 소스 7종 + custom — phosphor Providers.swift/GrokBot.swift 포팅.

각 소스는 ``fetch() -> list[ProviderSnapshot]``을 반환한다. 자격증명은
로컬에만 두고 서버에는 집계된 윈도우 숫자만 보낸다 — 토큰 원문은 절대
스냅샷·로그에 넣지 않는다.

모든 fetch는 동기식이다 — urllib/subprocess가 블로킹이라 collector의
전용 스레드에서 실행한다(Swift actor의 async는 필요 없다).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connector.phosphor import http as ph_http
from connector.phosphor import keychain, shell
from connector.phosphor.authrefresh import AuthRefresh
from connector.phosphor.models import (
    ProviderError,
    ProviderInfo,
    ProviderSnapshot,
    UsageWindow,
    date_value,
    expand_tilde,
    num,
    read_json_file,
    window_label,
)

logger = logging.getLogger("agentcenter.phosphor.sources")

HOME = Path.home()
AUTH_REFRESH = AuthRefresh()


def single(
    info: ProviderInfo,
    body: Callable[[], tuple[list[UsageWindow], str | None]],
) -> list[ProviderSnapshot]:
    """Swift UsageSource.single — ProviderError→state 매핑 래퍼."""
    now = datetime.now(UTC)
    try:
        windows, plan = body()
        return [ProviderSnapshot(info=info, state="ok", windows=windows,
                                 plan=plan, updated_at=now)]
    except ProviderError as e:
        state, msg = e.state
        return [ProviderSnapshot(info=info, state=state, state_message=msg,
                                 updated_at=now)]
    except Exception as e:  # 소스 버그가 collector를 죽이지 않게
        logger.warning("source %s failed: %s", info.id, type(e).__name__)
        return [ProviderSnapshot(info=info, state="error",
                                 state_message=str(e)[:200], updated_at=now)]


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Claude (Claude Code OAuth)
# ---------------------------------------------------------------------------


class ClaudeSource:
    """api.anthropic.com/api/oauth/usage — ~/.claude/.credentials.json 또는 Keychain.

    refresh token은 절대 사용하지 않는다 — 만료+refreshToken이면 "Claude Code가
    곧 갱신할 것"으로 보고 idle(기다림) 상태를 반환한다."""

    WAITING_MARKER = "token-refresh-waiting"
    KEYCHAIN_SERVICES = ("Claude Code-credentials",)

    def __init__(
        self,
        info: ProviderInfo | None = None,
        *,
        service: str | None = None,
        config_dir: str | Path | None = None,
    ) -> None:
        self.info = info or ProviderInfo.lookup("claude")
        self.service = service
        self.config_dir = Path(config_dir) if config_dir else None
        self._cached: tuple[str, str | None, datetime | None] | None = None

    @staticmethod
    def waiting(since: datetime) -> str:
        return f"{ClaudeSource.WAITING_MARKER} expired {int(since.timestamp())}"

    @staticmethod
    def is_waiting(message: str) -> bool:
        return message.startswith(ClaudeSource.WAITING_MARKER)

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def reset_credits(self) -> list[dict[str, Any]]:
        """cedar_ember 리셋 크레딧 — 사용자 옵트인(accounts prefs) 전용."""
        token, _, _ = self._credentials()
        obj = ph_http.json_get(
            "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "phosphor-hud/0.1",
            },
        )
        ember = obj.get("cedar_ember")
        if not isinstance(ember, dict):
            raise ProviderError.parse("not reported")
        if ember.get("eligible") is not True:
            reason = ember.get("ineligible_reason")
            raise ProviderError.parse(
                f"not eligible: {reason}" if reason else "not eligible"
            )
        out: list[dict[str, Any]] = []
        for g in ember.get("grants") or []:
            if not isinstance(g, dict):
                continue
            if g.get("paused") is True:
                continue
            left = num(g.get("resets_left"))
            if left is None or left <= 0:
                continue
            ends = date_value(g.get("ends_at"))
            if ends is not None and ends < _now():
                continue
            out.append({
                "title": "Limit reset",
                "amount": f"×{int(left)}",
                "expires": ends.isoformat() if ends else None,
            })
        return out

    def _credentials(self) -> tuple[str, str | None, datetime | None]:
        if self._cached is not None:
            exp = self._cached[2]
            if exp is None or (exp - _now()).total_seconds() > 60:
                return self._cached
        directory = self.config_dir or (HOME / ".claude")
        candidates: list[dict[str, Any]] = []
        f = read_json_file(directory / ".credentials.json")
        if f:
            candidates.append(f)
        services = [self.service] if self.service else list(self.KEYCHAIN_SERVICES)
        for svc in services:
            blob = keychain.claude_credentials(svc)
            if blob:
                candidates.append(blob)

        def expiry(b: dict[str, Any]) -> float:
            oauth = b.get("claudeAiOauth")
            oauth = oauth if isinstance(oauth, dict) else b
            return num(oauth.get("expiresAt")) or 0.0

        def _oauth(b: dict[str, Any]) -> dict[str, Any]:
            inner = b.get("claudeAiOauth")
            return inner if isinstance(inner, dict) else b

        usable = [b for b in candidates if isinstance(_oauth(b).get("accessToken"), str)]
        if not usable:
            raise ProviderError.not_configured("Claude Code not logged in")
        blob = max(usable, key=expiry)
        oauth = _oauth(blob)
        token = oauth.get("accessToken")
        if not isinstance(token, str) or not token:
            raise ProviderError.not_configured("no Claude OAuth token")
        exp = date_value(oauth.get("expiresAt"))
        raw_plan = oauth.get("subscriptionType")
        plan = raw_plan.capitalize() if isinstance(raw_plan, str) and raw_plan else None
        if exp is not None and exp < _now():
            self._cached = None
            # refresh token이 있으면 Claude Code가 곧 갱신한다 — Phosphor는
            # 절대 refresh token을 쓰지 않는다(Claude Code 로그인을 몰래 회전 금지).
            if isinstance(oauth.get("refreshToken"), str):
                raise ProviderError.idle(self.waiting(exp))
            raise ProviderError.expired("login expired")
        self._cached = (token, plan, exp)
        return self._cached

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        token, plan, _ = self._credentials()
        obj = self._fetch_usage(token)
        windows = self.windows_from(obj)
        if not windows:
            raise ProviderError.parse("no windows")
        return windows, plan

    def _fetch_usage(self, token: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "phosphor-hud/0.1",
        }
        try:
            return ph_http.json_get(
                "https://api.anthropic.com/api/oauth/usage", headers=headers)
        except ProviderError as e:
            if e.kind != "expired":
                raise
            # 만료 전 토큰의 401은 Claude Code가 방금 회전시켰을 가능성 —
            # 자격증명을 다시 읽고 1회 재시도한다.
            self._cached = None
            fresh, _, _ = self._credentials()
            if fresh == token:
                raise ProviderError.expired(e.message) from None
            headers["Authorization"] = f"Bearer {fresh}"
            return ph_http.json_get(
                "https://api.anthropic.com/api/oauth/usage", headers=headers)

    @staticmethod
    def windows_from(obj: dict[str, Any]) -> list[UsageWindow]:
        """five_hour/seven_day/seven_day_opus|sonnet|oauth_apps|cowork + limits[]."""
        def window(key: str) -> dict[str, Any] | None:
            v = obj.get(key)
            return v if isinstance(v, dict) else None

        out: list[UsageWindow] = []
        five = window("five_hour")
        out.append(UsageWindow(
            label="5H",
            used_percent=(num(five.get("utilization")) if five else None) or 0.0,
            resets_at=date_value(five.get("resets_at")) if five else None,
            window_seconds=18000.0,
            active_session=five is not None,
        ))
        seven = window("seven_day")
        if seven is not None and num(seven.get("utilization")) is not None:
            out.append(UsageWindow(
                label="7D",
                used_percent=num(seven.get("utilization")) or 0.0,
                resets_at=date_value(seven.get("resets_at")),
                window_seconds=604800.0,
            ))
        for key, label in (
            ("seven_day_opus", "7D OPUS"),
            ("seven_day_sonnet", "7D SONNET"),
            ("seven_day_oauth_apps", "7D APPS"),
            ("seven_day_cowork", "7D COWORK"),
        ):
            w = window(key)
            if w is None or num(w.get("utilization")) is None:
                continue
            out.append(UsageWindow(
                label=label,
                used_percent=num(w.get("utilization")) or 0.0,
                resets_at=date_value(w.get("resets_at")),
                window_seconds=604800.0,
            ))
        for lim in obj.get("limits") or []:
            if not isinstance(lim, dict):
                continue
            if lim.get("kind") != "weekly_scoped":
                continue
            u = num(lim.get("percent"))
            if u is None:
                continue
            scope = lim.get("scope")
            scope = scope if isinstance(scope, dict) else {}
            model = scope.get("model")
            model = model if isinstance(model, dict) else {}
            surface = scope.get("surface")
            surface = surface if isinstance(surface, dict) else {}
            name = model.get("display_name") or surface.get("display_name") or "scoped"
            label = f"7D {str(name).upper()}"
            if any(w.label == label for w in out):
                continue
            out.append(UsageWindow(
                label=label,
                used_percent=u,
                resets_at=date_value(lim.get("resets_at")),
                window_seconds=604800.0,
            ))
        return out


# ---------------------------------------------------------------------------
# Codex (ChatGPT plan via ~/.codex/auth.json)
# ---------------------------------------------------------------------------


class CodexSource:
    def __init__(self, info: ProviderInfo | None = None, *, home: str | Path | None = None) -> None:
        self.info = info or ProviderInfo.lookup("codex")
        self.home = Path(home) if home else None

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def _codex_home(self) -> Path:
        if self.home is not None:
            return self.home
        env = os.environ.get("CODEX_HOME", "").strip()
        if env:
            return Path(expand_tilde(env))
        return HOME / ".codex"

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        directory = self._codex_home()
        creds = AUTH_REFRESH.codex_access(home=directory)
        headers = {"Authorization": f"Bearer {creds.token}",
                   "User-Agent": "codex-cli"}
        if creds.account_id:
            headers["ChatGPT-Account-Id"] = creds.account_id
        try:
            obj = ph_http.json_get(
                "https://chatgpt.com/backend-api/wham/usage", headers=headers)
        except ProviderError as e:
            if e.kind != "expired":
                raise
            fresh = AUTH_REFRESH.codex_access(home=directory, force=True)
            headers["Authorization"] = f"Bearer {fresh.token}"
            acct = fresh.account_id or creds.account_id
            if acct:
                headers["ChatGPT-Account-Id"] = acct
            obj = ph_http.json_get(
                "https://chatgpt.com/backend-api/wham/usage", headers=headers)
        rl = obj.get("rate_limit")
        rl = rl if isinstance(rl, dict) else {}
        windows: list[UsageWindow] = []
        for key in ("primary_window", "secondary_window"):
            w = rl.get(key)
            if not isinstance(w, dict):
                continue
            u = num(w.get("used_percent"))
            if u is None:
                continue
            secs = num(w.get("limit_window_seconds"))
            reset = date_value(w.get("reset_at"))
            if reset is None:
                after = num(w.get("reset_after_seconds"))
                if after is not None:
                    reset = datetime.fromtimestamp(
                        datetime.now(UTC).timestamp() + after, UTC)
            windows.append(UsageWindow(
                label=window_label(secs),
                used_percent=u,
                resets_at=reset,
                window_seconds=secs,
            ))
        if not windows:
            raise ProviderError.parse("no rate_limit windows")
        # primary/secondary 슬롯이 null이면 그 윈도우는 지금 돌지 않는다 —
        # 5H 행을 0%·비활성으로 유지한다.
        has_null = (
            ("primary_window" in rl and rl["primary_window"] is None)
            or ("secondary_window" in rl and rl["secondary_window"] is None)
        )
        if not any(w.label == "5H" for w in windows) and has_null:
            windows.insert(0, UsageWindow(
                label="5H", used_percent=0.0, window_seconds=18000.0,
                active_session=False))
        plan = obj.get("plan_type")
        return windows, plan.capitalize() if isinstance(plan, str) and plan else None


# ---------------------------------------------------------------------------
# Antigravity (`agy -p /usage --output-format json`)
# ---------------------------------------------------------------------------


def _app_support_dir() -> Path:
    uname = getattr(os, "uname", lambda: None)()
    if uname is not None and uname.sysname == "Darwin":
        return HOME / "Library" / "Application Support"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(expand_tilde(xdg)) / "phosphor" if xdg else HOME / ".local" / "share" / "phosphor"


class AntigravitySource:
    """agy의 자체 로그인으로 쿼터 리포트 — 자격증명은 건드리지 않는다."""

    def __init__(self, info: ProviderInfo | None = None) -> None:
        self.info = info or ProviderInfo.lookup("antigravity")

    @staticmethod
    def workspace() -> Path:
        return _app_support_dir() / "agy"

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        bin_path = shell.which("agy")
        if not bin_path:
            raise ProviderError.not_configured("Antigravity CLI not installed")
        ws = self.workspace()
        ws.mkdir(parents=True, exist_ok=True)
        try:
            raw = shell.run(
                bin_path,
                ["-p", "/usage", "--output-format", "json"],
                timeout=90,
                env={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
                cwd=ws,
            )
        except ProviderError:
            raise ProviderError.not_configured("Antigravity not signed in") from None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError.parse("agy usage report wasn't JSON") from None
        if not isinstance(obj, dict):
            raise ProviderError.parse("agy usage report wasn't JSON")
        if obj.get("status") != "SUCCESS":
            resp = obj.get("response")
            why = str(resp)[:60] if isinstance(resp, str) else "no usage report"
            raise ProviderError.not_configured(f"Antigravity: {why}")
        command = obj.get("command")
        command = command if isinstance(command, dict) else {}
        data = command.get("data")
        data = data if isinstance(data, dict) else {}
        groups = data.get("groups")
        if not isinstance(groups, list):
            resp = obj.get("response")
            why = str(resp)[:60] if isinstance(resp, str) else "no usage report"
            raise ProviderError.not_configured(f"Antigravity: {why}")
        windows: list[UsageWindow] = []
        for gi, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            name = str(group.get("name") or "").lower()
            suffix = ""
            if not (gi == 0 or "gemini" in name):
                if "claude" in name or "gpt" in name:
                    suffix = " CL·GPT"
                else:
                    suffix = f" {gi + 1}"
            buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
            buckets.sort(key=lambda b: 0 if b.get("window") == "5h" else 1)
            for bucket in buckets:
                left = num(bucket.get("remaining_fraction"))
                if left is None:
                    continue
                w = str(bucket.get("window") or "")
                if w == "5h":
                    label, secs = "5H", 18000.0
                elif w == "weekly":
                    label, secs = "7D", 604800.0
                else:
                    label, secs = w.upper(), None
                reset = date_value(bucket.get("reset_time"))
                if reset is not None and reset.timestamp() < 86400:
                    reset = None  # 1970 = 윈도우 미시작
                windows.append(UsageWindow(
                    label=label + suffix,
                    used_percent=min(100.0, max(0.0, (1 - left) * 100)),
                    resets_at=reset,
                    window_seconds=secs,
                ))
        if not windows:
            raise ProviderError.not_configured("no Antigravity quota on this account")
        return windows, None


# ---------------------------------------------------------------------------
# Grok (SuperGrok via ~/.grok/auth.json)
# ---------------------------------------------------------------------------


class GrokSource:
    def __init__(self, info: ProviderInfo | None = None) -> None:
        self.info = info or ProviderInfo.lookup("grok")

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        file = HOME / ".grok" / "auth.json"
        creds = AUTH_REFRESH.grok_access(file=file)
        headers = {
            "Authorization": f"Bearer {creds.token}",
            "x-xai-token-auth": "xai-grok-cli",
        }
        url = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
        try:
            obj = ph_http.json_get(url, headers=headers)
        except ProviderError as e:
            if e.kind != "expired":
                raise
            fresh = AUTH_REFRESH.grok_access(file=file, force=True)
            headers["Authorization"] = f"Bearer {fresh.token}"
            obj = ph_http.json_get(url, headers=headers)
        cfg = obj.get("config")
        cfg = cfg if isinstance(cfg, dict) else obj
        used = num(cfg.get("creditUsagePercent"))
        if used is None:
            od_used = cfg.get("onDemandUsed")
            od_cap = cfg.get("onDemandCap")
            od_used = od_used if isinstance(od_used, dict) else {}
            od_cap = od_cap if isinstance(od_cap, dict) else {}
            u, cap = num(od_used.get("val")), num(od_cap.get("val"))
            if u is not None and cap is not None and cap > 0:
                used = u / cap * 100
        period = cfg.get("currentPeriod")
        period = period if isinstance(period, dict) else {}
        end = date_value(period.get("end")) or date_value(cfg.get("billingPeriodEnd"))
        start = date_value(period.get("start")) or date_value(cfg.get("billingPeriodStart"))
        # 기간 초반에는 퍼센트가 아예 빠진다 — 활성 기간+미보고 = 0%.
        if used is None and start is not None and end is not None \
                and start <= _now() < end:
            used = 0.0
        if used is None:
            raise ProviderError.parse("no credit usage in billing response")
        secs = (end - start).total_seconds() if start is not None and end is not None else None
        window = UsageWindow(
            label=window_label(secs),
            used_percent=used,
            resets_at=end,
            window_seconds=secs,
        )
        plan = obj.get("subscription_tier") or cfg.get("subscriptionTier")
        return [window], plan.capitalize() if isinstance(plan, str) and plan else None


# ---------------------------------------------------------------------------
# Grok Bot (데스크톱 앱의 주간 사용 캐시 — 읽기 전용)
# ---------------------------------------------------------------------------


_B32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_B32_MAP = {c: i for i, c in enumerate(_B32_ALPHABET)}


def base32_decode(s: str) -> str | None:
    """RFC 4648 base32(대소문자 무시, 패딩 선택) → UTF-8 문자열."""
    buf = 0
    bits = 0
    out = bytearray()
    for ch in s.upper():
        if ch == "=":
            continue
        v = _B32_MAP.get(ch)
        if v is None:
            return None
        buf = (buf << 5) | v
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((buf >> bits) & 0xFF)
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


class GrokBotSource:
    """~/Library/Application Support/Grok Bot/sand-client-persistence의
    weekly-usage.cache — 앱이 쓴 마지막 읽기만 사용(네트워크 요청 없음)."""

    USAGE_SUFFIX = ".weekly-usage.cache"
    ACCOUNT_SLOT_KEY = "sand.client.slice.client-meta.account-slot"

    def __init__(self, info: ProviderInfo | None = None) -> None:
        self.info = info or ProviderInfo.lookup("grokbot")

    @staticmethod
    def folder() -> Path:
        return HOME / "Library" / "Application Support" / "Grok Bot" / "sand-client-persistence"

    @classmethod
    def usage_file(cls) -> Path | None:
        folder = cls.folder()
        try:
            names = [p.name for p in folder.iterdir()]
        except OSError:
            return None
        keyed: list[tuple[str, Path]] = []
        for name in names:
            if not name.endswith(".blob"):
                continue
            key = base32_decode(name[:-5])
            if key is not None:
                keyed.append((key, folder / name))
        usage = [(k, u) for k, u in keyed if k.endswith(cls.USAGE_SUFFIX)]
        if not usage:
            return None
        slot = next((u for k, u in keyed if k == cls.ACCOUNT_SLOT_KEY), None)
        if slot is not None:
            obj = read_json_file(slot)
            account = obj.get("value") if obj else None
            if isinstance(account, str) and account:
                encoded = urllib.parse.quote(account, safe="-_.~")
                for k, u in usage:
                    if f".{encoded}." in k or f".{account}." in k:
                        return u
        def mtime(u: Path) -> float:
            try:
                return u.stat().st_mtime
            except OSError:
                return 0.0
        return max((u for _, u in usage), key=mtime)

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    @classmethod
    def parse(
        cls, obj: dict[str, Any], *, now: datetime | None = None
    ) -> tuple[list[UsageWindow], str | None]:
        now = now or _now()
        value = obj.get("value")
        value = value if isinstance(value, dict) else {}
        if value.get("kind") != "present":
            raise ProviderError.idle("Open Grok Bot to load usage")
        reading = value.get("reading")
        reading = reading if isinstance(reading, dict) else {}
        usage = reading.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        if not usage:
            raise ProviderError.idle("Open Grok Bot to load usage")
        plan = cls.plan_label(usage)
        used = num(usage.get("percentUsed"))
        if used is None:
            raise ProviderError.idle("Grok Bot reported no usage yet")
        reset = date_value(usage.get("nextResetMs"))
        if reset is not None and reset < now:
            # 이전 기간의 읽기 — 앱이 다음 실행 때 갱신한다.
            return [UsageWindow(label="7D", used_percent=0.0,
                                window_seconds=604800.0)], plan
        windows = [UsageWindow(label="7D",
                               used_percent=min(100.0, max(0.0, used)),
                               resets_at=reset, window_seconds=604800.0)]
        od = usage.get("onDemand")
        od = od if isinstance(od, dict) else {}
        limit = num(od.get("limitCents"))
        if limit is not None and limit > 0:
            spent = num(od.get("usedCents")) or 0.0
            windows.append(UsageWindow.balance_window(
                "EXTRA",
                left=max(0.0, limit - spent) / 100,
                total=limit / 100,
                unit="USD",
                resets_at=reset,
            ))
        return windows, plan

    @staticmethod
    def plan_label(usage: dict[str, Any]) -> str | None:
        parts: list[str] = []
        label = usage.get("grokPlanLabel")
        if isinstance(label, str):
            for cut in ("Grok Bot", "Plan"):
                label = label.replace(cut, "")
            label = label.strip()
            if label:
                parts.append(label)
        if usage.get("isSandTrial") is True:
            parts.append("Trial")
        if usage.get("isTeamSeat") is True:
            parts.append("Team")
        return " · ".join(parts) if parts else None

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        if not self.folder().is_dir():
            raise ProviderError.not_configured("Grok Bot app not installed")
        file = self.usage_file()
        obj = read_json_file(file) if file else None
        if obj is None:
            raise ProviderError.not_configured("Open Grok Bot once to load its usage")
        return self.parse(obj)


# ---------------------------------------------------------------------------
# Copilot (GitHub CLI 로그인 재사용)
# ---------------------------------------------------------------------------


class CopilotSource:
    def __init__(self, info: ProviderInfo | None = None) -> None:
        self.info = info or ProviderInfo.lookup("copilot")

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        gh = shell.which("gh")
        token = ""
        if gh:
            try:
                token = shell.run(gh, ["auth", "token"], timeout=10).strip()
            except ProviderError:
                token = ""
        if not token:
            raise ProviderError.not_configured("GitHub CLI not logged in")
        obj = ph_http.json_get(
            "https://api.github.com/copilot_internal/user",
            headers={
                "Authorization": f"token {token}",
                "User-Agent": "phosphor-hud",
            },
        )
        snaps = obj.get("quota_snapshots")
        snaps = snaps if isinstance(snaps, dict) else {}
        reset = date_value(obj.get("quota_reset_date_utc")) or date_value(
            obj.get("quota_reset_date"))
        windows: list[UsageWindow] = []
        for key, label in (
            ("premium_interactions", "PREMIUM"),
            ("chat", "CHAT"),
            ("completions", "COMPL"),
        ):
            q = snaps.get(key)
            if not isinstance(q, dict):
                continue
            if q.get("unlimited") is True:
                continue
            entitled = num(q.get("entitlement"))
            if entitled is None or entitled <= 0:  # 0 = 이 플랜에 없음
                continue
            left = num(q.get("percent_remaining"))
            if left is None:
                continue
            windows.append(UsageWindow(
                label=label,
                used_percent=max(0.0, 100.0 - left),
                resets_at=reset,
                window_seconds=30 * 86400.0,
            ))
        if not windows:
            raise ProviderError.not_configured("no Copilot plan on this GitHub account")
        sku = obj.get("access_type_sku")
        plan = None
        if isinstance(sku, str) and sku.startswith("free"):
            plan = "Free"
        else:
            cp = obj.get("copilot_plan")
            if isinstance(cp, str) and cp:
                plan = "Individual" if cp == "individual" else cp.capitalize()
        return windows, plan


# ---------------------------------------------------------------------------
# Muse Code (`muse usage --json`)
# ---------------------------------------------------------------------------


class MuseSource:
    def __init__(self, info: ProviderInfo | None = None) -> None:
        self.info = info or ProviderInfo.lookup("muse")

    @staticmethod
    def signed_in() -> bool:
        if os.environ.get("META_API_KEY", "").strip():
            return True
        obj = read_json_file(HOME / ".config" / "muse" / "auth.json")
        if not obj:
            return False
        providers = obj.get("providers")
        return isinstance(providers, dict) and isinstance(providers.get("meta"), dict)

    def fetch(self) -> list[ProviderSnapshot]:
        return single(self.info, self._load_pair)

    def _load_pair(self) -> tuple[list[UsageWindow], str | None]:
        bin_path = shell.which("muse")
        if not bin_path:
            raise ProviderError.not_configured("Muse Code not connected")
        raw = shell.run(bin_path, ["usage", "--json"], timeout=25)
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError.parse(
                "`muse usage --json` did not print JSON (needs Muse CLI 1.4.13+)") from None
        if not isinstance(obj, dict):
            raise ProviderError.parse(
                "`muse usage --json` did not print JSON (needs Muse CLI 1.4.13+)")
        allowance = obj.get("allowance")
        if not isinstance(allowance, dict):
            extra = self.balance_or_meter(obj)
            if extra:
                return extra, None
            reason = obj.get("reason")
            reason = reason if isinstance(reason, str) else "no allowance"
            if reason == "api_key":
                raise ProviderError.idle("Signed in with an API key · no usage data")
            if self.signed_in():
                raise ProviderError.idle("Signed in · no usage data yet")
            if reason == "no_allowance" or "login" in reason:
                raise ProviderError.not_configured("Muse Code not signed in")
            raise ProviderError.parse(f"Muse: {reason.replace('_', ' ')}")
        windows: list[UsageWindow] = []
        for key, label, secs in (("window", "5H", 18000.0), ("weekly", "7D", 604800.0)):
            w = allowance.get(key)
            w = w if isinstance(w, dict) else None
            # idle 5시간 윈도우는 빠질 수 있다 — Claude처럼 0%로 보여준다.
            u = num(w.get("usedPercent")) if w else None
            if u is None:
                if key == "window":
                    u = 0.0
                else:
                    continue
            reset_ms = num(w.get("resetsAtMs")) if w else None
            reset = datetime.fromtimestamp(reset_ms / 1000, UTC) if reset_ms else None
            windows.append(UsageWindow(
                label=label, used_percent=u, resets_at=reset, window_seconds=secs))
        windows += self.balance_or_meter(obj)
        tier = allowance.get("tier")
        plan = None
        if isinstance(tier, str) and tier:
            plan = tier.replace("Muse Code ", "").replace(" Usage", "")
        return windows, plan

    @staticmethod
    def balance_or_meter(obj: dict[str, Any]) -> list[UsageWindow]:
        """balance→잔량 바 / usage→미터 — Muse 1.4.25엔 없지만 이후 버전 대비."""
        b = obj.get("balance")
        if isinstance(b, dict):
            left = None
            for k in ("remaining", "left", "balance"):
                v = num(b.get(k))
                if v is not None:
                    left = v
                    break
            if left is not None:
                total = num(b.get("total"))
                if total is None:
                    total = num(b.get("limit"))
                unit = b.get("unit")
                return [UsageWindow.balance_window(
                    "BAL", left=left, total=total,
                    unit=unit if isinstance(unit, str) else "credits",
                    resets_at=date_value(b.get("resetsAt") or b.get("resetsAtMs")),
                )]
        u = obj.get("usage")
        if isinstance(u, dict):
            used = num(u.get("tokens"))
            if used is None:
                used = num(u.get("used"))
            if used is not None:
                secs = num(u.get("windowSeconds")) or 604800.0
                unit = u.get("unit")
                return [UsageWindow.meter_window(
                    window_label(secs), used=used,
                    unit=unit if isinstance(unit, str) else "tokens",
                    resets_at=date_value(u.get("resetsAt") or u.get("resetsAtMs")),
                    window_seconds=secs,
                )]
        return []


# ---------------------------------------------------------------------------
# Custom providers (~/.config/phosphor/providers.json)
# ---------------------------------------------------------------------------


class CustomSource:
    """providers.json의 command가 출력하는 JSON windows(quota/balance/meter)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else HOME / ".config" / "phosphor" / "providers.json"

    def fetch(self) -> list[ProviderSnapshot]:
        entries = self._entries()
        out: list[ProviderSnapshot] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            pid = entry.get("id")
            cmd = entry.get("command")
            if not isinstance(pid, str) or not isinstance(cmd, str):
                continue
            info = ProviderInfo.lookup(
                pid,
                name=entry.get("name") if isinstance(entry.get("name"), str) else None,
                color_hex=entry.get("color") if isinstance(entry.get("color"), str) else None,
            )
            def _body(c: str = cmd) -> tuple[list[UsageWindow], str | None]:
                return self._run(c)

            out += single(info, _body)
        return out

    def _entries(self) -> list[Any]:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return []
        return obj if isinstance(obj, list) else []

    def _run(self, cmd: str) -> tuple[list[UsageWindow], str | None]:
        raw = shell.run("/bin/sh", ["-c", expand_tilde(cmd)], timeout=30)
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            raise ProviderError.parse("command did not print JSON") from None
        if not isinstance(obj, dict):
            raise ProviderError.parse("command did not print JSON")
        windows: list[UsageWindow] = []
        for w in obj.get("windows") or []:
            if not isinstance(w, dict):
                continue
            parsed = self._window(w)
            if parsed is not None:
                windows.append(parsed)
        if not windows:
            raise ProviderError.parse("no windows")
        plan = obj.get("plan")
        return windows, plan if isinstance(plan, str) else None

    @staticmethod
    def _window(w: dict[str, Any]) -> UsageWindow | None:
        secs = num(w.get("windowSeconds"))
        label = w.get("label")
        label = label if isinstance(label, str) and label else window_label(secs)
        reset = date_value(w.get("resetsAt"))
        unit = w.get("unit")
        unit = unit if isinstance(unit, str) else ""
        kind = w.get("kind")
        kind = kind if isinstance(kind, str) else "quota"
        if kind == "balance":
            left = num(w.get("left"))
            if left is None:
                return None
            return UsageWindow.balance_window(
                label, left=left, total=num(w.get("total")), unit=unit,
                resets_at=reset, window_seconds=secs)
        if kind == "meter":
            used = num(w.get("used"))
            if used is None:
                return None
            return UsageWindow.meter_window(
                label, used=used, unit=unit,
                resets_at=reset, window_seconds=secs)
        u = num(w.get("used"))
        if u is None:
            return None
        return UsageWindow(label=label, used_percent=u,
                           resets_at=reset, window_seconds=secs)


# ---------------------------------------------------------------------------
# 레지스트리 — nativeSource 포팅
# ---------------------------------------------------------------------------

_NATIVE_FACTORIES: dict[str, Callable[[], Any]] = {
    "claude": ClaudeSource,
    "codex": CodexSource,
    "antigravity": AntigravitySource,
    "grok": GrokSource,
    "grokbot": GrokBotSource,
    "copilot": CopilotSource,
    "muse": MuseSource,
}


def native_source(provider_id: str) -> Any | None:
    factory = _NATIVE_FACTORIES.get(provider_id)
    return factory() if factory else None


def native_ids() -> list[str]:
    return list(_NATIVE_FACTORIES)
