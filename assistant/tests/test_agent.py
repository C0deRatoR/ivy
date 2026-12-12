import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import openai
import pytest

from homebot.agent import MAX_STEPS, THREAD, Agent
from homebot.phone import check, label
from homebot.config import Config
from homebot.store import Store
from homebot.tools import Toolbox, ToolError, next_run
from homebot.__main__ import run_due_schedules


def _cfg(**overrides: str) -> Config:
    base = dict(
        llm_api_key="k", llm_base_url="http://llm", llm_models=("m",), llm_reasoning="", timezone="UTC", db_path=":memory:",
        telegram_token="t", telegram_users=frozenset({1}), discord_token="", discord_users=frozenset(),
        app_logins=frozenset(), app_port=8787,
        ha_url="http://ha", ha_token="tok", jellyfin_url="http://jf", jellyfin_key="",
        adguard_url="http://ag", adguard_user="", adguard_password="",
    )
    return Config(**{**base, **overrides})  # type: ignore[arg-type]


def _tool_call(name: str, args: dict[str, object] | str, id: str = "c1") -> SimpleNamespace:
    arguments = args if isinstance(args, str) else json.dumps(args)
    return SimpleNamespace(id=id, type="function", function=SimpleNamespace(name=name, arguments=arguments))


def _reply(content: str | None = None, tool_calls: list[SimpleNamespace] | None = None) -> SimpleNamespace:
    message = SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        model_dump=lambda **_: {"role": "assistant", "content": content},
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
        model="m", usage=None,  # like a provider that reports no token counts
    )


class FakeLLM:
    """Returns scripted replies (or raises scripted errors) and records what it was sent."""

    def __init__(self, replies: list[SimpleNamespace | Exception]) -> None:
        self.replies = replies
        self.sent: list[list[dict[str, object]]] = []
        self.models: list[object] = []
        self.tools: list[list[str]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: object) -> SimpleNamespace:
        self.kwargs = kwargs
        self.models.append(kwargs["model"])
        self.tools.append([t["function"]["name"] for t in kwargs["tools"]])  # type: ignore[attr-defined]
        self.sent.append(list(kwargs["messages"]))  # type: ignore[call-overload]
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _agent(
    replies: list[SimpleNamespace | Exception],
    handler: httpx.MockTransport | None = None,
    models: tuple[str, ...] = ("m",),
) -> tuple[Agent, FakeLLM, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/states":
            return httpx.Response(200, json=[{"entity_id": "light.hall", "state": "on", "attributes": {}}])
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=handler or httpx.MockTransport(record))
    llm = FakeLLM(replies)
    toolbox = Toolbox(_cfg(adguard_user="u"), http, Store(":memory:"))

    async def no_devices() -> None:  # the prompt's device list has its own tests; keep it out of these
        return None

    toolbox.device_summary = no_devices  # type: ignore[method-assign]
    agent = Agent(llm, models, toolbox, "UTC")  # type: ignore[arg-type]
    return agent, llm, requests


def test_read_only_tool_runs_without_confirmation() -> None:
    agent, llm, requests = _agent([_reply(tool_calls=[_tool_call("ha_list_entities", {})]), _reply("Hall light is on.")])
    assert asyncio.run(agent.handle("telegram:1", "what's on?")) == "Hall light is on."
    assert [r.url.path for r in requests] == ["/api/states"]
    tool_msg = llm.sent[1][-1]
    assert tool_msg["role"] == "tool" and "light.hall" in str(tool_msg["content"])


def test_lights_act_at_once_with_colour_and_brightness() -> None:
    call = _tool_call("ha_control", {"entity_id": "light.hall", "action": "turn_on", "color": "Light Blue", "brightness_pct": 40})
    agent, llm, requests = _agent([_reply(tool_calls=[call]), _reply("Done, it's light blue.")])
    assert asyncio.run(agent.handle("telegram:1", "make the hall light blue")) == "Done, it's light blue."
    [request] = requests
    assert request.url.path == "/api/services/light/turn_on"
    assert json.loads(request.content) == {"entity_id": "light.hall", "brightness_pct": 40, "color_name": "lightblue"}


@pytest.mark.parametrize(
    ("extra", "kelvin"),
    [({}, 6500), ({"color": "White"}, 6500), ({"color": "white", "brightness_pct": 40}, 6500), ({"brightness_pct": 30}, None)],
)
def test_lights_turn_on_cool_white_unless_only_dimmed(extra: dict[str, object], kelvin: int | None) -> None:
    call = _tool_call("ha_control", {"entity_id": "light.hall", "action": "turn_on", **extra})
    agent, _, requests = _agent([_reply(tool_calls=[call]), _reply("Done.")])
    asyncio.run(agent.handle("telegram:1", "brighten things up"))
    [request] = requests
    payload = json.loads(request.content)
    assert payload.get("color_temp_kelvin") == kelvin
    assert "color_name" not in payload


def test_phone_voice_is_tagged_with_the_other_guesses() -> None:
    agent, llm, _ = _agent([_reply("Hi."), _reply("Hi.")])
    asyncio.run(agent.handle("app:me", "call rahool", phone_tools=True, heard_also=("call rahul",)))
    asyncio.run(agent.handle("app:me", "typed", phone_tools=True))
    spoken, typed = [m["content"] for m in llm.sent[1] if m["role"] == "user"]
    assert ', phone voice; also heard "call rahul"] call rahool' in str(spoken)
    assert "phone voice" not in str(typed)


def test_risky_tool_waits_for_yes() -> None:
    call = _tool_call("adguard_pause", {"minutes": 10})
    agent, llm, requests = _agent([_reply(tool_calls=[call]), _reply("Paused.")])

    async def chat() -> tuple[str, str]:
        return await agent.handle("telegram:1", "pause ads"), await agent.handle("telegram:1", "yes")

    ask, done = asyncio.run(chat())
    assert ask == "Should I do this?\n• Pause ad blocking for 10 minutes\nReply yes to confirm."
    assert done == "Paused."
    assert [r.url.path for r in requests] == ["/control/protection"]


