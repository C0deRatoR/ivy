"""Swiggy, Zomato and Zepto through their official MCP servers.

Each service is logged into once from a machine with a browser (`python -m homebot.connectors login
swiggy_food`), which writes a token file. On the server Ivy reads that file, refreshes the token
herself, and offers the service's tools to the model under a prefix (swiggy_food__search_restaurants).
"""

import asyncio
import json
import logging
import re
import sys
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import cast
from urllib.parse import parse_qs, urlparse

from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client  # the SDK's own client factory (timeouts, redirects)
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from mcp.types import CallToolResult, TextContent, Tool
from openai.types.chat import ChatCompletionToolParam

from .tools import ToolError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Service:
    name: str
    url: str


SERVICES = {
    "swiggy_food": Service("Swiggy Food", "https://mcp.swiggy.com/food"),
    "swiggy_im": Service("Swiggy Instamart", "https://mcp.swiggy.com/im"),
    "zomato": Service("Zomato", "https://mcp-server.zomato.com/mcp"),
    "zepto": Service("Zepto", "https://mcp.zepto.co.in/mcp"),
}

CALLBACK_PORT = 8765
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
MAX_RESULT = 6000  # characters of a tool result passed to the model
SEP = "__"

# Tools that spend money or change the account need the user's yes. Matched on the verb the tool
# name starts with, so place_food_order and confirm_order count but get_payment_options doesn't.
COMMITS = re.compile(r"^(place|confirm|checkout|pay|cancel|book|reserve|delete|remove|tip)(_|$)", re.I)


class FileTokenStorage(TokenStorage):
    """Tokens and the registered client for one service, in one JSON file only the owner can read."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, object]:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _write(self, key: str, value: dict[str, object]) -> None:
        data = self._read() | {key: value}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.write_text(json.dumps(data))

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._read().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._write("tokens", tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._read().get("client")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._write("client", client_info.model_dump(mode="json", exclude_none=True))


def _client_metadata() -> OAuthClientMetadata:
    return OAuthClientMetadata.model_validate(
        {
            "client_name": "Ivy (self-hosted home assistant)",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
    )


async def _no_browser(url: str) -> None:
    raise ToolError(
        "The login has expired. Log in again from the laptop, in assistant/: "
        "uv run python -m homebot.connectors login <service> (see the README)."
    )


async def _no_callback() -> AuthorizationCodeResult:
    raise ToolError(
        "The login has expired. Log in again from the laptop, in assistant/: "
        "uv run python -m homebot.connectors login <service> (see the README)."
    )


def _provider(service: Service, storage: TokenStorage, interactive: bool) -> OAuthClientProvider:
    return OAuthClientProvider(
        server_url=service.url,
        client_metadata=_client_metadata(),
        storage=storage,
        redirect_handler=_open_browser if interactive else _no_browser,
        callback_handler=_wait_for_callback if interactive else _no_callback,
    )


# Typed MCP objects, not getattr: MCP 2 renamed inputSchema to input_schema, and a getattr default
# quietly sent every Swiggy tool to the model with no arguments.
def _openai_tool(prefix: str, tool: Tool) -> ChatCompletionToolParam:
    schema = dict(tool.input_schema or {"type": "object", "properties": {}})
    schema.pop("$schema", None)  # Gemini's OpenAI endpoint rejects JSON Schema meta keys
    # Anthropic rejects top-level combinators (Swiggy's "addressId or lat/lng"); the service still validates.
    for key in ("anyOf", "oneOf", "allOf"):
        schema.pop(key, None)
    return cast(
        ChatCompletionToolParam,
        {
            "type": "function",
            "function": {
                "name": f"{prefix}{SEP}{tool.name}"[:64],
                "description": (tool.description or "")[:1000],
                "parameters": schema,
            },
        },
    )


def _text(result: CallToolResult) -> str:
    parts = [c.text for c in result.content if isinstance(c, TextContent)]
    text = "\n".join(p for p in parts if p) or json.dumps(result.structured_content or {})
    if result.is_error:
        raise ToolError(text[:500] or "The service reported an error")
    return text[:MAX_RESULT]


class Connectors:
    """The services that have a token file in [folder]."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.tools: list[ChatCompletionToolParam] = []
        self.needs_ok: frozenset[str] = frozenset()
        self._services: dict[str, Service] = {}

    async def load(self) -> None:
        """Connect to every logged-in service and collect its tools. A broken service is skipped."""
        tools: list[ChatCompletionToolParam] = []
        for key, service in SERVICES.items():
            if not (self.folder / f"{key}.json").exists():
                continue
            try:
                listed = await self._session(key, lambda s: s.list_tools())
            except Exception:
                # Startup must survive one service being down or logged out; the rest still work.
                log.exception("could not load %s tools", service.name)
                continue
            self._services[key] = service
            tools += [_openai_tool(key, t) for t in listed.tools]
            log.info("%s: %d tools", service.name, len(listed.tools))
        self.tools = tools
        self.needs_ok = frozenset(
            t["function"]["name"] for t in tools if COMMITS.search(t["function"]["name"].split(SEP, 1)[1])
        )

    async def broken(self) -> dict[str, str]:
        """Logged-in services that don't answer now, by key, each with a sentence on how to fix it.
        A service that answers again gets its tools back, so a fresh login needs no restart."""
        failed = {}
        for key, service in SERVICES.items():
            if not (self.folder / f"{key}.json").exists():
                continue
            try:
                await self._session(key, lambda s: s.list_tools())
            except Exception as e:  # anything from the network to an expired login: report, don't crash
                log.warning("%s check failed", service.name, exc_info=e)
                failed[key] = (
                    f"{service.name} isn't working: its login has probably expired. Log in again from the laptop, in "
                    f"assistant/: uv run python -m homebot.connectors login {key} (see the README)."
                )
                continue
            if key not in self._services:
                log.info("%s answers again; reloading the tools", service.name)
                await self.load()
        return failed

    def describe(self, name: str, args: dict[str, object]) -> str:
        """The confirmation line, e.g. "Swiggy Food: place food order (payment_method=COD)"."""
        key, tool = name.split(SEP, 1)
        details = ", ".join(f"{k}={v}" for k, v in args.items())
        return f"{SERVICES[key].name}: {tool.replace('_', ' ')}" + (f" ({details[:200]})" if details else "")

    def handles(self, name: str) -> bool:
        return name.split(SEP, 1)[0] in self._services

    async def call(self, name: str, args: dict[str, object]) -> str:
        key, tool = name.split(SEP, 1)
        if key not in self._services:
            raise ToolError(f"{key} is not connected")
        try:
            result = await self._session(key, lambda s: s.call_tool(tool, args))
        except ToolError:
            raise
        except Exception as e:
            # Network failures arrive wrapped in task-group ExceptionGroups; the model only needs to
            # know the service failed, the log keeps the detail.
            log.warning("%s call %s failed", key, tool, exc_info=e)
            raise ToolError(f"{SERVICES[key].name} didn't respond properly. Try again in a bit.") from e
        return _text(result)

    async def _session(self, key: str, work):  # type: ignore[no-untyped-def]
        service = SERVICES[key]
        auth = _provider(service, FileTokenStorage(self.folder / f"{key}.json"), interactive=False)
        async with streamable_http_client(service.url, http_client=create_mcp_http_client(auth=auth)) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return await work(session)


