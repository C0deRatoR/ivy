import asyncio
import json

import httpx
import pytest

from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg

TORRENTS = [
    {"name": "Linux.ISO.Collection", "state": "downloading", "progress": 0.25, "size": 32.2e9, "dlspeed": 3.6e6, "eta": 7260},
    {"name": "Big.Buck.Bunny.2008.1080p", "state": "queuedDL", "progress": 0, "size": 2.1e9, "dlspeed": 0, "eta": 8_640_000},
    {"name": "Sintel.2010.1080p", "state": "uploading", "progress": 1, "size": 9e9, "dlspeed": 0, "eta": 0},
]


def _toolbox(password_ok: bool = True, user: str = "admin", cookie: str = "QBT_SID_8080") -> tuple[Toolbox, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def qbittorrent(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/auth/login":
            # qBittorrent answers 200 either way; only a good login sets the SID cookie
            return httpx.Response(200, headers={"set-cookie": f"{cookie}=abc; path=/"} if password_ok else {}, text="Ok.")
        if request.url.path == "/api/v2/torrents/info":
            if request.headers.get("cookie") != f"{cookie}=abc":
                return httpx.Response(403)
            return httpx.Response(200, json=TORRENTS)
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(qbittorrent))
    cfg = _cfg(qbittorrent_url="http://qb", qbittorrent_user=user, qbittorrent_password="pw")
    return Toolbox(cfg, http, Store(":memory:")), seen


def test_lists_unfinished_downloads_with_progress_and_time_left() -> None:
    box, seen = _toolbox()
    rows = json.loads(asyncio.run(box.run("downloads", {}, "voice:speaker")))
    assert rows == [
        {"name": "Linux.ISO.Collection", "state": "downloading", "done": "25% of 32.2 GB", "speed": "3.6 MB/s", "time_left": "2h 1m"},
        {"name": "Big.Buck.Bunny.2008.1080p", "state": "waiting its turn", "done": "0% of 2.1 GB", "speed": "0.0 MB/s", "time_left": "unknown"},
    ]
    assert dict(httpx.QueryParams(seen[0].content.decode())) == {"username": "admin", "password": "pw"}


def test_qbittorrent_4_session_cookie_works_too() -> None:
    box, _ = _toolbox(cookie="SID")
    assert len(json.loads(asyncio.run(box._downloads()))) == 2


def test_a_refused_login_says_so() -> None:
    box, _ = _toolbox(password_ok=False)
    with pytest.raises(ToolError, match="refused the login"):
        asyncio.run(box._downloads())


def test_offered_only_when_qbittorrent_is_set_up() -> None:
    names = lambda box: {t["function"]["name"] for t in box.tools()}  # noqa: E731
    assert "downloads" in names(_toolbox()[0])
    assert "downloads" not in names(_toolbox(user="")[0])
