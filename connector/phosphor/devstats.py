"""DevStats — phosphor-hud DevStats.swift(Phosphor + PhosphorCore) 포팅
(spec 011 T032).

`gh api` 검색 15쿼리(merged/opened/commits × today/7d/30d + 주간 버킷) +
로컬 git 커밋(~/Projects 등 직계 저장소, author=email) + FX 환율.
PRBenchmark/ROI 순수 함수도 여기 둔다 — 서버는 자체 포팅을 쓴다.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from connector.phosphor import _core as core

logger = logging.getLogger("agentcenter.phosphor.devstats")

DEV_STATS_FILE = "dev-stats.json"
FX_FILE = "fx-usd.json"
FX_URL = "https://open.er-api.com/v6/latest/USD"
FX_MAX_AGE = 86_400.0
GH_TIMEOUT = 20.0
LOGIN_TIMEOUT = 15.0
GIT_TIMEOUT = 15.0

LOCAL_REPO_ROOTS = ("Projects", "Developer", "code", "src")

RunFn = Callable[..., str]
WhichFn = Callable[..., str | None]


# ---------------------------------------------------------------------------
# DevCounts — PhosphorCore/DevStats.swift
# ---------------------------------------------------------------------------


@dataclass
class DevCounts:
    login: str
    merged_today: int = 0
    merged_7: int = 0
    merged_30: int = 0
    opened_today: int = 0
    opened_7: int = 0
    opened_30: int = 0
    commits_today: int = 0
    commits_7: int = 0
    commits_30: int = 0
    merged_weeks: list[int] = field(default_factory=list)  # [7d, 8-14d, 15-21d, 22-28d]
    commit_weeks: list[int] = field(default_factory=list)
    local_commits_7: int | None = None
    local_commits_30: int | None = None
    local_repos: int | None = None
    fetched_at: datetime | None = None

    @property
    def prs_per_week(self) -> float:
        return self.merged_30 / (30.0 / 7.0)

    @property
    def commits_per_week(self) -> float:
        return self.commits_30 / (30.0 / 7.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "merged_today": self.merged_today,
            "merged_7": self.merged_7,
            "merged_30": self.merged_30,
            "opened_today": self.opened_today,
            "opened_7": self.opened_7,
            "opened_30": self.opened_30,
            "commits_today": self.commits_today,
            "commits_7": self.commits_7,
            "commits_30": self.commits_30,
            "merged_weeks": list(self.merged_weeks),
            "commit_weeks": list(self.commit_weeks),
            "local_commits_7": self.local_commits_7,
            "local_commits_30": self.local_commits_30,
            "local_repos": self.local_repos,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
        }

    @staticmethod
    def trend(weeks: list[int]) -> dict[str, Any] | None:
        """이번 주 vs 이전 3주 평균 — 히스토리 없으면 None."""
        if not weeks:
            return None
        cur = weeks[0]
        prev = weeks[1:]
        if not prev:
            return None
        avg = sum(prev) / len(prev)
        change = (cur - avg) / avg if avg > 0 else None
        return {"current": cur, "previous_average": avg, "change": change}


# ---------------------------------------------------------------------------
# GitHubQueries — 검색 쿼리 15개
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    key: str
    endpoint: str  # "search/issues" | "search/commits"
    q: str


def _utc_day(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%d")


def github_queries(
    login: str, *, now: datetime | None = None, tz: tzinfo | None = None
) -> list[Query]:
    """GitHubQueries.all — 날짜는 UTC 해석, 'today'는 로컬 자정 기준."""
    tz = tz or datetime.now().astimezone().tzinfo or UTC
    now = now or datetime.now(tz)
    now = now.astimezone(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def ago(n: int) -> datetime:
        return now - timedelta(days=n)

    t = today.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def rng(a: int, b: int) -> str:
        return f"{_utc_day(ago(a))}..{_utc_day(ago(b))}"

    pr = f"author:{login} type:pr"
    cm = f"author:{login}"
    q = [
        Query("mergedToday", "search/issues", f"{pr} is:merged merged:>={t}"),
        Query("merged7", "search/issues", f"{pr} is:merged merged:>={_utc_day(ago(7))}"),
        Query("merged30", "search/issues", f"{pr} is:merged merged:>={_utc_day(ago(30))}"),
        Query("openedToday", "search/issues", f"{pr} created:>={t}"),
        Query("opened7", "search/issues", f"{pr} created:>={_utc_day(ago(7))}"),
        Query("opened30", "search/issues", f"{pr} created:>={_utc_day(ago(30))}"),
        Query("commitsToday", "search/commits", f"{cm} author-date:>={t}"),
        Query("commits7", "search/commits", f"{cm} author-date:>={_utc_day(ago(7))}"),
        Query("commits30", "search/commits", f"{cm} author-date:>={_utc_day(ago(30))}"),
    ]
    for w in (1, 2, 3):
        q.append(
            Query(
                f"mergedW{w}", "search/issues", f"{pr} is:merged merged:{rng(7 * w + 7, 7 * w + 1)}"
            )
        )
        q.append(
            Query(f"commitsW{w}", "search/commits", f"{cm} author-date:{rng(7 * w + 7, 7 * w + 1)}")
        )
    return q


def counts_from_results(
    login: str, results: dict[str, int], *, at: datetime | None = None
) -> DevCounts:
    """GitHubQueries.counts — 결과 dict → DevCounts."""
    c = DevCounts(login=login, fetched_at=at or datetime.now(UTC))
    c.merged_today = results.get("mergedToday", 0)
    c.merged_7 = results.get("merged7", 0)
    c.merged_30 = results.get("merged30", 0)
    c.opened_today = results.get("openedToday", 0)
    c.opened_7 = results.get("opened7", 0)
    c.opened_30 = results.get("opened30", 0)
    c.commits_today = results.get("commitsToday", 0)
    c.commits_7 = results.get("commits7", 0)
    c.commits_30 = results.get("commits30", 0)
    c.merged_weeks = [c.merged_7] + [results.get(f"mergedW{w}", 0) for w in (1, 2, 3)]
    c.commit_weeks = [c.commits_7] + [results.get(f"commitsW{w}", 0) for w in (1, 2, 3)]
    return c


# ---------------------------------------------------------------------------
# 수집
# ---------------------------------------------------------------------------


def gh_login(run: RunFn, which: WhichFn) -> tuple[str | None, str | None]:
    """(login, problem) — gh 미설치/미로그인."""
    gh = which("gh")
    if not gh:
        return None, "GitHub CLI (gh) not installed"
    try:
        login = run(gh, ["api", "user", "--jq", ".login"], timeout=LOGIN_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None, "gh isn't signed in (gh auth login)"
    if not login:
        return None, "gh isn't signed in (gh auth login)"
    return login, None


def run_queries(gh: str, queries: list[Query], *, run: RunFn | None = None) -> dict[str, int]:
    """15개 검색을 순차 실행(분당 30회 제한 안) — 실패한 쿼리는 생략."""
    run = run or core.shell_run
    results: dict[str, int] = {}
    for q in queries:
        try:
            out = run(
                gh,
                ["api", "-X", "GET", q.endpoint, "-f", f"q={q.q}", "--jq", ".total_count"],
                timeout=GH_TIMEOUT,
            )
        except Exception as e:  # noqa: BLE001 — 한 쿼리 실패는 건너뛴다
            logger.debug("gh query %s failed: %s", q.key, type(e).__name__)
            continue
        try:
            results[q.key] = int(out.strip())
        except ValueError:
            continue
    return results


def local_commits(
    home: Path | None = None, *, run: RunFn | None = None, which: WhichFn | None = None
) -> tuple[int, int, int]:
    """(d7, d30, repos) — ~/Projects 등 직계 .git 저장소의 author 커밋."""
    home = home or Path.home()
    run = run or core.shell_run
    which = which or core.shell_which
    git = which("git", ["/usr/bin/git"])
    if not git:
        return (0, 0, 0)
    try:
        email = run(git, ["config", "--global", "user.email"], timeout=5)
    except Exception:  # noqa: BLE001
        return (0, 0, 0)
    if not email:
        return (0, 0, 0)
    repos: list[Path] = []
    for root_name in LOCAL_REPO_ROOTS:
        root = home / root_name
        try:
            names = [p.name for p in root.iterdir()]
        except OSError:
            continue
        for name in names:
            if (root / name / ".git").exists():
                repos.append(root / name)
    d7 = 0
    d30 = 0
    for r in repos:
        for days, is_week in ((30, False), (7, True)):
            try:
                out = run(
                    git,
                    [
                        "-C",
                        str(r),
                        "log",
                        "--all",
                        f"--since={days} days ago",
                        f"--author={email}",
                        "--format=%H",
                    ],
                    timeout=GIT_TIMEOUT,
                )
            except Exception as e:  # noqa: BLE001
                logger.debug("git log %s failed: %s", r, type(e).__name__)
                continue
            n = len({ln for ln in out.splitlines() if ln.strip()})
            if is_week:
                d7 += n
            else:
                d30 += n
    return (d7, d30, len(repos))


# ---------------------------------------------------------------------------
# FX — open.er-api.com 일 1회 캐시
# ---------------------------------------------------------------------------


def load_fx(
    cache_path: Path, *, fetch: bool = True, now: float | None = None
) -> tuple[dict[str, float], str | None]:
    """(rates, date) — 캐시가 24h 이내면 재사용, 아니면 fetch."""
    now = now if now is not None else time.time()
    rates: dict[str, float] = {}
    date: str | None = None
    try:
        obj = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            raw = obj.get("rates")
            if isinstance(raw, dict):
                rates = {
                    str(k): float(v)
                    for k, v in raw.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
            date = obj.get("time_last_update_utc")
            date = date if isinstance(date, str) else None
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    try:
        fresh = (now - cache_path.stat().st_mtime) < FX_MAX_AGE
    except OSError:
        fresh = False
    if fetch and (not fresh or not rates):
        try:
            req = urllib.request.Request(FX_URL, headers={"User-Agent": "agentcenter"})  # noqa: S310
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
                data = resp.read()
            obj = json.loads(data)
            raw = obj.get("rates") if isinstance(obj, dict) else None
            if isinstance(raw, dict):
                rates = {
                    str(k): float(v)
                    for k, v in raw.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
                date = obj.get("time_last_update_utc")
                date = date if isinstance(date, str) else None
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                core.atomic_write_json(cache_path, obj)
        except Exception as e:  # noqa: BLE001 — FX 실패는 기존 캐시/빈 값으로
            logger.warning("fx fetch failed: %s", type(e).__name__)
    return rates, date


# ---------------------------------------------------------------------------
# 오케스트레이션 + 보고
# ---------------------------------------------------------------------------


def collect_devstats(
    *,
    home: Path | None = None,
    state_dir: Path | None = None,
    run: RunFn | None = None,
    which: WhichFn | None = None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    fetch_fx: bool = True,
) -> dict[str, Any]:
    """DevStatsService.refreshIfDue + 보고 dict — problem은 실패 이유."""
    home = home or Path.home()
    run = run or core.shell_run
    which = which or core.shell_which
    state_dir = state_dir or (home / ".agentcenter" / "usage-hud")
    now = now or datetime.now(tz or datetime.now().astimezone().tzinfo or UTC)

    problem: str | None = None
    counts: DevCounts | None = None
    login, problem = gh_login(run, which)
    if login is not None:
        gh = which("gh") or "gh"
        results = run_queries(gh, github_queries(login, now=now, tz=tz), run=run)
        if "merged30" not in results:
            problem = "GitHub search didn't answer"
        else:
            counts = counts_from_results(login, results, at=now)
            d7, d30, repos = local_commits(home, run=run, which=which)
            counts.local_commits_7 = d7
            counts.local_commits_30 = d30
            counts.local_repos = repos
    rates, fx_date = load_fx(state_dir / FX_FILE, fetch=fetch_fx)

    out: dict[str, Any] = {
        "problem": problem,
        "fx": {"rates": rates, "date": fx_date},
    }
    if counts is not None:
        out.update(counts.to_dict())
    else:
        out.update(
            {
                "login": login,
                "merged_today": 0,
                "merged_7": 0,
                "merged_30": 0,
                "opened_today": 0,
                "opened_7": 0,
                "opened_30": 0,
                "commits_today": 0,
                "commits_7": 0,
                "commits_30": 0,
                "merged_weeks": [],
                "commit_weeks": [],
                "local_commits_7": None,
                "local_commits_30": None,
                "local_repos": None,
            }
        )
    return out


# ---------------------------------------------------------------------------
# PRBenchmark / ROI — PhosphorCore/DevStats.swift 순수 함수
# ---------------------------------------------------------------------------

PRBENCHMARK_SOURCE = (
    "LinearB 2026 Software Engineering Benchmarks Report (8.1M PRs, 4,800+ teams, "
    "42 countries): Merge Frequency per dev/week — Elite > 2.0 (top 10%), "
    "Good 1.2–2.0 (top 30%), Fair 0.66–1.2 (top 60%), "
    "Needs focus < 0.66 (bottom 40%). Team-level rate; an individual estimate "
    "is approximate."
)
PRBENCHMARK_URL = "https://linearb.io/resources/engineering-benchmarks"
_PR_ANCHORS = ((0.0, 100.0), (0.66, 60.0), (1.2, 30.0), (2.0, 10.0))


def pr_benchmark_place(prs_per_week: float) -> dict[str, Any]:
    """PRBenchmark.place — LinearB 티어 + 보간 top%."""
    r = prs_per_week
    if r > 2.0:
        return {"tier": "Elite", "top_percent": None, "label": "Elite · Top 10%"}
    top = 100.0
    for (a_rate, a_top), (b_rate, b_top) in zip(_PR_ANCHORS, _PR_ANCHORS[1:], strict=False):
        if a_rate <= r <= b_rate:
            top = a_top + (b_top - a_top) * (r - a_rate) / (b_rate - a_rate)
    tier = "Good" if r >= 1.2 else ("Fair" if r >= 0.66 else "Needs focus")
    pct = round(top)
    return {"tier": tier, "top_percent": pct, "label": f"{tier} · est. Top {pct}%"}


def roi_usd(amounts: dict[str, float], units_per_usd: dict[str, float]) -> float | None:
    """ROI.usd — {"KRW": 290000, "USD": 20} → USD 환산. 환율 없으면 None."""
    total = 0.0
    for cur, v in amounts.items():
        if cur.upper() == "USD":
            total += v
            continue
        r = units_per_usd.get(cur.upper())
        if r is None or r <= 0:
            return None
        total += v / r
    return total


def roi_ratio(api_value_usd: float, spend_usd: float) -> float | None:
    """ROI.ratio — spend>0이고 apiValue>0일 때만."""
    return api_value_usd / spend_usd if spend_usd > 0 and api_value_usd > 0 else None


def roi_per_pr(value: float, merged: int) -> float | None:
    """ROI.perPR — merged>0일 때만."""
    return value / merged if merged > 0 else None
