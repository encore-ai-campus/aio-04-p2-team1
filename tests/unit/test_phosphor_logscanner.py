"""logscanner.py 테스트 — 파서 fixture·ledger dedupe/prune·오프셋 재개·
codex 누적 delta/리셋·스캔 end-to-end·보고 행."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from connector.phosphor import logscanner as ls

TZ = UTC
NOW = datetime(2026, 1, 20, 12, 0, 0, tzinfo=TZ)


def _claude_line(
    ts: str, *, mid: str = "m1", rid: str = "r1", model: str = "claude-opus-4-1", **usage: int
) -> str:
    u = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 10,
        "cache_creation_input_tokens": 5,
        **usage,
    }
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": ts,
            "requestId": rid,
            "message": {"id": mid, "model": model, "usage": u},
        }
    )


class TestParsers:
    def test_claude_basic(self):
        e = ls.parse_claude(json.loads(_claude_line("2026-01-10T10:00:00Z")))
        assert e is not None
        assert e.source == "claude" and e.model == "claude-opus-4-1"
        assert e.usage.input == 100 and e.usage.output == 50
        assert e.usage.cache_read == 10 and e.usage.cache_write == 5
        assert e.dedupe_key == "claude:m1:r1"

    def test_claude_skips_synthetic_and_zero(self):
        assert (
            ls.parse_claude(json.loads(_claude_line("2026-01-10T10:00:00Z", model="<synthetic>")))
            is None
        )
        zero = json.dumps(
            {
                "timestamp": "2026-01-10T10:00:00Z",
                "message": {
                    "id": "x",
                    "model": "m",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }
        )
        assert ls.parse_claude(json.loads(zero)) is None
        assert ls.parse_claude({"message": {}}) is None

    def test_claude_dedupe_key_varies(self):
        a = ls.parse_claude(json.loads(_claude_line("2026-01-10T10:00:00Z", rid="r1")))
        b = ls.parse_claude(json.loads(_claude_line("2026-01-10T10:00:01Z", rid="r2")))
        assert a.dedupe_key != b.dedupe_key

    def test_codex_turn_context_and_deltas(self):
        st = ls.CodexState()
        tc = {
            "type": "turn_context",
            "timestamp": "2026-01-10T10:00:00Z",
            "payload": {"model": "gpt-5.1"},
        }
        assert ls.parse_codex(tc, st) is None
        assert st.model == "gpt-5.1"

        def token(total: dict, last: dict | None = None) -> dict:
            info = {"total_token_usage": total}
            if last is not None:
                info["last_token_usage"] = last
            return {
                "type": "event_msg",
                "timestamp": "2026-01-10T10:01:00Z",
                "payload": {"type": "token_count", "info": info},
            }

        # 첫 레코드: 누적값 전체가 delta
        e1 = ls.parse_codex(
            token(
                {
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 100,
                }
            ),
            st,
        )
        assert e1 is not None and e1.model == "gpt-5.1"
        # input은 cached 포함 → input=600, cache_read=400
        assert e1.usage.input == 600 and e1.usage.cache_read == 400
        assert e1.usage.output == 100

        # 두 번째: 누적 delta
        e2 = ls.parse_codex(
            token(
                {
                    "input_tokens": 1500,
                    "cached_input_tokens": 700,
                    "cache_write_input_tokens": 10,
                    "output_tokens": 250,
                }
            ),
            st,
        )
        assert e2 is not None
        # 누적 델타: input 500 중 cached 300 → input=200, cache_read=300
        assert e2.usage.input == 200 and e2.usage.cache_read == 300
        assert e2.usage.cache_write == 10 and e2.usage.output == 150

    def test_codex_counter_reset_falls_back_to_last_usage(self):
        st = ls.CodexState()
        ls.parse_codex(
            {
                "type": "event_msg",
                "timestamp": "2026-01-10T10:00:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 400,
                            "output_tokens": 100,
                        }
                    },
                },
            },
            st,
        )
        # 카운터가 줄어듦(리셋) → last_token_usage 사용
        e = ls.parse_codex(
            {
                "type": "event_msg",
                "timestamp": "2026-01-10T10:02:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 100,
                            "cached_input_tokens": 10,
                            "output_tokens": 20,
                        },
                        "last_token_usage": {
                            "input_tokens": 500,
                            "cached_input_tokens": 200,
                            "output_tokens": 60,
                        },
                    },
                },
            },
            st,
        )
        assert e is not None
        assert e.usage.input == 300 and e.usage.cache_read == 200
        assert e.usage.output == 60

    def test_gemini_tokens(self):
        obj = {
            "type": "gemini",
            "timestamp": "2026-01-10T10:00:00Z",
            "id": "g1",
            "model": "gemini-2.5-pro",
            "tokens": {"input": 1000, "output": 200, "thoughts": 50, "cached": 300},
        }
        e = ls.parse_gemini(obj)
        assert e is not None and e.source == "gemini"
        # input은 cached 포함 → 700, thoughts는 output에 합산 → 250
        assert e.usage.input == 700 and e.usage.output == 250
        assert e.usage.cache_read == 300
        assert e.dedupe_key == "gemini:g1"

    def test_cline_task(self):
        msgs = [
            {"say": "text", "text": "hello", "ts": 1767225600000},
            {
                "say": "api_req_started",
                "ts": 1767225601000,
                "text": json.dumps(
                    {
                        "tokensIn": 10,
                        "tokensOut": 5,
                        "cacheReads": 1,
                        "cacheWrites": 2,
                        "cost": 0.0123,
                        "model": "claude-sonnet-4",
                    }
                ),
            },
            {"say": "api_req_started", "ts": 1767225602000, "text": "not json"},
        ]
        events = ls.parse_cline_task(msgs, "cline", "task1")
        assert len(events) == 1
        e = events[0]
        assert e.source == "cline" and e.model == "claude-sonnet-4"
        assert e.usage.logged_cost == pytest.approx(0.0123)
        assert e.usage.input == 10 and e.usage.cache_write == 2
        assert e.dedupe_key == "cline:task1:1767225601000"


class TestLedger:
    def _event(self, day: str, source: str = "claude", model: str = "m", **kw) -> ls.UsageEvent:
        base = {"input": 10, "output": 5}
        base.update(kw)
        return ls.UsageEvent(
            source=source,
            model=model,
            date=datetime.fromisoformat(day).replace(tzinfo=TZ),
            usage=ls.TokenUsage(**base),
        )

    def test_add_and_dedupe(self):
        led = ls.UsageLedger()
        seen: set[int] = set()
        e = ls.UsageEvent(
            source="claude",
            model="m",
            date=datetime(2026, 1, 10, tzinfo=TZ),
            usage=ls.TokenUsage(input=10, output=5),
            dedupe_key="k1",
        )
        led.add(e, tz=TZ, seen_set=seen)
        led.add(e, tz=TZ, seen_set=seen)  # 같은 dedupe → 무시
        led.add(
            ls.UsageEvent(
                source="claude",
                model="m",
                date=datetime(2026, 1, 10, tzinfo=TZ),
                usage=ls.TokenUsage(input=7, output=3),
            ),
            tz=TZ,
            seen_set=seen,
        )  # dedupe 없음 → 합산
        row = led.days["2026-01-10"]["claude|m"]
        assert row.input == 17 and row.output == 8
        assert led.seen["2026-01-10"] == [ls.UsageLedger.fnv("k1")]

    def test_prune(self):
        led = ls.UsageLedger()
        for d in ("2025-10-01", "2026-01-10"):
            led.days[d] = {"claude|m": ls.TokenUsage(input=1)}
            led.seen[d] = [1]
        led.prune(keep_days=60, now=datetime(2026, 1, 20, tzinfo=TZ), tz=TZ)
        assert "2025-10-01" not in led.days
        assert "2026-01-10" in led.days

    def test_persistence_roundtrip(self, tmp_path: Path):
        led = ls.UsageLedger()
        led.files["/x/y.jsonl"] = ls.FileMark(
            size=100, mtime=1.5, offset=50, codex={"model": "gpt-5", "last": {"input": 1}}
        )
        led.days["2026-01-10"] = {"claude|m": ls.TokenUsage(input=3, output=2, logged_cost=0.5)}
        led.seen["2026-01-10"] = [123]
        led.scanned_at = NOW
        led.since = NOW - timedelta(days=7)
        p = tmp_path / "ledger.json"
        ls.save_ledger(led, p)
        back = ls.load_ledger(p)
        assert back.days["2026-01-10"]["claude|m"].input == 3
        assert back.days["2026-01-10"]["claude|m"].logged_cost == 0.5
        assert back.files["/x/y.jsonl"].offset == 50
        assert back.files["/x/y.jsonl"].codex["model"] == "gpt-5"
        assert back.seen["2026-01-10"] == [123]
        assert back.since == NOW - timedelta(days=7)

    def test_daily_totals_and_summary(self):
        from connector.phosphor.pricing import ModelPrice, PriceTable

        prices = PriceTable(
            {
                "claude-opus-4-1": ModelPrice(
                    input=1e-6, output=5e-6, cache_read=1e-7, cache_write=2e-6
                )
            }
        )
        led = ls.UsageLedger()
        led.days["2026-01-19"] = {
            "claude|claude-opus-4-1": ls.TokenUsage(
                input=1000, output=100, cache_read=500, cache_write=100
            ),
            "codex|unknown-model": ls.TokenUsage(input=999),
        }
        totals = led.daily_totals(prices)
        by_src = {t.source: t for t in totals}
        # claude: 1000*1e-6 + 100*5e-6 + 500*1e-7 + 100*2e-6 = 0.001+0.0005+0.00005+0.0002
        assert by_src["claude"].cost == pytest.approx(0.00175)
        assert by_src["claude"].unpriced_tokens == 0
        assert by_src["codex"].unpriced_tokens == 999
        s = led.summary(7, prices=prices, now=NOW, tz=TZ)
        assert s.tokens == 1000 + 100 + 500 + 100 + 999
        assert s.unpriced_tokens == 999

    def test_model_breakdown(self):
        led = ls.UsageLedger()
        led.days["2026-01-19"] = {
            "claude|a": ls.TokenUsage(input=10),
            "claude|b": ls.TokenUsage(input=50),
            "codex|a": ls.TokenUsage(input=99),
        }
        bd = led.model_breakdown(7, "claude", now=NOW, tz=TZ)
        assert [m for m, _ in bd] == ["b", "a"]


class TestScanner:
    def _write(self, root: Path, rel: str, lines: list[str]) -> Path:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_scan_claude_end_to_end(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        f = self._write(
            proj,
            "s.jsonl",
            [
                _claude_line("2026-01-19T10:00:00Z", mid="a", rid="r1"),
                _claude_line("2026-01-19T11:00:00Z", mid="b", rid="r2", input_tokens=200),
                '{"type":"summary","timestamp":"2026-01-19T12:00:00Z"}',  # needle 없음
            ],
        )
        sources = [
            ls.LogSource(
                "claude",
                "claude",
                (str(home / ".claude" / "projects"),),
                needles=('"usage"',),
                file_suffix=".jsonl",
            )
        ]
        led = ls.UsageLedger()
        ls.LogScanner(sources=sources, tz=TZ).scan(led, now=NOW)
        day = led.days.get("2026-01-19", {})
        row = day["claude|claude-opus-4-1"]
        assert row.input == 300 and row.output == 100
        assert str(f) in led.files

    def test_incremental_offset_resume(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        f = self._write(proj, "s.jsonl", [_claude_line("2026-01-19T10:00:00Z", mid="a")])
        sources = [
            ls.LogSource(
                "claude", "claude", (str(home / ".claude" / "projects"),), needles=('"usage"',)
            )
        ]
        led = ls.UsageLedger()
        scanner = ls.LogScanner(sources=sources, tz=TZ)
        scanner.scan(led, now=NOW)
        assert led.days["2026-01-19"]["claude|claude-opus-4-1"].input == 100

        # 파일에 라인 추가 → 두 번째 스캔은 새 라인만
        with open(f, "a") as fh:
            fh.write(_claude_line("2026-01-19T12:00:00Z", mid="b") + "\n")
        scanner.scan(led, now=NOW)
        row = led.days["2026-01-19"]["claude|claude-opus-4-1"]
        assert row.input == 200  # 100 + 100, 첫 줄 재계산 없음

    def test_dedupe_across_rescan(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        f = self._write(proj, "s.jsonl", [_claude_line("2026-01-19T10:00:00Z", mid="a", rid="r1")])
        sources = [
            ls.LogSource(
                "claude", "claude", (str(home / ".claude" / "projects"),), needles=('"usage"',)
            )
        ]
        led = ls.UsageLedger()
        scanner = ls.LogScanner(sources=sources, tz=TZ)
        scanner.scan(led, now=NOW)
        # 파일을 비워 교체(size<offset → offset 리셋) 후 같은 내용을 다시 쓰면
        # 처음부터 재파싱되지만 dedupe 해시가 이중 계산을 막는다.
        f.write_text("")
        scanner.scan(led, now=NOW)
        f.write_text(_claude_line("2026-01-19T10:00:00Z", mid="a", rid="r1") + "\n")
        scanner.scan(led, now=NOW)
        assert led.days["2026-01-19"]["claude|claude-opus-4-1"].input == 100

    def test_same_size_mtime_replace_detected_by_inode(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        f = self._write(proj, "s.jsonl", [_claude_line("2026-01-19T10:00:00Z", mid="a", rid="r1")])
        sources = [
            ls.LogSource(
                "claude", "claude", (str(home / ".claude" / "projects"),), needles=('"usage"',)
            )
        ]
        led = ls.UsageLedger()
        scanner = ls.LogScanner(sources=sources, tz=TZ)
        scanner.scan(led, now=NOW)
        st = f.stat()
        # 같은 크기·같은 mtime으로 다른 inode의 파일로 교체
        other = proj / "other.jsonl"
        other.write_text(
            _claude_line("2026-01-19T10:00:00Z", mid="b", rid="r2", input_tokens=500) + "\n",
            encoding="utf-8",
        )
        os.replace(other, f)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        scanner.scan(led, now=NOW)
        row = led.days["2026-01-19"]["claude|claude-opus-4-1"]
        # 교체 전 a(100) + 교체 후 b(500) — mtime/size가 같아도 inode로 재스캔
        assert row.input == 600

    def test_codex_file_state_persists(self, tmp_path: Path):
        home = tmp_path / "home"
        sess = home / ".codex" / "sessions" / "2026" / "01" / "20"
        sess.mkdir(parents=True)
        lines = [
            json.dumps(
                {
                    "type": "turn_context",
                    "timestamp": "2026-01-19T10:00:00Z",
                    "payload": {"model": "gpt-5.1"},
                }
            ),
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-01-19T10:01:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 100,
                            }
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-01-19T10:02:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1600,
                                "cached_input_tokens": 700,
                                "output_tokens": 250,
                            }
                        },
                    },
                }
            ),
        ]
        (sess / "rollout.jsonl").write_text("\n".join(lines) + "\n")
        sources = [
            ls.LogSource(
                "codex",
                "codex",
                (str(home / ".codex" / "sessions"),),
                needles=('"turn_context"', '"token_count"'),
            )
        ]
        led = ls.UsageLedger()
        ls.LogScanner(sources=sources, tz=TZ).scan(led, now=NOW)
        row = led.days["2026-01-19"]["codex|gpt-5.1"]
        # 첫 레코드 600+400cached+100out, 둘째 delta 300+300cached+150out
        assert row.input == 900 and row.output == 250
        assert row.cache_read == 700
        # codex 상태가 파일 마크에 저장됐는지
        mark = next(iter(led.files.values()))
        assert mark.codex is not None and mark.codex["model"] == "gpt-5.1"

    def test_cline_whole_file_and_dedupe(self, tmp_path: Path):
        home = tmp_path / "home"
        task = (
            home
            / "Library"
            / "Application Support"
            / "Code"
            / "User"
            / "globalStorage"
            / "saoudrizwan.claude-dev"
            / "tasks"
            / "t1"
        )
        task.mkdir(parents=True)
        payload = {
            "say": "api_req_started",
            "ts": 1768867200000,
            "text": json.dumps({"tokensIn": 10, "tokensOut": 5, "cost": 0.01, "model": "m"}),
        }
        f = task / "ui_messages.json"
        f.write_text(json.dumps([payload]))
        sources = [
            ls.LogSource(
                "cline",
                "cline",
                (str(task.parent.parent.parent.parent.parent),),
                file_suffix="ui_messages.json",
                whole_file=True,
            )
        ]
        # roots는 tasks 디렉터리여야 함 — globalStorage 아래 tasks
        tasks_root = task.parent
        sources = [
            ls.LogSource(
                "cline",
                "cline",
                (str(tasks_root),),
                file_suffix="ui_messages.json",
                whole_file=True,
            )
        ]
        led = ls.UsageLedger()
        scanner = ls.LogScanner(sources=sources, tz=TZ)
        scanner.scan(led, now=NOW)
        key = "cline|m"
        found = {k: v for d in led.days.values() for k, v in d.items()}
        assert key in found
        # 파일 변경(mtime) → 재파싱하지만 dedupe로 이중 계산 안 됨
        f.write_text(json.dumps([payload]))
        os.utime(f, (NOW.timestamp() + 10, NOW.timestamp() + 10))
        scanner.scan(led, now=NOW + timedelta(seconds=20))
        total = sum(v.input for d in led.days.values() for k, v in d.items() if k == key)
        assert total == 10

    def test_old_files_and_events_filtered(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        self._write(proj, "s.jsonl", [_claude_line("2020-01-01T10:00:00Z", mid="old")])
        # mtime을 cutoff 이후로 속여도 이벤트 날짜가 cutoff 이전이면 제외
        sources = [
            ls.LogSource(
                "claude", "claude", (str(home / ".claude" / "projects"),), needles=('"usage"',)
            )
        ]
        led = ls.UsageLedger()
        ls.LogScanner(sources=sources, window_days=35, tz=TZ).scan(led, now=NOW)
        assert not led.days or all(d >= "2025-12-16" for d in led.days)

    def test_report_rows(self, tmp_path: Path):
        led = ls.UsageLedger()
        led.days["2026-01-19"] = {
            "claude|m1": ls.TokenUsage(input=1, output=2, logged_cost=0.1),
            "codex|m2": ls.TokenUsage(input=3, cache_read=4),
        }
        led.days["2025-01-01"] = {"claude|old": ls.TokenUsage(input=99)}
        rows = ls.to_report_rows(led, days=35, now=NOW, tz=TZ)
        assert len(rows) == 2
        r = next(r for r in rows if r["source"] == "claude")
        assert r["day"] == "2026-01-19" and r["model"] == "m1"
        assert r["logged_cost"] == 0.1 and r["input"] == 1
        assert all(r["day"] != "2025-01-01" for r in rows)

    def test_scan_if_due_interval(self, tmp_path: Path):
        home = tmp_path / "home"
        proj = home / ".claude" / "projects" / "p1"
        self._write(proj, "s.jsonl", [_claude_line("2026-01-19T10:00:00Z")])
        sources = [
            ls.LogSource(
                "claude", "claude", (str(home / ".claude" / "projects"),), needles=('"usage"',)
            )
        ]
        scanner = ls.LogScanner(sources=sources, tz=TZ)
        p = tmp_path / "ledger.json"
        t0 = datetime(2026, 1, 20, tzinfo=TZ)
        led1 = ls.scan_if_due(min_interval=600, path=p, scanner=scanner, now=t0)
        assert led1.days  # 스캔됨·저장됨
        assert p.exists()
        # 새 파일 추가 후 interval 이내 → 재스캔 안 함
        self._write(proj, "s2.jsonl", [_claude_line("2026-01-19T11:00:00Z", mid="b", rid="r2")])
        led2 = ls.scan_if_due(
            min_interval=600, path=p, scanner=scanner, now=t0 + timedelta(seconds=100)
        )
        assert "s2" not in str(led2.files) or len(led2.files) == 1
        # interval 경과 → 다시 스캔
        led3 = ls.scan_if_due(
            min_interval=600, path=p, scanner=scanner, now=t0 + timedelta(seconds=700)
        )
        assert len(led3.files) == 2

    def test_logs_snapshot(self):
        led = ls.UsageLedger()
        led.days["2026-01-20"] = {"gemini|g": ls.TokenUsage(input=100, output=50)}
        led.days["2026-01-15"] = {"gemini|g": ls.TokenUsage(input=1000)}
        led.scanned_at = NOW
        snap = ls.logs_snapshot(led, now=NOW, tz=TZ)
        assert snap["today"]["gemini"]["tokens"] == 150
        assert snap["week"]["gemini"]["tokens"] == 1150
        assert snap["month"]["gemini"]["tokens"] == 1150
        assert snap["scanned_at"] is not None


class TestLogSourceStandard:
    def test_standard_roots(self, tmp_path: Path):
        env = {"CLAUDE_CONFIG_DIR": "/cfg/a,/cfg/b", "CODEX_HOME": "/codex-home"}
        sources = {s.id: s for s in ls.LogSource.standard(home=tmp_path, env=env)}
        assert set(sources) == {"claude", "codex", "gemini", "cline", "roo"}
        assert f"{tmp_path}/.claude/projects" in sources["claude"].roots
        assert "/cfg/a/projects" in sources["claude"].roots
        assert "/cfg/b/projects" in sources["claude"].roots
        assert sources["codex"].roots == ("/codex-home/sessions",)
        assert sources["gemini"].roots == (f"{tmp_path}/.gemini/tmp",)
        assert sources["cline"].whole_file and sources["roo"].whole_file
        assert sources["cline"].file_suffix == "ui_messages.json"
        # VS Code 호스트 6곳
        assert len(sources["cline"].roots) == 6