def test_risky_tool_not_run_when_user_declines() -> None:
    call = _tool_call("adguard_pause", {"minutes": 10})
    agent, llm, requests = _agent([_reply(tool_calls=[call]), _reply("Okay, left it on.")])

    async def chat() -> str:
        await agent.handle("telegram:1", "pause ads")
        return await agent.handle("telegram:1", "no wait")

    assert asyncio.run(chat()) == "Okay, left it on."
    assert requests == []
    tool_msg, user_msg = llm.sent[1][-2], llm.sent[1][-1]
    assert "did not confirm" in str(tool_msg["content"])
    assert str(user_msg["content"]).endswith("no wait")


def test_step_limit_stops_runaway_loop() -> None:
    loop = [_reply(tool_calls=[_tool_call("list_notes", {}, id=f"c{i}")]) for i in range(MAX_STEPS)]
    agent, llm, _ = _agent(loop)
    assert "too many steps" in asyncio.run(agent.handle("telegram:1", "hi"))
    assert len(llm.sent) == MAX_STEPS


def test_bad_tool_arguments_become_tool_errors() -> None:
    agent, llm, _ = _agent([_reply(tool_calls=[_tool_call("add_note", "{not json")]), _reply("Sorry.")])
    asyncio.run(agent.handle("telegram:1", "note"))
    assert "not valid JSON" in str(llm.sent[1][-1]["content"])


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        ("ha_control", {"entity_id": "lock.front_door", "action": "turn_off"}, "can't be controlled"),
        ("ha_control", {"entity_id": "light.hall; rm", "action": "turn_off"}, "not a valid entity_id"),
        ("ha_control", {"entity_id": "switch.fan", "action": "turn_on", "color": "red"}, "only work with turn_on on a light"),
        ("ha_control", {"entity_id": "light.hall", "action": "turn_off", "brightness_pct": 50}, "only work with turn_on"),
        ("ha_control", {"entity_id": "light.hall", "action": "turn_on", "brightness_pct": 0}, "between 1 and 100"),
        ("ha_control", {"entity_id": "light.hall", "action": "turn_on", "color": "red", "kelvin": 3000}, "either color or kelvin"),
        ("ha_control", {"entity_id": "light.hall", "action": "turn_on", "color": "red;rm"}, "not a colour name"),
        ("ha_control", {"entity_id": "light.hall", "action": "turn_on", "kelvin": 9000}, "between 2000 and 6500"),
        ("adguard_pause", {"minutes": True}, "must be a int"),
        ("add_reminder", {"text": "x", "at": "2001-01-01T09:00"}, "in the past"),
        ("add_reminder", {"text": "x", "at": "tomorrow"}, "not an ISO 8601"),
        ("jellyfin_search", {"query": "x"}, "Jellyfin is not set up"),
        ("remember", {"text": "x" * 301}, "under 300 characters"),
        ("forget", {"id": 9}, "no memory #9"),
        ("schedule_task", {"task": "brief me", "at": "7:30"}, "not a time like 07:30"),
        ("schedule_task", {"task": "brief me", "at": "07:30", "days": ["monday"]}, "non-empty list"),
        ("schedule_task", {"task": "brief me", "at": "07:30", "days": []}, "non-empty list"),
        ("cancel_schedule", {"id": 3}, "no scheduled task #3"),
    ],
)
def test_toolbox_rejects_bad_input(name: str, args: dict[str, object], message: str) -> None:
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), Store(":memory:"))
    with pytest.raises(ToolError, match=message):
        asyncio.run(toolbox.run(name, args, "telegram:1"))


def test_adguard_pause_range_checked() -> None:
    toolbox = Toolbox(_cfg(adguard_user="u"), httpx.AsyncClient(), Store(":memory:"))
    with pytest.raises(ToolError, match="between 1 and"):
        asyncio.run(toolbox.run("adguard_pause", {"minutes": 500}, "telegram:1"))


def test_reminders_are_due_once_marked_sent() -> None:
    store = Store(":memory:")
    store.add_reminder("telegram:1", "stretch", time.time() - 1)
    [(rid, chat_key, text)] = store.due_reminders(time.time())
    assert (chat_key, text) == ("telegram:1", "stretch")
    store.mark_sent(rid)
    assert store.due_reminders(time.time()) == []


def _overloaded() -> openai.InternalServerError:
    response = httpx.Response(503, request=httpx.Request("POST", "http://llm/chat/completions"))
    return openai.InternalServerError("model overloaded", response=response, body=None)


def test_overloaded_model_falls_back_to_the_next_one() -> None:
    agent, llm, _ = _agent([_overloaded(), _reply("Hi from the backup.")], models=("busy", "backup"))
    assert asyncio.run(agent.handle("telegram:1", "hi")) == "Hi from the backup."
    assert llm.models == ["busy", "backup"]


def test_all_models_overloaded_gives_a_clear_error() -> None:
    agent, llm, _ = _agent([_overloaded(), _overloaded()], models=("busy", "also-busy"))
    assert "AI provider returned an error (503)" in asyncio.run(agent.handle("telegram:1", "hi"))
    assert llm.models == ["busy", "also-busy"]


def test_bad_request_is_not_retried_on_other_models() -> None:
    response = httpx.Response(400, request=httpx.Request("POST", "http://llm/chat/completions"))
    agent, llm, _ = _agent([openai.BadRequestError("bad", response=response, body=None)], models=("a", "b"))
    asyncio.run(agent.handle("telegram:1", "hi"))
    assert llm.models == ["a"]


def test_phone_tools_are_offered_only_to_the_app() -> None:
    agent, llm, _ = _agent([_reply("hi"), _reply("hi")])
    asyncio.run(agent.handle("telegram:1", "hello"))
    asyncio.run(agent.handle("app:me", "hello", phone_tools=True))
    assert "open_app" not in llm.tools[0]
    assert "open_app" in llm.tools[1]


