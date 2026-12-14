"""분석용 LLM provider 경계 — AnalysisProvider 프로토콜 + 구현체 (M2.5).

계약:
- AnalysisProvider.complete()는 모든 구현체가 지키는 단일 진입점 —
  예산 확인 → 모델 호출 → (출력, usage, model_version) 반환.
  분석·검사 step은 이 프로토콜에만 의존하고 구체 provider를 모른다
  (모형 provider로 테스트 가능 — spec Assumptions).
- OpenAICompatProvider는 llm/client.py의 OpenAICompatClient를 감싼다 —
  ModelConfig(base_url/api_key/model/temperature/max_tokens/timeout)는
  config(Settings)에서 주입하고 자격증명은 로그에 남기지 않는다.
- FakeProvider는 결정적 canned 응답 — 단위·통합 테스트가 실제 모델
  호출 없이 분석 흐름을 검증한다. model_version은 "fake-<version>"으로
  기록돼 scan/analysis 행의 model_version과 구분된다.
- 예산: complete()는 호출 전 budget.before_llm_call()을 먼저 호출한다
  — budget=None이면 상한 검사 없이 통과한다(비용 추적이 필요 없는
  경로 전용; 분석 워커는 항상 budget을 주입한다).
"""

from __future__ import annotations

from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from ..config import Settings
from .budget import Budget, before_llm_call
from .client import (
    LLMClient,
    ModelConfig,
    OpenAICompatClient,
    ToolCall,
    ToolCallResult,
)

T = TypeVar("T", bound=BaseModel)


class AnalysisProvider(Protocol):
    """분석·검사 워커의 모델 호출 경계.

    반환: (파싱된 출력, usage{tokens_in,tokens_out}, model_version).
    schema가 주어지면 검증된 BaseModel, 아니면 JSON/dict/원문 str —
    llm/client.py LLMClient 계약과 동일하다."""

    def complete(
        self,
        *,
        system: str,
        user: str,
        schema: type[T] | None = None,
        budget: Budget | None = None,
        est_cost_usd: float = 0.0,
    ) -> tuple[Any, dict[str, int], str]:
        """모델 1회 호출 — budget이 있으면 호출 전 상한을 검사한다.
        est_cost_usd는 호출 전 입력 토큰 기반 비용 추정치(선택)."""
        ...


class FakeProvider:
    """결정적 테스트 provider — canned 응답을 순서대로 반환한다.

    responses가 소진되면 마지막 응답을 반복한다. schema가 주어지고
    canned가 dict면 model_validate를 시도한다 — 실패해도 원문을
    그대로 반환해 파싱 실패 경로 테스트가 가능하다."""

    def __init__(self, responses: list[Any] | None = None, *, version: str = "0.1.0") -> None:
        self._responses = list(responses or [])
        self._version = version
        self.calls: list[dict[str, Any]] = []

    @property
    def model_version(self) -> str:
        return f"fake-{self._version}"

    def complete(
        self,
        *,
        system: str,
        user: str,
        schema: type[T] | None = None,
        budget: Budget | None = None,
        est_cost_usd: float = 0.0,
    ) -> tuple[Any, dict[str, int], str]:
        if budget is not None:
            before_llm_call(budget, est_cost_usd=est_cost_usd)
        self.calls.append({"system": system, "user": user})
        if self._responses:
            canned = self._responses.pop(0)
        else:
            canned = {"status": "ok", "summary": ""}
        output: Any = canned
        if schema is not None and isinstance(canned, dict):
            try:
                output = schema.model_validate(canned)
            except Exception:
                output = canned
        return output, {"tokens_in": 0, "tokens_out": 0}, self.model_version


