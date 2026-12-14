"""devstats.py 테스트 — 쿼리 생성·카운트·gh/git 주입·FX 캐시·ROI."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from connector.phosphor import devstats as ds

NOW = datetime(2026, 1, 20, 12, 0, 0, tzinfo=UTC)


class TestQueries:
    def test_fifteen_queries(self):
        qs = ds.github_queries("octocat", now=NOW, tz=UTC)
        assert len(qs) == 15
        keys = [q.key for q in qs]
        for k in (
            "mergedToday",
            "merged7",
            "merged30",
            "openedToday",
            "opened7",
            "opened30",
            "commitsToday",
            "commits7",
            "commits30",
            "mergedW1",
            "mergedW2",
            "mergedW3",
            "commitsW1",
            "commitsW2",
            "commitsW3",
        ):
            assert k in keys
        assert all(q.endpoint in ("search/issues", "search/commits") for q in qs)
        assert all("author:octocat" in q.q for q in qs)

    def test_counts_from_results(self):
        c = ds.counts_from_results(
            "octocat",
            {
                "mergedToday": 1,
                "merged7": 5,
                "merged30": 12,
                "openedToday": 2,
                "opened7": 6,
                "opened30": 20,
                "commitsToday": 3,
                "commits7": 9,
                "commits30": 40,
                "mergedW1": 4,
                "mergedW2": 3,
                "mergedW3": 2,
                "commitsW1": 8,
                "commitsW2": 7,
                "commitsW3": 6,
            },
            at=NOW,
        )
        assert c.merged_30 == 12 and c.commits_30 == 40
        assert c.merged_weeks == [5, 4, 3, 2]
        assert c.commit_weeks == [9, 8, 7, 6]
        assert c.prs_per_week == 12 / (30 / 7)
        assert c.fetched_at == NOW
        assert c.to_dict()["login"] == "octocat"

    def test_trend(self):
        assert ds.DevCounts.trend([]) is None
        assert ds.DevCounts.trend([5]) is None
        t = ds.DevCounts.trend([10, 5, 5, 5])
        assert t is not None and t["current"] == 10
        assert t["change"] == 1.0  # (10-5)/5


class TestGh:
    def test_gh_login_missing(self):
        login, problem = ds.gh_login(lambda *a, **k: "", lambda n, e=None: None)
        assert login is None and "not installed" in problem

    def test_gh_login_not_signed_in(self):
        login, problem = ds.gh_login(
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")),
            lambda n, e=None: "/usr/bin/gh",
        )
        assert login is None and "signed in" in problem

    def test_gh_login_ok(self):
        login, problem = ds.gh_login(
            lambda p, args, timeout=20.0: "octocat", lambda n, e=None: "/usr/bin/gh"
        )
        assert login == "octocat" and problem is None

    def test_run_queries_skips_failures(self):
        calls = []

        def run(path, args, timeout=20.0):
            calls.append(args)
            if "search/issues" in args:
                return "7"
            raise RuntimeError("boom")

        qs = ds.github_queries("me", now=NOW, tz=UTC)
        out = ds.run_queries("/usr/bin/gh", qs, run=run)
        # issues 쿼리 9개 성공, commits 쿼리 6개 실패로 생략
        assert out["merged30"] == 7 and "commits30" not in out
        assert len(calls) == 15


class TestLocalCommits:
    def test_counts_unique_hashes(self, tmp_path: Path):
        (tmp_path / "Projects" / "repo1" / ".git").mkdir(parents=True)
        (tmp_path / "Projects" / "notrepo").mkdir(parents=True)
        (tmp_path / "code" / "repo2" / ".git").mkdir(parents=True)

        def run(path, args, timeout=20.0):
            if "config" in args:
                return "me@example.com"
            if "--since=7 days ago" in args:
                return "h1\nh2\n"
            return "h1\nh2\nh3\nh3\n"  # 중복 해시는 1회만

        def which(n, e=None):
            return "/usr/bin/git" if n == "git" else None

        d7, d30, repos = ds.local_commits(tmp_path, run=run, which=which)
        # 두 저장소 각각에 같은 해시 집합 → repo 수만큼 합산
        assert (d7, d30, repos) == (4, 6, 2)

    def test_no_git(self, tmp_path: Path):
        assert ds.local_commits(tmp_path, run=lambda *a, **k: "", which=lambda n, e=None: None) == (
            0,
            0,
            0,
        )


class TestFx:
    def test_fresh_cache_no_fetch(self, tmp_path: Path):
        p = tmp_path / "fx-usd.json"
        p.write_text(
            json.dumps(
                {
                    "rates": {"KRW": 1400.0, "JPY": 150.0},
                    "time_last_update_utc": "Mon, 20 Jan 2026 00:00:00 +0000",
                }
            )
        )
        os_time = time.time()
        rates, date = ds.load_fx(p, fetch=True, now=os_time)
        assert rates["KRW"] == 1400.0 and date is not None

    def test_missing_cache_no_fetch(self, tmp_path: Path):
        rates, date = ds.load_fx(tmp_path / "none.json", fetch=False)
        assert rates == {} and date is None

    def test_stale_cache_fetch_writes(self, tmp_path: Path, monkeypatch):
        p = tmp_path / "fx.json"
        p.write_text(json.dumps({"rates": {"KRW": 1.0}}))
        old = time.time() - ds.FX_MAX_AGE - 10
        import os

        os.utime(p, (old, old))

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"rates": {"KRW": 1420.0}, "time_last_update_utc": "new"}
                ).encode()

        monkeypatch.setattr(ds.urllib.request, "urlopen", lambda *a, **k: Resp())
        rates, date = ds.load_fx(p, fetch=True, now=time.time())
        assert rates["KRW"] == 1420.0 and date == "new"
        assert json.loads(p.read_text())["rates"]["KRW"] == 1420.0


class TestCollect:
    def test_full_collect(self, tmp_path: Path):
        (tmp_path / "Projects" / "repo" / ".git").mkdir(parents=True)

        def run(path, args, timeout=20.0):
            if args[:2] == ["api", "user"]:
                return "octocat"
            if "search/issues" in args or "search/commits" in args:
                return "4"
            if "config" in args:
                return "me@example.com"
            return "abc123\n"  # git log

        def which(n, e=None):
            return "/usr/bin/x" if n in ("gh", "git") else None

        out = ds.collect_devstats(
            home=tmp_path,
            state_dir=tmp_path / "state",
            run=run,
            which=which,
            now=NOW,
            tz=UTC,
            fetch_fx=False,
        )
        assert out["problem"] is None
        assert out["login"] == "octocat"
        assert out["merged_30"] == 4 and out["commits_30"] == 4
        assert out["local_commits_7"] == 1 and out["local_repos"] == 1
        assert out["fx"]["rates"] == {}

    def test_gh_missing(self, tmp_path: Path):
        out = ds.collect_devstats(
            home=tmp_path,
            state_dir=tmp_path / "s",
            run=lambda *a, **k: "",
            which=lambda n, e=None: None,
            now=NOW,
            fetch_fx=False,
        )
        assert out["problem"] is not None and out["login"] is None


class TestBenchmarkRoi:
    def test_benchmark_tiers(self):
        assert ds.pr_benchmark_place(3.0)["tier"] == "Elite"
        assert ds.pr_benchmark_place(1.5)["tier"] == "Good"
        assert ds.pr_benchmark_place(0.8)["tier"] == "Fair"
        assert ds.pr_benchmark_place(0.1)["tier"] == "Needs focus"
        elite = ds.pr_benchmark_place(3.0)
        assert elite["top_percent"] is None
        good = ds.pr_benchmark_place(1.2)
        assert good["top_percent"] == 30  # 앵커 경계

    def test_roi(self):
        assert ds.roi_usd({"USD": 20, "KRW": 28000}, {"KRW": 1400.0}) == 40.0
        assert ds.roi_usd({"KRW": 1000}, {}) is None  # 환율 없음
        assert ds.roi_ratio(100, 50) == 2.0
        assert ds.roi_ratio(0, 50) is None
        assert ds.roi_per_pr(90, 3) == 30.0
        assert ds.roi_per_pr(90, 0) is None