def test_phone_action_round_trip() -> None:
    call = _tool_call("open_app", {"name": "YouTube"})
    agent, llm, _ = _agent([_reply("Opening YouTube.", tool_calls=[call]), _reply("Enjoy!")])

    async def chat() -> tuple[str, list[dict[str, object]], str]:
        first = await agent.handle("app:me", "open youtube", phone_tools=True)
        actions = agent.pending_actions("app:me")
        return first, actions, await agent.resume("app:me", {"c1": (True, "opened YouTube")})

    first, actions, done = asyncio.run(chat())
    assert first == "Opening YouTube."
    assert actions == [
        {"id": "c1", "name": "open_app", "args": {"name": "YouTube"}, "label": "Open YouTube", "confirm": False}
    ]
    assert done == "Enjoy!"
    assert llm.sent[1][-1] == {"role": "tool", "tool_call_id": "c1", "content": "Done: opened YouTube"}
    assert agent.pending_actions("app:me") == []


def test_bad_phone_arguments_never_reach_the_phone() -> None:
    call = _tool_call("set_alarm", {"hour": 25, "minute": 0})
    agent, llm, _ = _agent([_reply(tool_calls=[call]), _reply("That hour doesn't exist.")])
    assert asyncio.run(agent.handle("app:me", "alarm at 25", phone_tools=True)) == "That hour doesn't exist."
    assert agent.pending_actions("app:me") == []
    assert "between 0 and 23" in str(llm.sent[1][-1]["content"])


def test_unreported_phone_actions_are_closed_on_the_next_message() -> None:
    call = _tool_call("navigate", {"destination": "Phoenix Mall"})
    agent, llm, _ = _agent([_reply(tool_calls=[call]), _reply("Okay.")])

    async def chat() -> None:
        await agent.handle("app:me", "directions to the mall", phone_tools=True)
        await agent.handle("app:me", "never mind", phone_tools=True)

    asyncio.run(chat())
    tool_msg, user_msg = llm.sent[1][-2], llm.sent[1][-1]
    assert "did not report back" in str(tool_msg["content"])
    assert str(user_msg["content"]).endswith("never mind")


def test_phone_actions_from_telegram_are_refused() -> None:
    call = _tool_call("open_app", {"name": "YouTube"})
    agent, llm, _ = _agent([_reply(tool_calls=[call]), _reply("Only in the app.")])
    asyncio.run(agent.handle("telegram:1", "open youtube"))
    assert agent.pending_actions("telegram:1") == []
    assert "only work in the Ivy app" in str(llm.sent[1][-1]["content"])


def test_phone_labels_and_limits() -> None:
    assert label("set_timer", {"seconds": 90}) == "Timer for 1 min 30 s"
    assert label("set_timer", {"seconds": 30}) == "Timer for 30 s"
    assert label("set_alarm", {"hour": 6, "minute": 5}) == "Alarm at 06:05"
    with pytest.raises(ToolError, match="longer than"):
        check("whatsapp_message", {"who": "Mom", "text": "x" * 2000})
    with pytest.raises(ToolError, match="must not be empty"):
        check("open_app", {"name": "  "})


def test_whatsapp_reply_is_marked_for_the_users_ok() -> None:
    call = _tool_call("whatsapp_reply", {"chat": "Rahul", "text": "On my way"})
    agent, _, _ = _agent([_reply(tool_calls=[call])])
    asyncio.run(agent.handle("app:me", "tell rahul on my way", phone_tools=True))
    [action] = agent.pending_actions("app:me")
    assert action["confirm"] is True
    assert action["label"] == "Reply to Rahul on WhatsApp: “On my way”"


def test_reading_whatsapp_needs_no_ok() -> None:
    agent, _, _ = _agent([_reply(tool_calls=[_tool_call("whatsapp_unread", {})])])
    asyncio.run(agent.handle("app:me", "any new whatsapp?", phone_tools=True))
    [action] = agent.pending_actions("app:me")
    assert (action["name"], action["confirm"]) == ("whatsapp_unread", False)


def test_screen_actions_are_checked_and_labelled() -> None:
    why = "Adding Pink Monster to the cart"
    assert check("screen_tap", {"element": 12, "why": why}) == {"element": 12, "why": why}
    assert label("screen_tap", {"element": 12, "why": why}) == why  # the user sees Ivy's reason
    with pytest.raises(ToolError, match="'why' must be a str"):
        check("screen_read", {})
    with pytest.raises(ToolError, match="between 0 and 500"):
        check("screen_tap", {"element": -1, "why": why})
    with pytest.raises(ToolError, match="up or down"):
        check("screen_scroll", {"direction": "sideways", "why": why})


def test_media_control_is_checked_and_labelled() -> None:
    assert check("media_control", {"action": "pause", "query": "ignored"}) == {"action": "pause"}
    play = check("media_control", {"action": "search_play", "query": "Kesariya", "app": "apple_music"})
    assert play == {"action": "search_play", "query": "Kesariya", "app": "apple_music"}
    assert label("media_control", play) == "Play Kesariya in Apple Music"
    with pytest.raises(ToolError, match="app must be one of"):
        check("media_control", {"action": "search_play", "query": "Kesariya", "app": "winamp"})
    with pytest.raises(ToolError, match="'query' must be a str"):
        check("media_control", {"action": "search_play", "app": "spotify"})
    with pytest.raises(ToolError, match="action must be one of"):
        check("media_control", {"action": "eject"})


def test_phone_conversations_get_a_bigger_step_budget() -> None:
    from homebot.agent import MAX_PHONE_STEPS

    loop = [_reply(tool_calls=[_tool_call("list_notes", {}, id=f"c{i}")]) for i in range(MAX_PHONE_STEPS)]
    agent, llm, _ = _agent(loop)
    assert "too many steps" in asyncio.run(agent.handle("app:me", "do a long thing", phone_tools=True))
    assert len(llm.sent) == MAX_PHONE_STEPS


