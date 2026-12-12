"""The eval runner on a fake Claude: what passes is graded, and what isn't an answer stays out."""

import asyncio
from typing import Any

import anthropic
import pytest

from homebot.claude import ClaudeChat
from homebot.evals import LIGHT, CaseError, cases, result_row, run_case, transcript
from tests.test_agent import _cfg

LIGHT_ON = next(c for c in cases("UTC") if c.name == "light on, laptop")


def _claude(served: str = "claude-haiku-5-5", fail: Exception | None = None) -> ClaudeChat:
    class Messages:
        async def create(self, **kwargs: Any) -> anthropic.types.Message:
            if fail:
                raise fail
            answered = kwargs["messages"][-1]["content"][0]["type"] == "tool_result"
            return anthropic.types.Message.model_validate({
                "id": "msg_1", "type": "message", "role": "assistant", "model": served,
                "stop_reason": "end_turn" if answered else "tool_use", "stop_sequence": None,
                "usage": {"input_tokens": 50, "output_tokens": 12, "cache_read_input_tokens": 4000},
                "content": [{"type": "text", "text": "Done."}] if answered else [
                    {"type": "tool_use", "id": "toolu_1", "name": "ha_control",
                     "input": {"entity_id": LIGHT, "action": "turn_on"}}],
            })

    chat = ClaudeChat(anthropic.AsyncAnthropic(api_key="test"), "disabled", "low")
    chat.client = type("Client", (), {"messages": Messages()})()  # type: ignore[assignment]
    return chat


def test_a_good_answer_is_graded_with_its_usage_and_transcript():
    trace = asyncio.run(run_case(_cfg(), _claude(), ("claude-haiku-5-5",), "", LIGHT_ON))
    row = result_row(LIGHT_ON, 0, trace)
    assert row["grade"] == {"pass": True} and row["model"] == "claude-haiku-5-5" and row["status"] == "ok"
    assert row["meta"]["model_calls"] == 2 and row["meta"]["reply"] == "Done."
    assert row["usage"] == {"input_tokens": 100, "output_tokens": 24, "cache_read_input_tokens": 8000,
                            "cache_creation_input_tokens": 0}
    turns = transcript(trace.usage, trace.reply)
    assert [t["role"] for t in turns] == ["system", "user", "tool_call", "tool_result", "assistant"]


@pytest.mark.parametrize(
    ("client", "kind"),
    [
        (_claude(served="claude-sonnet-5-5"), "served_model_mismatch"),
        (_claude(fail=anthropic.APIConnectionError(request=None)), "api_error"),  # type: ignore[arg-type]
    ],
)
def test_no_answer_is_an_error_not_a_failed_case(client: ClaudeChat, kind: str):
    with pytest.raises(CaseError) as raised:
        asyncio.run(run_case(_cfg(), client, ("claude-haiku-5-5",), "", LIGHT_ON))
    assert raised.value.kind == kind
