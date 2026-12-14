"""accounts.py 테스트 — ScreenReadings merge/staleness·profiles·
프로바이더별 수집(모두 주입)·collect_accounts 보고 형태."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from connector.phosphor import _core as core
from connector.phosphor import accounts as ac

NOW = datetime(2026, 1, 20, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def ctx(tmp_path: Path) -> ac.Ctx:
    return ac.Ctx.default(home=tmp_path, config_dir=tmp_path / "cfg", now=NOW)


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


class TestStaleness:
    def test_fresh(self):
        assert (
            ac.staleness_reasons(
                next_bill=NOW + timedelta(days=5), checked_at=NOW - timedelta(days=3), now=NOW
            )
            == []
        )

    def test_bill_passed_and_old(self):
        r = ac.staleness_reasons(
            next_bill=NOW - timedelta(days=1), checked_at=NOW - timedelta(days=40), now=NOW
        )
        assert r == ["billDatePassed", "old"]
        text = ac.staleness_summary(
            r, next_bill=NOW - timedelta(days=1), checked_at=NOW - timedelta(days=40), now=NOW
        )
        assert text is not None and text.startswith("Needs refresh:")
        assert "has passed" in text and "40 days ago" in text

    def test_unknown_age(self):
        assert ac.staleness_reasons(next_bill=None, checked_at=None, now=NOW) == ["unknownAge"]


class TestScreenReadings:
    def test_merge_fills_only_missing(self, ctx: ac.Ctx):
        a = ac.AccountInfo(source="api")
        a.plan = "Pro"
        reading = {
            "checkedAt": "2026-01-18T00:00:00Z",
            "source": "https://x/settings",
            "plan": "Max 20x",
            "monthlyPrice": 290000,
            "currency": "krw",
            "nextBill": "2026-02-01",
            "credits": [
                {"title": "Full reset", "amount": "×1", "expires": "2026-02-05T00:00:00Z"},
                {"title": "Expired", "amount": "×1", "expires": "2020-01-01T00:00:00Z"},
            ],
        }
        ac.merge_screen_reading(a, reading, now=NOW)
        # plan은 이미 있음 → 유지, 나머지는 채움
        assert a.plan == "Pro"
        assert a.monthly_price == 290000 and a.currency == "KRW"
        assert a.next_bill is not None
        assert {f for f in a.from_screen} == {"price", "bill", "credits"}
        assert [c.title for c in a.credits] == ["Full reset"]  # 만료 크레딧 제외
        assert a.screen_source == "https://x/settings"
        assert a.stale_reasons == []

    def test_override_replaces(self, ctx: ac.Ctx):
        a = ac.AccountInfo(source="api", plan="Old Plan")
        reading = {"checkedAt": "2026-01-19T00:00:00Z", "plan": "New Plan", "override": ["plan"]}
        ac.merge_screen_reading(a, reading, now=NOW)
        assert a.plan == "New Plan" and a.plan_overridden is True

    def test_stale_reasons_set(self, ctx: ac.Ctx):
        a = ac.AccountInfo(source="api")
        reading = {
            "checkedAt": "2025-11-01T00:00:00Z",
            "nextBill": "2025-12-01",
            "monthlyPrice": 20,
        }
        ac.merge_screen_reading(a, reading, now=NOW)
        assert "billDatePassed" in a.stale_reasons
        assert "old" in a.stale_reasons

    def test_no_checked_at_ignored(self, ctx: ac.Ctx):
        a = ac.AccountInfo(source="api")
        ac.merge_screen_reading(a, {"plan": "X"}, now=NOW)
        assert a.plan is None and not a.from_screen

    def test_screen_readings_all(self, ctx: ac.Ctx):
        _write_json(
            ctx.config_dir / "billing-screens.json",
            {"claude": {"checkedAt": "2026-01-19T00:00:00Z", "plan": "Max"}, "bad": "not dict"},
        )
        all_ = ac.screen_readings_all(ctx.config_dir)
        assert all_["claude"]["plan"] == "Max"
        assert "bad" not in all_


class TestProfiles:
    def test_parse_valid(self, tmp_path: Path):
        data = json.dumps(
            {
                "profiles": [
                    {"provider": "codex", "name": "Work", "home": "~/.codex-work"},
                    {"provider": "claude", "name": "my acct", "configDir": "~/.claude-work"},
                ]
            }
        )
        r = ac.parse_profiles(data, home="/home/u")
        assert r.problems == []
        assert len(r.profiles) == 2
        codex, claude = r.profiles
        assert codex.id == "codex@work"
        assert codex.home == "/home/u/.codex-work"
        assert claude.id == "claude@my-acct"
        assert claude.config_dir == "/home/u/.claude-work"

    def test_problems(self):
        data = json.dumps(
            {
                "profiles": [
                    {"provider": "grok", "name": "x"},
                    {"provider": "codex", "name": "nohome"},
                    {"provider": "claude", "name": "nocfg"},
                    {"provider": "codex", "name": "dup", "home": "/a"},
                    {"provider": "codex", "name": "Dup", "home": "/b"},
                ]
            }
        )
        r = ac.parse_profiles(data)
        assert len(r.profiles) == 1  # dup만 slug가 달라 둘 다? — "Dup"→"dup" 충돌
        # slug("Dup")=="dup" → duplicate 문제, profiles는 첫 번째만
        assert any("multi-account" in p for p in r.problems)
        assert any("CODEX_HOME" in p for p in r.problems)
        assert any("configDir" in p for p in r.problems)
        assert any("duplicate" in p for p in r.problems)

    def test_claude_keychain_service(self):
        p = ac.Profile(provider="claude", name="w", config_dir="/x/y")
        svc = p.claude_keychain_service
        assert svc is not None and svc.startswith("Claude Code-credentials-")
        p2 = ac.Profile(provider="claude", name="w", keychain_service="custom")
        assert p2.claude_keychain_service == "custom"


class TestClaudeInfo:
    def test_full(self, ctx: ac.Ctx):
        _write_json(
            ctx.home / ".claude.json",
            {
                "oauthAccount": {
                    "organizationType": "claude_max_5x",
                    "organizationRateLimitTier": "default_claude_max_5x",
                    "billingType": "stripe_subscription",
                    "hasExtraUsageEnabled": False,
                },
                "passesEligibilityCache": {"a": {"remaining_passes": 3}},
            },
        )
        a = ac.claude_info(ctx)
        assert a.plan is not None and "5x" in a.plan
        assert a.price_note and "doesn't report the price" in a.price_note
        assert any(c.title == "Guest passes" and c.amount == "×3" for c in a.credits)
        assert "Extra usage is off" in (a.credits_note or "")
        assert "Reset credits: off" in (a.credits_note or "")

    def test_reset_credits_optin(self, ctx: ac.Ctx):
        ctx.claude_reset_credits = True
        ctx.reset_credits_fn = lambda: [ac.CreditInfo(title="Limit reset", amount="×1")]
        a = ac.claude_info(ctx)
        assert any(c.title == "Limit reset" for c in a.credits)

    def test_no_plan_cached(self, ctx: ac.Ctx):
        a = ac.claude_info(ctx)
        assert a.plan is None
        assert "hasn't cached" in (a.plan_note or "")


class TestCodexInfo:
    def _creds(self):
        return SimpleNamespace(token="tok", account_id="acct_1")

    def test_full_flow(self, ctx: ac.Ctx):
        responses = {
            "subscriptions?account_id=acct_1": {
                "plan_type": "plus",
                "entitlement": {
                    "subscription_plan": "chatgptplus",
                    "billing_currency": "usd",
                    "renews_at": "2026-02-01T00:00:00Z",
                    "billing_period": "monthly",
                    "is_active_subscription_gratis": False,
                },
                "will_renew": True,
            },
            "checkout_pricing_config/configs/USD": {
                "currency_config": {"plus": {"month": {"amount": 20}}}
            },
            "wham/rate-limit-reset-credits": {
                "credits": [
                    {"title": "Reset", "status": "available", "expires_at": "2026-02-01T00:00:00Z"},
                    {"title": "Used", "status": "used"},
                ]
            },
            "wham/usage": {"credits": {"has_credits": True, "balance": 5.5}},
        }
        calls: list[str] = []

        def fake_get(url, *, headers=None, timeout=15.0):
            for k, v in responses.items():
                if url.endswith("/" + k):
                    calls.append(k)
                    return v
            raise AssertionError(f"unexpected url {url}")

        ctx.http_get = fake_get
        ctx.codex_access = lambda *, home, force=False: self._creds()
        a = ac.codex_info(ctx)
        assert a.plan == "ChatGPT Plus"
        assert a.currency == "USD"
        assert a.monthly_price == 20.0
        assert a.next_bill is not None
        titles = [c.title for c in a.credits]
        assert "Reset" in titles and "Usage credits" in titles
        assert calls[0].startswith("subscriptions")

    def test_not_logged_in(self, ctx: ac.Ctx):
        def boom(*, home, force=False):
            raise core.ProviderError.not_configured("no")

        ctx.codex_access = boom
        a = ac.codex_info(ctx)
        assert a.plan_note == "Codex not logged in with ChatGPT"

    def test_cancels_note(self, ctx: ac.Ctx):
        ctx.codex_access = lambda *, home, force=False: self._creds()
        ctx.http_get = lambda url, **kw: {
            "subscriptions": {
                "plan_type": "pro",
                "entitlement": {
                    "cancels_at": "2026-03-01T00:00:00Z",
                    "subscription_plan": "chatgptpro",
                },
            },
        }.get(url.rsplit("/", 1)[-1].split("?")[0], {})
        # subscriptions 외 엔드포인트는 실패 → planNote는 subscription catch로
        a = ac.codex_info(ctx)
        assert a.bill_note is not None and "Cancels" in a.bill_note


class TestOthers:
    def test_grok_static(self):
        a = ac.grok_info()
        assert "doesn't report" in (a.price_note or "")

    def test_antigravity_static(self):
        a = ac.antigravity_info()
        assert a.plan_note and "limits only" in a.plan_note

    def test_grokbot_no_file(self, ctx: ac.Ctx):
        a = ac.grokbot_info(ctx)
        assert "Open Grok Bot" in (a.plan_note or "")

    def test_grokbot_reads_cache(self, ctx: ac.Ctx, tmp_path: Path):
        # base32 인코딩된 파일명으로 usage cache 생성
        key = ac.base32_decode  # noqa: F841 — decode만 쓰고 encode는 수동
        import base64

        def b32e(s: str) -> str:
            return base64.b32encode(s.encode()).decode().rstrip("=")

        folder = (
            ctx.home / "Library" / "Application Support" / "Grok Bot" / "sand-client-persistence"
        )
        folder.mkdir(parents=True)
        name = b32e("sand.client.slice.account.abc.weekly-usage.cache") + ".blob"
        _write_json(
            folder / name,
            {
                "value": {
                    "kind": "present",
                    "reading": {
                        "usage": {
                            "percentUsed": 10.7,
                            "grokPlanLabel": "Grok Bot Pro Plan",
                            "isSandTrial": False,
                            "onDemand": {"usedCents": 25, "limitCents": 100},
                        }
                    },
                }
            },
        )
        a = ac.grokbot_info(ctx)
        assert a.plan == "Pro"
        assert any(c.title == "Extra usage credit" for c in a.credits)

    def test_copilot(self, ctx: ac.Ctx):
        ctx.shell_which = lambda name, extra=None: "/usr/bin/gh" if name == "gh" else None
        ctx.shell_run = lambda p, args, timeout=20.0: "gh-token"
        ctx.http_get = lambda url, **kw: {
            "access_type_sku": "",
            "copilot_plan": "individual",
            "quota_snapshots": {"premium_interactions": {"entitlement": 300, "remaining": 120}},
            "quota_reset_date_utc": "2026-02-01T00:00:00Z",
        }
        a = ac.copilot_info(ctx)
        assert a.plan == "Individual"
        assert any("120 of 300" in c.amount for c in a.credits)

    def test_copilot_no_gh(self, ctx: ac.Ctx):
        ctx.shell_which = lambda name, extra=None: None
        a = ac.copilot_info(ctx)
        assert "not logged in" in (a.plan_note or "")

    def test_muse(self, ctx: ac.Ctx):
        ctx.shell_which = lambda name, extra=None: "/usr/bin/muse" if name == "muse" else None
        ctx.shell_run = lambda p, args, timeout=20.0: json.dumps(
            {"allowance": {"tier": "Muse Code Pro Usage"}}
        )
        a = ac.muse_info(ctx)
        # Swift는 tier 문자열을 그대로 plan으로 쓴다
        assert a.plan == "Muse Code Pro Usage"


class TestCollect:
    def test_catalog_provider_screen_only(self, ctx: ac.Ctx):
        _write_json(
            ctx.config_dir / "billing-screens.json",
            {"cursor": {"checkedAt": "2026-01-19T00:00:00Z", "plan": "Pro"}},
        )
        a = ac.collect_account("cursor", ctx)
        assert a is not None
        assert a.plan == "Pro"  # 화면 판독이 병합됨
        assert a.from_screen == {"plan"}

    def test_catalog_provider_not_reported(self, ctx: ac.Ctx):
        a = ac.collect_account("warp", ctx)
        assert a is not None
        assert a.plan is None and "Not reported" in (a.plan_note or "")

    def test_unknown_provider_none(self, ctx: ac.Ctx):
        assert ac.collect_account("no-such-provider", ctx) is None

    def test_collect_accounts_rows(self, ctx: ac.Ctx):
        _write_json(ctx.home / ".claude.json", {"oauthAccount": {"organizationType": "claude_pro"}})
        rows, screens = ac.collect_accounts(ctx, provider_ids=["claude", "grok", "warp"], now=NOW)
        by = {r["instance"]: r for r in rows}
        assert by["claude"]["provider"] == "claude"
        assert by["claude"]["account"]["plan"] is not None
        assert by["grok"]["account"]["plan_note"]
        assert by["warp"]["account"]["plan_note"].startswith("Not reported")
        # 계약 snake_case 키 존재
        acc = by["claude"]["account"]
        for k in (
            "plan",
            "plan_note",
            "monthly_price",
            "currency",
            "price_note",
            "next_bill",
            "bill_note",
            "credits",
            "credits_note",
            "source",
            "from_screen",
            "plan_overridden",
            "screen_source",
            "screen_checked_at",
            "stale_reasons",
            "stale_text",
        ):
            assert k in acc, k

    def test_billing_screens_reported_raw(self, ctx: ac.Ctx):
        reading = {"checkedAt": "2026-01-19T00:00:00Z", "plan": "Max"}
        _write_json(ctx.config_dir / "billing-screens.json", {"claude": reading})
        rows, screens = ac.collect_accounts(ctx, provider_ids=["claude"], now=NOW)
        assert screens["claude"] == reading
