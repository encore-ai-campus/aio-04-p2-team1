"""Claude Code → agentcenter 이벤트 수집기.

workmateboard `bridge_claude.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``CLAUDE_PROJECTS_DIR``(기본 ~/.claude/projects) 아래
``<slug>/*.jsonl``(transcript) + ``~/.claude/sessions/*.json``(실행 중
세션의 sessionId+mtime — transcript가 멈춰도 recency를 끌어올린다).
emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|waiting_input|idle
  (미해결 interactive tool_use(AskUserQuestion/ExitPlanMode)가 있으면
  waiting_input — 일반 tool_use 미해결은 running/idle)
- usage_reported — 세션별 누적 토큰이 증가했을 때 델타만 전송
- run_step — transcript tail의 tool_use/tool_result 쌍(최대 100개)

실행::

    uv run python connector/claude_code_collector.py
    # 또는
    python -m connector.claude_code_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: CLAUDE_PROJECTS_DIR, CLAUDE_STATE_PATH, CLAUDE_POLL_SECONDS,
CLAUDE_MAX_SESSIONS, CLAUDE_HEARTBEAT_SECONDS,
AGENTCENTER_CLAUDE_CONNECTOR_ENV(env 파일 경로).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    # 직접 실행 대비 — 리포 루트를 sys.path에 추가한다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connector.scanners import claude as _scanner
from connector.source_registry import TOOL_SPECS, collector_class, run_main

# 스캐너는 connector/scanners/claude.py로 옮겼다. 기존 import 경로(테스트·스크립트)가
# 깨지지 않도록 비공개 이름까지 다시 내보낸다.
globals().update({k: v for k, v in vars(_scanner).items() if not k.startswith("__")})

# ---------------------------------------------------------------------------
# Collector — collector_common.CollectorEngine 상속
# ---------------------------------------------------------------------------


# 수집기 클래스와 단독 실행 진입점은 도구 표(source_registry)에서 생성한다.
ClaudeCodeCollector = collector_class(TOOL_SPECS["claude"])


def main() -> int:
    return run_main("claude")


if __name__ == "__main__":
    sys.exit(main())
