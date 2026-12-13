"""tool-calling 클라이언트·agent provider 단위 테스트 (spec 012).

HTTP는 tests/unit/test_llm_infra.py와 같은 패턴으로 httpx.Client를
monkeypatch해 가짜 응답을 주입한다."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agentcenter.llm.client import (
    LLMError,
    ModelConfig,
    OpenAICompatClient,
    ToolCallResult,
)
from agentcenter.llm.provider import FakeAgentProvider, OpenAICompatAgentProvider

MODEL = ModelConfig(model="m-test", base_url="https://llm.test/v1", api_key="k")
MESSAGES = [{"role": "user", "content": "hi"}]
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "search things",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


def _chat_response(message: dict, *, status_code: int = 200, usage=None) -> object:
    class _Resp:
        def __init__(self) -> None:
            self.status_code = status_code
            self.text = json.dumps({"error": "boom"})

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {
                "choices": [{"message": message}],
                "usage": usage or {"prompt_tokens": 3, "completion_tokens": 5},
            }

    return _Resp()


def _fake_httpx(monkeypatch, responses: list):
    """httpx.Client.post를 가로채 responses를 순서대로 반환한다.
    마지막 응답은 반복된다."""
    calls: list[dict] = []

    class _Client:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": headers, "json": dict(json)})
            item = responses.pop(0) if len(responses) > 1 else responses[0]
            return item

    monkeypatch.setattr("agentcenter.llm.client.httpx.Client", _Client)
    return calls


def test_complete_with_tools_parses_tool_calls(monkeypatch):
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "search",
                    "arguments": '{"q": "agent", "limit": 3}',
                },
            }
        ],
    }
    calls = _fake_httpx(monkeypatch, [_chat_response(message)])
    client = OpenAICompatClient()

    result, usage = client.complete_with_tools(
        model=MODEL, messages=MESSAGES, tools=TOOLS, tool_choice="auto"
    )

    assert isinstance(result, ToolCallResult)
    assert result.content is None
    assert len(result.tool_calls) == 1
    tc = result.tool_calls[0]
    assert tc.id == "call_1"
    assert tc.name == "search"
    assert tc.arguments == {"q": "agent", "limit": 3}
    assert result.raw_message is message or result.raw_message == message
    assert usage == {"tokens_in": 3, "tokens_out": 5}

    # payload 계약 — tools/tool_choice/messages가 그대로 전달된다
    sent = calls[0]["json"]
    assert sent["messages"] == MESSAGES
    assert sent["tools"] == TOOLS
    assert sent["tool_choice"] == "auto"
    assert calls[0]["url"] == "https://llm.test/v1/chat/completions"
    assert calls[0]["headers"]["Authorization"] == "Bearer k"


def test_complete_with_tools_bad_arguments_json_keeps_empty_dict(monkeypatch):
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_x",
                "function": {"name": "search", "arguments": "{not json"},
            }
        ],
    }
    _fake_httpx(monkeypatch, [_chat_response(message)])
    result, _ = OpenAICompatClient().complete_with_tools(
        model=MODEL, messages=MESSAGES, tools=TOOLS
    )
    assert result.tool_calls[0].arguments == {}
    # 원문은 raw_message에 보존된다
    assert result.raw_message["tool_calls"][0]["function"]["arguments"] == "{not json"


def test_complete_with_tools_no_tool_calls(monkeypatch):
    message = {"role": "assistant", "content": "done"}
    calls = _fake_httpx(monkeypatch, [_chat_response(message)])
    result, usage = OpenAICompatClient().complete_with_tools(model=MODEL, messages=MESSAGES)
    assert result.content == "done"
    assert result.tool_calls == []
    assert result.raw_message == message
    assert usage == {"tokens_in": 3, "tokens_out": 5}
    # tools 미전달 시 payload에 tools/tool_choice 키가 없다
    assert "tools" not in calls[0]["json"]
    assert "tool_choice" not in calls[0]["json"]


def test_complete_with_tools_retries_on_500(monkeypatch):
    ok = _chat_response({"role": "assistant", "content": "ok"})
    calls = _fake_httpx(monkeypatch, [_chat_response({}, status_code=500), ok])
    client = OpenAICompatClient(max_retries=2, backoff=0)
    result, _ = client.complete_with_tools(model=MODEL, messages=MESSAGES)
    assert result.content == "ok"
    assert len(calls) == 2  # 500 1회 후 재시도 성공


def test_complete_with_tools_http_error_raises(monkeypatch):
    _fake_httpx(monkeypatch, [_chat_response({}, status_code=400)])
    client = OpenAICompatClient(max_retries=0)
    with pytest.raises(LLMError):
        client.complete_with_tools(model=MODEL, messages=MESSAGES)


def test_fake_agent_provider_ordering_coercion_and_repeat():
    provider = FakeAgentProvider(
        [
            {
                "content": None,
                "tool_calls": [{"name": "search", "arguments": {"q": "x"}}],
            },
            "final answer",
        ]
    )
    tools = TOOLS

    r1, u1 = provider.complete_with_tools(messages=MESSAGES, tools=tools)
    assert r1.content is None
    assert r1.tool_calls[0].id == "call_1"
    assert r1.tool_calls[0].name == "search"
    assert r1.tool_calls[0].arguments == {"q": "x"}
    assert r1.raw_message == {}
    assert u1 == {"tokens_in": 0, "tokens_out": 0}

    r2, _ = provider.complete_with_tools(messages=MESSAGES + [r1.raw_message], tools=tools)
    assert r2.content == "final answer"
    assert r2.tool_calls == []

    # 소진 후 마지막 응답 반복
    r3, _ = provider.complete_with_tools(messages=MESSAGES)
    assert r3.content == "final answer"

    # calls에 messages/tools가 기록된다
    assert len(provider.calls) == 3
    assert provider.calls[0]["tools"] is tools
    assert provider.calls[0]["messages"] == MESSAGES


def test_fake_agent_provider_tool_call_result_passthrough():
    canned = ToolCallResult(
        content=None,
        tool_calls=[],
        raw_message={"role": "assistant", "tool_calls": []},
    )
    provider = FakeAgentProvider([canned])
    result, _ = provider.complete_with_tools(messages=MESSAGES)
    assert result is canned


def test_openai_compat_agent_provider_delegates(monkeypatch):
    seen = {}

    class _Client:
        def complete_with_tools(self, *, model, messages, tools=None, tool_choice="auto"):
            seen["model"] = model
            seen["messages"] = messages
            seen["tools"] = tools
            return ToolCallResult(content="hi", tool_calls=[], raw_message={}), {
                "tokens_in": 1,
                "tokens_out": 2,
            }

    settings = SimpleNamespace(
        llm_model="gpt-x",
        llm_base_url="https://llm.test/v1",
        llm_api_key="secret",
        llm_timeout_seconds=12.0,
    )
    provider = OpenAICompatAgentProvider(settings, client=_Client())
    result, usage = provider.complete_with_tools(
        messages=MESSAGES, tools=TOOLS, tool_choice="required"
    )

    assert result.content == "hi"
    assert usage == {"tokens_in": 1, "tokens_out": 2}
    cfg = seen["model"]
    assert cfg.model == "gpt-x"
    assert cfg.base_url == "https://llm.test/v1"
    assert cfg.api_key == "secret"
    assert cfg.timeout_seconds == 12.0
    assert seen["tools"] is TOOLS

    # 명시 ModelConfig가 settings보다 우선한다
    explicit = ModelConfig(model="other", base_url="https://o.test")
    provider.complete_with_tools(model=explicit, messages=MESSAGES)
    assert seen["model"] is explicit

    # model 미설정 + override 없음 → ValueError
    empty = SimpleNamespace(llm_model="", llm_base_url="", llm_api_key="", llm_timeout_seconds=60.0)
    with pytest.raises(ValueError):
        OpenAICompatAgentProvider(empty, client=_Client()).complete_with_tools(messages=MESSAGES)


def test_temperature_rejected_is_dropped_and_remembered(monkeypatch):
    """claude-haiku-5-5처럼 temperature를 더는 받지 않는 모델 — 400이면 빼고 재시도한다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="m-notemp", base_url="https://llm.notemp/v1", api_key="k")
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))
    rejected = _chat_response({}, status_code=400)
    rejected.text = '{"error":{"message":"`temperature` is deprecated for this model."}}'
    ok = _chat_response({"content": "안녕", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [rejected, ok])
    result, _ = OpenAICompatClient(max_retries=2, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert result.content == "안녕"
    assert "temperature" in calls[0]["json"] and "temperature" not in calls[1]["json"]
    # 기억했으므로 다음 호출은 처음부터 빼고 보낸다
    calls2 = _fake_httpx(monkeypatch, [ok])
    OpenAICompatClient(max_retries=2, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert "temperature" not in calls2[0]["json"]
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))


def test_max_tokens_rejected_is_swapped_and_remembered(monkeypatch):
    """gpt-6-luna 등 신형 모델은 max_tokens를 거부 — max_completion_tokens로 바꿔 재시도한다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="gpt-6-luna", base_url="https://api.openai.com/v1", api_key="k")
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))
    rejected = _chat_response({}, status_code=400)
    rejected.text = (
        '{"error":{"message":"Unsupported parameter: \'max_tokens\' is not supported '
        'with this model. Use \'max_completion_tokens\' instead."}}'
    )
    ok = _chat_response({"content": "안녕", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [rejected, ok])
    result, _ = OpenAICompatClient(max_retries=2, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert result.content == "안녕"
    assert "max_tokens" in calls[0]["json"]
    assert "max_tokens" not in calls[1]["json"]
    assert calls[1]["json"]["max_completion_tokens"] == model.max_tokens
    # 기억했으므로 다음 호출은 처음부터 max_completion_tokens로 보낸다
    calls2 = _fake_httpx(monkeypatch, [ok])
    OpenAICompatClient(max_retries=2, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert "max_tokens" not in calls2[0]["json"]
    assert "max_completion_tokens" in calls2[0]["json"]
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))


def test_sequential_param_rejections_do_not_consume_retry_budget(monkeypatch):
    """gpt-6-luna 회귀 — max_tokens 거절 뒤 temperature 거절이 연속으로 와도
    파라미터 폴백은 재시도 예산을 소비하지 않아 max_retries=1로 성공해야 한다.

    수정 전: 폴백 continue가 attempt를 소비해 2회 연속 거절 시 루프가 고갈되고
    last_err=None인 채 'llm call failed: None'으로 실패했다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="m-seq", base_url="https://llm.seq/v1", api_key="k")
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))
    reject_tokens = _chat_response({}, status_code=400)
    reject_tokens.text = (
        '{"error":{"message":"Unsupported parameter: \'max_tokens\' is not supported '
        'with this model. Use \'max_completion_tokens\' instead."}}'
    )
    reject_temp = _chat_response({}, status_code=400)
    reject_temp.text = '{"error":{"message":"`temperature` is deprecated for this model."}}'
    ok = _chat_response({"content": "성공", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [reject_tokens, reject_temp, ok])
    result, _ = OpenAICompatClient(max_retries=1, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert result.content == "성공"
    assert len(calls) == 3
    # 최종 요청은 두 파라미터가 모두 교정돼 있다
    final = calls[2]["json"]
    assert "max_tokens" not in final and "max_completion_tokens" in final
    assert "temperature" not in final
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))


