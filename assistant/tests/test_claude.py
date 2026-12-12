import asyncio
import json
from typing import Any

from types import SimpleNamespace

import anthropic
import httpx
import openai
import pytest
from openai.types.chat import ChatCompletion

from homebot import config
from homebot.agent import Agent
from homebot.claude import ClaudeChat, Models, as_openai, client, to_anthropic, to_chat_completion
from homebot.evals import FakeToolbox
from tests.test_agent import _cfg


def _message(content: list[dict[str, Any]], stop_reason: str = "tool_use") -> anthropic.types.Message:
    return anthropic.types.Message.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 3000,
                  "cache_creation_input_tokens": 400},
    })


LIGHT_ON = {"type": "tool_use", "id": "toolu_1", "name": "ha_control",
            "input": {"entity_id": "light.room", "action": "turn_on"}}


def test_text_and_tool_calls_come_back_by_block_type_without_thinking():
    done = to_chat_completion(_message([
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": "On it."},
        LIGHT_ON,
    ]))
    message = done.choices[0].message
    assert message.content == "On it."
    assert message.tool_calls and json.loads(message.tool_calls[0].function.arguments) == LIGHT_ON["input"]
    assert done.choices[0].finish_reason == "tool_calls"
    assert done.usage and done.usage.prompt_tokens == 3500 and done.usage.completion_tokens == 20
    assert done.anthropic_usage["cache_creation_input_tokens"] == 400  # type: ignore[attr-defined]


def test_a_refusal_ends_like_a_content_filter_and_unknown_stops_raise():
    assert to_chat_completion(_message([], "refusal")).choices[0].finish_reason == "content_filter"
    with pytest.raises(ValueError):
        to_chat_completion(_message([{"type": "text", "text": "x"}], "pause_turn"))


def test_history_round_trips_through_ivy_s_own_format():
    """Agent stores the reply as message.model_dump(); the next step must turn it back into
    tool_use, with its result and the next user text in one user turn."""
    stored = to_chat_completion(_message([LIGHT_ON])).choices[0].message.model_dump(exclude_none=True)
    system, messages = to_anthropic([
        {"role": "system", "content": "You are Ivy."},
        {"role": "user", "content": "turn on the light"},
        stored,
        {"role": "tool", "tool_call_id": "toolu_1", "content": "Done: turn_on light.room"},
        {"role": "user", "content": "thanks"},
    ])
    assert system == "You are Ivy."
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == [LIGHT_ON]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Done: turn_on light.room"},
        {"type": "text", "text": "thanks"},
    ]


def test_a_photo_becomes_an_image_block():
    _, messages = to_anthropic([{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
    ]}])
    assert messages[0]["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}}


def test_the_request_carries_thinking_effort_and_tools_and_drops_openai_options():
    sent: dict[str, Any] = {}

    class Messages:
        async def create(self, **kwargs: Any) -> anthropic.types.Message:
            sent.update(kwargs)
            return _message([{"type": "text", "text": "Done."}], "end_turn")

    chat = ClaudeChat(anthropic.AsyncAnthropic(api_key="test"), "disabled", "low")
    chat.client = type("Client", (), {"messages": Messages()})()  # type: ignore[assignment]
    tool = {"type": "function", "function": {"name": "ha_control", "description": "Lights", "parameters": {"type": "object"}}}
    reply = asyncio.run(chat.chat.completions.create(
        model="claude-haiku-5-5", messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
        tools=[tool], reasoning_effort="none",
    ))
    assert reply.choices[0].message.content == "Done."
    assert sent["thinking"] == {"type": "disabled"} and sent["output_config"] == {"effort": "low"}
    assert sent["system"] == "S" and sent["tools"] == [{"name": "ha_control", "description": "Lights", "input_schema": {"type": "object"}}]
    assert "reasoning_effort" not in sent


def _status_error(kind: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return kind("overloaded", response=httpx.Response(status, request=request), body=None)


def test_anthropic_errors_become_the_openai_ones_ivy_falls_back_on():
    assert isinstance(as_openai(_status_error(anthropic.OverloadedError, 529)), openai.InternalServerError)
    assert isinstance(as_openai(_status_error(anthropic.RateLimitError, 429)), openai.RateLimitError)
    assert isinstance(as_openai(_status_error(anthropic.AuthenticationError, 401)), openai.AuthenticationError)
    timeout = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.anthropic.com"))
    assert isinstance(as_openai(timeout), openai.APITimeoutError)


def test_an_overloaded_claude_falls_back_to_the_next_model():
    """LLM_MODEL=claude-haiku-5-5,gpt-6-luna: when Claude is overloaded, Ivy still answers."""

    class Overloaded:
        async def create(self, **kwargs: Any) -> anthropic.types.Message:
            raise _status_error(anthropic.OverloadedError, 529)

    asked: list[str] = []

    async def other(**kwargs: Any) -> ChatCompletion:
        asked.append(kwargs["model"])
        return ChatCompletion.model_validate({
            "id": "c", "object": "chat.completion", "created": 0, "model": "gpt-6-luna",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hello."}}],
        })

    chat = ClaudeChat(anthropic.AsyncAnthropic(api_key="test"))
    chat.client = type("Client", (), {"messages": Overloaded()})()  # type: ignore[assignment]
    models = Models(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=other))), chat)  # type: ignore[arg-type]
    agent = Agent(models, ("claude-haiku-5-5", "gpt-6-luna"), FakeToolbox(_cfg()), "UTC")  # type: ignore[arg-type]
    assert asyncio.run(agent.handle("telegram:1", "hi")) == "Hello."
    assert asked == ["gpt-6-luna"]


