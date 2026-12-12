"""Messages Ivy sends on her own: trouble with the server, Home Assistant devices the user asked
her to watch, and Swiggy and Zomato orders on their way. Each alert is also logged, for summaries."""

import json
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable

import psutil

from .agent import nothing_new
from .store import Store
from .tools import Toolbox, ToolError

log = logging.getLogger(__name__)

DISK_FULL = 0.90  # share of a disk in use
TOO_HOT_C = 85
TASK_COOLDOWN = 10 * 60  # seconds: a device flapping on and off can't run a watch's task (a model call) more often
LOGIN_EVERY = 12  # health checks between login checks (hourly): each one calls Swiggy and Google
SERVICE_NAMES = {"home_assistant": "Home Assistant", "jellyfin": "Jellyfin", "adguard": "AdGuard"}
NEAR_MIN = 2  # an order this many minutes or fewer away is "almost here": Zomato has no "arrived" status
ETA = re.compile(r"(\d+)\s*mins?\b", re.I)
FINAL = re.compile(r"\bdelivered\b|\bcancel", re.I)  # a status after which "no longer active" is no news
# Service -> (tool listing its active orders, path to that list in the tool's JSON answer).
ORDER_TOOLS = {
    "Swiggy": ("swiggy_food__track_food_order", ("orders",)),
    "Zomato": ("zomato__get_order_tracking_info", ("order_tracking", "order_tracking_items")),
}

Send = Callable[[str, str], Awaitable[None]]  # (chat_key, text)
Note = Callable[[str], Awaitable[None]]  # adds Ivy's own message to the conversation
Run = Callable[[str, str], Awaitable[str]]  # the agent answering a message in a chat: (chat_key, text) -> reply


async def health_problems(toolbox: Toolbox) -> dict[str, str]:
    """What's wrong with the server now, by a stable key, each with a sentence for the user."""
    problems = {}
    for path in ("/", "/srv/share"):
        if os.path.isdir(path):
            du = shutil.disk_usage(path)
            if du.used / du.total > DISK_FULL:
                problems[f"disk {path}"] = f"Disk {path} is {du.used / du.total:.0%} full ({du.free / 1e9:.0f} GB left)."
    hottest = max((t.current for readings in psutil.sensors_temperatures().values() for t in readings), default=0)
    if hottest > TOO_HOT_C:
        problems["temperature"] = f"The server is running hot: {hottest:.0f} °C."
    for name, state in (await toolbox.services()).items():
        if state != "up":
            problems[f"service {name}"] = f"{SERVICE_NAMES.get(name, name)} is {state}."
    return problems


async def login_problems(toolbox: Toolbox) -> dict[str, str]:
    """Logins (Swiggy, Google, Spotify, Apple Music) that stopped working, by a stable key, each with how to fix it."""
    problems = {}
    if toolbox.connectors:
        problems |= {f"login {key}": text for key, text in (await toolbox.connectors.broken()).items()}
    if toolbox.google and (why := await toolbox.google.broken()):
        problems["login google"] = why
    if toolbox.spotify and (why := await toolbox.spotify.broken()):
        problems["login spotify"] = why
    if toolbox.apple_music and (why := await toolbox.apple_music.broken()):
        problems["login apple music"] = why
    return problems


def _first(order: dict[str, object], *keys: str) -> str:
    values = (str(order[k]).strip() for k in keys if isinstance(order.get(k), str | int))
    return next((v for v in values if v), "")


def _wording(detail: str) -> str:
    """The detail without its minutes, so a new ETA alone isn't news but "Rider has arrived" is."""
    return ETA.sub("# min", detail)


def active_orders(answer: object, path: tuple[str, ...]) -> dict[str, tuple[str, str, str]]:
    """Order id -> (restaurant, status, detail) from a tracking tool's answer. Only these fields are read:
    the answer also holds the rider's phone number, which Ivy must not pass on."""
    for step in path:
        answer = answer.get(step) if isinstance(answer, dict) else None
    orders = {}
    for order in answer if isinstance(answer, list) else []:
        if not isinstance(order, dict):
            continue
        # shortcut: Swiggy's field names are guesses (no active order to look at yet); check the log on the first one.
        order_id = _first(order, "order_id", "orderId", "id")
        status = _first(order, "order_status", "orderStatus", "status", "statusMessage")
        if not order_id or not status:
            log.warning("an active order without a recognised id or status; its fields: %s", sorted(order))
            continue
        restaurant = _first(order, "restaurant_name", "restaurantName", "restaurant") or "the restaurant"
        orders[order_id] = (restaurant, status, _first(order, "message", "etaText", "eta"))
    return orders


