import asyncio
import json

import httpx
import pytest

from homebot import tools
from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg

TV = {"Id": "s1", "Client": "Android TV", "SupportsRemoteControl": True, "UserId": "u1", "LastActivityDate": "2026-11-20"}


class FakeServers:
    """Jellyfin and Home Assistant: the TV's Jellyfin session appears once Ivy opens the app."""

    def __init__(self, session_open: bool, items: list[dict[str, object]], next_up: list[dict[str, object]] = ()) -> None:
        self.session_open = session_open
        self.items = items
        self.next_up = list(next_up)
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path
        if path == "/Sessions":
            return httpx.Response(200, json=[TV] if self.session_open else [])
        if path == "/Items":
            return httpx.Response(200, json={"Items": self.items})
        if path == "/Shows/NextUp":
            return httpx.Response(200, json={"Items": self.next_up})
        if path.endswith("/Episodes"):
            return httpx.Response(200, json={"Items": [{"Id": "e1", "Type": "Episode", "SeriesName": "Severance",
                                                         "ParentIndexNumber": 1, "IndexNumber": 1, "Name": "Good News"}]})
        if path == "/api/states/media_player.tv":
            return httpx.Response(200, json={"attributes": {"source_list": ["Jellyfin", "Prime Video"]}})
        if path == "/api/services/media_player/select_source":
            self.session_open = True
        return httpx.Response(200)


def _toolbox(fake: FakeServers) -> Toolbox:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return Toolbox(_cfg(jellyfin_key="key"), http, Store(":memory:"))


def _played(fake: FakeServers) -> httpx.Request:
    return next(r for r in fake.seen if r.url.path == "/Sessions/s1/Playing")


def test_a_movie_resumes_on_the_open_jellyfin() -> None:
    fake = FakeServers(True, [{"Id": "m1", "Type": "Movie", "Name": "Dune", "UserData": {"PlaybackPositionTicks": 600}}])
    reply = asyncio.run(_toolbox(fake).run("jellyfin_play", {"title": "dune", "entity_id": "media_player.tv"}, "voice:speaker"))
    assert reply == "Playing Dune on the TV, from where it was left."
    played = _played(fake).url.params
    assert (played["playCommand"], played["itemIds"], played["startPositionTicks"]) == ("PlayNow", "m1", "600")
    assert not any(r.url.path.startswith("/api/services") for r in fake.seen)  # Jellyfin was already open


def test_a_show_opens_jellyfin_first_and_plays_the_next_episode(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_wait(seconds: float) -> None:
        pass

    monkeypatch.setattr(tools.asyncio, "sleep", no_wait)
    next_up = [{"Id": "e5", "Type": "Episode", "SeriesName": "Severance", "ParentIndexNumber": 2,
                "IndexNumber": 5, "Name": "Trojan's Horse"}]
    fake = FakeServers(False, [{"Id": "sr", "Type": "Series", "Name": "Severance"}], next_up)
    reply = asyncio.run(_toolbox(fake).run("jellyfin_play", {"title": "Severance", "entity_id": "media_player.tv"}, "app:me"))
    assert reply == "Playing Severance S2E5, Trojan's Horse on the TV."
    opened = next(r for r in fake.seen if r.url.path == "/api/services/media_player/select_source")
    assert json.loads(opened.content)["source"] == "Jellyfin"
    assert _played(fake).url.params["itemIds"] == "e5"


def test_a_show_with_nothing_up_next_starts_at_the_first_episode() -> None:
    fake = FakeServers(True, [{"Id": "sr", "Type": "Series", "Name": "Severance"}])
    reply = asyncio.run(_toolbox(fake).run("jellyfin_play", {"title": "Severance", "entity_id": "media_player.tv"}, "app:me"))
    assert reply == "Playing Severance S1E1, Good News on the TV."


def test_nothing_found_or_jellyfin_never_connecting_is_said_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError, match="nothing called Barbie"):
        asyncio.run(_toolbox(FakeServers(True, [])).run("jellyfin_play", {"title": "Barbie", "entity_id": "media_player.tv"}, "app:me"))

    async def no_wait(seconds: float) -> None:
        pass

    monkeypatch.setattr(tools.asyncio, "sleep", no_wait)
    stuck = FakeServers(False, [])  # the app opens, but no session ever shows up
    original = stuck.__call__

    def never(request: httpx.Request) -> httpx.Response:
        response = original(request)
        stuck.session_open = False
        return response

    http = httpx.AsyncClient(transport=httpx.MockTransport(never))
    with pytest.raises(ToolError, match="didn't connect"):
        asyncio.run(Toolbox(_cfg(jellyfin_key="key"), http, Store(":memory:")).run(
            "jellyfin_play", {"title": "Dune", "entity_id": "media_player.tv"}, "app:me"))
