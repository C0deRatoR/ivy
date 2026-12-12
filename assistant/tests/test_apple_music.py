import asyncio
import base64
import json

import httpx
import pytest

from homebot.apple_music import AMP, ORIGIN, WEB_PLAYER, AppleMusic
from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg


def _jwt(exp: int) -> str:
    def part(data: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")

    return f"{part({'typ': 'JWT', 'alg': 'ES256'})}.{part({'iss': 'AMPWebPlay', 'exp': exp})}.c2ln"


WEB_TOKEN = _jwt(4_000_000_000)
SONG = {"id": "1635014240", "attributes": {"name": "Kesariya", "artistName": "Arijit Singh"}}


class FakeApple:
    """The web player's page and amp-api, recording every request. user_ok=False: the cookie has expired."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.user_ok = True
        self.playlist_tracks = [{"id": "i.1", "attributes": {"name": "Kesariya", "artistName": "Arijit Singh"}},
                                {"id": "i.2", "attributes": {"name": "Tum Hi Ho", "artistName": "Arijit Singh"}}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, method = str(request.url).split("?")[0], request.method
        if url == WEB_PLAYER:
            return httpx.Response(301, headers={"Location": f"{ORIGIN}/us/new"})
        if url == f"{ORIGIN}/us/new":
            return httpx.Response(200, text='<script src="/assets/index~B8RKPfmaCI.js"></script>')
        if url == f"{ORIGIN}/assets/index~B8RKPfmaCI.js":
            return httpx.Response(200, text=f'x="{WEB_TOKEN}";')
        assert request.headers["authorization"] == f"Bearer {WEB_TOKEN}"
        assert request.headers["origin"] == ORIGIN
        if not self.user_ok:
            return httpx.Response(403, json={"errors": [{"status": "403"}]})
        assert request.headers["music-user-token"] == "cookie-value-123456789"
        if url == f"{AMP}/v1/me/storefront":
            return httpx.Response(200, json={"data": [{"id": "in"}]})
        if url == f"{AMP}/v1/catalog/in/search":
            return httpx.Response(200, json={"results": {"songs": {"data": [SONG]}}})
        if url == f"{AMP}/v1/me/library/playlists" and method == "GET":
            return httpx.Response(200, json={"data": [{"id": "p.ivy", "attributes": {"name": "Road Trip", "canEdit": True}},
                                                      {"id": "p.app", "attributes": {"name": "Made In The App"}},
                                                      {"id": "p.fav", "attributes": {"name": "Favourite Songs", "canEdit": False}}]})
        if url == f"{AMP}/v1/me/library/playlists":
            return httpx.Response(201, json={"data": [{"id": "p.new"}]})
        if url == f"{AMP}/v1/me/library/playlists/p.app/tracks" and method != "GET":
            return httpx.Response(500, json={"errors": [{"title": "Unable to update tracks"}]})
        if url == f"{AMP}/v1/me/library/playlists/p.ivy/tracks" and method == "GET":
            return httpx.Response(200, json={"data": self.playlist_tracks}) if self.playlist_tracks else httpx.Response(404)
        if url in (f"{AMP}/v1/me/library/playlists/p.ivy/tracks", f"{AMP}/v1/me/library/playlists/p.new/tracks"):
            return httpx.Response(204)
        return httpx.Response(404)

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and str(r.url).split("?")[0] == AMP + path]


@pytest.fixture
def apple() -> tuple[Toolbox, FakeApple]:
    fake = FakeApple()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return Toolbox(_cfg(), http, Store(":memory:"), apple_music=AppleMusic("cookie-value-123456789", http)), fake


def _run(toolbox: Toolbox, name: str, args: dict[str, object]) -> str:
    return asyncio.run(toolbox.run(name, args, "app:me"))


def test_no_tools_without_the_cookie() -> None:
    assert AppleMusic("", httpx.AsyncClient()).tools == []
    assert not AppleMusic("", httpx.AsyncClient()).handles("apple_music_search")


def test_search_uses_the_web_players_token_and_the_accounts_country(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    assert _run(toolbox, "apple_music_search", {"query": "kesariya"}) == "Kesariya by Arijit Singh"
    _run(toolbox, "apple_music_search", {"query": "tum hi ho"})
    search = fake.sent("GET", "/v1/catalog/in/search")[0].url.params
    assert (search["term"], search["types"]) == ("kesariya", "songs")
    # The page and the storefront are read once, not per request.
    assert sum(str(r.url).startswith(ORIGIN) for r in fake.requests) == 3  # redirect, page, script
    assert len(fake.sent("GET", "/v1/me/storefront")) == 1


def test_create_and_add_to_a_playlist(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    assert _run(toolbox, "apple_music_playlist_create", {"name": "Workout"}) == "Created the playlist “Workout”."
    assert json.loads(fake.sent("POST", "/v1/me/library/playlists")[0].content) == {"attributes": {"name": "Workout"}}
    reply = _run(toolbox, "apple_music_playlist_add", {"playlist": "road trip", "songs": ["Kesariya"]})
    assert reply == "Added Kesariya by Arijit Singh to “Road Trip”."
    added = fake.sent("POST", "/v1/me/library/playlists/p.ivy/tracks")[0]
    assert json.loads(added.content) == {"data": [{"id": "1635014240", "type": "songs"}]}


def test_a_change_apple_refuses_is_reported(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, _ = apple
    with pytest.raises(ToolError, match="refused to change “Made In The App”"):
        _run(toolbox, "apple_music_playlist_add", {"playlist": "made in the app", "songs": ["Kesariya"]})


def test_a_playlist_apple_marks_read_only_is_left_alone(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    listed = _run(toolbox, "apple_music_playlists", {})
    assert listed.endswith("Apple doesn't let these be changed: Favourite Songs")
    for tool in ("apple_music_playlist_add", "apple_music_playlist_remove"):
        with pytest.raises(ToolError, match="doesn't let “Favourite Songs” be changed. Nothing was changed"):
            _run(toolbox, tool, {"playlist": "favourite songs", "songs": ["Kesariya"]})
    assert not [r for r in fake.requests if "p.fav" in str(r.url)]  # not even tried


def test_remove_waits_for_a_yes_and_takes_out_only_that_song(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    assert toolbox.needs_ok("apple_music_playlist_remove") and not toolbox.needs_ok("apple_music_playlist_add")
    assert toolbox.describe("apple_music_playlist_remove", {"playlist": "Road Trip", "songs": ["Kesariya"]}) == (
        "Remove “Kesariya” from your Apple Music playlist “Road Trip”")
    with pytest.raises(ToolError, match="matches several songs"):
        _run(toolbox, "apple_music_playlist_remove", {"playlist": "Road Trip", "songs": ["arijit"]})
    reply = _run(toolbox, "apple_music_playlist_remove", {"playlist": "Road Trip", "songs": ["tum hi ho"]})
    assert reply == "Removed Tum Hi Ho by Arijit Singh from “Road Trip”."
    [removed] = fake.sent("DELETE", "/v1/me/library/playlists/p.ivy/tracks")
    assert dict(removed.url.params) == {"ids[library-songs]": "i.2", "mode": "all"}
    fake.playlist_tracks = []  # Apple answers an empty playlist with 404
    with pytest.raises(ToolError, match="no song matching"):
        _run(toolbox, "apple_music_playlist_remove", {"playlist": "Road Trip", "songs": ["Kesariya"]})


def test_an_expired_cookie_says_how_to_fix_it(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    fake.user_ok = False
    with pytest.raises(ToolError, match="copy a fresh media-user-token.*private API"):
        _run(toolbox, "apple_music_playlists", {})
    assert toolbox.apple_music is not None
    assert "APPLE_MUSIC_USER_TOKEN" in str(asyncio.run(toolbox.apple_music.broken()))
    fake.user_ok = True
    assert asyncio.run(toolbox.apple_music.broken()) is None


def test_a_changed_web_player_is_reported() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html></html>")))
    with pytest.raises(ToolError, match="web player's token: it has probably changed"):
        asyncio.run(AppleMusic("cookie-value-123456789", http).call("apple_music_playlists", {}))


def test_a_new_playlist_takes_songs_before_apple_lists_it(apple: tuple[Toolbox, FakeApple]) -> None:
    toolbox, fake = apple
    # Seen live: the new playlist is missing from Apple's list for a few seconds after it's made.
    _run(toolbox, "apple_music_playlist_create", {"name": "Gym"})
    assert _run(toolbox, "apple_music_playlist_add", {"playlist": "gym", "songs": ["Kesariya"]}) == (
        "Added Kesariya by Arijit Singh to “Gym”.")
    assert fake.sent("POST", "/v1/me/library/playlists/p.new/tracks")