class OpenAICompatProvider:
    """OpenAI 호환 엔드포인트 provider — llm/client.py 클라이언트 래퍼.

    model_version은 실제 호출 모델명(settings.llm_model) — 분석·스캔
    행의 model_version/rule_version 결합에 사용된다(원본 해시와 함께
    저장돼 결과 재사용 판정의 일부가 된다)."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: LLMClient | None = None,
        model: str | None = None,
    ) -> None:
        self._settings = settings
        self._client: LLMClient = client or OpenAICompatClient()
        # llm_model이 비어 있으면 radar와 동일하게 분석용 기본값 없음 —
        # 호출 시점에 명시 model 또는 settings.llm_model을 요구한다.
        self._model_override = model

    def _model_config(self, model: str | None) -> ModelConfig:
        name = model or self._model_override or self._settings.llm_model
        if not name:
            raise ValueError("llm model is not configured (llm_model)")
        return ModelConfig(
            model=name,
            base_url=self._settings.llm_base_url or "https://api.openai.com/v1",
            api_key=self._settings.llm_api_key,
            timeout_seconds=float(getattr(self._settings, "llm_timeout_seconds", 60.0)),
        )

    def complete(
        self,
        *,
        system: str,
        user: str,
        schema: type[T] | None = None,
        budget: Budget | None = None,
        model: str | None = None,
        est_cost_usd: float = 0.0,
    ) -> tuple[Any, dict[str, int], str]:
        if budget is not None:
            before_llm_call(budget, est_cost_usd=est_cost_usd)
        cfg = self._model_config(model)
        output, usage = self._client.complete(model=cfg, system=system, user=user, schema=schema)
        return output, usage, cfg.model


class AgentProvider(Protocol):
    """agent runtime의 tool-calling 모델 경계 (spec 012).

    AnalysisProvider와 달리 system/user 분리가 아니라 OpenAI 형식의
    messages 배열 전체를 받는다 — runtime이 tool 결과를 history에
    append하며 step 루프를 돌리기 때문. 예산은 runtime의 step_budget이
    담당하므로 이 경계에는 budget 파라미터가 없다."""

    def complete_with_tools(
        self,
        *,
        model: ModelConfig | None = None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
    ) -> tuple[ToolCallResult, dict[str, int]]:
        """tool-calling 1회 호출 — 반환: (ToolCallResult, usage)."""
        ...


class OpenAICompatAgentProvider:
    """OpenAI 호환 엔드포인트의 agent tool-calling provider.

    ModelConfig는 OpenAICompatProvider와 동일 규칙으로 Settings에서
    주입한다. client는 OpenAICompatClient(또는 complete_with_tools를
    구현한 duck type)를 주입할 수 있다."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: OpenAICompatClient | None = None,
        model: str | None = None,
    ) -> None:
        self._settings = settings
        self._client = client or OpenAICompatClient()
        self._model_override = model

    def _model_config(self, model: ModelConfig | None) -> ModelConfig:
        if model is not None:
            return model
        name = self._model_override or self._settings.llm_model
        if not name:
            raise ValueError("llm model is not configured (llm_model)")
        return ModelConfig(
            model=name,
            base_url=self._settings.llm_base_url or "https://api.openai.com/v1",
            api_key=self._settings.llm_api_key,
            timeout_seconds=float(getattr(self._settings, "llm_timeout_seconds", 60.0)),
        )

    def complete_with_tools(
        self,
        *,
        model: ModelConfig | None = None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
    ) -> tuple[ToolCallResult, dict[str, int]]:
        cfg = self._model_config(model)
        return self._client.complete_with_tools(
            model=cfg, messages=messages, tools=tools, tool_choice=tool_choice
        )


class FakeAgentProvider:
    """결정적 agent-runtime 테스트 provider — canned 응답을 순서대로 반환.

    responses 원소: ToolCallResult | dict | str.
    - dict: {"content": str|None, "tool_calls": [{"name","arguments",...}]} —
      ToolCallResult로 변환한다(id는 "call_N", raw_message={}).
    - str: content만 있는 ToolCallResult로 변환.
    소진 후에는 마지막 응답을 반복한다. calls에 {messages, tools}를
    기록해 호출 인자 검증에 쓴다."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def complete_with_tools(
        self,
        *,
        model: ModelConfig | None = None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
    ) -> tuple[ToolCallResult, dict[str, int]]:
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if self._responses:
            canned = (
                self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
            )
        else:
            canned = {"content": "ok", "tool_calls": []}
        return self._coerce(canned), {"tokens_in": 0, "tokens_out": 0}

    @staticmethod
    def _coerce(canned: Any) -> ToolCallResult:
        if isinstance(canned, ToolCallResult):
            return canned
        if isinstance(canned, str):
            return ToolCallResult(content=canned, tool_calls=[], raw_message={})
        if isinstance(canned, dict):
            tool_calls: list[ToolCall] = []
            for i, tc in enumerate(canned.get("tool_calls") or []):
                if isinstance(tc, ToolCall):
                    tool_calls.append(tc)
                elif isinstance(tc, dict):
                    tool_calls.append(
                        ToolCall(
                            id=str(tc.get("id") or f"call_{i + 1}"),
                            name=str(tc.get("name") or ""),
                            arguments=tc.get("arguments") or {},
                        )
                    )
            return ToolCallResult(
                content=canned.get("content"),
                tool_calls=tool_calls,
                raw_message={},
            )
        return ToolCallResult(content=str(canned), tool_calls=[], raw_message={})
