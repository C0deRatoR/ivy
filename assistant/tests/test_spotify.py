import asyncio
import json
from pathlib import Path

import httpx
import pytest

from homebot.spotify import API, TOKEN_URL, Spotify
from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg

TRACK = {"type": "track", "uri": "spotify:track:t1", "name": "Blinding Lights", "artists": [{"name": "The Weeknd"}]}
OTHER = {"type": "track", "uri": "spotify:track:t2", "name": "Save Your Tears", "artists": [{"name": "The Weeknd"}]}
PLAYLIST = {"id": "p1", "uri": "spotify:playlist:p1", "name": "Workout", "items": {"total": 2}}
DEVICES = [{"id": "d1", "name": "k0de-laptop", "type": "Computer", "is_active": True, "volume_percent": 40},
           {"id": "d2", "name": "Pixel 8", "type": "Smartphone", "is_active": False},
           {"id": None, "name": "Restricted", "type": "Speaker"}]


class FakeSpotify:
    """Answers like Spotify's Web API and records every request. error: (status, body, headers) for player calls."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.refresh_token = "r2"
        self.error: tuple[int, dict[str, object], dict[str, str]] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, method = str(request.url).split("?")[0], request.method
        if url == TOKEN_URL:
            form = dict(x.split("=") for x in request.content.decode().split("&"))
            if form["refresh_token"] == "dead":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600, "refresh_token": self.refresh_token})
        assert request.headers["authorization"] == "Bearer at"
        if self.error and "/me/player" in url:
            status, body, headers = self.error
            return httpx.Response(status, json=body, headers=headers)
        if url == f"{API}/search":
            kind = request.url.params["type"]
            item = TRACK if kind == "track" else {"uri": f"spotify:{kind}:x", "name": request.url.params["q"].title()}
            return httpx.Response(200, json={f"{kind}s": {"items": [item]}})
        if url == f"{API}/me/player/devices":
            return httpx.Response(200, json={"devices": DEVICES})
        if url == f"{API}/me/player" and method == "GET":
            return httpx.Response(200, json={"is_playing": True, "item": TRACK, "device": DEVICES[0], "shuffle_state": False})
        if url == f"{API}/me/player/currently-playing":
            return httpx.Response(200, json={"item": TRACK})
        if url == f"{API}/me/playlists" and method == "GET":
            return httpx.Response(200, json={"items": [PLAYLIST, {"id": "p2", "uri": "spotify:playlist:p2", "name": "Workout Mix"}],
                                             "next": None})
        if url == f"{API}/playlists/p1/items" and method == "GET":
            return httpx.Response(200, json={"items": [{"item": TRACK}, {"item": OTHER}], "next": None})
        if url.startswith(f"{API}/playlists/p1/items") or url == f"{API}/me/playlists":
            return httpx.Response(201, json={"snapshot_id": "s"})
        if url.startswith(f"{API}/me/"):
            return httpx.Response(204)
        return httpx.Response(404, json={"error": {"status": 404, "message": "Not found."}})

    def sent(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == f"/v1{path}"]


@pytest.fixture
def spotify(tmp_path: Path) -> tuple[Toolbox, FakeSpotify, Path]:
    token = tmp_path / "spotify.json"
    token.write_text(json.dumps({"refresh_token": "r1"}))
    fake = FakeSpotify()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    toolbox = Toolbox(_cfg(), http, Store(":memory:"), spotify=Spotify("c" * 32, token, http))
    return toolbox, fake, token


def _run(toolbox: Toolbox, name: str, args: dict[str, object]) -> str:
    return asyncio.run(toolbox.run(name, args, "voice:speaker"))


def test_no_tools_without_a_client_id_or_a_login(tmp_path: Path) -> None:
    token = tmp_path / "spotify.json"
    assert Spotify("c" * 32, token, httpx.AsyncClient()).tools == []
    token.write_text("{}")
    assert Spotify("", token, httpx.AsyncClient()).tools == []
    assert not Spotify("", token, httpx.AsyncClient()).handles("spotify_play")
    assert len(Spotify("c" * 32, token, httpx.AsyncClient()).tools) == 8


def test_play_a_song_searches_and_plays_it(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    assert _run(toolbox, "spotify_play", {"query": "blinding lights", "type": "track"}) == "Playing Blinding Lights by The Weeknd."
    search = fake.sent("GET", "/search")[0].url.params
    assert (search["q"], search["type"], search["limit"]) == ("blinding lights", "track", "1")
    assert json.loads(fake.sent("PUT", "/me/player/play")[0].content) == {"uris": ["spotify:track:t1"]}


def test_my_playlist_plays_on_the_phone(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    assert _run(toolbox, "spotify_play", {"query": "workout", "type": "playlist", "device": "phone"}) == "Playing your playlist Workout."
    play = fake.sent("PUT", "/me/player/play")[0]
    assert play.url.params["device_id"] == "d2"
    assert json.loads(play.content) == {"context_uri": "spotify:playlist:p1"}
    assert not fake.sent("GET", "/search")  # the user's own playlist wins


def test_controls_and_transfer(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    _run(toolbox, "spotify_control", {"action": "volume", "volume_pct": 30})
    assert fake.sent("PUT", "/me/player/volume")[0].url.params["volume_percent"] == "30"
    _run(toolbox, "spotify_control", {"action": "transfer", "device": "laptop"})
    assert json.loads(fake.sent("PUT", "/me/player")[0].content) == {"device_ids": ["d1"], "play": True}
    with pytest.raises(ToolError, match="No Spotify device called “TV”.*k0de-laptop, Pixel 8$"):
        _run(toolbox, "spotify_control", {"action": "transfer", "device": "TV"})
    with pytest.raises(ToolError, match="volume_pct"):
        _run(toolbox, "spotify_control", {"action": "volume", "volume_pct": 300})


def test_status_says_what_plays_where(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, _, _ = spotify
    status = _run(toolbox, "spotify_status", {})
    assert status.startswith("Playing: Blinding Lights by The Weeknd on k0de-laptop (volume 40%, shuffle off)")
    assert "Pixel 8 (Smartphone)" in status and "Restricted" not in status


@pytest.mark.parametrize(("status", "body", "headers", "said"), [
    (404, {"error": {"status": 404, "message": "Player command failed: No active device found", "reason": "NO_ACTIVE_DEVICE"}},
     {}, "Open Spotify on the phone"),
    (403, {"error": {"status": 403, "message": "Premium required", "reason": "PREMIUM_REQUIRED"}}, {}, "Premium"),
    (429, {}, {"Retry-After": "7"}, "Try again in 7 seconds"),
])
def test_player_errors_are_said_plainly(
    spotify: tuple[Toolbox, FakeSpotify, Path], status: int, body: dict[str, object], headers: dict[str, str], said: str
) -> None:
    toolbox, fake, _ = spotify
    fake.error = (status, body, headers)
    with pytest.raises(ToolError, match=said):
        _run(toolbox, "spotify_control", {"action": "pause"})


def test_the_new_refresh_token_is_kept(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, _, token = spotify
    _run(toolbox, "spotify_control", {"action": "next"})
    assert json.loads(token.read_text()) == {"refresh_token": "r2"}
    assert token.stat().st_mode & 0o777 == 0o600


def test_an_expired_login_is_reported(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, _, token = spotify
    token.write_text(json.dumps({"refresh_token": "dead"}))
    assert toolbox.spotify is not None
    assert "python -m homebot.spotify login" in str(asyncio.run(toolbox.spotify.broken()))


def test_add_the_song_playing_now_or_searched_songs(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    assert _run(toolbox, "spotify_playlist_add", {"playlist": "workout"}) == "Added Blinding Lights by The Weeknd to “Workout”."
    assert json.loads(fake.sent("POST", "/playlists/p1/items")[0].content) == {"uris": ["spotify:track:t1"]}
    _run(toolbox, "spotify_playlist_add", {"playlist": "Workout", "songs": ["blinding lights", "blinding lights"]})
    assert len(fake.sent("GET", "/search")) == 2
    with pytest.raises(ToolError, match="Several playlists match “work”"):
        _run(toolbox, "spotify_playlist_add", {"playlist": "work"})
    with pytest.raises(ToolError, match="list of song names"):
        _run(toolbox, "spotify_playlist_add", {"playlist": "Workout", "songs": "blinding lights"})


def test_create_is_private_unless_asked(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    assert _run(toolbox, "spotify_playlist_create", {"name": "Road Trip"}) == "Created the playlist “Road Trip”."
    assert json.loads(fake.sent("POST", "/me/playlists")[0].content) == {"name": "Road Trip", "public": False}


def test_remove_and_delete_wait_for_a_yes(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, _, _ = spotify
    assert toolbox.needs_ok("spotify_playlist_remove") and toolbox.needs_ok("spotify_playlist_delete")
    assert not toolbox.needs_ok("spotify_playlist_add")
    assert toolbox.describe("spotify_playlist_remove", {"playlist": "Workout", "songs": ["Blinding Lights"]}) == (
        "Remove “Blinding Lights” from your Spotify playlist “Workout”")


def test_remove_takes_out_only_the_one_song_meant(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    with pytest.raises(ToolError, match="matches several songs.*Nothing was removed"):
        _run(toolbox, "spotify_playlist_remove", {"playlist": "Workout", "songs": ["weeknd"]})
    with pytest.raises(ToolError, match="no song matching “Hello”"):
        _run(toolbox, "spotify_playlist_remove", {"playlist": "Workout", "songs": ["Hello"]})
    assert not fake.sent("DELETE", "/playlists/p1/items")
    reply = _run(toolbox, "spotify_playlist_remove", {"playlist": "Workout", "songs": ["save your tears"]})
    assert reply == "Removed Save Your Tears by The Weeknd from “Workout”."
    assert json.loads(fake.sent("DELETE", "/playlists/p1/items")[0].content) == {"items": [{"uri": "spotify:track:t2"}]}


def test_delete_unfollows_the_playlist(spotify: tuple[Toolbox, FakeSpotify, Path]) -> None:
    toolbox, fake, _ = spotify
    assert _run(toolbox, "spotify_playlist_delete", {"playlist": "Workout"}) == "Deleted “Workout”."
    assert fake.sent("DELETE", "/me/library")[0].url.params["uris"] == "spotify:playlist:p1"


def test_a_song_named_title_then_artist_matches_its_title_by_artist() -> None:
    from homebot.spotify import songs_to_remove

    items = {"a": "Blinding Lights by The Weeknd", "b": "Save Your Tears by The Weeknd", "c": "Lights by Ellie Goulding"}
    # How the model names songs (the add tool's example is "Kesariya Arijit Singh"); seen live on Apple Music.
    assert songs_to_remove(items, ["Blinding Lights The Weeknd"], "Mix") == {"a": "Blinding Lights by The Weeknd"}
    with pytest.raises(ToolError, match="matches several songs"):
        songs_to_remove(items, ["Lights"], "Mix")  # still only ever the one song the user can mean
