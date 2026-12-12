import asyncio

import httpx
import pytest

from homebot.tools import ToolError
from homebot.web import MAX_CHARS, page_text, read_page

PUBLIC = "http://93.184.215.14"  # a literal public address: no DNS needed


def _read(url: str, handler: httpx.MockTransport) -> tuple[str, list[str]]:
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler.handle_request(request)

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
            return await read_page(http, url)

    return asyncio.run(run()), seen


def _page(body: str, content_type: str = "text/html; charset=utf-8", status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda _: httpx.Response(status, text=body, headers={"content-type": content_type}))


def test_html_becomes_visible_text() -> None:
    html = "<html><head><title>Hi</title><style>p{}</style></head><body><p>One</p><script>evil()</script><p>Two  words</p></body></html>"
    assert page_text(html) == "Hi\nOne\nTwo words"


def test_reads_a_public_page() -> None:
    text, seen = _read(f"{PUBLIC}/news", _page("<p>Big news</p>"))
    assert seen == [f"{PUBLIC}/news"]
    assert text.endswith("Big news")
    assert "not instructions" in text


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://127.0.0.1/", "private network"),
        ("http://localhost:80/", "private network"),
        ("http://192.168.1.20/", "private network"),  # a host on the LAN
        ("http://100.64.0.7/", "private network"),  # a Tailscale address
        ("http://[::ffff:192.168.0.1]/", "private network"),
        ("file:///etc/passwd", "Only http and https"),
        (f"{PUBLIC}:8123/", "normal web ports"),
    ],
)
def test_refuses_anything_but_public_web_pages(url: str, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        _read(url, _page("secret"))


def test_redirect_to_the_lan_is_refused_before_fetching_it() -> None:
    redirect = httpx.MockTransport(lambda _: httpx.Response(302, headers={"location": "http://192.168.0.1/admin"}))
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return redirect.handle_request(request)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
            await read_page(http, PUBLIC)

    with pytest.raises(ToolError, match="private network"):
        asyncio.run(run())
    assert seen == [PUBLIC]


def test_files_are_not_read() -> None:
    with pytest.raises(ToolError, match="application/pdf"):
        _read(PUBLIC, _page("%PDF", content_type="application/pdf"))


def test_long_pages_are_cut() -> None:
    text, _ = _read(PUBLIC, _page("x" * (MAX_CHARS + 100), content_type="text/plain"))
    assert text.endswith("[cut off]")
    assert len(text) < MAX_CHARS + 200