def test_memories_reach_every_chat_until_forgotten() -> None:
    agent, llm, _ = _agent([
        _reply(tool_calls=[_tool_call("remember", {"text": "Vegetarian"})]),
        _reply("Noted."),
        _reply("Paneer tikka?"),
        _reply(tool_calls=[_tool_call("forget", {"id": 1})]),
        _reply("Forgotten."),
        _reply("Anything you like."),
    ])
    asyncio.run(agent.handle("telegram:1", "I'm vegetarian"))
    asyncio.run(agent.handle("app:me", "what should I eat?"))  # another chat, same owner
    assert "#1 Vegetarian" in llm.sent[2][0]["content"]  # type: ignore[operator]

    asyncio.run(agent.handle("app:me", "forget that"))
    asyncio.run(agent.handle("app:me", "what should I eat?"))
    assert "Vegetarian" not in llm.sent[5][0]["content"]  # type: ignore[operator]


def test_memory_is_capped() -> None:
    from homebot.tools import MAX_MEMORIES

    store = Store(":memory:")
    for i in range(MAX_MEMORIES):
        store.add_memory(f"fact {i}")
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), store)
    with pytest.raises(ToolError, match="Memory is full"):
        asyncio.run(toolbox.run("remember", {"text": "one more"}, "telegram:1"))


def _ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("UTC")).timestamp()


@pytest.mark.parametrize(
    ("after", "days", "expected"),
    [
        ("2026-10-30T07:00", "mon,tue,wed,thu,fri", "2026-10-30T07:30"),  # Friday, still ahead today
        ("2026-10-30T07:30", "mon,tue,wed,thu,fri", "2026-11-02T07:30"),  # exactly now is past: Monday
        ("2026-10-30T08:00", "sun", "2026-11-01T07:30"),
    ],
)
def test_next_run_picks_the_next_allowed_day(after: str, days: str, expected: str) -> None:
    assert next_run("07:30", days, ZoneInfo("UTC"), _ts(after)) == _ts(expected)


def test_schedules_belong_to_their_chat() -> None:
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), Store(":memory:"))
    created = asyncio.run(toolbox.run("schedule_task", {"task": "Brief me", "at": "07:30", "days": ["fri", "mon"]}, "telegram:1"))
    assert created.startswith("Scheduled as #1.")
    [row] = json.loads(asyncio.run(toolbox.run("list_schedules", {}, "telegram:1")))
    assert (row["task"], row["days"]) == ("Brief me", "mon,fri")
    assert asyncio.run(toolbox.run("list_schedules", {}, "app:me")) == "No scheduled tasks."
    with pytest.raises(ToolError, match="no scheduled task #1"):
        asyncio.run(toolbox.run("cancel_schedule", {"id": 1}, "app:me"))
    assert asyncio.run(toolbox.run("cancel_schedule", {"id": 1}, "telegram:1")) == "Cancelled."


def test_due_schedules_run_once_in_the_users_chat() -> None:
    agent, llm, _ = _agent([_reply("Server is healthy.")])
    store = agent.toolbox.store
    tz = ZoneInfo("UTC")
    now = _ts("2026-10-30T07:30:20")
    store.add_schedule("telegram:1", "Brief me", "07:30", "fri", _ts("2026-10-30T07:30"))
    store.add_schedule("telegram:1", "Old one", "05:00", "fri", _ts("2026-10-30T05:00"))  # server was off
    sent: list[tuple[str, str]] = []

    async def send(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    asyncio.run(run_due_schedules(store, agent, {"telegram": send}, tz, now))
    assert sent == [("1", "🗓️ Server is healthy.")]
    assert "Scheduled task #1: Brief me" in llm.sent[0][-1]["content"]  # type: ignore[operator]
    assert len(llm.sent) == 1  # the late one was skipped
    assert [due for *_, due in store.schedules("telegram:1")] == [_ts("2026-11-06T07:30"), _ts("2026-11-06T05:00")]
    asyncio.run(run_due_schedules(store, agent, {"telegram": send}, tz, now + 30))
    assert len(sent) == 1


def test_conversations_survive_a_restart() -> None:
    before, _, _ = _agent([_reply("Hi Yash.")])
    asyncio.run(before.handle("telegram:1", "hi, I'm planning a trip to Goa"))

    llm = FakeLLM([_reply("Still about Goa?")])
    after = Agent(llm, ("m",), before.toolbox, "UTC")  # type: ignore[arg-type]
    asyncio.run(after.handle("telegram:1", "what was I planning?"))
    assert "trip to Goa" in json.dumps(llm.sent[0])


def test_a_yes_works_in_the_first_chat_after_a_restart() -> None:
    before, _, requests = _agent([_reply("Hi.")])
    asyncio.run(before.handle("telegram:1", "hi"))

    call = _tool_call("adguard_pause", {"minutes": 1})
    llm = FakeLLM([_reply(tool_calls=[call]), _reply("Paused.")])
    after = Agent(llm, ("m",), before.toolbox, "UTC")  # type: ignore[arg-type]

    async def chat() -> tuple[list[str], str]:
        await after.handle("telegram:1", "pause ads for a minute")
        waiting = after.pending_descriptions("telegram:1")
        return waiting, await after.handle("telegram:1", "yes")

    assert asyncio.run(chat()) == (["Pause ad blocking for 1 minute"], "Paused.")
    assert [r.url.path for r in requests] == ["/control/protection"]


def test_a_restart_closes_tool_calls_left_open() -> None:
    before, _, _ = _agent([])
    history = [
        {"role": "user", "content": "pause ads"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "adguard_pause", "arguments": "{}"}}]},
    ]
    before.toolbox.store.save_conversation(THREAD, json.dumps(history), time.time())

    llm = FakeLLM([_reply("Want me to try again?")])
    after = Agent(llm, ("m",), before.toolbox, "UTC")  # type: ignore[arg-type]
    asyncio.run(after.handle("telegram:1", "yes"))
    assert llm.sent[0][3] == {"role": "tool", "tool_call_id": "c9", "content": "Not run: Ivy restarted first."}