def test_a_saved_call_with_broken_arguments_still_converts():
    _, messages = to_anthropic([{"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "ha_control", "arguments": "{oops"}}]}])
    assert messages[0]["content"][0]["input"] == {"unparsed_arguments": "{oops"}


def test_a_call_without_tools_sends_none():
    sent: dict[str, Any] = {}

    class Messages:
        async def create(self, **kwargs: Any) -> anthropic.types.Message:
            sent.update(kwargs)
            return _message([{"type": "text", "text": "{}"}], "end_turn")

    chat = ClaudeChat(anthropic.AsyncAnthropic(api_key="test"))
    chat.client = type("Client", (), {"messages": Messages()})()  # type: ignore[assignment]
    asyncio.run(chat.chat.completions.create(model="claude-haiku-5-5", messages=[{"role": "user", "content": "x"}],
                                             response_format={"type": "json_object"}))  # the trainer's call
    assert "tools" not in sent and "response_format" not in sent
    assert sent["thinking"] == {"type": "adaptive"} and sent["output_config"] == {"effort": "low"}


@pytest.mark.parametrize(
    ("models", "keys", "error"),
    [
        ("claude-haiku-5-5,gpt-6-luna", {"LLM_API_KEY": "k"}, "ANTHROPIC_API_KEY"),
        ("claude-haiku-5-5,gpt-6-luna", {"ANTHROPIC_API_KEY": "a"}, "LLM_API_KEY"),
        ("claude-haiku-5-5", {"ANTHROPIC_API_KEY": "a"}, None),  # Claude alone needs no OpenAI key
        ("gpt-6-luna", {"LLM_API_KEY": "k", "TRAINER_MODEL": "claude-sonnet-5-5"}, "ANTHROPIC_API_KEY"),  # the trainer's too
    ],
)
def test_every_listed_model_needs_its_key(monkeypatch: pytest.MonkeyPatch, models: str, keys: dict[str, str], error: str | None):
    for name in ("LLM_API_KEY", "ANTHROPIC_API_KEY", "IVY_SERVER_URL", "TRAINER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_MODEL", models)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")  # some channel must be on
    for name, value in keys.items():
        monkeypatch.setenv(name, value)
    if error:
        with pytest.raises(config.ConfigError, match=error):
            config.load()
    else:
        assert config.load().llm_models == ("claude-haiku-5-5",)


def test_a_claude_trainer_model_gets_a_claude_client_even_when_the_chat_is_on_openai():
    models = client(_cfg(trainer_models=("claude-sonnet-5-5", "gpt-6-luna")))  # _cfg: LLM_MODEL is ("m",)
    assert models.claude is not None and models.other is not None
    assert client(_cfg()).claude is None


def test_a_json_schema_reply_format_becomes_claude_structured_output():
    sent: dict[str, Any] = {}

    class Messages:
        async def create(self, **kwargs: Any) -> anthropic.types.Message:
            sent.update(kwargs)
            return _message([{"type": "text", "text": '{"answer": "Eat."}'}], "end_turn")

    chat = ClaudeChat(anthropic.AsyncAnthropic(api_key="test"))
    chat.client = type("Client", (), {"messages": Messages()})()  # type: ignore[assignment]
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    asyncio.run(chat.chat.completions.create(
        model="claude-sonnet-5-5", messages=[{"role": "user", "content": "x"}],
        response_format={"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": schema}}))
    assert sent["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": schema}}
