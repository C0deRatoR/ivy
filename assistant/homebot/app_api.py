import asyncio
import json
import re
from pathlib import Path

from aiohttp import web
from aiohttp.typedefs import Handler

from . import trainer as coaching
from .agent import Agent
from .music_lights import HEX, LightsError, MusicLights
from .store import Store

# Set by `tailscale serve` on every proxied request from a tailnet user. The API listens on
# 127.0.0.1 only, so requests can't reach it without passing through Tailscale.
LOGIN_HEADER = "Tailscale-User-Login"
# Set by a device other than the phone (the laptop's speaker), so its reminders come back to it.
DEVICE_HEADER = "X-Ivy-Device"
DEVICE_NAME = re.compile(r"^[a-z0-9-]{1,32}$")
MAX_TEXT = 4000
MAX_RESULTS = 10
MAX_HEARD = 4  # the recognizer's other guesses for a spoken message
MAX_DETAIL = 4000  # room for a page of unread WhatsApp messages
CHAT_KEY = web.RequestKey("chat_key", str)


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


class AppChannel:
    """JSON API for the Flutter app. Sign-in is your Tailscale identity."""

    def __init__(
        self,
        allowed: frozenset[str],
        agent: Agent,
        store: Store,
        port: int,
        updates: Path | None = None,
        trainer: coaching.Trainer | None = None,
        lights: MusicLights | None = None,
    ) -> None:
        self.allowed = allowed
        self.agent = agent
        self.store = store
        self.port = port
        self.trainer = trainer  # Ivy as the gym trainer, for Nutrioto
        self.lights = lights  # room lights in Starsong's colours
        self.updates = updates  # ivy.apk and version.json, put there by app/publish.sh; kokoro-en.zip (README)
        self.app = web.Application(middlewares=[self._auth])
        self.app.add_routes(
            [
                web.get("/api/me", self._me),
                web.post("/api/chat", self._chat),
                web.get("/api/inbox", self._inbox),
                web.post("/api/actions", self._actions),
                web.post("/api/trainer", self._trainer),
                web.get("/api/trainer/history", self._trainer_history),
                web.post("/api/trainer/forget", self._trainer_forget),
                web.post("/api/music-lights", self._music_lights),
                web.get("/api/lights", self._lights_state),
                web.post("/api/lights", self._lights_set),
                web.get("/api/app/version", self._app_version),
                web.get("/api/app/apk", self._app_apk),
                web.get("/api/app/voice", self._app_voice),
            ]
        )

    @web.middleware
    async def _auth(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        login = request.headers.get(LOGIN_HEADER, "")
        if not login:
            return _error(401, "Open the app through Tailscale (tailscale serve); no Tailscale login was sent.")
        if login not in self.allowed:
            return _error(403, f"{login} is not in APP_ALLOWED_LOGINS on the server.")
        device = request.headers.get(DEVICE_HEADER)
        if device is not None and not DEVICE_NAME.match(device):
            return _error(400, f"{DEVICE_HEADER} must be a short name like laptop.")
        request[CHAT_KEY] = f"app:{login}/{device}" if device else f"app:{login}"
        return await handler(request)

    async def _me(self, request: web.Request) -> web.Response:
        return web.json_response({"login": request.headers[LOGIN_HEADER]})

    async def _chat(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return _error(400, "'text' must be a non-empty string.")
        if len(text) > MAX_TEXT:
            return _error(400, f"Message is longer than {MAX_TEXT} characters.")
        heard_also = body.get("heard_also", [])
        if not (
            isinstance(heard_also, list)
            and len(heard_also) <= MAX_HEARD
            and all(isinstance(h, str) and len(h) <= MAX_TEXT for h in heard_also)
        ):
            return _error(400, f"'heard_also' must be a list of up to {MAX_HEARD} strings.")
        chat_key = request[CHAT_KEY]
        # Only the Android app can run phone actions; it says so with this flag.
        reply = await self.agent.handle(
            chat_key,
            text.strip(),
            phone_tools=body.get("phone_actions") is True,
            room_mic=DEVICE_HEADER in request.headers,  # only the laptop's speaker sends it
            laptop_tools=body.get("laptop_actions") is True,  # the laptop runs these and reports to /api/actions
            # A spoken message brings the recognizer's other guesses, which help Ivy undo mishearings.
            heard_also=tuple(h.strip() for h in heard_also if h.strip()) if body.get("voice") is True else None,
        )
        return self._reply(chat_key, reply)

    async def _actions(self, request: web.Request) -> web.Response:
        """The app reports how the phone actions went; Ivy continues from there."""
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        raw = body.get("results") if isinstance(body, dict) else None
        if not isinstance(raw, list) or not 0 < len(raw) <= MAX_RESULTS:
            return _error(400, f"'results' must be a list of 1 to {MAX_RESULTS} items.")
        results: dict[str, tuple[bool, str]] = {}
        for item in raw:
            if not (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("ok"), bool)
                and isinstance(item.get("detail"), str)
            ):
                return _error(400, "Each result needs 'id' (string), 'ok' (true/false) and 'detail' (string).")
            results[item["id"][:100]] = (item["ok"], item["detail"][:MAX_DETAIL])
        chat_key = request[CHAT_KEY]
        return self._reply(chat_key, await self.agent.resume(chat_key, results))

    async def _music_lights(self, request: web.Request) -> web.Response:
        """Starsong's lead colour ("#rrggbb") for the room lights, or null to put them back."""
        if self.lights is None:
            return _error(404, "Music lights aren't set up on this server (MUSIC_LIGHTS is empty).")
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        color = body.get("color", "") if isinstance(body, dict) else ""
        if color is not None and not (isinstance(color, str) and HEX.match(color)):
            return _error(400, "'color' must be \"#rrggbb\" or null.")
        try:
            await (self.lights.show(color) if color else self.lights.restore())
        except LightsError as e:
            return _error(502, str(e))
        return web.json_response({"ok": True})

    async def _lights_state(self, request: web.Request) -> web.Response:
        """The room lights for the laptop's lights menu, when it can't reach the bulb itself (off the
        home LAN, or on Wi-Fi where the router blocks WiZ's UDP)."""
        if self.lights is None:
            return _error(404, "Room lights aren't set up on this server (MUSIC_LIGHTS is empty).")
        try:
            return web.json_response(await self.lights.states())
        except LightsError as e:
            return _error(502, str(e))

    async def _lights_set(self, request: web.Request) -> web.Response:
        """One change to all the room lights: {"on": bool}, {"brightness": 1-100}, {"color": "#rrggbb"},
        {"kelvin": 1500-10000} or {"effect": name}."""
        if self.lights is None:
            return _error(404, "Room lights aren't set up on this server (MUSIC_LIGHTS is empty).")
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        if not isinstance(body, dict) or len(body) != 1:
            return _error(400, "Send one change: on, brightness, color, kelvin or effect.")
        ((key, value),) = body.items()
        valid = {
            "on": isinstance(value, bool),
            "brightness": type(value) is int and 1 <= value <= 100,
            "color": isinstance(value, str) and HEX.match(value) is not None,
            "kelvin": type(value) is int and 1500 <= value <= 10000,
            "effect": isinstance(value, str) and 0 < len(value) <= 50,
        }
        if not valid.get(key):
            return _error(400, f"Bad change {key!r}: on (true/false), brightness (1-100), color (\"#rrggbb\"), kelvin (1500-10000) or effect (a name).")
        try:
            await self.lights.set(key, value)
        except ValueError as e:
            return _error(400, str(e))
        except LightsError as e:
            return _error(502, str(e))
        return web.json_response({"ok": True})

    async def _trainer(self, request: web.Request) -> web.Response:
        """Nutrioto's training summary in, Ivy's note and proposed routine changes out. Not the chat:
        the data never enters Ivy's conversation, and no tool can run from it."""
        if self.trainer is None:
            return _error(404, "The trainer isn't set up on this server.")
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        if not isinstance(body, dict):
            return _error(400, "Body must be a JSON object.")
        kind, data, raw_turns = body.get("kind"), body.get("data"), body.get("turns", [])
        if kind not in coaching.KINDS:
            return _error(400, f"'kind' must be one of {', '.join(sorted(coaching.KINDS))}.")
        if not isinstance(data, dict) or len(json.dumps(data)) > coaching.MAX_DATA_CHARS:
            return _error(400, f"'data' must be a JSON object under {coaching.MAX_DATA_CHARS} characters.")
        if not isinstance(raw_turns, list) or len(raw_turns) > coaching.MAX_TURNS:
            return _error(400, f"'turns' must be a list of at most {coaching.MAX_TURNS} messages.")
        turns: list[tuple[str, str]] = []
        for turn in raw_turns:
            if not (
                isinstance(turn, dict)
                and turn.get("role") in ("user", "ivy")
                and isinstance(turn.get("text"), str)
                and 0 < len(turn["text"].strip()) <= coaching.MAX_TURN_CHARS
            ):
                return _error(400, f"Each turn needs 'role' (user or ivy) and 'text' (1 to {coaching.MAX_TURN_CHARS} characters).")
            turns.append((turn["role"], turn["text"].strip()))
        if kind == "chat" and (not turns or turns[-1][0] != "user"):
            return _error(400, "A chat must end with the user's message.")
        try:
            reply = await self.trainer.coach(request.headers[LOGIN_HEADER], kind, data, turns)
        except coaching.TrainerError as e:
            return _error(502, str(e))
        return web.json_response(reply)

    async def _trainer_history(self, request: web.Request) -> web.Response:
        """The trainer chat as kept on the server, so any device opens it where it was left."""
        if self.trainer is None:
            return _error(404, "The trainer isn't set up on this server.")
        limit = request.query.get("limit", "40")
        if not limit.isdigit() or not 0 < int(limit) <= 200:
            return _error(400, "'limit' must be 1 to 200.")
        return web.json_response({"messages": self.trainer.history(request.headers[LOGIN_HEADER], int(limit))})

    async def _trainer_forget(self, request: web.Request) -> web.Response:
        """Undo for something Ivy remembered from the trainer chat."""
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Body must be JSON.")
        memory_id = body.get("id") if isinstance(body, dict) else None
        if not isinstance(memory_id, int) or isinstance(memory_id, bool) or memory_id <= 0:
            return _error(400, "'id' must be a memory id.")
        if not self.store.forget_memory(memory_id):
            return _error(404, "Ivy doesn't remember that any more.")
        return web.json_response({"forgotten": memory_id})

    def _reply(self, chat_key: str, reply: str) -> web.Response:
        return web.json_response(
            {
                "reply": reply,
                "needs_confirmation": self.agent.awaiting_confirmation(chat_key),
                # What the app says out loud instead of the chat's bulleted confirmation.
                "question": self.agent.confirmation_question(chat_key),
                "actions": self.agent.pending_actions(chat_key),
            }
        )

    async def _inbox(self, request: web.Request) -> web.Response:
        after = request.query.get("after", "0")
        if not after.isdigit():
            return _error(400, "'after' must be a message id.")
        rows = self.store.inbox_after(request[CHAT_KEY], int(after))
        return web.json_response({"messages": [{"id": i, "text": t, "at": at} for i, t, at in rows]})

    async def _app_version(self, request: web.Request) -> web.Response:
        """The newest published Android build, which the app offers as an update."""
        if self.updates is None or not (self.updates / "version.json").exists():
            return _error(404, "No app update has been published.")
        return web.json_response(json.loads((self.updates / "version.json").read_text()))

    async def _app_apk(self, request: web.Request) -> web.StreamResponse:
        if self.updates is None or not (self.updates / "ivy.apk").exists():
            return _error(404, "No app update has been published.")
        return web.FileResponse(
            self.updates / "ivy.apk",
            headers={"Content-Type": "application/vnd.android.package-archive",
                     "Content-Disposition": 'attachment; filename="ivy.apk"'},
        )

    async def _app_voice(self, request: web.Request) -> web.StreamResponse:
        """Kokoro's English model, which the Android app downloads once to speak in the speakers' voice."""
        if self.updates is None or not (self.updates / "kokoro-en.zip").exists():
            return _error(404, "Ivy's voice model isn't on the server.")
        return web.FileResponse(self.updates / "kokoro-en.zip", headers={"Content-Type": "application/zip"})

    async def send(self, login: str, text: str) -> None:
        self.store.add_inbox(f"app:{login}", text)

    async def run(self) -> None:
        runner = web.AppRunner(self.app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.port).start()
        await asyncio.Event().wait()