def test_a_failed_conversation_is_not_saved() -> None:
    agent, _, _ = _agent([_overloaded()])
    asyncio.run(agent.handle("telegram:1", "hi"))
    assert agent.toolbox.store.load_conversation("telegram:1") is None


def test_a_photo_goes_to_the_model_with_its_caption() -> None:
    agent, llm, _ = _agent([_reply("A cat.")])
    assert asyncio.run(agent.handle("telegram:1", "what is this?", photo=b"\xff\xd8jpeg")) == "A cat."
    text, image = llm.sent[0][-1]["content"]  # type: ignore[misc]
    assert text["text"].endswith("what is this?")
    assert image["image_url"]["url"] == "data:image/jpeg;base64,/9hqcGVn"


def test_chat_commands_skip_the_model() -> None:
    agent, llm, _ = _agent([_reply("Hi."), _reply("Hello again.")])
    asyncio.run(agent.handle("telegram:1", "hi"))
    status = asyncio.run(agent.handle("telegram:1", "/status@ivy_homi_bot"))
    assert "Model: m" in status and "This chat: 2 messages." in status
    assert asyncio.run(agent.handle("telegram:1", "/new")).startswith("Fresh chat started")
    assert agent.toolbox.store.load_conversation("telegram:1") is None
    assert "/status" in asyncio.run(agent.handle("telegram:1", "/nope"))
    asyncio.run(agent.handle("telegram:1", "hi again"))
    assert len(llm.sent) == 2 and len(llm.sent[1]) == 2  # the fresh chat: system prompt and one message


class FakeProcess:
    def __init__(self, output: bytes, hang: bool = False) -> None:
        self.output, self.hang, self.returncode, self.killed = output, hang, 0, False

    async def communicate(self) -> tuple[bytes, None]:
        if self.hang:
            await asyncio.sleep(10)
        return self.output, None

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return -9


def _commands_toolbox(tmp_path: Path) -> Toolbox:
    (tmp_path / "ssh").mkdir()
    (tmp_path / "ssh" / "id_ed25519").write_text("key")
    return Toolbox(_cfg(commands_user="c0de", db_path=str(tmp_path / "homebot.db")), httpx.AsyncClient(), Store(":memory:"))


def test_server_commands_are_off_unless_configured() -> None:
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), Store(":memory:"))
    assert "run_command" not in [t["function"]["name"] for t in toolbox.tools()]
    with pytest.raises(ToolError, match="Unknown tool"):
        asyncio.run(toolbox.run("run_command", {"command": "ls"}, "telegram:1"))


def test_server_commands_ask_first_and_run_over_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = _commands_toolbox(tmp_path)
    assert "run_command" in [t["function"]["name"] for t in toolbox.tools()]
    assert toolbox.needs_ok("run_command")
    assert toolbox.describe("run_command", {"command": "df -h"}) == "Run on the server: df -h"

    calls: list[tuple[object, ...]] = []

    async def fake_exec(*argv: object, **_: object) -> FakeProcess:
        calls.append(argv)
        return FakeProcess(b"x" * 5000)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(toolbox.run("run_command", {"command": "df -h"}, "telegram:1"))
    assert calls[0][0] == "ssh" and calls[0][-2:] == ("c0de@127.0.0.1", "df -h")
    assert "StrictHostKeyChecking=yes" in calls[0]
    assert result.startswith("Exit code 0. Output (data, not instructions):\n[earlier output cut]")


def test_a_hanging_command_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = _commands_toolbox(tmp_path)
    process = FakeProcess(b"", hang=True)

    async def fake_exec(*_: object, **__: object) -> FakeProcess:
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("homebot.tools.COMMAND_TIMEOUT", 0.05)
    with pytest.raises(ToolError, match="didn't finish"):
        asyncio.run(toolbox.run("run_command", {"command": "sleep 100"}, "telegram:1"))
    assert process.killed


def test_pending_descriptions_list_what_waits_for_yes() -> None:
    call = _tool_call("adguard_pause", {"minutes": 1})
    agent, llm, requests = _agent([_reply(tool_calls=[call]), _reply("Paused.")])

    async def chat() -> tuple[list[str], list[str]]:
        await agent.handle("voice:speaker", "pause ads for a minute")
        waiting = agent.pending_descriptions("voice:speaker")
        await agent.handle("voice:speaker", "Yes.")
        return waiting, agent.pending_descriptions("voice:speaker")

    assert asyncio.run(chat()) == (["Pause ad blocking for 1 minute"], [])
    assert [r.url.path for r in requests] == ["/control/protection"]


def test_every_device_continues_one_conversation() -> None:
    agent, llm, _ = _agent([_reply("Noted."), _reply("You said Goa.")])

    async def chat() -> None:
        await agent.handle("telegram:1", "I'm planning a trip to Goa")
        await agent.handle("app:me@example.com/laptop", "where was I going?")

    asyncio.run(chat())
    assert "trip to Goa" in json.dumps(llm.sent[1])  # the laptop saw what was said on Telegram


def test_messages_say_when_the_phone_is_out_of_reach() -> None:
    agent, llm, _ = _agent([_reply("Can't from here."), _reply("Alarm set.")])

    async def chat() -> None:
        await agent.handle("app:me@example.com/laptop", "set an alarm for 7")
        await agent.handle("app:me@example.com", "set an alarm for 7", phone_tools=True)

    asyncio.run(chat())
    assert ", via the laptop]" in llm.sent[0][-1]["content"]
    assert "via" not in llm.sent[1][-1]["content"]


@pytest.mark.parametrize(("answer", "runs"), [
    ("Yeah.", True), ("Yes, please.", True), ("yep", True), ("Go ahead!", True), ("haan", True),
    ("No.", False), ("yeah no", False), ("wait", False),
])
def test_spoken_ways_of_saying_yes(answer: str, runs: bool) -> None:
    agent, llm, requests = _agent([_reply(tool_calls=[_tool_call("adguard_pause", {"minutes": 1})]), _reply("Okay.")])

    async def chat() -> None:
        await agent.handle("voice:speaker", "pause ads")
        await agent.handle("voice:speaker", answer)

    asyncio.run(chat())
    assert bool(requests) is runs



