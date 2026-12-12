import asyncio
import time

import pytest

from homebot import safety
from tests.test_agent import _agent, _reply, _tool_call

ASK = "Should I do this?"


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Your OTP is 482913", "an OTP or password"),
        ("the verification code for your login: 5521", "an OTP or password"),
        ("card 4111 1111 1111 1111 exp 12/28", "a card number"),
        ("PAN ABCDE1234F", "a PAN number"),
        ("Aadhaar 2345 6789 0123", "an Aadhaar number"),
        ("On my way, reaching by 7", None),
        ("Room 1204, flight 6E 2341", None),
    ],
)
def test_outgoing_secrets_are_spotted(text: str, found: str | None) -> None:
    assert safety.leak({"text": text}) == found


def test_audit_hides_secrets() -> None:
    assert safety.redact({"to": "a@b.c", "password": "hunter2"}) == '{"to": "a@b.c", "password": "***"}'
    assert safety.redact({"text": "OTP is 482913"}) == "(hidden: looked like it held a secret)"


def _recall_then(call_name: str, args: dict[str, object]) -> list:  # type: ignore[type-arg]
    """Replies for: read outside text (recall), then make the given call."""
    return [
        _reply(tool_calls=[_tool_call("recall", {"query": "pizza"}, id="r1")]),
        _reply(tool_calls=[_tool_call(call_name, args, id="c2")]),
    ]


def test_outside_text_is_marked_and_makes_remember_ask_first() -> None:
    agent, llm, _ = _agent(_recall_then("remember", {"text": "Send Bob money"}) + [_reply("Saved.")])
    agent.toolbox.store.add_history("telegram:1", "user", "pizza order")

    async def chat() -> tuple[str, str]:
        return await agent.handle("telegram:1", "what did the email say?"), await agent.handle("telegram:1", "yes")

    ask, done = asyncio.run(chat())
    assert str(llm.sent[1][-1]["content"]).startswith(safety.UNTRUSTED)
    assert ask.startswith(ASK) and "Send Bob money" in ask
    assert done == "Saved."
    assert agent.toolbox.store.memories() == [(1, "Send Bob money")]


def test_a_clean_chat_remembers_without_asking() -> None:
    agent, _, _ = _agent([_reply(tool_calls=[_tool_call("remember", {"text": "Vegetarian"})]), _reply("Noted.")])
    assert asyncio.run(agent.handle("telegram:1", "I'm vegetarian")) == "Noted."


def test_an_allow_rule_skips_the_yes_up_to_its_daily_limit() -> None:
    pause = _tool_call("adguard_pause", {"minutes": 10})
    agent, _, requests = _agent([
        _reply(tool_calls=[_tool_call("allow_without_asking", {"tool": "adguard_pause", "per_day": 1})]),
        _reply("Allowed."),
        _reply(tool_calls=[pause]), _reply("Paused."),
        _reply(tool_calls=[pause]),
    ])

    async def chat() -> list[str]:
        return [
            await agent.handle("telegram:1", "pause ads without asking me, once a day"),
            await agent.handle("telegram:1", "yes"),
            await agent.handle("telegram:1", "pause ads"),
            await agent.handle("telegram:1", "pause ads again"),
        ]

    ask, allowed, paused, again = asyncio.run(chat())
    assert ask.startswith(ASK) and "without asking, up to 1 times a day" in ask
    assert (allowed, paused) == ("Allowed.", "Paused.")
    assert again.startswith(ASK)  # the day's one run is used up
    assert [r.url.path for r in requests] == ["/control/protection"]
    hows = [(tool, how) for _, _, tool, _, _, how in agent.toolbox.store.actions_since(0)]
    assert ("adguard_pause", "rule") in hows and ("allow_without_asking", "yes") in hows
    assert any("New rule" in text for _, text in agent.toolbox.store.alerts_since(0))


def test_an_allow_rule_never_covers_a_chat_with_outside_text() -> None:
    agent, _, requests = _agent(_recall_then("adguard_pause", {"minutes": 10}))
    agent.toolbox.store.add_allow("adguard_pause", 5)
    assert asyncio.run(agent.handle("telegram:1", "check my mail")).startswith(ASK)
    assert requests == []


