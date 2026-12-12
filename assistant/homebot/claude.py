"""Claude behind the one call Ivy makes (client.chat.completions.create), through the Anthropic
SDK, so the agent loop and the trainer run on Claude unchanged. Anthropic errors are raised as
the matching openai ones, which is what those callers fall back on and explain to the user.

Thinking blocks are never sent back. Ivy's history isn't append-only (old tool results are trimmed
and the device list in the system prompt changes every message), and the API rejects a replayed
thinking block after such an edit; dropping them is allowed.
"""

import json
import time
from types import SimpleNamespace
from typing import Any

import anthropic
import openai
from openai.types.chat import ChatCompletion

from .config import Config

# Light thinking: in the evals (2026-11-29) Haiku 5.5 this way matched gpt-6-luna and answered
# sooner; with thinking off it read its reasoning aloud more often and misread requests.
THINKING, EFFORT = "adaptive", "low"
MAX_TOKENS = 8192  # replies are short, but thinking counts toward this and the trainer's JSON is longer
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length",
          "refusal": "content_filter"}
# Most specific first: OverloadedError is an InternalServerError, so 529s fall back like 500s.
ERRORS: list[tuple[type[anthropic.APIStatusError], type[openai.APIStatusError]]] = [
    (anthropic.AuthenticationError, openai.AuthenticationError),
    (anthropic.PermissionDeniedError, openai.PermissionDeniedError),
    (anthropic.RateLimitError, openai.RateLimitError),
    (anthropic.InternalServerError, openai.InternalServerError),
    (anthropic.BadRequestError, openai.BadRequestError),
]


class ClaudeChat:
    """Looks like openai.AsyncOpenAI to its callers: .chat.completions.create(model, messages, tools)."""

    def __init__(self, client: anthropic.AsyncAnthropic, thinking: str = THINKING, effort: str = EFFORT) -> None:
        self.client = client
        self.thinking = {"type": thinking}  # "disabled" (Haiku), "between_tools" (Sonnet 5.5) or "adaptive"
        self.effort = effort
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, *, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                     response_format: dict[str, Any] | None = None, **_openai_only: object) -> ChatCompletion:
        # _openai_only: reasoning_effort. response_format: a json_schema one becomes Claude's
        # structured output, so the reply is guaranteed to match; Claude has no plain json_object
        # mode, and without a schema it sometimes drops the opening '{"answer": "'.
        system, converted = to_anthropic(messages)
        output_config: dict[str, Any] = {"effort": self.effort}
        if response_format and response_format.get("type") == "json_schema":
            output_config["format"] = {"type": "json_schema", "schema": response_format["json_schema"]["schema"]}
        try:
            response = await self.client.messages.create(
                model=model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=converted,  # type: ignore[arg-type]
                thinking=self.thinking,  # type: ignore[arg-type]
                output_config=output_config,  # type: ignore[arg-type]
                cache_control={"type": "ephemeral"},  # the prompt and tools repeat on every step
                **({"tools": [_tool(t) for t in tools]} if tools else {}),  # type: ignore[arg-type]
            )
        except anthropic.APIError as e:
            raise as_openai(e) from e
        return to_chat_completion(response)


class Models:
    """The one client Ivy's agent and trainer use: claude-* models go to Claude, the rest to the
    OpenAI-compatible API, so LLM_MODEL can list one as the other's fallback."""

    def __init__(self, other: openai.AsyncOpenAI | None, claude: ClaudeChat | None) -> None:
        self.other = other
        self.claude = claude
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, *, model: str, **kwargs: Any) -> ChatCompletion:
        client = self.claude if model.startswith("claude-") else self.other
        if client is None:  # config.load() requires the key for every model listed
            raise ValueError(f"no API key for {model}")
        return await client.chat.completions.create(model=model, **kwargs)


def client(cfg: Config, thinking: str = THINKING, effort: str = EFFORT) -> Models:
    claude = any(m.startswith("claude-") for m in cfg.all_models)
    other = any(not m.startswith("claude-") for m in cfg.all_models)
    return Models(
        openai.AsyncOpenAI(api_key=cfg.llm_api_key, base_url=cfg.llm_base_url, timeout=30, max_retries=1) if other else None,
        ClaudeChat(anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key, timeout=30, max_retries=1), thinking, effort)
        if claude else None,
    )