# --- one-time login, run on a machine with a browser -------------------------------------------

_callback: asyncio.Future[AuthorizationCodeResult] | None = None


async def _open_browser(url: str) -> None:
    print(f"\nLog in here if the browser didn't open:\n{url}\n")
    webbrowser.open(url)


async def _wait_for_callback() -> AuthorizationCodeResult:
    assert _callback is not None
    return await _callback


def _serve_callback(loop: asyncio.AbstractEventLoop, done: asyncio.Future[AuthorizationCodeResult]) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = parse_qs(urlparse(self.path).query)
            code, state = query.get("code", [None])[0], query.get("state", [None])[0]
            self.send_response(200 if code else 400)
            self.end_headers()
            self.wfile.write(b"Ivy is logged in. You can close this tab." if code else b"Login failed.")
            if code:
                result = AuthorizationCodeResult(code=code, state=state, iss=query.get("iss", [None])[0])
                loop.call_soon_threadsafe(done.set_result, result)

        def log_message(self, format: str, *args: object) -> None:
            pass  # keep the terminal quiet during login

    server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
    Thread(target=server.handle_request, daemon=True).start()


async def login(key: str, folder: Path) -> None:
    global _callback
    service = SERVICES[key]
    loop = asyncio.get_running_loop()
    _callback = loop.create_future()
    _serve_callback(loop, _callback)
    auth = _provider(service, FileTokenStorage(folder / f"{key}.json"), interactive=True)
    async with streamable_http_client(service.url, http_client=create_mcp_http_client(auth=auth)) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            listed = await session.list_tools()
    print(f"Logged in to {service.name}. Token saved to {folder / f'{key}.json'}")
    for t in listed.tools:
        read_only = t.annotations.read_only_hint if t.annotations else None
        print(f"  {t.name:40} read-only={read_only}")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "login" or sys.argv[2] not in SERVICES:
        sys.exit(f"usage: python -m homebot.connectors login {{{','.join(SERVICES)}}}")
    # Outside the repo: these are login tokens.
    asyncio.run(login(sys.argv[2], Path.home() / ".config" / "ivy" / "connectors"))