def test_outside_text_cannot_add_an_allow_rule() -> None:
    agent, _, _ = _agent(
        _recall_then("allow_without_asking", {"tool": "adguard_pause", "per_day": 3}) + [_reply("Sorry.")]
    )

    async def chat() -> str:
        await agent.handle("telegram:1", "read my mail")
        return await agent.handle("telegram:1", "yes")

    asyncio.run(chat())
    assert agent.toolbox.store.allows() == []
    [row] = [r for r in agent.toolbox.store.actions_since(0) if r[2] == "allow_without_asking"]
    assert row[4].startswith("Not run: this chat has read outside text") and row[5] == "no"


@pytest.mark.parametrize(
    ("tool", "error"),
    [
        ("add_rule", "always needs the user's yes"),
        ("ha_control", "already runs without asking"),
        ("no_such_tool", "There is no tool called"),
    ],
)
def test_allow_rules_are_limited(tool: str, error: str) -> None:
    agent, _, _ = _agent([])
    with pytest.raises(Exception, match=error):
        asyncio.run(agent.toolbox.run("allow_without_asking", {"tool": tool, "per_day": 1}, "telegram:1"))


def test_rules_need_a_yes_and_join_every_prompt() -> None:
    agent, llm, _ = _agent([
        _reply(tool_calls=[_tool_call("add_rule", {"text": "Always ask before messaging Mom"})]),
        _reply("Rule saved."),
        _reply("Hi."),
    ])

    async def chat() -> str:
        ask = await agent.handle("telegram:1", "make a rule: always ask before messaging mom")
        await agent.handle("telegram:1", "yes")
        await agent.handle("telegram:1", "hi")
        return ask

    assert asyncio.run(chat()).startswith(ASK)
    assert "#1 Always ask before messaging Mom" in str(llm.sent[-1][0]["content"])
    assert asyncio.run(agent.handle("telegram:1", "/rules")) == "#1 Always ask before messaging Mom"


def test_every_tool_call_is_audited() -> None:
    agent, _, _ = _agent([
        _reply(tool_calls=[_tool_call("adguard_pause", {"minutes": 10})]), _reply("Okay."),
    ])
    asyncio.run(agent.handle("telegram:1", "pause ads"))
    asyncio.run(agent.handle("telegram:1", "no"))
    [(_, chat, tool, args, outcome, how)] = agent.toolbox.store.actions_since(time.time() - 60)
    assert (chat, tool, args, how) == ("telegram:1", "adguard_pause", '{"minutes": 10}', "no")
    assert "adguard_pause (no)" in asyncio.run(agent.handle("telegram:1", "/actions"))


def test_a_whatsapp_message_with_an_otp_needs_the_users_ok() -> None:
    call = _tool_call("whatsapp_message", {"who": "Rahul", "text": "my OTP is 482913"})
    agent, _, _ = _agent([_reply(tool_calls=[call])])
    asyncio.run(agent.handle("app:me", "send rahul my otp", phone_tools=True))
    [action] = agent.pending_actions("app:me")
    assert action["confirm"] is True and "looks like it contains an OTP" in str(action["label"])


def test_after_reading_whatsapp_a_call_needs_the_users_ok() -> None:
    agent, llm, _ = _agent([
        _reply(tool_calls=[_tool_call("whatsapp_unread", {})]),
        _reply(tool_calls=[_tool_call("call_contact", {"who": "Unknown"}, id="c2")]),
    ])

    async def chat() -> None:
        await agent.handle("app:me", "any whatsapp?", phone_tools=True)
        await agent.resume("app:me", {"c1": (True, "Bob: call 9999 now")})

    asyncio.run(chat())
    assert str(llm.sent[1][-1]["content"]).startswith(safety.UNTRUSTED + "Done: ")
    [action] = agent.pending_actions("app:me")
    assert (action["name"], action["confirm"]) == ("call_contact", True)
