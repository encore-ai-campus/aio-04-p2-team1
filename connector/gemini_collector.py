"""Gemini / Antigravity CLI → agentcenter 이벤트 수집기.

workmateboard `bridge_gemini.py` + `agent_bridge.py`(Bridge diff/push)의
의미론을 agentcenter 수집 계약(POST /api/v1/events/batch,
POST /api/v1/heartbeats)으로 포팅한 독립 실행형 커넥터다.

수집 원천: ``GEMINI_CONVERSATIONS_DIR``(기본
~/.gemini/antigravity-cli/conversations) 아래 ``*.db``(SQLite —
steps.step_payload는 protobuf blob) + ``../conversation_summaries.db``
(제목/워크스페이스 메타) + ``../presence/*.lock``(db가 오래돼도 lock이
최근이면 활성 세션). emits:

- session_started / session_ended — agent_session 수명주기
- run_state_changed — status ∈ running|idle (스캔 상태는 mtime
  기반 working/rest 뿐 — decision 판정 없음)
- 응답 모델 — conversations/*.db의 gen_metadata(생성 호출당 1행)에서 모델 id를
  읽어 response_model로 싣는다(없으면 비워 둔다). 요청 모델은 별도 필드를
  확인하지 못해 보내지 않는다.
- usage_reported — 앱·CLI gen_metadata의 생성별 토큰을 모델별로 합산한다.
  통합 수집기는 gemini 소스의 계량을 명시적으로 허용한 경우에만 전송한다.
- run_step — steps.step_type=132(도구 실행) 행의 metadata protobuf에서
  call_id/도구명을 읽어 완료(3)/실패(7) 단계를 emit한다. 결과 본문은
  암호문이라 result_summary는 비운다(에러는 error_details에서 읽는다).

실행::

    uv run python connector/gemini_collector.py
    # 또는
    python -m connector.gemini_collector

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: GEMINI_CONVERSATIONS_DIR, GEMINI_STATE_PATH,
GEMINI_POLL_SECONDS, GEMINI_MAX_SESSIONS, GEMINI_HEARTBEAT_SECONDS,
AGENTCENTER_GEMINI_CONNECTOR_ENV(env 파일 경로).

주의: steps 테이블은 protobuf blob 기반이라 스키마가 불안정하다.
최신 step의 payload에서 텍스트 조각을 best-effort로 추출하고,
실패하면 doing='gemini session'으로 degrade한다.

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    # 직접 실행 대비 — 리포 루트를 sys.path에 추가한다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connector.scanners import gemini as _scanner
from connector.source_registry import TOOL_SPECS, collector_class, run_main

# 스캐너는 connector/scanners/gemini.py로 옮겼다. 기존 import 경로(테스트·스크립트)가
# 깨지지 않도록 비공개 이름까지 다시 내보낸다.
globals().update({k: v for k, v in vars(_scanner).items() if not k.startswith("__")})

# ---------------------------------------------------------------------------
# Collector — collector_common.CollectorEngine 상속
# ---------------------------------------------------------------------------


# 수집기 클래스와 단독 실행 진입점은 도구 표(source_registry)에서 생성한다.
GeminiCollector = collector_class(TOOL_SPECS["gemini"])


def main() -> int:
    return run_main("gemini")


if __name__ == "__main__":
    sys.exit(main())