def test_complete_sequential_param_rejections_succeed_with_budget_intact(monkeypatch):
    """complete() 경로도 동일 — assistant_graph가 max_retries=1로 이 경로를 쓴다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="m-seq-plain", base_url="https://llm.seqp/v1", api_key="k")
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))
    reject_tokens = _chat_response({}, status_code=400)
    reject_tokens.text = (
        '{"error":{"message":"Unsupported parameter: \'max_tokens\' is not supported '
        'with this model. Use \'max_completion_tokens\' instead."}}'
    )
    reject_temp = _chat_response({}, status_code=400)
    reject_temp.text = '{"error":{"message":"`temperature` is deprecated for this model."}}'
    ok = _chat_response({"content": "plain ok", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [reject_tokens, reject_temp, ok])
    out, _usage = OpenAICompatClient(max_retries=1, backoff=0).complete(
        model=model, system="sys", user="hi"
    )
    assert len(calls) == 3
    final = calls[2]["json"]
    assert "max_tokens" not in final and "max_completion_tokens" in final
    assert "temperature" not in final
    client_mod._NO_MAX_TOKENS.discard((model.base_url, model.model))
    client_mod._NO_TEMPERATURE.discard((model.base_url, model.model))


def test_transient_budget_still_bounded(monkeypatch):
    """일시 오류(5xx) 재시도는 폴백과 무관하게 max_retries에 그대로 제한된다."""
    model = ModelConfig(model="m-5xx", base_url="https://llm.5xx/v1", api_key="k")
    err = _chat_response({}, status_code=500)
    err.text = "server error"
    calls = _fake_httpx(monkeypatch, [err, err, err])
    with pytest.raises(LLMError):
        OpenAICompatClient(max_retries=1, backoff=0).complete_with_tools(
            model=model, messages=MESSAGES, tools=TOOLS
        )
    # max_retries=1 → 최대 2회 전송
    assert len(calls) == 2


def test_reasoning_tools_rejected_adds_reasoning_effort_none(monkeypatch):
    """gpt-6-luna — reasoning 기본 모델은 chat/completions에서 함수 도구 거절.
    reasoning_effort=none을 명시해 재시도하고 기억한다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="m-reason", base_url="https://llm.reason/v1", api_key="k")
    client_mod._NO_REASONING_NONE.discard((model.base_url, model.model))
    rejected = _chat_response({}, status_code=400)
    rejected.text = (
        '{"error":{"message":"Function tools with reasoning_effort are not supported '
        'for this model in /v1/chat/completions. To use function tools, use '
        '/v1/responses or set reasoning_effort to \'none\'"}}'
    )
    ok = _chat_response({"content": "도구 응답", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [rejected, ok])
    result, _ = OpenAICompatClient(max_retries=1, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert result.content == "도구 응답"
    assert "reasoning_effort" not in calls[0]["json"]
    assert calls[1]["json"]["reasoning_effort"] == "none"
    # 기억했으므로 다음 호출은 처음부터 명시한다
    calls2 = _fake_httpx(monkeypatch, [ok])
    OpenAICompatClient(max_retries=1, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert calls2[0]["json"]["reasoning_effort"] == "none"
    client_mod._NO_REASONING_NONE.discard((model.base_url, model.model))


def test_triple_rejection_sequence_still_succeeds(monkeypatch):
    """gpt-6-luna 실제 시나리오 — max_tokens→temperature→reasoning 3연속 거절 후 성공.
    max_retries=1이어도 폴백은 예산을 소비하지 않아야 한다."""
    from agentcenter.llm import client as client_mod

    model = ModelConfig(model="m-triple", base_url="https://llm.triple/v1", api_key="k")
    caches = (client_mod._NO_MAX_TOKENS, client_mod._NO_TEMPERATURE, client_mod._NO_REASONING_NONE)
    for cache in caches:
        cache.discard((model.base_url, model.model))
    r1 = _chat_response({}, status_code=400)
    r1.text = (
        '{"error":{"message":"Unsupported parameter: \'max_tokens\' is not supported '
        'with this model. Use \'max_completion_tokens\' instead."}}'
    )
    r2 = _chat_response({}, status_code=400)
    r2.text = '{"error":{"message":"`temperature` is deprecated for this model."}}'
    r3 = _chat_response({}, status_code=400)
    r3.text = (
        '{"error":{"message":"Function tools with reasoning_effort are not supported '
        'for this model. set reasoning_effort to \'none\'"}}'
    )
    ok = _chat_response({"content": "최종 성공", "tool_calls": []})
    calls = _fake_httpx(monkeypatch, [r1, r2, r3, ok])
    result, _ = OpenAICompatClient(max_retries=1, backoff=0).complete_with_tools(
        model=model, messages=MESSAGES, tools=TOOLS
    )
    assert result.content == "최종 성공"
    assert len(calls) == 4
    final = calls[3]["json"]
    assert "max_tokens" not in final and "max_completion_tokens" in final
    assert "temperature" not in final
    assert final["reasoning_effort"] == "none"
    caches = (client_mod._NO_MAX_TOKENS, client_mod._NO_TEMPERATURE, client_mod._NO_REASONING_NONE)
    for cache in caches:
        cache.discard((model.base_url, model.model))


def test_other_400_is_still_an_error(monkeypatch):
    bad = _chat_response({}, status_code=400)
    bad.text = '{"error":{"message":"invalid model"}}'
    _fake_httpx(monkeypatch, [bad])
    with pytest.raises(LLMError):
        OpenAICompatClient(max_retries=0, backoff=0).complete_with_tools(
            model=MODEL, messages=MESSAGES, tools=TOOLS
        )


# ---- 1212-LG13 캐시된 입력 토큰 ----


def test_usage_includes_cached_tokens_only_when_reported(monkeypatch):
    from agentcenter.llm.client import usage_from_response

    assert usage_from_response({"usage": {"prompt_tokens": 9, "completion_tokens": 2}}) == {
        "tokens_in": 9,
        "tokens_out": 2,
    }
    cached = {
        "prompt_tokens": 8395,
        "completion_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 8320},
    }
    assert usage_from_response({"usage": cached})["tokens_cached"] == 8320
    zero = {**cached, "prompt_tokens_details": {"cached_tokens": 0}}
    assert usage_from_response({"usage": zero})["tokens_cached"] == 0
    assert usage_from_response({}) == {"tokens_in": 0, "tokens_out": 0}

    _fake_httpx(monkeypatch, [_chat_response({"role": "assistant", "content": "hi"}, usage=cached)])
    _, usage = OpenAICompatClient().complete_with_tools(
        model=MODEL, messages=MESSAGES, tools=TOOLS, tool_choice="auto"
    )
    assert usage == {"tokens_in": 8395, "tokens_out": 7, "tokens_cached": 8320}
