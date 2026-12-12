"""Spotify through its Web API: playback on any device with Spotify open, and the user's playlists.

Log in once from a machine with a browser (`python -m homebot.spotify login <client id>`), using a
Spotify developer app whose redirect URI is http://127.0.0.1:8765/callback. That writes spotify.json
next to the other connector tokens; on the server Ivy refreshes the access token herself.
Only endpoints that development-mode apps still get after Spotify's February 2026 changes are used.
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from openai.types.chat import ChatCompletionToolParam

from .tools import ToolError, _optional, _text, _tool

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
    "user-library-read",
)
KINDS = ("track", "album", "artist", "playlist")
CONTROLS = ("play", "pause", "next", "previous", "volume", "shuffle_on", "shuffle_off", "transfer")
PAGE = 50  # Spotify's largest page for playlists and their items
MAX_PLAYLISTS = 200
MAX_PLAYLIST_ITEMS = 1000  # read when matching songs to remove
MAX_SONGS = 20  # per add or remove
RELOGIN = "Log in again from the laptop: python -m homebot.spotify login <client id> (see the README)."

TOOLS: list[ChatCompletionToolParam] = [
    _tool("spotify_status", "What's playing on Spotify and where, and the devices Spotify can play on now."),
    _tool(
        "spotify_control",
        "Control Spotify: play (resume), pause, next, previous, volume (with volume_pct), shuffle_on, "
        "shuffle_off, or transfer playback to a device (phone, laptop, TV, or a name from spotify_status).",
        {
            "action": {"type": "string", "enum": list(CONTROLS)},
            "volume_pct": {"type": "integer", "description": "0 to 100, for volume"},
            "device": {"type": "string", "description": "For transfer, or to act on a device that isn't the active one"},
        },
        optional=("volume_pct", "device"),
    ),
    _tool(
        "spotify_play",
        "Search Spotify and play the best match. A playlist is looked for among the user's own first.",
        {
            "query": {"type": "string", "description": "e.g. 'Blinding Lights The Weeknd' or 'Workout'"},
            "type": {"type": "string", "enum": list(KINDS)},
            "device": {"type": "string", "description": "Where to play; leave out for the active device"},
        },
        optional=("device",),
    ),
    _tool("spotify_playlists", "List the user's Spotify playlists."),
    _tool(
        "spotify_playlist_create",
        "Create a Spotify playlist for the user (private unless asked otherwise).",
        {"name": {"type": "string"}, "description": {"type": "string"}, "public": {"type": "boolean"}},
        optional=("description", "public"),
    ),
    _tool(
        "spotify_playlist_add",
        "Add songs to one of the user's Spotify playlists. Each song is searched for; leave songs out to "
        "add the song playing now.",
        {
            "playlist": {"type": "string", "description": "The playlist's name"},
            "songs": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['Levitating Dua Lipa']"},
        },
        optional=("songs",),
    ),
    _tool(
        "spotify_playlist_remove",
        "Remove songs from one of the user's Spotify playlists, matched by title (and artist).",
        {"playlist": {"type": "string"}, "songs": {"type": "array", "items": {"type": "string"}}},
    ),
    _tool("spotify_playlist_delete", "Delete one of the user's Spotify playlists.", {"playlist": {"type": "string"}}),
]
TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOLS)
NEEDS_OK = frozenset({"spotify_playlist_remove", "spotify_playlist_delete"})


def _label(item: dict[str, Any]) -> str:
    """'Blinding Lights by The Weeknd', for a track, album, artist, playlist or podcast episode."""
    artists = ", ".join(a["name"] for a in item.get("artists") or [])
    by = artists or (item.get("show") or {}).get("name")
    return f"{item['name']} by {by}" if by else item["name"]


def _songs(args: dict[str, object], required: bool) -> list[str]:
    raw = args.get("songs")
    if raw is None and not required:
        return []
    if not isinstance(raw, list) or not all(isinstance(s, str) and s.strip() for s in raw) or not raw and required:
        raise ToolError("'songs' must be a list of song names")
    if len(raw) > MAX_SONGS:
        raise ToolError(f"At most {MAX_SONGS} songs at a time")
    return [s.strip() for s in raw]


def pick_playlist(playlists: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    """One playlist by name: an exact name, else the one whose name contains it."""
    key = wanted.strip().casefold()
    matches = [p for p in playlists if p["name"].casefold() == key] or [p for p in playlists if key in p["name"].casefold()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ToolError(f"There's no playlist called “{wanted}”")
    raise ToolError(f"Several playlists match “{wanted}”: {', '.join(p['name'] for p in matches[:10])}. Which one?")


def songs_to_remove(items: dict[str, str], songs: list[str], playlist: str) -> dict[str, str]:
    """The playlist's items (id -> 'Title by Artist') that the user's song names mean, one each."""
    remove: dict[str, str] = {}
    for song in songs:
        # "Blinding Lights The Weeknd" (how the model names songs) means "Blinding Lights by The Weeknd".
        words = set(re.findall(r"\w+", song.casefold()))
        hits = {key: label for key, label in items.items()
                if song.casefold() in label.casefold() or words <= set(re.findall(r"\w+", label.casefold()))}
        if not hits:
            raise ToolError(f"“{playlist}” has no song matching “{song}”. Nothing was removed")
        if len(hits) > 1:
            # The user confirmed the words they said; only ever remove the one song they can mean.
            raise ToolError(f"“{song}” matches several songs: {'; '.join(list(hits.values())[:10])}. Nothing was removed")
        remove |= hits
    return remove


class Spotify:
    """The Spotify account logged in to [token_file], when SPOTIFY_CLIENT_ID is set and the file exists."""

    def __init__(self, client_id: str, token_file: Path, http: httpx.AsyncClient) -> None:
        self.client_id = client_id
        self.token_file = token_file
        self.http = http
        self._access: tuple[str, float] | None = None  # token, expiry
        # Every refresh hands out a new refresh token and retires the old one: one refresh at a time.
        self._refreshing = asyncio.Lock()

    def _ready(self) -> bool:
        return bool(self.client_id) and self.token_file.exists()

    @property
    def tools(self) -> list[ChatCompletionToolParam]:
        return TOOLS if self._ready() else []

    def handles(self, name: str) -> bool:
        return name in TOOL_NAMES and self._ready()

    def needs_ok(self, name: str) -> bool:
        return name in NEEDS_OK

    def describe(self, name: str, args: dict[str, object]) -> str:
        match name:
            case "spotify_playlist_remove":
                songs = args.get("songs") if isinstance(args.get("songs"), list) else []
                titles = ", ".join(f"“{s}”" for s in songs)  # type: ignore[union-attr]
                return f"Remove {titles} from your Spotify playlist “{args.get('playlist')}”"
            case "spotify_playlist_delete":
                return f"Delete your Spotify playlist “{args.get('playlist')}”"
            case _:
                return f"{name} {json.dumps(args)}"

    async def broken(self) -> str | None:
        """Why the login stopped working, or None while it works (or isn't set up)."""
        if not self._ready():
            return None
        try:
            await self._token()
        except ToolError as e:
            return str(e)
        except httpx.HTTPError:
            return None  # Spotify unreachable for a moment isn't a broken login
        return None

    async def call(self, name: str, args: dict[str, object]) -> str:
        match name:
            case "spotify_status":
                return await self._status()
            case "spotify_control":
                volume = _optional(args, "volume_pct", int)
                device = _optional(args, "device", str)
                return await self._control(_text(args, "action"), None if volume is None else int(str(volume)), device)
            case "spotify_play":
                kind = _text(args, "type")
                if kind not in KINDS:
                    raise ToolError(f"'type' must be one of {', '.join(KINDS)}")
                return await self._play(_text(args, "query"), kind, _optional(args, "device", str))
            case "spotify_playlists":
                found = [{"name": p["name"], "songs": (p.get("items") or {}).get("total")} for p in await self._playlists()]
                return json.dumps(found, ensure_ascii=False) if found else "No playlists."
            case "spotify_playlist_create":
                body: dict[str, object] = {"name": _text(args, "name"), "public": _optional(args, "public", bool) is True}
                if description := _optional(args, "description", str):
                    body["description"] = description
                await self._request("POST", f"{API}/me/playlists", json=body)
                return f"Created the playlist “{body['name']}”."
            case "spotify_playlist_add":
                return await self._add(_text(args, "playlist"), _songs(args, required=False))
            case "spotify_playlist_remove":
                return await self._remove(_text(args, "playlist"), _songs(args, required=True))
            case "spotify_playlist_delete":
                playlist = await self._playlist(_text(args, "playlist"))
                # Spotify has no real delete: unfollowing your own playlist removes it from your library.
                await self._request("DELETE", f"{API}/me/library", params={"uris": playlist["uri"]})
                return f"Deleted “{playlist['name']}”."
            case _:
                raise ToolError(f"Unknown tool {name}")

    # Playback

    async def _status(self) -> str:
        now = await self._request("GET", f"{API}/me/player")
        devices = await self._devices()
        if item := now.get("item"):
            device = now.get("device") or {}
            state = "Playing" if now.get("is_playing") else "Paused"
            line = (f"{state}: {_label(item)} on {device.get('name')} (volume {device.get('volume_percent')}%, "
                    f"shuffle {'on' if now.get('shuffle_state') else 'off'})")
        else:
            line = "Nothing is playing on Spotify."
        listed = ", ".join(f"{d['name']} ({d['type']}{', active' if d.get('is_active') else ''})" for d in devices)
        return f"{line}\nDevices: {listed or 'none: Spotify must be open on the phone, laptop or TV'}"

    async def _control(self, action: str, volume: int | None, device: str | None) -> str:
        params = {"device_id": await self._device_id(device)} if device else {}
        match action:
            case "play":
                await self._request("PUT", f"{API}/me/player/play", params=params)
            case "pause":
                await self._request("PUT", f"{API}/me/player/pause", params=params)
            case "next" | "previous":
                await self._request("POST", f"{API}/me/player/{action}", params=params)
            case "volume":
                if volume is None or not 0 <= volume <= 100:
                    raise ToolError("'volume_pct' must be 0 to 100")
                await self._request("PUT", f"{API}/me/player/volume", params=params | {"volume_percent": volume})
            case "shuffle_on" | "shuffle_off":
                state = "true" if action == "shuffle_on" else "false"
                await self._request("PUT", f"{API}/me/player/shuffle", params=params | {"state": state})
            case "transfer":
                if not device:
                    raise ToolError("'device' is needed for transfer")
                await self._request("PUT", f"{API}/me/player", json={"device_ids": [params["device_id"]], "play": True})
            case _:
                raise ToolError(f"'action' must be one of {', '.join(CONTROLS)}")
        return "Done."

    async def _play(self, query: str, kind: str, device: str | None) -> str:
        mine = [p for p in await self._playlists() if p["name"].casefold() == query.casefold()] if kind == "playlist" else []
        uri, label = (mine[0]["uri"], f"your playlist {mine[0]['name']}") if mine else await self._search(query, kind)
        params = {"device_id": await self._device_id(device)} if device else {}
        body = {"uris": [uri]} if kind == "track" else {"context_uri": uri}
        await self._request("PUT", f"{API}/me/player/play", params=params, json=body)
        return f"Playing {label}."

    async def _search(self, query: str, kind: str) -> tuple[str, str]:
        """The best match's URI and a label to say."""
        found = await self._request("GET", f"{API}/search", params={"q": query, "type": kind, "limit": 1})
        items = [i for i in (found.get(f"{kind}s") or {}).get("items") or [] if i]
        if not items:
            raise ToolError(f"Spotify found no {kind} for “{query}”")
        return items[0]["uri"], _label(items[0])

    async def _devices(self) -> list[dict[str, Any]]:
        listed = (await self._request("GET", f"{API}/me/player/devices")).get("devices") or []
        return [d for d in listed if d.get("id")]  # restricted devices have no id and can't be controlled

    async def _device_id(self, wanted: str) -> str:
        devices = await self._devices()
        key = wanted.strip().casefold()
        kind = {"laptop": "computer", "pc": "computer", "phone": "smartphone", "mobile": "smartphone"}.get(key, key)
        for d in devices:
            if key in d["name"].casefold() or kind == d["type"].casefold():
                return str(d["id"])
        names = ", ".join(d["name"] for d in devices) or "none"
        raise ToolError(f"No Spotify device called “{wanted}”. Open Spotify there first. Devices now: {names}")

    # Playlists

    async def _playlists(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for offset in range(0, MAX_PLAYLISTS, PAGE):
            page = await self._request("GET", f"{API}/me/playlists", params={"limit": PAGE, "offset": offset})
            found += [p for p in page.get("items") or [] if p]
            if not page.get("next"):
                break
        return found

    async def _playlist(self, wanted: str) -> dict[str, Any]:
        return pick_playlist(await self._playlists(), wanted)

    async def _add(self, name: str, songs: list[str]) -> str:
        playlist = await self._playlist(name)
        if songs:
            found = [await self._search(song, "track") for song in songs]
        else:
            now = await self._request("GET", f"{API}/me/player/currently-playing")
            item = now.get("item")
            if not item or item.get("type") != "track":
                raise ToolError("No song is playing on Spotify; say which songs to add")
            found = [(item["uri"], _label(item))]
        await self._request("POST", f"{API}/playlists/{playlist['id']}/items", json={"uris": [uri for uri, _ in found]})
        return f"Added {', '.join(label for _, label in found)} to “{playlist['name']}”."

    async def _remove(self, name: str, songs: list[str]) -> str:
        playlist = await self._playlist(name)
        items: dict[str, str] = {}  # uri -> label, for each song in the playlist
        for offset in range(0, MAX_PLAYLIST_ITEMS, PAGE):
            page = await self._request(
                "GET", f"{API}/playlists/{playlist['id']}/items", params={"limit": PAGE, "offset": offset}
            )
            items |= {e["item"]["uri"]: _label(e["item"]) for e in page.get("items") or [] if e and e.get("item")}
            if not page.get("next"):
                break
        remove = songs_to_remove(items, songs, playlist["name"])
        await self._request(
            "DELETE", f"{API}/playlists/{playlist['id']}/items", json={"items": [{"uri": u} for u in remove]}
        )
        return f"Removed {', '.join(remove.values())} from “{playlist['name']}”."

    # HTTP

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        response = await self.http.request(method, url, headers={"Authorization": f"Bearer {await self._token()}"}, **kwargs)
        if not response.is_success:
            self._fail(response)
        return response.json() if response.content else {}

    def _fail(self, response: httpx.Response) -> None:
        """Turn Spotify's error into words the user can act on."""
        try:
            error = response.json().get("error")
        except ValueError:
            error = None
        message = str(error.get("message", "")) if isinstance(error, dict) else ""
        reason = str(error.get("reason", "")) if isinstance(error, dict) else ""
        code = response.status_code
        if code == 401:
            self._access = None
            raise ToolError(f"Spotify didn't accept Ivy's login. Try again; if it keeps failing: {RELOGIN}")
        if code == 429:
            wait = response.headers.get("Retry-After", "")
            raise ToolError(f"Spotify is rate limiting Ivy. Try again in {wait if wait.isdigit() else 'a few'} seconds")
        if reason == "NO_ACTIVE_DEVICE" or "no active device" in message.lower():
            raise ToolError("No Spotify device is active. Open Spotify on the phone, laptop or TV, or name a device")
        if reason == "PREMIUM_REQUIRED":
            raise ToolError("That needs Spotify Premium on the logged-in account")
        if code in (400, 403, 404):
            raise ToolError(f"Spotify refused: {message[:200] or f'HTTP {code}'}")
        response.raise_for_status()

    async def _token(self) -> str:
        async with self._refreshing:
            if self._access and self._access[1] > time.time() + 60:
                return self._access[0]
            saved = json.loads(self.token_file.read_text())
            response = await self.http.post(
                TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": saved["refresh_token"], "client_id": self.client_id},
            )
            if response.status_code in (400, 401):  # invalid_grant: revoked, expired or another client id
                raise ToolError(f"The Spotify login has expired. {RELOGIN}")
            response.raise_for_status()
            token = response.json()
            if token.get("refresh_token") and token["refresh_token"] != saved["refresh_token"]:
                _save(self.token_file, saved | {"refresh_token": token["refresh_token"]})
            self._access = (token["access_token"], time.time() + int(token.get("expires_in", 3600)))
            return self._access[0]


def _save(path: Path, data: dict[str, object]) -> None:
    """Replace the token file in one step: a crash mid-write must not lose the only refresh token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.touch(mode=0o600, exist_ok=True)
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


# --- one-time login, run on a machine with a browser -------------------------------------------


async def login(client_id: str, token_file: Path) -> None:
    from .connectors import REDIRECT_URI, _serve_callback

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    loop = asyncio.get_running_loop()
    callback = loop.create_future()
    _serve_callback(loop, callback)
    url = AUTH_URL + "?" + urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": " ".join(SCOPES),
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
    })
    print(f"\nLog in here if the browser didn't open:\n{url}\n")
    webbrowser.open(url)
    result = await callback
    if result.state != state:
        sys.exit("Login failed: the reply didn't match this login attempt.")
    async with httpx.AsyncClient(timeout=20) as http:
        response = await http.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": result.code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
    if not response.is_success:
        sys.exit(f"Spotify refused the login: {response.text[:300]}")
    _save(token_file, {"refresh_token": response.json()["refresh_token"]})
    print(f"Logged in to Spotify. Token saved to {token_file}")


if __name__ == "__main__":
    client = sys.argv[2] if len(sys.argv) == 3 else os.environ.get("SPOTIFY_CLIENT_ID", "")
    if len(sys.argv) not in (2, 3) or sys.argv[1] != "login" or not client:
        sys.exit("usage: python -m homebot.spotify login <client id>")
    # Outside the repo: this is a login token.
    asyncio.run(login(client, Path.home() / ".config" / "ivy" / "connectors" / "spotify.json"))
