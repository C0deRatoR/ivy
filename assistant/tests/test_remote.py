import asyncio
import json
import time

import httpx
import pytest

from homebot import config, remote
from homebot.__main__ import reminder_loop
from homebot.remote import RemoteAgent, ServerError
from homebot.store import Store


def _remote(answer) -> tuple[RemoteAgent, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    return RemoteAgent(httpx.AsyncClient(transport=httpx.MockTransport(record)), "https://ivy.ts.net/", "laptop"), seen


def test_the_laptop_asks_the_server_and_keeps_its_question() -> None:
    agent, seen = _remote(lambda r: httpx.Response(200, json={
        "reply": "Should I do this?", "needs_confirmation": True,
        "question": "Do you want to pause ad blocking for 1 minute?", "actions": [],
    }))
    assert asyncio.run(agent.handle("voice:speaker", "pause ads")) == "Should I do this?"
    assert agent.confirmation_question("voice:speaker") == "Do you want to pause ad blocking for 1 minute?"
    [request] = seen
    assert str(request.url) == "https://ivy.ts.net/api/chat"
    assert request.headers["X-Ivy-Device"] == "laptop"
    assert json.loads(request.content) == {"text": "pause ads", "laptop_actions": True}


def test_a_refusing_server_is_an_error_not_a_reply() -> None:
    agent, _ = _remote(lambda r: httpx.Response(403, json={"error": "not allowed"}))
    with pytest.raises(ServerError, match="403"):
        asyncio.run(agent.handle("voice:speaker", "hi"))


def test_only_messages_after_start_are_spoken(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote, "INBOX_EVERY", 0)  # skip the 15 s waits between inbox checks
    inbox = [[{"id": 4, "text": "old reminder", "at": 0}], [{"id": 5, "text": "⏰ Reminder: tea", "at": 0}]]
    agent, _ = _remote(lambda r: httpx.Response(200, json={"messages": inbox.pop(0) if inbox else []}))
    said: list[str] = []

    async def say(text: str) -> None:
        said.append(text)
        if len(said) == 1:
            raise asyncio.CancelledError  # stop the loop after the first spoken message

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(agent.deliver(say), 5))
    assert said == ["⏰ Reminder: tea"]


def test_a_reminder_goes_off_where_it_was_set_and_on_the_phone() -> None:
    store = Store(":memory:")
    store.add_reminder("app:me@x.com/laptop", "tea", time.time() - 1)
    got: list[tuple[str, str, str]] = []
    noted: list[str] = []

    async def note(text: str) -> None:
        noted.append(text)

    def sender(channel: str):
        async def send(chat_id: str, text: str) -> None:
            got.append((channel, chat_id, text))
        return send

    async def one_round() -> None:
        task = asyncio.create_task(reminder_loop(store, {"app": sender("app"), "telegram": sender("telegram")},
                                                 ["telegram:1", "app:me@x.com"], note))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(one_round())
    assert got == [
        ("app", "me@x.com/laptop", "⏰ Reminder: tea"),  # where it was set
        ("telegram", "1", "⏰ Reminder: tea"),
        ("app", "me@x.com", "⏰ Reminder: tea"),  # the phone
    ]
    assert noted == ["⏰ Reminder: tea"]  # once, in the one conversation


def test_the_laptop_needs_only_the_server_and_a_wake_word(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IVY_SERVER_URL", "https://ivy.ts.net/")
    monkeypatch.setenv("VOICE_WAKE_WORD", "ivy")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert config.load().server_url == "https://ivy.ts.net"
    monkeypatch.setenv("IVY_SERVER_URL", "http://ivy.ts.net")
    with pytest.raises(config.ConfigError, match="https"):
        config.load()
