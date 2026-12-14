"""로컬 호스트 에이전트 관제 어댑터 — 정규화 봉투.

계약은 DevinAdapter와 동일하므로 상속해 재사용한다. 차이는 client_name
해석 하나다:

- local_agent_collector는 호스트의 여러 도구(claude/codex/gemini/devin)
  세션을 한 프로세스에서 관측한다. 각 세션이 자기 도구의 client_name을
  유지해야 서버가 (org, machine, client_name) 범위에서 전용 커넥터와
  같은 agent/session/run으로 해석한다 — 전부 "local-agent"로 찍으면
  서버에 중복 세션이 생긴다.
- 수집기가 record["client_name"]에 세션별 원래 도구 이름을 실어 보내면
  이 어댑터가 payload.client_name으로 우선 사용한다. 없으면(호스트
  모니터 세션 등) 기본값 "local-agent"를 쓴다.
"""

from __future__ import annotations

from typing import Any

from connector.adapters.devin import DevinAdapter


class LocalAgentAdapter(DevinAdapter):
    """로컬 호스트 관측 레코드 → 정규화 이벤트 봉투.

    record["client_name"]이 있으면 payload.client_name을 그 값으로
    덮어쓴다 — 세션별 원래 도구 식별자 보존용."""

    client_name = "local-agent"

    def normalize(self, record: dict[str, Any]) -> dict[str, Any]:
        env = super().normalize(record)
        cn = record.get("client_name")
        if isinstance(cn, str) and cn.strip():
            env["payload"]["client_name"] = cn.strip()[:256]
        # host_metric 등 커스텀 kind의 수치 페이로드 — 수집기가 만든
        # dict만 통과시키고 문자열·중첩 외 값은 버린다(최소 수집 원칙).
        metrics = record.get("metrics")
        if isinstance(metrics, dict):
            env["payload"]["metrics"] = {
                str(k): v
                for k, v in list(metrics.items())[:32]
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        return env