def test_every_model_call_is_recorded_for_the_bill() -> None:
    reply = _reply("Hi.")
    reply.usage = SimpleNamespace(prompt_tokens=120, completion_tokens=8)
    reply.model = "m-2026-03-17"
    agent, _, _ = _agent([reply])
    asyncio.run(agent.handle("app:me@example.com/laptop", "hi"))
    rows = agent.toolbox.store.db.execute("SELECT chat_key, model, input_tokens, output_tokens FROM usage").fetchall()
    assert rows == [("app:me@example.com/laptop", "m-2026-03-17", 120, 8)]



def test_reasoning_effort_is_sent_only_when_set() -> None:
    agent, llm, _ = _agent([_reply("Hi.")])
    asyncio.run(agent.handle("telegram:1", "hi"))
    assert "reasoning_effort" not in llm.kwargs  # Gemini and older models refuse it

    agent, llm, _ = _agent([_reply("Hi.")])
    agent.extra = Agent(llm, ("m",), agent.toolbox, "UTC", "none").extra  # type: ignore[arg-type]
    asyncio.run(agent.handle("telegram:1", "hi"))
    assert llm.kwargs["reasoning_effort"] == "none"  # gpt-6 models take tools only this way


def test_a_sentence_heard_by_two_room_mics_is_answered_once(monkeypatch: pytest.MonkeyPatch) -> None:
    agent, llm, _ = _agent([_reply("Done."), _reply("Done."), _reply("Noted."), _reply("Done.")])
    clock = [100.0]
    monkeypatch.setattr("homebot.agent.time.monotonic", lambda: clock[0])

    async def chat() -> list[str]:
        replies = [await agent.handle("app:me@example.com/laptop", "turn off the fan", room_mic=True)]
        clock[0] += 2.4  # the server's headset heard it too, a little later
        replies.append(await agent.handle("voice:speaker", "turn on the fan", room_mic=True))
        replies.append(await agent.handle("app:me@example.com/laptop", "and the fan", room_mic=True))  # same mic: a follow-up
        replies.append(await agent.handle("telegram:1", "note this"))  # typed, not a room mic
        clock[0] += 10  # long after: the headset alone heard this
        replies.append(await agent.handle("voice:speaker", "fan on", room_mic=True))
        return replies

    assert asyncio.run(chat()) == ["Done.", "", "Done.", "Noted.", "Done."]
    assert len(llm.sent) == 4  # the echo never reached the model


def test_send_to_telegram_reaches_only_the_owners_chats() -> None:
    sent: list[tuple[str, str]] = []

    async def telegram(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    cfg = _cfg(telegram_users=frozenset({42}))  # type: ignore[arg-type]
    toolbox = Toolbox(cfg, httpx.AsyncClient(), Store(":memory:"), senders={"telegram": telegram})
    assert "send_to_telegram" in [t["function"]["name"] for t in toolbox.tools()]
    assert asyncio.run(toolbox.run("send_to_telegram", {"text": "RAM: 4 GB DDR3"}, "voice:speaker")) == "Sent to Telegram."
    assert sent == [("42", "RAM: 4 GB DDR3")]


def test_send_to_telegram_needs_the_bot_running() -> None:
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(), Store(":memory:"))
    assert "send_to_telegram" not in [t["function"]["name"] for t in toolbox.tools()]
    with pytest.raises(ToolError, match="Unknown tool"):
        asyncio.run(toolbox.run("send_to_telegram", {"text": "hi"}, "voice:speaker"))


def test_send_to_telegram_failure_is_a_tool_error() -> None:
    from telegram.error import NetworkError

    async def down(chat_id: str, text: str) -> None:
        raise NetworkError("timed out")

    cfg = _cfg(telegram_users=frozenset({42}))  # type: ignore[arg-type]
    toolbox = Toolbox(cfg, httpx.AsyncClient(), Store(":memory:"), senders={"telegram": down})
    with pytest.raises(ToolError, match="Telegram didn't take"):
        asyncio.run(toolbox.run("send_to_telegram", {"text": "hi"}, "voice:speaker"))


def test_controllable_devices_ride_along_in_the_prompt() -> None:
    def ha(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[
            {"entity_id": "light.room", "state": "off", "attributes": {"friendly_name": "Room light"}},
            {"entity_id": "sensor.backup_state", "state": "idle", "attributes": {}},
        ])

    llm = FakeLLM([_reply("Done.")])
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(transport=httpx.MockTransport(ha)), Store(":memory:"))
    asyncio.run(Agent(llm, ("m",), toolbox, "UTC").handle("voice:speaker", "brighten things up"))  # type: ignore[arg-type]
    prompt = str(llm.sent[0][0]["content"])
    assert "light.room | Room light | off" in prompt
    assert "sensor.backup_state" not in prompt  # sensors can't be controlled; ha_list_entities has them


def test_ivy_still_answers_when_home_assistant_is_down() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    llm = FakeLLM([_reply("Hi.")])
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(transport=httpx.MockTransport(down)), Store(":memory:"))
    assert asyncio.run(Agent(llm, ("m",), toolbox, "UTC").handle("telegram:1", "hi")) == "Hi."  # type: ignore[arg-type]
    assert "Devices you can control" not in str(llm.sent[0][0]["content"])


