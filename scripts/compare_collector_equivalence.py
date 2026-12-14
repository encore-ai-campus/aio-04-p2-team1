"""전용 수집기와 local_agent_collector가 같은 로컬 데이터에서 같은 이벤트를 내는지 비교한다.

사용: ``uv run python scripts/compare_collector_equivalence.py [--generated] [도구 ...]``
``--generated``: 전용 쪽을 source_registry가 생성한 클래스로 바꿔 비교한다.
읽기 전용(HTTP는 가짜) — 이 PC의 실제 ~/.codex, ~/.claude, ~/.gemini를 스캔한다.
출력: 이벤트 종류별 개수와, 한쪽에만 있는 이벤트 예시(호스트 세션 제외).
"""

import collections
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")
from connector.claude_code_collector import ClaudeCodeCollector, scan_claude
from connector.codex_collector import CodexCollector, scan_codex
from connector.gemini_collector import GeminiCollector, scan_gemini_all
from connector.local_agent_collector import LocalAgentCollector, LocalSource


class Fake:
    def __init__(self):
        self.batches = []

    def post_batch(self, ev):
        self.batches.append(ev)
        return {
            "summary": {"accepted": len(ev)},
            "results": [{"event_id": e["id"], "status": "accepted"} for e in ev],
        }

    def post_heartbeat(self):
        return True


CASES = {
    "codex": (CodexCollector, "codex", scan_codex, Path.home() / ".codex" / "sessions"),
    "claude": (ClaudeCodeCollector, "claude", scan_claude, Path.home() / ".claude" / "projects"),
    "gemini": (
        GeminiCollector,
        "gemini",
        scan_gemini_all,
        Path.home() / ".gemini" / "antigravity-cli" / "conversations",
    ),
}


def run(name):
    ded_cls, src, scanner, root = CASES[name]
    if GENERATED:
        # 표에서 생성한 수집기 클래스로 바꿔 기존 구현과 같은지 본다.
        from connector.source_registry import TOOL_SPECS, collector_class

        ded_cls = collector_class(TOOL_SPECS[src])
    now = (
        (max((f.stat().st_mtime for f in root.rglob("*") if f.is_file()), default=time.time()) + 30)
        if name != "claude"
        else time.time()
    )
    if name == "gemini":
        root = Path.home() / ".gemini" / "antigravity" / "conversations"
    tmp = Path(tempfile.mkdtemp())
    h1, h2 = Fake(), Fake()
    d = ded_cls(
        base_url="http://x",
        token="dummy",  # noqa: S106
        data_dir=root,
        state_path=tmp / "d.json",
        http=h1,
        clock=lambda: now,
    )
    d.cycle()
    local = LocalAgentCollector(
        base_url="http://x",
        token="dummy",  # noqa: S106
        data_dir=tmp,
        state_path=tmp / "l.json",
        http=h2,
        clock=lambda: now,
        sources=[LocalSource(src, root, scanner)],
        usage_sources=[src],
        process_scanner=lambda: set(),
        hostname="h",
        health_seconds=0,
    )
    local.cycle()
    ev1 = [e for b in h1.batches for e in b]
    ev2 = [e for b in h2.batches for e in b if not str(e.get("session_id", "")).startswith("host:")]
    return ev1, ev2


def key(e):
    p = e.get("payload", {})
    drop = {"occurred_at", "observed_at", "received_at"}
    return (
        e["type"],
        e.get("id") if e.get("type") == "run_step" else None,
        e.get("session_id"),
        e.get("run_id"),
        json.dumps(
            {k: v for k, v in sorted(p.items()) if k not in drop},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ),
    )


GENERATED = "--generated" in sys.argv
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
for name in ARGS or CASES:
    try:
        a, b = run(name)
    except Exception as ex:
        print(name, "ERROR", repr(ex))
        continue
    ca, cb = collections.Counter(e["type"] for e in a), collections.Counter(e["type"] for e in b)
    print(f"== {name}: dedicated={len(a)} local_agent={len(b)}")
    print("  types dedicated:", dict(ca))
    print("  types local    :", dict(cb))
    ka, kb = collections.Counter(map(key, a)), collections.Counter(map(key, b))
    only_a, only_b = ka - kb, kb - ka
    same = sum((ka & kb).values())
    print(
        f"  identical={same} only_dedicated={sum(only_a.values())}"
        f" only_local={sum(only_b.values())}"
    )
    for lab, only in (("D", only_a), ("L", only_b)):
        shown = 0
        for k in only:
            if shown >= 3:
                break
            print(f"   [{lab}] {k[0]} sid={str(k[2])[:12]} {k[4][:420]}")
            shown += 1
