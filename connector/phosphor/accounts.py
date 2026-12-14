"""계정·구독 정보 수집 — phosphor-hud Accounts.swift + ScreenReadings +
Profiles.swift 포팅 (spec 011 T022-T023).

각 프로바이더가 서비스 자체가 보고하는 값(plan/가격/결제일/크레딧)만 읽는다.
읽지 못한 값은 추측하지 않고 *_note 필드에 이유를 남긴다. billing-screens.json
수동 판독분은 API/캐시가 비워둔 칸만 채운다(override 목록은 덮어쓴다).
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from connector.phosphor import _core as core

logger = logging.getLogger("agentcenter.phosphor.accounts")

CONFIG_DIR = Path.home() / ".config" / "phosphor"
BILLING_SCREENS_FILE = "billing-screens.json"
ACCOUNTS_FILE = "accounts.json"

# Staleness.maxAgeDays — Billing.swift 포팅
STALENESS_MAX_AGE_DAYS = 30


# ---------------------------------------------------------------------------
# Staleness — Billing.swift 포팅
# ---------------------------------------------------------------------------


def staleness_reasons(
    *, next_bill: datetime | None, checked_at: datetime | None, now: datetime | None = None
) -> list[str]:
    """billing-screen 판독이 못 믿을 이유 코드 목록."""
    now = now or datetime.now().astimezone()
    out: list[str] = []
    if next_bill is not None and next_bill < now:
        out.append("billDatePassed")
    if checked_at is not None:
        days = int((now - checked_at).total_seconds() / 86_400)
        if days > STALENESS_MAX_AGE_DAYS:
            out.append("old")
    else:
        out.append("unknownAge")
    return out


def staleness_text(
    reason: str, *, next_bill: datetime | None = None, days: int | None = None
) -> str:
    if reason == "billDatePassed" and next_bill is not None:
        return f"next bill ({next_bill.strftime('%b %d')}) has passed"
    if reason == "old" and days is not None:
        return f"read {days} days ago"
    return "no check date"


def staleness_summary(
    reasons: list[str],
    *,
    next_bill: datetime | None = None,
    checked_at: datetime | None = None,
    now: datetime | None = None,
) -> str | None:
    """ "Needs refresh: …" — 신선하면 None."""
    if not reasons:
        return None
    now = now or datetime.now().astimezone()
    parts = []
    days = int((now - checked_at).total_seconds() / 86_400) if checked_at is not None else None
    for r in reasons:
        parts.append(staleness_text(r, next_bill=next_bill, days=days))
    return "Needs refresh: " + " · ".join(parts)


# ---------------------------------------------------------------------------
# ScreenReadings — billing-screens.json 읽기·병합
# ---------------------------------------------------------------------------


@dataclass
class CreditInfo:
    title: str
    amount: str = ""
    expires: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "amount": self.amount,
            "expires": self.expires.isoformat() if self.expires else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CreditInfo:
        return cls(
            title=str(d.get("title") or ""),
            amount=str(d.get("amount") or ""),
            expires=core.date_value(d.get("expires")),
        )


@dataclass
class AccountInfo:
    """서비스가 보고한 구독 정보 — 못 읽은 값은 note로."""

    source: str
    plan: str | None = None
    plan_note: str | None = None
    monthly_price: float | None = None
    currency: str = "USD"
    price_note: str | None = None
    next_bill: datetime | None = None
    bill_note: str | None = None
    credits: list[CreditInfo] = field(default_factory=list)
    credits_note: str | None = None
    from_screen: set[str] = field(default_factory=set)
    plan_overridden: bool = False
    screen_source: str | None = None
    screen_checked_at: datetime | None = None
    stale_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "plan_note": self.plan_note,
            "monthly_price": self.monthly_price,
            "currency": self.currency,
            "price_note": self.price_note,
            "next_bill": self.next_bill.isoformat() if self.next_bill else None,
            "bill_note": self.bill_note,
            "credits": [c.to_dict() for c in self.credits],
            "credits_note": self.credits_note,
            "source": self.source,
            "from_screen": sorted(self.from_screen),
            "plan_overridden": self.plan_overridden,
            "screen_source": self.screen_source,
            "screen_checked_at": (
                self.screen_checked_at.isoformat() if self.screen_checked_at else None
            ),
            "stale_reasons": list(self.stale_reasons),
            "stale_text": staleness_summary(
                self.stale_reasons,
                next_bill=self.next_bill if "bill" in self.from_screen else None,
                checked_at=self.screen_checked_at,
            ),
        }


def screen_readings_all(config_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """ScreenReadings.all — billing-screens.json 전체."""
    path = (config_dir or CONFIG_DIR) / BILLING_SCREENS_FILE
    obj = core.read_json_file(path)
    if not isinstance(obj, dict):
        return {}
    return {k: v for k, v in obj.items() if isinstance(v, dict)}


def _screen_date(v: Any) -> datetime | None:
    """ScreenReadings.date — "YYYY-MM-DD"(로컬 자정) 또는 ISO/epoch."""
    return core.iso_date_only(v)


def merge_screen_reading(
    a: AccountInfo, r: dict[str, Any] | None, *, now: datetime | None = None
) -> None:
    """ScreenReadings.merge — API/캐시가 비워둔 칸만 채운다(override 제외)."""
    now = now or datetime.now().astimezone()
    if not r:
        return
    checked = _screen_date(r.get("checkedAt"))
    if checked is None:
        return
    used = False
    override = {str(x) for x in (r.get("override") or []) if isinstance(x, str)}
    plan = r.get("plan")
    if (a.plan is None or "plan" in override) and isinstance(plan, str) and plan:
        a.plan = plan
        a.from_screen.add("plan")
        used = True
        if "plan" in override:
            a.plan_overridden = True
    price = core.num(r.get("monthlyPrice"))
    if (a.monthly_price is None or "monthlyPrice" in override) and price is not None:
        a.monthly_price = price
        cur = r.get("currency")
        a.currency = (cur if isinstance(cur, str) else a.currency).upper()
        a.from_screen.add("price")
        used = True
    bill = _screen_date(r.get("nextBill"))
    if (a.next_bill is None or "nextBill" in override) and bill is not None:
        a.next_bill = bill
        a.from_screen.add("bill")
        used = True
    have = {c.title for c in a.credits}
    for c in r.get("credits") or []:
        if not isinstance(c, dict):
            continue
        title = c.get("title")
        if not isinstance(title, str) or not title or title in have:
            continue
        exp = _screen_date(c.get("expires"))
        if exp is not None and exp < now:
            continue
        a.credits.append(CreditInfo(title=title, amount=str(c.get("amount") or ""), expires=exp))
        a.from_screen.add("credits")
        used = True
    if used:
        src = r.get("source")
        a.screen_source = src if isinstance(src, str) else None
        a.screen_checked_at = checked
        # 화면에서 온 날짜만 stale 판정 — 서비스가 보고한 날짜는 live다.
        bill_for_stale = a.next_bill if "bill" in a.from_screen else None
        a.stale_reasons = staleness_reasons(next_bill=bill_for_stale, checked_at=checked, now=now)


# ---------------------------------------------------------------------------
# Profiles — accounts.json 멀티계정
# ---------------------------------------------------------------------------

SUPPORTED_PROVIDERS = frozenset({"claude", "codex"})

_SLUG_DROP = re.compile(r"[^A-Za-z0-9\-_.]+")


def profile_slug(s: str) -> str:
    """Profile.slug — 소문자 + 영숫자/-_. 외 문자는 '-'."""
    return _SLUG_DROP.sub("-", s.lower())


@dataclass(frozen=True)
class Profile:
    provider: str
    name: str
    home: str | None = None
    config_dir: str | None = None
    keychain_service: str | None = None

    @property
    def id(self) -> str:
        return f"{self.provider}@{profile_slug(self.name)}"

    @property
    def claude_keychain_service(self) -> str | None:
        """Claude Code 비기본 config dir의 Keychain 서비스명(sha256 앞 8hex)."""
        import hashlib

        if self.keychain_service:
            return self.keychain_service
        if not self.config_dir:
            return None
        hexed = hashlib.sha256(self.config_dir.encode("utf-8")).hexdigest()
        return f"Claude Code-credentials-{hexed[:8]}"


def _expand(p: str | None, home: str) -> str | None:
    if p is None:
        return None
    if p == "~":
        return home
    if p.startswith("~/"):
        return home + p[1:]
    return p


@dataclass
class ProfilesResult:
    profiles: list[Profile] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def parse_profiles(data: bytes | str | None, *, home: str | None = None) -> ProfilesResult:
    """ProfilesConfig.parse — accounts.json 검증·확장."""
    home = home or str(Path.home())
    out = ProfilesResult()
    if data is None:
        return out
    try:
        obj = json.loads(data)
    except json.JSONDecodeError:
        out.problems.append("accounts.json is not a JSON object")
        return out
    if not isinstance(obj, dict):
        out.problems.append("accounts.json is not a JSON object")
        return out
    raws = obj.get("profiles")
    raws = raws if isinstance(raws, list) else []
    ids: set[str] = set()
    for n, raw in enumerate(raws):
        if not isinstance(raw, dict):
            out.problems.append(f"profile {n + 1}: needs provider and name")
            continue
        provider = raw.get("provider")
        provider = provider.lower() if isinstance(provider, str) else None
        name = raw.get("name")
        if not provider or not isinstance(name, str) or not name:
            out.problems.append(f"profile {n + 1}: needs provider and name")
            continue
        if provider not in SUPPORTED_PROVIDERS:
            out.problems.append(f"profile {n + 1}: {provider} has no multi-account support yet")
            continue
        p = Profile(
            provider=provider,
            name=name,
            home=_expand(raw.get("home") if isinstance(raw.get("home"), str) else None, home),
            config_dir=_expand(
                raw.get("configDir") if isinstance(raw.get("configDir"), str) else None, home
            ),
            keychain_service=raw.get("keychainService")
            if isinstance(raw.get("keychainService"), str)
            else None,
        )
        if provider == "codex" and p.home is None:
            out.problems.append(f'{p.id}: set "home" (its CODEX_HOME)')
            continue
        if provider == "claude" and p.config_dir is None and p.keychain_service is None:
            out.problems.append(f'{p.id}: set "configDir" or "keychainService"')
            continue
        if p.id in ids:
            out.problems.append(f"{p.id}: duplicate")
            continue
        ids.add(p.id)
        out.profiles.append(p)
    return out


def load_profiles(config_dir: Path | None = None, *, home: str | None = None) -> ProfilesResult:
    path = (config_dir or CONFIG_DIR) / ACCOUNTS_FILE
    try:
        data = path.read_bytes()
    except OSError:
        return ProfilesResult()
    return parse_profiles(data, home=home)


# ---------------------------------------------------------------------------
# 수집 컨텍스트 — 테스트에서 전부 주입 가능
# ---------------------------------------------------------------------------


@dataclass
class Ctx:
    """계정 수집 의존성 — 기본값은 실제 홈/파일/네트워크."""

    home: Path = field(default_factory=lambda: Path.home())
    config_dir: Path = field(default_factory=lambda: CONFIG_DIR)
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    now: datetime = field(default_factory=lambda: datetime.now().astimezone())
    claude_reset_credits: bool = False
    http_get: Callable[..., dict[str, Any]] | None = None
    shell_run: Callable[..., str] | None = None
    shell_which: Callable[..., str | None] | None = None
    codex_access: Callable[..., Any] | None = None
    reset_credits_fn: Callable[[], list[CreditInfo]] | None = None

    @classmethod
    def default(cls, **kw: Any) -> Ctx:
        ctx = cls()
        for k, v in kw.items():
            setattr(ctx, k, v)
        return ctx

    def get_json(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 15.0
    ) -> dict[str, Any]:
        fn = self.http_get or core.http_json_get
        return fn(url, headers=headers, timeout=timeout)

    def run(self, path: str, args: list[str], *, timeout: float = 20.0) -> str:
        fn = self.shell_run or core.shell_run
        return fn(path, args, timeout=timeout)

    def which(self, name: str, extra: list[str] | None = None) -> str | None:
        fn = self.shell_which or core.shell_which
        return fn(name, list(extra or []))


# ---------------------------------------------------------------------------
# 프로바이더별 수집
# ---------------------------------------------------------------------------


def claude_info(ctx: Ctx) -> AccountInfo:
    """~/.claude.json oauthAccount — 플랜/가격 메모/게스트 패스/리셋 크레딧."""
    a = AccountInfo(source="Claude Code's account cache (~/.claude.json)")
    cfg = core.read_json_file(ctx.home / ".claude.json") or {}
    acct = cfg.get("oauthAccount")
    acct = acct if isinstance(acct, dict) else {}
    org_type = acct.get("organizationType")
    if isinstance(org_type, str) and org_type:
        plan = org_type.replace("claude_", "").capitalize()
        tier = acct.get("organizationRateLimitTier")
        if isinstance(tier, str):
            m = re.search(r"(\d+)x$", tier)
            if m:
                plan += " " + m.group(0)
        a.plan = plan
    else:
        a.plan_note = "Claude Code hasn't cached the plan"
    billing = acct.get("billingType")
    via_apple = billing == "apple_subscription"
    a.price_note = (
        "Billed by Apple; Claude doesn't report the price"
        if via_apple
        else "Claude doesn't report the price to Claude Code"
    )
    a.bill_note = (
        "Billed by Apple; Claude doesn't report the date"
        if via_apple
        else "Claude doesn't report the billing date to Claude Code"
    )
    notes: list[str] = []
    if acct.get("hasExtraUsageEnabled") is False:
        notes.append("Extra usage is off")
    passes_cache = cfg.get("passesEligibilityCache")
    if isinstance(passes_cache, dict):
        for v in passes_cache.values():
            if isinstance(v, dict):
                left = core.num(v.get("remaining_passes"))
                if left is not None and left > 0:
                    a.credits.append(CreditInfo(title="Guest passes", amount=f"×{int(left)}"))
                break
    if ctx.claude_reset_credits:
        try:
            fn = ctx.reset_credits_fn
            if fn is None:
                raise RuntimeError("no reset credits reader")
            a.credits += fn()
        except Exception as e:  # noqa: BLE001 — 읽기 실패는 note로만
            notes.append(f"Reset credits: couldn't read ({core.safe_error(e)})")
    else:
        notes.append(
            "Reset credits: off. Claude Code doesn't expose them; "
            "reading them uses your Claude login outside Claude Code"
        )
    a.credits_note = " · ".join(notes) if notes else None
    return a


def _codex_get(
    ctx: Ctx, creds: Any, path: str, *, access_fn: Callable[[bool], Any] | None = None
) -> dict[str, Any]:
    """chatgpt.com/backend-api GET — 401/expired 시 1회 강제 갱신 후 재시도."""

    def request(access: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {access.token}", "User-Agent": "phosphor-hud/0.2"}
        if getattr(access, "account_id", None):
            headers["ChatGPT-Account-Id"] = access.account_id
        return ctx.get_json(f"https://chatgpt.com/backend-api/{path}", headers=headers)

    try:
        return request(creds)
    except core.ProviderError as e:
        if getattr(e, "kind", "") != "expired" and "expired" not in str(e):
            raise
        if access_fn is not None:
            return request(access_fn(True))
        raise


def codex_info(ctx: Ctx) -> AccountInfo:
    """ChatGPT account — subscriptions + 가격표 + 리셋/사용 크레딧."""
    a = AccountInfo(source="ChatGPT account (Codex login)")
    home = ctx.env.get("CODEX_HOME") or str(ctx.home / ".codex")

    def access(force: bool = False) -> Any:
        if ctx.codex_access is not None:
            return ctx.codex_access(home=home, force=force)
        return core.codex_access(home, force=force)

    try:
        creds = access()
    except Exception:  # noqa: BLE001 — 미로그인/만료 모두 동일 처리
        a.plan_note = "Codex not logged in with ChatGPT"
        return a
    account = getattr(creds, "account_id", None)

    def get(path: str) -> dict[str, Any]:
        return _codex_get(ctx, creds, path, access_fn=access)

    plan_key: str | None = None
    try:
        sub_path = "subscriptions"
        if account:
            sub_path += f"?account_id={urllib.parse.quote(account)}"
        sub = get(sub_path)
        ent = sub.get("entitlement")
        ent = ent if isinstance(ent, dict) else {}
        plan_type = sub.get("plan_type")
        sub_plan = ent.get("subscription_plan")
        if isinstance(sub_plan, str) and sub_plan.startswith("chatgpt"):
            plan_key = sub_plan[7:]
        elif isinstance(sub_plan, str):
            plan_key = sub_plan
        elif isinstance(plan_type, str):
            plan_key = plan_type
        if isinstance(plan_type, str):
            a.plan = "ChatGPT " + plan_type.capitalize()
        elif isinstance(sub_plan, str):
            a.plan = sub_plan
        cur = ent.get("billing_currency") or sub.get("billing_currency")
        a.currency = (cur if isinstance(cur, str) else "USD").upper()
        will_renew = sub.get("will_renew")
        will_renew = True if will_renew is None else bool(will_renew)
        cancels = core.date_value(ent.get("cancels_at"))
        renews = core.date_value(ent.get("renews_at")) or core.date_value(sub.get("active_until"))
        if cancels is not None:
            a.bill_note = f"Cancels {core.short_date(cancels)}; no next bill"
        elif will_renew and renews is not None:
            a.next_bill = renews
        else:
            a.bill_note = "Not set to renew"
        period = ent.get("billing_period") or sub.get("billing_period")
        discounted = isinstance(ent.get("discount"), dict) or bool(ent.get("applied_discounts"))
        if ent.get("is_active_subscription_gratis") is True:
            a.monthly_price = 0.0
        elif plan_key:
            prices = get(f"checkout_pricing_config/configs/{a.currency}")
            cfg = prices.get("currency_config")
            cfg = cfg.get(plan_key) if isinstance(cfg, dict) else None
            cfg = cfg if isinstance(cfg, dict) else {}
            month = cfg.get("month")
            month = month if isinstance(month, dict) else {}
            amt = core.num(month.get("amount"))
            if period == "monthly" and amt is not None:
                if discounted:
                    a.price_note = "A discount applies; ChatGPT doesn't report the discounted price"
                else:
                    a.monthly_price = amt
            else:
                a.price_note = (
                    f"ChatGPT lists no monthly price for this plan ({period or 'unknown period'})"
                )
    except Exception as e:  # noqa: BLE001
        note = f"Couldn't read the subscription ({core.safe_error(e)})"
        a.plan_note = a.plan_note or note
        a.price_note = a.price_note or "Couldn't read"
        a.bill_note = a.bill_note or "Couldn't read"
    try:
        r = get("wham/rate-limit-reset-credits")
        credits = r.get("credits")
        found = False
        for c in credits if isinstance(credits, list) else []:
            if not isinstance(c, dict) or c.get("status") != "available":
                continue
            found = True
            a.credits.append(
                CreditInfo(
                    title=str(c.get("title") or "Reset"),
                    amount="×1",
                    expires=core.date_value(c.get("expires_at")),
                )
            )
        if not found:
            a.credits_note = "No reset credits"
    except Exception as e:  # noqa: BLE001
        a.credits_note = f"Reset credits: couldn't read ({core.safe_error(e)})"
    try:
        usage = get("wham/usage")
        credits = usage.get("credits")
        credits = credits if isinstance(credits, dict) else {}
        bal = core.num(credits.get("balance"))
        if credits.get("has_credits") is True and bal is not None and bal > 0:
            a.credits.append(
                CreditInfo(title="Usage credits", amount=f"{core.fmt_compact(bal)} left")
            )
    except Exception as e:  # noqa: BLE001 — 크레딧은 부가 정보
        logger.debug("codex usage credits skipped: %s", type(e).__name__)
    return a


def grok_info() -> AccountInfo:
    """Grok CLI — 플랜은 행에 표시되고 가격/결제일/크레딧은 미보고."""
    a = AccountInfo(source="Grok CLI billing")
    a.plan_note = "Shown on the row when the Grok CLI login is valid"
    a.price_note = "Grok CLI doesn't report the price"
    a.bill_note = "Grok CLI doesn't report the billing date"
    a.credits_note = "Grok CLI doesn't report reset credits"
    return a


# -- Grok Bot usage cache (GrokBot.swift 포팅 — base32 파일명 디코딩) ---------

_B32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def base32_decode(s: str) -> str | None:
    """RFC 4648 base32(대소문자·패딩 무시) → UTF-8 문자열."""
    table = {c: i for i, c in enumerate(_B32_ALPHABET)}
    buf = 0
    bits = 0
    out = bytearray()
    for ch in s.upper():
        if ch == "=":
            continue
        v = table.get(ch)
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


def grokbot_usage_file(home: Path | None = None) -> Path | None:
    """GrokBotSource.usageFile — 계정 슬롯 또는 최신 weekly-usage.cache."""
    folder = (
        (home or Path.home())
        / "Library"
        / "Application Support"
        / "Grok Bot"
        / "sand-client-persistence"
    )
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
    usage = [(k, u) for k, u in keyed if k.endswith(".weekly-usage.cache")]
    if not usage:
        return None
    slot = next((u for k, u in keyed if k == "sand.client.slice.client-meta.account-slot"), None)
    if slot is not None:
        obj = core.read_json_file(slot)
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


def grokbot_info(ctx: Ctx) -> AccountInfo:
    """Grok Bot 앱의 usage 캐시 — plan/onDemand 크레딧."""
    a = AccountInfo(source="Grok Bot app's usage cache")
    file = grokbot_usage_file(ctx.home)
    obj = core.read_json_file(file) if file else None
    value = obj.get("value") if obj else None
    value = value if isinstance(value, dict) else {}
    reading = value.get("reading")
    reading = reading if isinstance(reading, dict) else {}
    usage = reading.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    if not usage:
        a.plan_note = "Open Grok Bot once to load it"
        return a
    # Swift GrokBot.planLabel — "Grok Bot"/"Plan" 제거, Trial/Team 접미사.
    label = usage.get("grokPlanLabel")
    parts: list[str] = []
    if isinstance(label, str) and label:
        cleaned = label.replace("Grok Bot", "").replace("Plan", "").strip()
        if cleaned:
            parts.append(cleaned)
    if usage.get("isSandTrial") is True:
        parts.append("Trial")
    if usage.get("isTeamSeat") is True:
        parts.append("Team")
    a.plan = " · ".join(parts) if parts else "Grok Bot"
    a.price_note = "The Grok Bot app doesn't keep the price on this Mac"
    a.bill_note = "The Grok Bot app doesn't keep the billing date on this Mac"
    od = usage.get("onDemand")
    od = od if isinstance(od, dict) else {}
    limit = core.num(od.get("limitCents"))
    if limit is not None and limit > 0:
        used = core.num(od.get("usedCents")) or 0.0
        left = max(0.0, limit - used) / 100
        a.credits.append(
            CreditInfo(
                title="Extra usage credit",
                amount=f"{core.money(left, 'USD')} of {core.money(limit / 100, 'USD')} left",
            )
        )
    else:
        a.credits_note = "No extra credit"
    return a


def copilot_info(ctx: Ctx) -> AccountInfo:
    """copilot_internal/user — gh auth token 재사용."""
    a = AccountInfo(source="GitHub Copilot account")
    gh = ctx.which("gh")
    token = ""
    if gh:
        try:
            token = ctx.run(gh, ["auth", "token"], timeout=10).strip()
        except Exception:  # noqa: BLE001
            token = ""
    if not token:
        a.plan_note = "GitHub CLI not logged in"
        return a
    try:
        obj = ctx.get_json(
            "https://api.github.com/copilot_internal/user",
            headers={"Authorization": f"token {token}", "User-Agent": "phosphor-hud"},
        )
    except Exception as e:  # noqa: BLE001
        a.plan_note = f"Couldn't read ({core.safe_error(e)})"
        return a
    sku = obj.get("access_type_sku")
    sku = sku if isinstance(sku, str) else ""
    free = sku.startswith("free")
    if free:
        a.plan = "Copilot Free"
    elif not sku:
        cp = obj.get("copilot_plan")
        a.plan = cp.capitalize() if isinstance(cp, str) and cp else None
    else:
        a.plan = sku
    if free:
        a.monthly_price = 0.0
        a.bill_note = "Free plan, no bill"
    else:
        a.price_note = "GitHub doesn't report the price here"
        a.bill_note = "GitHub doesn't report the billing date here"
    snaps = obj.get("quota_snapshots")
    snaps = snaps if isinstance(snaps, dict) else {}
    premium = snaps.get("premium_interactions")
    premium = premium if isinstance(premium, dict) else {}
    ent = core.num(premium.get("entitlement"))
    if ent is not None and ent > 0:
        left = core.num(premium.get("remaining")) or 0.0
        a.credits.append(
            CreditInfo(
                title="Premium requests",
                amount=f"{int(left)} of {int(ent)} left",
                expires=core.date_value(obj.get("quota_reset_date_utc")),
            )
        )
    else:
        a.credits_note = "No premium requests on this plan"
    return a


def antigravity_info() -> AccountInfo:
    a = AccountInfo(source="agy /usage")
    a.plan_note = "agy reports limits only, not the plan"
    a.price_note = "Not reported by agy"
    a.bill_note = "Not reported by agy"
    a.credits_note = (
        "Not reported by agy. agy /usage is Antigravity's own quota "
        "only: Gemini app (web) chat, image and Veo quotas, Google AI "
        "credits (Flow/Whisk), Gemini CLI and the AI Studio API are "
        "tracked separately (Providers → More Providers)"
    )
    return a


def muse_info(ctx: Ctx) -> AccountInfo:
    """muse usage --json — allowance.tier → plan."""
    a = AccountInfo(source="muse usage --json")
    bin_path = ctx.which("muse")
    obj: dict[str, Any] | None = None
    if bin_path:
        try:
            raw = ctx.run(bin_path, ["usage", "--json"], timeout=25)
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:  # noqa: BLE001
            obj = None
    if obj is None:
        a.plan_note = "Muse CLI not available"
        return a
    allowance = obj.get("allowance")
    allowance = allowance if isinstance(allowance, dict) else None
    if allowance is not None:
        tier = allowance.get("tier")
        a.plan = tier if isinstance(tier, str) else None
        a.price_note = "Muse doesn't report the price"
        a.bill_note = "Muse doesn't report the billing date"
    else:
        a.plan = "No subscription"
        a.price_note = "No subscription"
        a.bill_note = "No subscription"
    a.credits_note = "Muse doesn't report reset credits"
    return a


def _catalog_account(
    provider_id: str, base: str, screens: dict[str, dict[str, Any]]
) -> AccountInfo | None:
    """catalog 프로바이더 — billing-screens.json만."""
    spec = core.catalog_spec(base)
    has_screen_source = core.has_source(spec, "billingScreen") if spec else False
    if not spec or not (has_screen_source or screens.get(provider_id)):
        return None
    a = AccountInfo(
        source=(
            "extra account (accounts.json)"
            if "@" in provider_id
            else f"{spec.name}: no account API"
        )
    )
    hint = (
        f" · read it from {spec.billing_url} into billing-screens.json" if spec.billing_url else ""
    )
    a.plan_note = "Not reported" + hint
    a.price_note = "Not reported"
    a.bill_note = "Not reported"
    return a


def collect_account(
    provider_id: str,
    ctx: Ctx | None = None,
    *,
    screens: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> AccountInfo | None:
    """Accounts.fetchService + ScreenReadings.merge — 인스턴스 id("claude@work")."""
    ctx = ctx or Ctx.default()
    now = now or ctx.now
    screens = screens if screens is not None else screen_readings_all(ctx.config_dir)
    pid = provider_id.lower()
    base = pid.split("@", 1)[0]

    a: AccountInfo | None
    if base == "claude" and "@" not in pid:
        a = claude_info(ctx)
    elif base == "codex" and "@" not in pid:
        a = codex_info(ctx)
    elif base == "grok":
        a = grok_info()
    elif base == "grokbot":
        a = grokbot_info(ctx)
    elif base == "copilot":
        a = copilot_info(ctx)
    elif base == "antigravity":
        a = antigravity_info()
    elif base == "muse":
        a = muse_info(ctx)
    elif base in ("claude", "codex"):
        # 멀티계정 인스턴스 — 프로필 홈/키체인으로 동일 수집
        prof = _profile_for(pid, ctx)
        if prof is not None:
            pctx = _profile_ctx(ctx, prof)
            a = claude_info(pctx) if base == "claude" else codex_info(pctx)
        else:
            a = _catalog_account(pid, base, screens)
    else:
        a = _catalog_account(pid, base, screens)
    if a is None:
        return None
    merge_screen_reading(a, screens.get(pid) or screens.get(base), now=now)
    return a


def _profile_for(pid: str, ctx: Ctx) -> Profile | None:
    try:
        result = load_profiles(ctx.config_dir, home=str(ctx.home))
    except Exception:  # noqa: BLE001
        return None
    for p in result.profiles:
        if p.id == pid:
            return p
    return None


def _profile_ctx(ctx: Ctx, p: Profile) -> Ctx:
    kw: dict[str, Any] = {}
    if p.provider == "codex" and p.home:
        kw["env"] = {**ctx.env, "CODEX_HOME": p.home}
    if p.provider == "claude" and p.config_dir:
        # claude_info는 ~/.claude.json을 읽는다 — configDir 프로필은
        # accounts.json의 configDir/.credentials.json은 네이티브 소스 영역.
        # 계정 정보는 메인 ~/.claude.json 기준이므로 컨텍스트는 공유한다.
        pass
    return Ctx.default(
        home=ctx.home,
        config_dir=ctx.config_dir,
        env=kw.get("env", ctx.env),
        now=ctx.now,
        claude_reset_credits=ctx.claude_reset_credits,
        http_get=ctx.http_get,
        shell_run=ctx.shell_run,
        shell_which=ctx.shell_which,
        codex_access=ctx.codex_access,
        reset_credits_fn=ctx.reset_credits_fn,
    )


# ---------------------------------------------------------------------------
# 보고 조립
# ---------------------------------------------------------------------------

NATIVE_ACCOUNT_PROVIDERS = ("claude", "codex", "grok", "grokbot", "copilot", "antigravity", "muse")


def account_instances(ctx: Ctx | None = None) -> list[str]:
    """보고할 계정 인스턴스 — 네이티브 7종 + 멀티계정 프로필 + catalog."""
    ctx = ctx or Ctx.default()
    ids = list(NATIVE_ACCOUNT_PROVIDERS)
    try:
        ids += [p.id for p in load_profiles(ctx.config_dir, home=str(ctx.home)).profiles]
    except Exception as e:  # noqa: BLE001
        logger.debug("profiles load skipped: %s", type(e).__name__)
    for s in core.catalog_specs():
        if core.has_source(s, "billingScreen") and s.id not in ids:
            ids.append(s.id)
    return ids


def collect_accounts(
    ctx: Ctx | None = None, *, provider_ids: list[str] | None = None, now: datetime | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(accounts[] 행, billing_screens{}) — contracts/usage-hud-api.md 형태."""
    ctx = ctx or Ctx.default()
    screens = screen_readings_all(ctx.config_dir)
    ids = provider_ids if provider_ids is not None else account_instances(ctx)
    rows: list[dict[str, Any]] = []
    for pid in ids:
        try:
            a = collect_account(pid, ctx, screens=screens, now=now)
        except Exception as e:  # noqa: BLE001 — 한 프로바이더 실패가 전체를 죽이지 않게
            logger.warning("account %s failed: %s", pid, type(e).__name__)
            continue
        if a is None:
            continue
        rows.append(
            {
                "instance": pid,
                "provider": pid.split("@", 1)[0],
                "account": a.to_dict(),
            }
        )
    return rows, dict(screens)