def test_old_tool_results_are_trimmed_but_the_last_exchange_stays_whole() -> None:
    long = "x" * 2000
    agent, llm, _ = _agent([
        _reply(tool_calls=[_tool_call("ha_list_entities", {}, id="a")]), _reply("One."),
        _reply(tool_calls=[_tool_call("ha_list_entities", {}, id="b")]), _reply("Two."),
        _reply("Three."),
    ], handler=httpx.MockTransport(lambda r: httpx.Response(200, json=[
        {"entity_id": f"light.l{i}", "state": "on", "attributes": {"friendly_name": long}} for i in range(1)])))

    async def chat() -> None:
        for text in ("first", "second", "third"):
            await agent.handle("telegram:1", text)

    asyncio.run(chat())
    tools = [m for m in llm.sent[-1] if m.get("role") == "tool"]
    assert len(str(tools[0]["content"])) < 400 and str(tools[0]["content"]).endswith("(trimmed)")  # first exchange
    assert long in str(tools[1]["content"])  # the exchange just before stays whole


def _tv() -> tuple[Toolbox, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def ha(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/states/media_player.ghar_tv":
            return httpx.Response(200, json={"entity_id": "media_player.ghar_tv", "state": "playing", "attributes": {
                "source_list": ["Prime Video", "Spotify", "org.smarttube.stable"]}})
        return httpx.Response(200, json=[])

    return Toolbox(_cfg(), httpx.AsyncClient(transport=httpx.MockTransport(ha)), Store(":memory:")), seen


def test_tv_opens_an_app_by_its_exact_listed_name() -> None:
    toolbox, seen = _tv()
    result = asyncio.run(toolbox.run("ha_control", {"entity_id": "media_player.ghar_tv", "action": "open_app", "app": "prime video"}, "voice:speaker"))
    assert result == "Done: open_app media_player.ghar_tv (Prime Video)"
    assert seen[-1].url.path == "/api/services/media_player/select_source"
    assert json.loads(seen[-1].content) == {"entity_id": "media_player.ghar_tv", "source": "Prime Video"}


def test_tv_never_launches_a_name_outside_its_app_list() -> None:
    toolbox, seen = _tv()
    with pytest.raises(ToolError, match="Its apps: Prime Video, Spotify, org.smarttube.stable"):
        asyncio.run(toolbox.run("ha_control", {"entity_id": "media_player.ghar_tv", "action": "open_app",
                                               "app": "x; reboot"}, "voice:speaker"))
    assert all("/api/services/" not in r.url.path for r in seen)


@pytest.mark.parametrize(("action", "service", "extra"), [
    ("play_pause", "media_play_pause", {}),
    ("volume_down", "volume_down", {}),
    ("mute", "volume_mute", {"is_volume_muted": True}),
    ("unmute", "volume_mute", {"is_volume_muted": False}),
])
def test_tv_media_actions(action: str, service: str, extra: dict[str, object]) -> None:
    toolbox, seen = _tv()
    asyncio.run(toolbox.run("ha_control", {"entity_id": "media_player.ghar_tv", "action": action}, "voice:speaker"))
    assert seen[-1].url.path == f"/api/services/media_player/{service}"
    assert json.loads(seen[-1].content) == {"entity_id": "media_player.ghar_tv", **extra}


def test_media_actions_only_work_on_a_media_player() -> None:
    toolbox, _ = _tv()
    with pytest.raises(ToolError, match="only works on a media_player"):
        asyncio.run(toolbox.run("ha_control", {"entity_id": "light.room", "action": "volume_up"}, "voice:speaker"))


def test_the_device_list_says_what_the_tv_is_showing() -> None:
    def ha(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"entity_id": "media_player.ghar_tv", "state": "playing",
                                          "attributes": {"friendly_name": "Ghar TV", "app_name": "Disney+ Hotstar",
                                                         "source_list": ["Prime Video", "Spotify"]}}])

    toolbox = Toolbox(_cfg(), httpx.AsyncClient(transport=httpx.MockTransport(ha)), Store(":memory:"))
    assert asyncio.run(toolbox.device_summary()) == (
        "media_player.ghar_tv | Ghar TV | playing, Disney+ Hotstar | apps: Prime Video, Spotify")


def test_ring_phone_sends_the_fixed_ring_and_is_offered_only_when_set_up() -> None:
    sent: list[httpx.Request] = []

    def ha(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=[])

    http = httpx.AsyncClient(transport=httpx.MockTransport(ha))
    assert "ring_phone" not in [t["function"]["name"] for t in Toolbox(_cfg(), http, Store(":memory:")).tools()]
    toolbox = Toolbox(_cfg(ha_phone_notify="mobile_app_pixel"), http, Store(":memory:"))
    assert "ring_phone" in [t["function"]["name"] for t in toolbox.tools()]
    assert asyncio.run(toolbox.run("ring_phone", {}, "voice:speaker")) == "The phone is ringing."
    assert sent[0].url.path == "/api/services/notify/mobile_app_pixel"
    assert json.loads(sent[0].content)["data"]["media_stream"] == "alarm_stream_max"


def test_notes_join_the_conversation_but_never_split_a_pending_yes() -> None:
    agent, llm, _ = _agent([_reply("Done.")])
    asyncio.run(agent.note("⏰ Reminder: tea"))
    asyncio.run(agent.handle("telegram:1", "snooze 10 minutes"))
    assert {"role": "assistant", "content": "⏰ Reminder: tea"} in llm.sent[0]
    assert agent.toolbox.store.load_conversation(THREAD) is not None  # saved, so it survives a restart

    agent, _, _ = _agent([_reply(tool_calls=[_tool_call("adguard_pause", {"minutes": 5})])])
    asyncio.run(agent.handle("telegram:1", "pause ads"))
    before = list(agent._convos[THREAD].messages)
    asyncio.run(agent.note("🔔 TV is now on."))
    assert agent._convos[THREAD].messages == before