def as_openai(e: anthropic.APIError) -> openai.APIError:
    if isinstance(e, anthropic.APITimeoutError):
        return openai.APITimeoutError(request=e.request)  # type: ignore[arg-type]
    if isinstance(e, anthropic.APIConnectionError):
        return openai.APIConnectionError(message=e.message, request=e.request)  # type: ignore[arg-type]
    if isinstance(e, anthropic.APIStatusError):
        kind = next((o for a, o in ERRORS if isinstance(e, a)), openai.APIStatusError)
        return kind(e.message, response=e.response, body=e.body)  # type: ignore[arg-type]
    return openai.APIError(e.message, request=e.request, body=e.body)  # type: ignore[arg-type]


def to_anthropic(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI chat messages -> (system, Anthropic messages). Tool results become tool_result blocks
    in a user turn, merged with the user text that follows so the roles alternate."""
    system: list[str] = []
    out: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        match m["role"]:
            case "system":
                system.append(m["content"])
            case "user":
                add("user", _user_blocks(m["content"]))
            case "tool":
                content = m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                add("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": content}])
            case "assistant":
                blocks: list[dict[str, Any]] = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                blocks += [
                    {"type": "tool_use", "id": c["id"], "name": c["function"]["name"], "input": _input(c["function"]["arguments"])}
                    for c in m.get("tool_calls") or []
                ]
                add("assistant", blocks or [{"type": "text", "text": "(no reply)"}])  # empty text is rejected
            case role:
                raise ValueError(f"unexpected message role {role!r}")
    return "\n\n".join(system), out


def _input(arguments: str | None) -> dict[str, Any]:
    """A saved call's arguments as an object. Another model's history can hold arguments that
    weren't valid JSON (Agent answered those with an error); Claude needs an object anyway."""
    try:
        value = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"unparsed_arguments": arguments}
    return value if isinstance(value, dict) else {"value": value}


def _user_blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    blocks = []
    for part in content:
        if part["type"] == "text":
            blocks.append({"type": "text", "text": part["text"]})
        elif part["type"] == "image_url" and part["image_url"]["url"].startswith("data:"):
            header, data = part["image_url"]["url"].split(",", 1)  # data:image/jpeg;base64,...
            media_type = header.removeprefix("data:").removesuffix(";base64")
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
        else:
            raise ValueError(f"unsupported message part {part['type']!r}")
    return blocks


def _tool(tool: dict[str, Any]) -> dict[str, Any]:
    f = tool["function"]
    return {"name": f["name"], "description": f.get("description", ""),
            "input_schema": f.get("parameters") or {"type": "object", "properties": {}}}


def to_chat_completion(response: anthropic.types.Message) -> ChatCompletion:
    """Text and tool calls by block type (thinking blocks are dropped), usage with cache reads
    counted in prompt_tokens as OpenAI counts them. The raw usage rides along for cost."""
    if response.stop_reason not in FINISH:
        raise ValueError(f"unexpected stop_reason {response.stop_reason!r}")
    text = "".join(b.text for b in response.content if b.type == "text")
    calls = [
        {"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}}
        for b in response.content
        if b.type == "tool_use"
    ]
    u = response.usage
    cached = u.cache_read_input_tokens or 0
    prompt = u.input_tokens + cached + (u.cache_creation_input_tokens or 0)
    completion = ChatCompletion.model_validate({
        "id": response.id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": response.model,
        "choices": [{
            "index": 0,
            "finish_reason": FINISH[response.stop_reason],
            "message": {"role": "assistant", "content": text or None, "tool_calls": calls or None},
        }],
        "usage": {"prompt_tokens": prompt, "completion_tokens": u.output_tokens,
                  "total_tokens": prompt + u.output_tokens, "prompt_tokens_details": {"cached_tokens": cached}},
    })
    completion.anthropic_usage = u.model_dump()  # type: ignore[attr-defined]
    return completion
