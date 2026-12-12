"""Apple Music playlists through the user's own web-player session (unofficial).

There is no free official API for a user's library, so this makes the same requests the web player
at music.apple.com makes, to amp-api.music.apple.com: with the public token the web player embeds
(read from its page, like a browser does) and the user's media-user-token cookie
(APPLE_MUSIC_USER_TOKEN, copied by hand from the browser). Apple doesn't document any of it and can
change it at any time. Apple marks each playlist editable or not (canEdit): the user's own ones are,
while some (like Favourite Songs) aren't, and Apple answers changes to those with HTTP 500.
"""

import base64
import json
import re
import time
from typing import Any

import httpx
from openai.types.chat import ChatCompletionToolParam

from .spotify import _songs, pick_playlist, songs_to_remove
from .tools import ToolError, _optional, _text, _tool

AMP = "https://amp-api.music.apple.com"
ORIGIN = "https://music.apple.com"
WEB_PLAYER = "https://music.apple.com/us/browse"
BUNDLE = re.compile(r"/assets/index[~-][A-Za-z0-9_-]+\.js")
# The web player's own developer token: a JWT issued by "AMPWebPlay".
WEB_TOKEN = re.compile(r"eyJ0eXAiOiJKV1Q[A-Za-z0-9_-]+\.eyJpc3MiOiJBTVBXZWJQbGF5[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"}
PAGE = 100
MAX_PLAYLISTS = 300
MAX_PLAYLIST_SONGS = 1000
SEARCH_RESULTS = 5
UNOFFICIAL = "Ivy reaches Apple Music through its web player's private API, which Apple can change at any time."
NEW_COOKIE = "copy a fresh media-user-token from music.apple.com into APPLE_MUSIC_USER_TOKEN (see the README)"

TOOLS: list[ChatCompletionToolParam] = [
    _tool("apple_music_playlists", "List the user's Apple Music playlists."),
    _tool("apple_music_search", "Search the Apple Music catalog for songs.", {"query": {"type": "string"}}),
    _tool(
        "apple_music_playlist_create",
        "Create an Apple Music playlist for the user.",
        {"name": {"type": "string"}, "description": {"type": "string"}},
        optional=("description",),
    ),
    _tool(
        "apple_music_playlist_add",
        "Add songs to one of the user's Apple Music playlists; each is searched for.",
        {
            "playlist": {"type": "string", "description": "The playlist's name"},
            "songs": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['Kesariya Arijit Singh']"},
        },
    ),
    _tool(
        "apple_music_playlist_remove",
        "Remove songs from one of the user's Apple Music playlists, matched by title (and artist).",
        {"playlist": {"type": "string"}, "songs": {"type": "array", "items": {"type": "string"}}},
    ),
]
TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOLS)
NEEDS_OK = frozenset({"apple_music_playlist_remove"})


def _label(song: dict[str, Any]) -> str:
    attributes = song.get("attributes") or {}
    name = attributes.get("name", "?")
    return f"{name} by {attributes['artistName']}" if attributes.get("artistName") else name


def _expiry(token: str) -> float:
    """When a JWT expires (its exp claim). Read, not verified: Apple checks it, Ivy only plans around it."""
    payload = token.split(".")[1]
    return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])


def _editable(playlist: dict[str, Any]) -> dict[str, Any]:
    if not playlist["editable"]:
        raise ToolError(f"Apple Music doesn't let “{playlist['name']}” be changed. Nothing was changed")
    return playlist