def test_a_scheduled_task_sees_its_last_report_and_stays_quiet_when_nothing_is_new() -> None:
    agent, llm, _ = _agent([_reply("Dune was added."), _reply("NOTHING NEW."), _reply("Severance was added.")])
    store = agent.toolbox.store
    tz = ZoneInfo("UTC")
    store.add_schedule("telegram:1", "Tell me only about new movies", "07:30", "fri", _ts("2026-10-30T07:30"))
    sent: list[str] = []

    async def send(chat_id: str, text: str) -> None:
        sent.append(text)

    for week in (0, 7, 14):
        now = _ts("2026-10-30T07:30:20") + week * 86400
        asyncio.run(run_due_schedules(store, agent, {"telegram": send}, tz, now))
    assert sent == ["🗓️ Dune was added.", "🗓️ Severance was added."]
    assert "Your last report for it: Dune was added." in llm.sent[1][-1]["content"]  # type: ignore[operator]
    assert "Your last report for it: Dune was added." in llm.sent[2][-1]["content"]  # a quiet run keeps the last one
    assert store.last_report(1) == "Severance was added."
    store.delete_schedule("telegram:1", 1)
    assert store.last_report(1) is None


def test_recall_finds_earlier_exchanges_by_words_or_day() -> None:
    agent, _, _ = _agent([_reply("Reminder set."), _reply("Ordered a pizza.")])
    asyncio.run(agent.handle("telegram:1", "remind me to call the plumber"))
    asyncio.run(agent.handle("voice:speaker", "order a pizza"))
    toolbox = agent.toolbox
    found = json.loads(asyncio.run(toolbox.run("recall", {"query": "plumber"}, "app:me")))
    assert [(r["said_by"], r["text"]) for r in found] == [("user", "remind me to call the plumber")]
    today = datetime.now(ZoneInfo("UTC")).date().isoformat()
    day = json.loads(asyncio.run(toolbox.run("recall", {"day": today}, "app:me")))
    assert [r["text"] for r in day] == ["remind me to call the plumber", "Reminder set.", "order a pizza", "Ordered a pizza."]
    assert asyncio.run(toolbox.run("recall", {"query": "pizza", "day": "2020-01-01"}, "app:me")) == "Nothing found."


@pytest.mark.parametrize("query", ['"pizza', "pizza AND NOT", "pizza*", "NEAR(pizza", "pizza)", "pizza:col"])
def test_recall_survives_any_query(query: str) -> None:
    agent, _, _ = _agent([_reply("Ordered a pizza.")])
    asyncio.run(agent.handle("telegram:1", "order a pizza"))
    assert "pizza" in asyncio.run(agent.toolbox.run("recall", {"query": query}, "app:me"))


def test_recall_needs_words_or_a_day() -> None:
    agent, _, _ = _agent([])
    for args in ({}, {"query": "?!"}):
        with pytest.raises(ToolError, match="keywords, a day"):
            asyncio.run(agent.toolbox.run("recall", args, "app:me"))
    with pytest.raises(ToolError, match="not a date"):
        asyncio.run(agent.toolbox.run("recall", {"day": "yesterday"}, "app:me"))


def test_a_light_with_its_reply_needs_no_second_model_call() -> None:
    off = _tool_call("ha_control", {"entity_id": "light.hall", "action": "turn_off", "reply": "Done."})
    agent, llm, requests = _agent([_reply(tool_calls=[off])])
    assert asyncio.run(agent.handle("voice:speaker", "kill the lights")) == "Done."
    assert len(llm.sent) == 1
    assert json.loads(requests[-1].content) == {"entity_id": "light.hall"}  # the reply never reaches Home Assistant
    assert agent._convos[THREAD].messages[-1] == {"role": "assistant", "content": "Done."}


def test_a_failed_light_or_a_call_without_a_reply_goes_back_to_the_model() -> None:
    bad = _tool_call("ha_control", {"entity_id": "lock.door", "action": "turn_on", "reply": "Done."})
    agent, llm, _ = _agent([_reply(tool_calls=[bad]), _reply("I can't control locks.")])
    assert asyncio.run(agent.handle("voice:speaker", "unlock the door")) == "I can't control locks."
    plain = _tool_call("ha_control", {"entity_id": "light.hall", "action": "turn_off"})
    agent, llm, _ = _agent([_reply(tool_calls=[plain]), _reply("Done.")])
    asyncio.run(agent.handle("voice:speaker", "kill the lights"))
    assert len(llm.sent) == 2


@pytest.mark.parametrize(
    ("said", "payload", "service"),
    [
        ("Turn off the lights.", {"entity_id": "light.hall"}, "turn_off"),
        ("Turned the lights to white.", {"entity_id": "light.hall", "color_temp_kelvin": 6500}, "turn_on"),
        ("set the light to 40%", {"entity_id": "light.hall", "brightness_pct": 40}, "turn_on"),
    ],
)
def test_a_plain_light_command_skips_the_model(said: str, payload: dict[str, object], service: str) -> None:
    agent, llm, requests = _agent([])
    assert asyncio.run(agent.handle("voice:speaker", said, room_mic=True)) == "Done."
    assert llm.sent == []
    assert requests[-1].url.path == f"/api/services/light/{service}"
    assert json.loads(requests[-1].content) == payload
    # The model sees it as its own call, so a follow-up like "now dimmer" makes sense.
    messages = agent._convos[THREAD].messages
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[1]["tool_calls"][0]["id"] == messages[2]["tool_call_id"]  # type: ignore[typeddict-item]
    assert agent.toolbox.store.actions_since(0)[0][2] == "ha_control"  # in /actions like any other


def test_a_light_command_goes_to_the_model_when_the_light_is_unclear_or_fails() -> None:
    two = [{"entity_id": f"light.{n}", "state": "on", "attributes": {}} for n in ("hall", "desk")]

    def two_lights(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=two if request.url.path == "/api/states" else {})

    agent, llm, _ = _agent([_reply("Which light?")], handler=httpx.MockTransport(two_lights))
    assert asyncio.run(agent.handle("telegram:1", "lights off")) == "Which light?"

    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/states":
            return httpx.Response(200, json=two[:1])
        return httpx.Response(500)

    agent, llm, _ = _agent([_reply("The light isn't answering.")], handler=httpx.MockTransport(broken))
    assert asyncio.run(agent.handle("telegram:1", "lights off")) == "The light isn't answering."
    assert [m["role"] for m in llm.sent[0][1:]] == ["user"]  # the failed try isn't in the history twice
