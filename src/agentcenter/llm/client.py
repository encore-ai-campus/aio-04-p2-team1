"""LLM 경계 — OpenAI 호환 chat/completions 최소 클라이언트.

jobMate llm/client.py에서 skillRadar 파이프라인이 실제로 쓰는 부분만
이식했다: ModelConfig, extract_json, OpenAICompatClient.complete.
function-calling(tools/tool_choice)·tracing/langsmith·FakeLLM는 포팅하지
않는다 — radar는 schema/JSON 추출 경로만 사용한다.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

logger = logging.getLogger("agentcenter.llm")

T = TypeVar("T", bound=BaseModel)


class ModelConfig(BaseModel):
    """호출 단위 모델 설정 — api_key는 코드에 두지 않고 settings/env에서 주입."""

    model: str
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    temperature: float = 0.2
    max_tokens: int = 4096
    timeout_seconds: float = 60.0


class LLMError(Exception):
    pass


class ToolCall(BaseModel):
    """모델이 요청한 도구 호출 1건 — arguments는 파싱된 JSON 객체."""

    id: str
    name: str
    arguments: dict[str, Any]


class ToolCallResult(BaseModel):
    """tool-calling 응답 — content·tool_calls·raw_message.

    raw_message는 응답 message dict 원문 — 다음 턴의 assistant 메시지로
    messages에 그대로 append해 대화 이력을 이어간다."""

    content: str | None
    tool_calls: list[ToolCall]
    raw_message: dict[str, Any]


# json_schema를 거부한 (base_url, model) — 매 호출마다 400을 먹고
# 폴백하는 것을 막기 위해 프로세스 내에서 기억한다. 제공자가 나중에
# 지원을 추가해도 프로세스 재시작 전까지는 json_object로 간다(기능
# 저하는 없고 스키마 강제만 약해진다 — model_validate가 최종 방어선).
_NO_STRICT_SCHEMA: set[tuple[str, str]] = set()
# `temperature`를 더는 받지 않는 모델(예: claude-haiku-5-5, 400 "temperature is deprecated")은
# 한 번 거절당하면 기억해 이후 호출부터 파라미터를 뺀다.
_NO_TEMPERATURE: set[tuple[str, str]] = set()
# `max_tokens`를 더는 받지 않는 모델(예: gpt-6-luna — max_completion_tokens 요구)은
# 한 번 거절당하면 기억해 이후 호출부터 올바른 키로 보낸다.
_NO_MAX_TOKENS: set[tuple[str, str]] = set()
# reasoning이 기본인 모델(gpt-6-luna)은 chat/completions에서 함수 도구와
# reasoning_effort를 함께 쓸 수 없다 — 거절당하면 reasoning_effort=none을
# 명시해 도구를 쓸 수 있게 한다. 이 캐시는 complete_with_tools만 읽는다 —
# tools=None으로 이 경로를 쓰는 호출에도 적용되지만 complete()는 무영향.
# reasoning 없음은 비용·지연에 유리하고 도구 호출에서는 선택지가 아니라 필수다.
_NO_REASONING_NONE: set[tuple[str, str]] = set()


def _temperature_rejected(status: int, body: str) -> bool:
    return status == 400 and "temperature" in body.lower()


def _max_tokens_rejected(status: int, body: str) -> bool:
    # 신형 OpenAI 모델의 거절 시그니처 — 원인 파라미터('max_tokens')와
    # 대체 키가 함께 명시될 때만. 무관한 400 본문이 대체 키를 언급해도
    # 캐시를 오염시키지 않도록 둘 다 요구한다.
    return status == 400 and "'max_tokens'" in body and "max_completion_tokens" in body


def _swap_max_tokens_key(payload: dict[str, Any]) -> None:
    if "max_tokens" in payload:
        payload["max_completion_tokens"] = payload.pop("max_tokens")


def _reasoning_tools_rejected(status: int, body: str) -> bool:
    # "Function tools with reasoning_effort are not supported …
    # set reasoning_effort to 'none'" — 원인(reasoning_effort)과 처방이
    # 함께 명시될 때만. 무관한 400이 우연히 한쪽만 언급해도 오염시키지 않는다.
    return (
        status == 400
        and "reasoning_effort" in body
        and "not supported" in body
        and "none" in body
    )


class LLMClient(Protocol):
    """LLM 호출 경계 — fake 구현이 동일 계약을 따른다.

    반환 계약: (파싱된 출력, usage{tokens_in,tokens_out}). schema가 주어지면
    검증된 모델/dict, 아니면 JSON 또는 원문 str."""

    def complete(
        self,
        *,
        model: ModelConfig,
        system: str,
        user: str,
        schema: type[T] | None = None,
    ) -> tuple[T | dict[str, Any] | str, dict[str, int]]:
        """반환: (파싱된 출력, usage{tokens_in,tokens_out})."""
        ...


def _strictify(node: Any) -> Any:
    """JSON Schema를 OpenAI strict 규격으로 변환한다.

    strict 모드는 모든 객체에 additionalProperties:false와 전 프로퍼티
    required를 요구한다 — pydantic model_json_schema()는 기본값 있는
    선택 필드를 required에서 빼므로 그대로 보내면 400이 된다. 재귀로
    $defs/중첩 객체까지 동일하게 맞춘다. 엄격 출력은 어차피
    model_validate로 재검증하므로 필드 누락 위험은 없다."""
    if isinstance(node, dict):
        out = {k: _strictify(v) for k, v in node.items()}
        props = out.get("properties")
        if isinstance(props, dict) and props:
            out["additionalProperties"] = False
            out["required"] = list(props.keys())
        return out
    if isinstance(node, list):
        return [_strictify(v) for v in node]
    return node


def usage_from_response(data: dict[str, Any]) -> dict[str, int]:
    """응답 `usage` → {tokens_in, tokens_out[, tokens_cached]} (1212-LG13).

    `tokens_cached`는 입력 중 공급자 캐시에서 읽은 토큰(OpenAI
    `prompt_tokens_details.cached_tokens`)이며 `tokens_in`의 일부다. 공급자가 값을
    주지 않으면 키를 넣지 않는다 — 미수집을 0(캐시 없음)으로 바꾸지 않는다."""
    raw = data.get("usage") or {}
    usage = {
        "tokens_in": int(raw.get("prompt_tokens") or 0),
        "tokens_out": int(raw.get("completion_tokens") or 0),
    }
    details = raw.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        usage["tokens_cached"] = int(details["cached_tokens"])
    return usage


def extract_json(text: str) -> Any:
    """모델 출력에서 JSON 객체/배열을 추출한다. 실패 시 ValueError."""
    # 코드펜스 우선
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
    candidates = [m.group(1)] if m else []
    # 첫 { 또는 [ ~ 마지막 } 또는 ]
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start >= 0:
        end_candidates = [i for i in (text.rfind("}"), text.rfind("]")) if i >= 0]
        end = max(end_candidates) if end_candidates else -1
        if end > start:
            candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            continue
    raise ValueError("no JSON found in model output")


class OpenAICompatClient:
    """OpenAI 호환 chat/completions 클라이언트. httpx + 재시도."""

    def __init__(self, max_retries: int = 2, backoff: float = 1.0) -> None:
        self._max_retries = max_retries
        self._backoff = backoff

    def complete(
        self,
        *,
        model: ModelConfig,
        system: str,
        user: str,
        schema: type[T] | None = None,
    ) -> tuple[Any, dict[str, int]]:
        headers = {"Content-Type": "application/json"}
        if model.api_key:
            headers["Authorization"] = f"Bearer {model.api_key}"
        payload: dict[str, Any] = {
            "model": model.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": model.temperature,
            "max_tokens": model.max_tokens,
        }
        if (model.base_url, model.model) in _NO_TEMPERATURE:
            payload.pop("temperature")
        if (model.base_url, model.model) in _NO_MAX_TOKENS:
            _swap_max_tokens_key(payload)
        # schema가 있으면 strict json_schema를 우선 시도한다 — 제공자가
        # 지원하지 않으면(400) json_object로 내려간다. 두 형식 모두
        # 최종 출력은 extract_json + schema.model_validate로 검증한다.
        used_strict_schema = False
        if schema is not None and (model.base_url, model.model) not in _NO_STRICT_SCHEMA:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "schema": _strictify(schema.model_json_schema()),
                    "strict": True,
                },
            }
            used_strict_schema = True
        elif schema is not None:
            payload["response_format"] = {"type": "json_object"}
        url = f"{model.base_url.rstrip('/')}/chat/completions"
        last_err: Exception | None = None
        # 파라미터 거절 폴백(temperature/max_tokens/json_schema)은 재시도 예산을
        # 소비하지 않는다 — 예산(transient)은 일시 오류(429/5xx/전송 실패)에만 쓴다.
        # 폴백은 적용 후 페이로드가 영구 수정돼 같은 호출에서 종류당 최대 1회라
        # while 루프는 fallback만으로는 무한 반복될 수 없다.
        transient = 0
        while True:
            try:
                with httpx.Client(timeout=model.timeout_seconds) as client:
                    resp = client.post(url, headers=headers, json=payload)
                if "temperature" in payload and _temperature_rejected(resp.status_code, resp.text):
                    logger.info("llm %s rejects temperature — retrying without it", model.model)
                    _NO_TEMPERATURE.add((model.base_url, model.model))
                    payload.pop("temperature")
                    continue
                if "max_tokens" in payload and _max_tokens_rejected(resp.status_code, resp.text):
                    logger.info(
                        "llm %s rejects max_tokens — switching to max_completion_tokens",
                        model.model,
                    )
                    _NO_MAX_TOKENS.add((model.base_url, model.model))
                    _swap_max_tokens_key(payload)
                    continue
                if resp.status_code in (400, 404, 422) and used_strict_schema:
                    # 구형/비OpenAI 호환 제공자는 json_schema 미지원 —
                    # 게이트웨이에 따라 400 외 404/422로도 거절하므로
                    # 셋 다 폴백한다. 거부를 기억해 다음 호출부터
                    # json_object로 바로 간다(폴백 재시도는 재시도 예산을
                    # 소비하지 않는다 — while 루프 주석 참조).
                    logger.info(
                        "llm %s rejected json_schema (http %s) — falling back to json_object",
                        model.model,
                        resp.status_code,
                    )
                    _NO_STRICT_SCHEMA.add((model.base_url, model.model))
                    payload["response_format"] = {"type": "json_object"}
                    used_strict_schema = False
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and transient < self._max_retries:
                    transient += 1
                    logger.warning(
                        "llm %s attempt %d/%d http %s — retrying",
                        model.model,
                        transient,
                        self._max_retries + 1,
                        resp.status_code,
                    )
                    time.sleep(self._backoff * (2 ** (transient - 1)))
                    continue
                if resp.status_code >= 400:
                    # 업스트림 에러 본문에 secret이 섞일 수 있으므로 길이만 남긴다
                    raise LLMError(f"llm http {resp.status_code}: {resp.text[:200]!r}")
                resp.raise_for_status()
                data = resp.json()
                message = data["choices"][0]["message"]
                text = message.get("content") or ""
                usage = usage_from_response(data)
                if schema is not None:
                    parsed = schema.model_validate(extract_json(text))
                    return parsed, usage
                try:
                    return extract_json(text), usage
                except ValueError:
                    return text, usage
            except (httpx.HTTPError, KeyError, IndexError, ValueError, ValidationError) as e:
                last_err = e
                if transient < self._max_retries:
                    transient += 1
                    logger.warning(
                        "llm %s attempt %d/%d failed: %s — retrying",
                        model.model,
                        transient,
                        self._max_retries + 1,
                        str(e)[:200],
                    )
                    time.sleep(self._backoff * (2 ** (transient - 1)))
                    continue
                logger.error(
                    "llm %s failed after %d attempts: %s",
                    model.model,
                    transient + 1,
                    str(e)[:200],
                )
                raise LLMError(f"llm call failed after {transient + 1} attempts: {e}") from e
        # 도달 불가 — while의 모든 경로는 return/raise/continue다.
        raise LLMError(f"llm call failed: {last_err}")

    def complete_with_tools(
        self,
        *,
        model: ModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
    ) -> tuple[ToolCallResult, dict[str, int]]:
        """OpenAI tool-calling chat/completions — messages는 system/user/
        assistant/tool role을 포함한 전체 배열. 재시도·usage 추출은
        complete()와 동일 규칙. tool_calls의 function.arguments는 JSON
        문자열로 오므로 파싱해 dict로 저장한다(파싱 실패 시 {})."""
        headers = {"Content-Type": "application/json"}
        if model.api_key:
            headers["Authorization"] = f"Bearer {model.api_key}"
        payload: dict[str, Any] = {
            "model": model.model,
            "messages": messages,
            "temperature": model.temperature,
            "max_tokens": model.max_tokens,
        }
        if (model.base_url, model.model) in _NO_TEMPERATURE:
            payload.pop("temperature")
        if (model.base_url, model.model) in _NO_MAX_TOKENS:
            _swap_max_tokens_key(payload)
        if (model.base_url, model.model) in _NO_REASONING_NONE:
            payload["reasoning_effort"] = "none"
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        url = f"{model.base_url.rstrip('/')}/chat/completions"
        last_err: Exception | None = None
        # 파라미터 거절 폴백(temperature/max_tokens/json_schema)은 재시도 예산을
        # 소비하지 않는다 — 예산(transient)은 일시 오류(429/5xx/전송 실패)에만 쓴다.
        # 폴백은 적용 후 페이로드가 영구 수정돼 같은 호출에서 종류당 최대 1회라
        # while 루프는 fallback만으로는 무한 반복될 수 없다.
        transient = 0
        while True:
            try:
                with httpx.Client(timeout=model.timeout_seconds) as client:
                    resp = client.post(url, headers=headers, json=payload)
                if "temperature" in payload and _temperature_rejected(resp.status_code, resp.text):
                    logger.info("llm %s rejects temperature — retrying without it", model.model)
                    _NO_TEMPERATURE.add((model.base_url, model.model))
                    payload.pop("temperature")
                    continue
                if "max_tokens" in payload and _max_tokens_rejected(resp.status_code, resp.text):
                    logger.info(
                        "llm %s rejects max_tokens — switching to max_completion_tokens",
                        model.model,
                    )
                    _NO_MAX_TOKENS.add((model.base_url, model.model))
                    _swap_max_tokens_key(payload)
                    continue
                if (
                    "tools" in payload
                    and "reasoning_effort" not in payload
                    and _reasoning_tools_rejected(resp.status_code, resp.text)
                ):
                    logger.info(
                        "llm %s rejects tools with reasoning — reasoning_effort=none 적용",
                        model.model,
                    )
                    _NO_REASONING_NONE.add((model.base_url, model.model))
                    payload["reasoning_effort"] = "none"
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and transient < self._max_retries:
                    transient += 1
                    logger.warning(
                        "llm %s attempt %d/%d http %s — retrying",
                        model.model,
                        transient,
                        self._max_retries + 1,
                        resp.status_code,
                    )
                    time.sleep(self._backoff * (2 ** (transient - 1)))
                    continue
                if resp.status_code >= 400:
                    raise LLMError(f"llm http {resp.status_code}: {resp.text[:200]!r}")
                resp.raise_for_status()
                data = resp.json()
                message = data["choices"][0]["message"]
                usage = usage_from_response(data)
                tool_calls: list[ToolCall] = []
                for tc in message.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    args_raw = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(args_raw)
                    except (TypeError, ValueError):
                        args = {}
                    if not isinstance(args, dict):
                        args = {}
                    tool_calls.append(
                        ToolCall(
                            id=str(tc.get("id") or ""),
                            name=str(fn.get("name") or ""),
                            arguments=args,
                        )
                    )
                return (
                    ToolCallResult(
                        content=message.get("content"),
                        tool_calls=tool_calls,
                        raw_message=message,
                    ),
                    usage,
                )
            except (httpx.HTTPError, KeyError, IndexError, ValueError, ValidationError) as e:
                last_err = e
                if transient < self._max_retries:
                    transient += 1
                    logger.warning(
                        "llm %s attempt %d/%d failed: %s — retrying",
                        model.model,
                        transient,
                        self._max_retries + 1,
                        str(e)[:200],
                    )
                    time.sleep(self._backoff * (2 ** (transient - 1)))
                    continue
                logger.error(
                    "llm %s failed after %d attempts: %s",
                    model.model,
                    transient + 1,
                    str(e)[:200],
                )
                raise LLMError(f"llm call failed after {transient + 1} attempts: {e}") from e
        # 도달 불가 — while의 모든 경로는 return/raise/continue다.
        raise LLMError(f"llm call failed: {last_err}")