class Alerts:
    def __init__(
        self, toolbox: Toolbox, store: Store, owners: list[str], send: Send, note: Note, run: Run, speakers: list[str] | None = None
    ) -> None:
        self.toolbox = toolbox
        self.store = store
        self.owners = owners  # chat keys that get server alerts
        self.speakers = speakers or []  # chat keys a speaker reads aloud (the laptop's): they get order updates too
        self.send = send
        self.note = note  # so "restart it" after "Jellyfin is down" makes sense
        self.run = run  # does a watch's task
        self._ran: dict[int, float] = {}  # watch id -> when its task last ran (monotonic)
        self._problems: dict[str, str] = {}
        self._logins: dict[str, str] = {}  # kept between the hourly login checks
        self._checks = 0
        self._states: dict[str, str] = {}  # entity_id -> state at the last check
        self.orders: dict[tuple[str, str], tuple[str, str, str]] = {}  # (service, order id) -> active_orders' value
        self._near: set[tuple[str, str]] = set()  # orders already told "almost here"

    async def check_health(self) -> None:
        """Alerts once when something goes wrong and once when it's fixed, not on every check."""
        if self._checks % LOGIN_EVERY == 0:
            self._logins = await login_problems(self.toolbox)
        self._checks += 1
        problems = await health_problems(self.toolbox) | self._logins
        for key in problems.keys() - self._problems.keys():
            warning = f"⚠️ {problems[key]}"
            # The first check after a restart knows nothing; a problem told before it and not fixed since isn't news.
            if self._checks == 1 and self.store.last_alert(warning, f"✅ Fixed: {problems[key]}") == warning:
                continue
            await self._alert(self.owners, warning)
        for key in self._problems.keys() - problems.keys():
            await self._alert(self.owners, f"✅ Fixed: {self._problems[key]}")
        self._problems = problems

    async def check_watches(self) -> None:
        watches = self.store.watches()
        if not watches:
            self._states = {}
            return
        states = await self.toolbox.ha_states()
        for watch_id, chat_key, entity_id, target, task in watches:
            before = self._states.get(entity_id)
            now, name = states.get(entity_id, ("unavailable", entity_id))
            # The first look only learns the state; an alert needs a change after the user asked.
            if before is not None and now != before and (target is None or now == target):
                if task:
                    await self._do(watch_id, chat_key, f"{name} is now {now}", task)
                else:
                    await self._alert([chat_key], f"🔔 {name} is now {now}.")
        self._states = {entity_id: states.get(entity_id, ("unavailable", ""))[0] for _, _, entity_id, _, _ in watches}

    async def check_orders(self) -> None:
        """Tells the owners (and the laptop's speaker) when a Swiggy or Zomato order appears, changes status or
        wording, is a couple of minutes away, and leaves the active list."""
        connectors = self.toolbox.connectors
        if not connectors:
            return
        orders = {}
        for service, (tool, path) in ORDER_TOOLS.items():
            if not connectors.handles(tool):
                continue
            try:
                answer = await connectors.call(tool, {})
                # Swiggy says this in plain text instead of an empty JSON list.
                found = {} if "no active order" in answer.lower() else active_orders(json.loads(answer), path)
            except (ToolError, ValueError) as e:
                log.warning("%s order check failed: %s", service, e)
                # Unknown isn't "delivered": keep what the last check saw.
                orders |= {key: order for key, order in self.orders.items() if key[0] == service}
                continue
            orders |= {(service, order_id): order for order_id, order in found.items()}
        chats = self.owners + self.speakers
        for key, (restaurant, status, detail) in orders.items():
            before = self.orders.get(key)
            eta = ETA.search(detail)
            near = eta is not None and int(eta[1]) <= NEAR_MIN
            if before is None or (before[1], _wording(before[2])) != (status, _wording(detail)):
                log.info("%s order %s: %s | %s", key[0], key[1], status, detail)  # to learn each service's wording
                more = f" ({detail})" if detail and detail != status else ""
                await self._alert(chats, f"🛵 {key[0]} order from {restaurant}: {status}{more}")
            elif near and key not in self._near:
                await self._alert(chats, f"🛵 Your {key[0]} order from {restaurant} is almost here: {detail}")
            if near:
                self._near.add(key)
        for key in self.orders.keys() - orders.keys():
            restaurant, status, _ = self.orders[key]
            if not FINAL.search(status):
                await self._alert(chats, f"✅ Your {key[0]} order from {restaurant} is no longer active: delivered or cancelled.")
        self.orders = orders
        self._near &= orders.keys()

    async def _do(self, watch_id: int, chat_key: str, change: str, task: str) -> None:
        """Run a watch's task through the agent, in the chat that set it up, and send the answer."""
        last = self._ran.get(watch_id)
        if last is not None and time.monotonic() - last < TASK_COOLDOWN:
            log.info("device trigger #%s skipped: it ran less than %d minutes ago", watch_id, TASK_COOLDOWN // 60)
            return
        self._ran[watch_id] = time.monotonic()
        self.store.log_alert(f"🔔 {change}: did “{task}”")
        try:
            reply = await self.run(chat_key, f"Device trigger #{watch_id}: {change}. Do this now: {task}")
            if not nothing_new(reply):
                await self.send(chat_key, f"🔔 {reply}")
        except Exception:
            # One failed task must not stop the other watches or the health checks.
            log.exception("device trigger #%s failed", watch_id)

    async def _alert(self, chat_keys: list[str], text: str) -> None:
        self.store.log_alert(text)
        for chat_key in chat_keys:
            await self.send(chat_key, text)
        await self.note(text)
