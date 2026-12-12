"""Ivy on a device other than the server, like the laptop: she listens and speaks there, but the
thinking and the memory are the server's, so every device continues the same conversation.

It talks to the server's app API through `tailscale serve`, which vouches for who is asking; the
device header tells the server where this device's reminders should come back to.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from . import laptop
from .app_api import DEVICE_HEADER

log = logging.getLogger(__name__)

INBOX_EVERY = 15  # seconds between looks for reminders sent to this device
CHAT_TIMEOUT = 120  # a request can take several model and tool steps
MAX_ACTION_ROUNDS = 6  # laptop actions run, reported, and maybe followed by more, per request


class ServerError(Exception):
    """The server couldn't be reached or answered with something unusable."""


class RemoteAgent:
    def __init__(self, http: httpx.AsyncClient, server: str, device: str) -> None:
        self.http = http
        self.server = server.rstrip("/")
        self.headers = {DEVICE_HEADER: device}
        self._question: str | None = None

    async def handle(self, chat_key: str, text: str, room_mic: bool = False) -> str:
        # room_mic goes unsent: the device header already tells the server this is a room mic.
        body = await self._call("POST", "/api/chat", json={"text": text, "laptop_actions": True}, timeout=CHAT_TIMEOUT)
        # The server hands laptop controls (suspend, lock, volume) back to run here; report, and go on.
        for _ in range(MAX_ACTION_ROUNDS):
            actions = body.get("actions")
            if not isinstance(actions, list) or not actions:
                break
            results = [await laptop.run(a) for a in actions]
            body = await self._call("POST", "/api/actions", json={"results": results}, timeout=CHAT_TIMEOUT)
        reply, question = body.get("reply"), body.get("question")
        if not isinstance(reply, str):
            raise ServerError("The server's reply had no text.")
        self._question = question if body.get("needs_confirmation") is True and isinstance(question, str) else None
        return reply

    def confirmation_question(self, chat_key: str) -> str | None:
        return self._question

    async def deliver(self, say: Callable[[str], Awaitable[None]]) -> None:
        """Speaks what the server sends this device, such as reminders set here. What arrived while
        the device was off is skipped: the phone got its own copy."""
        after: int | None = None
        while True:
            try:
                body = await self._call("GET", "/api/inbox", params={"after": after or 0})
                rows = [m for m in body.get("messages", []) if isinstance(m, dict) and isinstance(m.get("id"), int)]
                if after is not None:
                    for m in rows:
                        if isinstance(m.get("text"), str):
                            await say(m["text"])
                after = max([m["id"] for m in rows], default=after or 0)
            except ServerError as e:
                log.warning("couldn't check the server for messages: %s", e)
            await asyncio.sleep(INBOX_EVERY)

    async def _call(self, method: str, path: str, timeout: float = 10, **kwargs: object) -> dict[str, object]:
        try:
            response = await self.http.request(method, self.server + path, headers=self.headers, timeout=timeout, **kwargs)  # type: ignore[arg-type]
        except httpx.HTTPError as e:
            raise ServerError(f"Couldn't reach Ivy's server at {self.server}") from e
        try:
            body = response.json()
        except ValueError as e:
            raise ServerError(f"The server answered {response.status_code} without JSON") from e
        if response.status_code != 200 or not isinstance(body, dict):
            error = body.get("error") if isinstance(body, dict) else None
            raise ServerError(f"The server refused ({response.status_code}): {error or 'no reason given'}")
        return body