class AppleMusic:
    """The Apple Music account whose web-player cookie is [user_token]; no tools when it's empty."""

    def __init__(self, user_token: str, http: httpx.AsyncClient) -> None:
        self.user_token = user_token
        self.http = http
        self._web_token: tuple[str, float] | None = None  # token, expiry
        self._storefront: str | None = None  # the account's country, e.g. "in"
        # Apple lists a new playlist only seconds later, and Ivy adds songs to it straight away.
        self._created: list[dict[str, Any]] = []

    @property
    def tools(self) -> list[ChatCompletionToolParam]:
        return TOOLS if self.user_token else []

    def handles(self, name: str) -> bool:
        return name in TOOL_NAMES and bool(self.user_token)

    def needs_ok(self, name: str) -> bool:
        return name in NEEDS_OK

    def describe(self, name: str, args: dict[str, object]) -> str:
        if name == "apple_music_playlist_remove":
            songs = args.get("songs") if isinstance(args.get("songs"), list) else []
            titles = ", ".join(f"“{s}”" for s in songs)  # type: ignore[union-attr]
            return f"Remove {titles} from your Apple Music playlist “{args.get('playlist')}”"
        return f"{name} {json.dumps(args)}"

    async def broken(self) -> str | None:
        """Why the session stopped working, or None while it works (or isn't set up)."""
        if not self.user_token:
            return None
        try:
            await self._request("GET", "/v1/me/storefront")
        except ToolError as e:
            return str(e) if "media-user-token" in str(e) else None  # only an expired cookie is the user's to fix
        except httpx.HTTPError:
            return None
        return None

    async def call(self, name: str, args: dict[str, object]) -> str:
        match name:
            case "apple_music_playlists":
                playlists = await self._playlists()
                if not playlists:
                    return "No playlists."
                locked = [p["name"] for p in playlists if not p["editable"]]
                listed = json.dumps([p["name"] for p in playlists], ensure_ascii=False)
                return listed + (f"\nApple doesn't let these be changed: {', '.join(locked)}" if locked else "")
            case "apple_music_search":
                found = await self._search(_text(args, "query"), SEARCH_RESULTS)
                return "\n".join(_label(s) for s in found) or "Nothing found."
            case "apple_music_playlist_create":
                attributes = {"name": _text(args, "name")}
                if description := _optional(args, "description", str):
                    attributes["description"] = str(description)
                made = await self._request("POST", "/v1/me/library/playlists", json={"attributes": attributes})
                self._created += [{"id": p["id"], "name": attributes["name"], "editable": True}
                                  for p in made.get("data") or [] if p.get("id")]
                return f"Created the playlist “{attributes['name']}”."
            case "apple_music_playlist_add":
                return await self._add(_text(args, "playlist"), _songs(args, required=True))
            case "apple_music_playlist_remove":
                return await self._remove(_text(args, "playlist"), _songs(args, required=True))
            case _:
                raise ToolError(f"Unknown tool {name}")

    async def _playlists(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for offset in range(0, MAX_PLAYLISTS, PAGE):
            page = await self._request("GET", "/v1/me/library/playlists", params={"limit": PAGE, "offset": offset})
            for p in page.get("data") or []:
                attributes = p.get("attributes") or {}
                found.append({"id": p["id"], "name": attributes.get("name", ""), "editable": attributes.get("canEdit", True)})
            if not page.get("next"):
                break
        listed = {p["id"] for p in found}
        return found + [p for p in self._created if p["id"] not in listed]

    async def _search(self, query: str, limit: int) -> list[dict[str, Any]]:
        if self._storefront is None:
            listed = (await self._request("GET", "/v1/me/storefront")).get("data") or [{}]
            self._storefront = str(listed[0].get("id") or "us")
        found = await self._request(
            "GET", f"/v1/catalog/{self._storefront}/search", params={"term": query, "types": "songs", "limit": limit}
        )
        return ((found.get("results") or {}).get("songs") or {}).get("data") or []

    async def _add(self, name: str, songs: list[str]) -> str:
        playlist = _editable(pick_playlist(await self._playlists(), name))
        found = []
        for song in songs:
            hits = await self._search(song, 1)
            if not hits:
                raise ToolError(f"Apple Music found no song for “{song}”. Nothing was added")
            found.append(hits[0])
        await self._request(
            "POST", f"/v1/me/library/playlists/{playlist['id']}/tracks",
            json={"data": [{"id": s["id"], "type": "songs"} for s in found]}, playlist=playlist["name"],
        )
        return f"Added {', '.join(_label(s) for s in found)} to “{playlist['name']}”."

    async def _remove(self, name: str, songs: list[str]) -> str:
        playlist = _editable(pick_playlist(await self._playlists(), name))
        items: dict[str, str] = {}  # the song's id within the library -> label
        for offset in range(0, MAX_PLAYLIST_SONGS, PAGE):
            page = await self._request(
                "GET", f"/v1/me/library/playlists/{playlist['id']}/tracks", params={"limit": PAGE, "offset": offset},
                empty_ok=True,
            )
            items |= {s["id"]: _label(s) for s in page.get("data") or []}
            if not page.get("next"):
                break
        remove = songs_to_remove(items, songs, playlist["name"])
        # One request per song: the web player's own remove call takes one id.
        for song_id in remove:
            await self._request(
                "DELETE", f"/v1/me/library/playlists/{playlist['id']}/tracks",
                params={"ids[library-songs]": song_id, "mode": "all"}, playlist=playlist["name"],
            )
        return f"Removed {', '.join(remove.values())} from “{playlist['name']}”."

    # HTTP

    async def _request(
        self, method: str, path: str, playlist: str = "", empty_ok: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {await self._token()}", "Music-User-Token": self.user_token, "Origin": ORIGIN}
        response = await self.http.request(method, AMP + path, headers=headers, **kwargs)
        if response.status_code == 404 and empty_ok:
            return {}  # Apple answers an empty playlist's songs with 404
        if response.status_code == 401:  # the web player's token; 403 is the user's cookie
            self._web_token = None  # Apple may have rotated it: the next call reads the new one
            raise ToolError(f"Apple Music refused the web player's token. Try again. {UNOFFICIAL}")
        if response.status_code == 403:
            raise ToolError(f"Apple Music didn't accept your session: {NEW_COOKIE}. {UNOFFICIAL}")
        if response.status_code == 429:
            raise ToolError("Apple Music is rate limiting Ivy. Try again later (it can take up to an hour)")
        if response.status_code == 500 and playlist:
            raise ToolError(f"Apple Music refused to change “{playlist}”")
        if response.status_code == 404:
            raise ToolError("Apple Music says that doesn't exist")
        if not response.is_success:
            raise ToolError(f"Apple Music answered HTTP {response.status_code}. {UNOFFICIAL}")
        return response.json() if response.content else {}

    async def _token(self) -> str:
        """The web player's public developer token, read from its page as a browser would, until it expires."""
        if self._web_token and self._web_token[1] > time.time() + 3600:
            return self._web_token[0]
        page = await self.http.get(WEB_PLAYER, headers=BROWSER, follow_redirects=True)
        bundle = BUNDLE.search(page.text) if page.is_success else None
        script = await self.http.get(ORIGIN + bundle.group(0), headers=BROWSER, timeout=30) if bundle else None
        token = WEB_TOKEN.search(script.text) if script is not None and script.is_success else None
        if not token:
            raise ToolError(f"Couldn't read the Apple Music web player's token: it has probably changed. {UNOFFICIAL}")
        self._web_token = (token.group(0), _expiry(token.group(0)))
        return self._web_token[0]

