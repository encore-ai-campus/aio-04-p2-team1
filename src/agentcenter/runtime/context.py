"""engine·graph가 공유하는 런타임 헬퍼 — 순환 import 방지용 중립 모듈.

engine(선형 tool-calling loop)과 graph(LangGraph 실행 경로)는 같은 모델 설정
규칙을 써야 한다. 한쪽이 다른 쪽을 import하면 순환이 되므로, 양쪽이 이 모듈만
참조한다.
"""

from __future__ import annotations

from typing import Any

from ..llm.client import ModelConfig


def effective_model(settings: Any, agent_def: dict[str, Any] | None = None) -> str:
    """실행에 실제로 쓸 모델 이름 — 환경변수 우선, 비면 저장 모델."""
    env_model = str(getattr(settings, "llm_model", "") or "").strip()
    return env_model or str((agent_def or {}).get("model") or "")


def model_config(settings: Any, agent_def: dict[str, Any]) -> ModelConfig:
    """agent_def/설정 → provider ModelConfig.

    모델은 환경변수 AGENTCENTER_LLM_MODEL이 언제나 우선한다(1212-LG14, 사용자 결정). 저장된
    에이전트 모델은 만들 때 복사된 값이라 .env를 바꿔도 남아, OpenAI 주소로 Claude 모델명을
    보내 404가 났다(12-12 실행 b42a6050, 예전 관제 에이전트). 환경변수가 비었을 때만 저장
    모델을 쓴다. 예전 엔진·단일 그래프·요약·검증이 모두 이 함수를 거친다."""
    return ModelConfig(
        model=effective_model(settings, agent_def),
        base_url=str(getattr(settings, "llm_base_url", "") or "https://api.openai.com/v1"),
        api_key=str(getattr(settings, "llm_api_key", "") or ""),
    )
