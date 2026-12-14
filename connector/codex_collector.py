"""Codex CLI → agentcenter 이벤트 수집기.

workmateboard `bridge_codex.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``CODEX_SESSIONS_DIR``(기본 ~/.codex/sessions) 아래
``**/*.jsonl`` + ``**/*.jsonl.zst``(rollout, zstd 압축) +
``~/.codex/sqlite/codex.db``의 ``local_thread_catalog``(데스크톱/IDE
스레드 — rollout과 thread_id가 겹치면 rollout 우선). emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|waiting_input|idle
  (미해결 decision tool call이 마지막 신호면 waiting_input,
  task_complete가 마지막 신호면 idle)
- usage_reported — 세션별 누적 토큰이 증가했을 때 델타만 전송
  (token_count의 total_token_usage는 누적값 — 마지막 것을 취한다)
- run_step — 도구 호출(call)과 output이 짝지어진 경우 완료/실패 단계.
  output이 없는 호출은 상태를 확정할 수 없어 emit하지 않는다.

실행::

    uv run python connector/codex_collector.py
    # 또는
    python -m connector.codex_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: CODEX_SESSIONS_DIR, CODEX_STATE_PATH, CODEX_POLL_SECONDS,
CODEX_MAX_SESSIONS, CODEX_HEARTBEAT_SECONDS,
AGENTCENTER_CODEX_CONNECTOR_ENV(env 파일 경로). .zst 압축 rollout은
시스템 ``zstd`` 바이너리가 필요하다(없으면 해당 파일은 건너뛴다).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    # 직접 실행 대비 — 리포 루트를 sys.path에 추가한다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connector.scanners import codex as _scanner
from connector.source_registry import TOOL_SPECS, collector_class, run_main

# 스캐너는 connector/scanners/codex.py로 옮겼다. 기존 import 경로(테스트·스크립트)가
# 깨지지 않도록 비공개 이름까지 다시 내보낸다.
globals().update({k: v for k, v in vars(_scanner).items() if not k.startswith("__")})

# ---------------------------------------------------------------------------
# Collector — collector_common.CollectorEngine 상속
# ---------------------------------------------------------------------------


# 수집기 클래스와 단독 실행 진입점은 도구 표(source_registry)에서 생성한다.
CodexCollector = collector_class(TOOL_SPECS["codex"])


def main() -> int:
    return run_main("codex")


if __name__ == "__main__":
    sys.exit(main())
