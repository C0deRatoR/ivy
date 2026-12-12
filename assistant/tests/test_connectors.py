import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp.types import CallToolResult, TextContent, Tool

from homebot.connectors import COMMITS, SERVICES, Connectors, _openai_tool, _text
from homebot.tools import ToolError

from .test_agent import _cfg, _reply, _tool_call, FakeLLM

import httpx

from homebot.agent import Agent
from homebot.store import Store
from homebot.tools import Toolbox


class FakeConnectors(Connectors):
    """A logged-in Swiggy Food with two tools; records calls instead of going to Swiggy."""

    def __init__(self) -> None:
        super().__init__(Path("/nonexistent"))
        self._services = {"swiggy_food": SERVICES["swiggy_food"]}
        self.tools = [
            _openai_tool("swiggy_food", Tool(name="get_food_cart", description="cart", input_schema={"type": "object"})),
            _openai_tool("swiggy_food", Tool(name="place_food_order", description="order", input_schema={"type": "object"})),
        ]
        self.needs_ok = frozenset({"swiggy_food__place_food_order"})
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call(self, name: str, args: dict[str, object]) -> str:
        self.calls.append((name, args))
        return "ok"


def _agent(replies: list[SimpleNamespace]) -> tuple[Agent, FakeLLM, FakeConnectors]:
    connectors = FakeConnectors()
    llm = FakeLLM(replies)  # type: ignore[arg-type]
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), Store(":memory:"), connectors)
    return Agent(llm, ("m",), toolbox, "UTC"), llm, connectors  # type: ignore[arg-type]


def test_connector_tools_are_offered_and_lookups_run_at_once() -> None:
    agent, llm, connectors = _agent([_reply(tool_calls=[_tool_call("swiggy_food__get_food_cart", {})]), _reply("2 items")])
    assert asyncio.run(agent.handle("telegram:1", "what's in my cart")) == "2 items"
    assert "swiggy_food__place_food_order" in llm.tools[0]
    assert connectors.calls == [("swiggy_food__get_food_cart", {})]


def test_placing_an_order_waits_for_yes() -> None:
    call = _tool_call("swiggy_food__place_food_order", {"payment_method": "COD"})
    agent, _, connectors = _agent([_reply(tool_calls=[call]), _reply("Ordered.")])

    async def chat() -> tuple[str, str]:
        return await agent.handle("telegram:1", "order it"), await agent.handle("telegram:1", "yes")

    ask, done = asyncio.run(chat())
    assert ask == "Should I do this?\n• Swiggy Food: place food order (payment_method=COD)\nReply yes to confirm."
    assert done == "Ordered."
    assert connectors.calls == [("swiggy_food__place_food_order", {"payment_method": "COD"})]


def test_declined_order_is_never_placed() -> None:
    call = _tool_call("swiggy_food__place_food_order", {})
    agent, _, connectors = _agent([_reply(tool_calls=[call]), _reply("Okay, cancelled.")])

    async def chat() -> None:
        await agent.handle("telegram:1", "order it")
        await agent.handle("telegram:1", "no")

    asyncio.run(chat())
    assert connectors.calls == []


@pytest.mark.parametrize(
    ("tool", "needs_ok"),
    [
        ("place_food_order", True),
        ("confirm_order", True),
        ("checkout", True),
        ("delete_address", True),
        ("get_payment_options", False),
        ("check_payment_status", False),
        ("search_restaurants", False),
        ("update_cart", False),
    ],
)
def test_commit_rule(tool: str, needs_ok: bool) -> None:
    assert bool(COMMITS.search(tool)) is needs_ok


def test_tool_conversion_and_errors() -> None:
    schema = {"$schema": "x", "type": "object", "properties": {"addressId": {"type": "string"}}, "required": ["addressId"],
              "anyOf": [{"required": ["addressId"]}]}  # Anthropic 400s on top-level anyOf
    tool = _openai_tool("zepto", Tool(name="search", description="d", input_schema=schema))
    assert tool["function"]["name"] == "zepto__search"
    # The model must see the tool's real arguments.
    assert tool["function"]["parameters"] == {  # type: ignore[index]
        "type": "object", "properties": {"addressId": {"type": "string"}}, "required": ["addressId"],
    }
    assert _text(CallToolResult(content=[TextContent(type="text", text="hi")], is_error=False)) == "hi"
    with pytest.raises(ToolError, match="sold out"):
        _text(CallToolResult(content=[TextContent(type="text", text="sold out")], is_error=True))


def test_broken_reports_failing_services_and_reloads_one_that_answers_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "swiggy_food.json").write_text("{}")
    (tmp_path / "swiggy_im.json").write_text("{}")
    connectors = Connectors(tmp_path)
    reloads: list[int] = []

    async def session(key: str, work: object) -> None:
        if key == "swiggy_food":
            raise RuntimeError("OAuth flow error")

    async def load() -> None:
        reloads.append(1)

    monkeypatch.setattr(connectors, "_session", session)
    monkeypatch.setattr(connectors, "load", load)
    failed = asyncio.run(connectors.broken())
    assert list(failed) == ["swiggy_food"] and "login swiggy_food" in failed["swiggy_food"]
    assert reloads == [1]  # Instamart answers but had no tools loaded: they come back
