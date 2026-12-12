import asyncio
import json
from collections import namedtuple

import httpx
import pytest

from homebot import alerts
from homebot.alerts import Alerts
from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg

Usage = namedtuple("Usage", "total used free")


class FakeHA:
    def __init__(self) -> None:
        self.states = {"media_player.tv": "off", "light.bed": "on"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/states":
            return httpx.Response(200, json=[
                {"entity_id": e, "state": s, "attributes": {"friendly_name": e.split(".")[1].upper()}}
                for e, s in self.states.items()
            ])
        return httpx.Response(200)  # every service answers


def _setup(owners: list[str] | None = None) -> tuple[Alerts, Toolbox, FakeHA, list[tuple[str, str]]]:
    """sent also gets ("note", text) for each alert noted in the conversation."""
    ha = FakeHA()
    store = Store(":memory:")
    toolbox = Toolbox(_cfg(), httpx.AsyncClient(transport=httpx.MockTransport(ha)), store)
    sent: list[tuple[str, str]] = []

    async def send(chat_key: str, text: str) -> None:
        sent.append((chat_key, text))

    async def note(text: str) -> None:
        sent.append(("note", text))

    async def run(chat_key: str, text: str) -> str:
        sent.append(("run " + chat_key, text))
        return "NOTHING NEW" if "quiet" in text else "Lights on."

    return Alerts(toolbox, store, owners or ["telegram:1"], send, note, run, ["app:me/laptop"]), toolbox, ha, sent


def test_a_device_alert_fires_on_the_asked_state_only() -> None:
    watcher, toolbox, ha, sent = _setup()
    reply = asyncio.run(toolbox.run("watch_device", {"entity_id": "media_player.tv", "state": "on"}, "app:me"))
    assert reply.startswith("Alert #1 set") and "TV turns on" in reply
    asyncio.run(watcher.check_watches())  # learns the state; no alert yet
    ha.states["media_player.tv"] = "on"
    asyncio.run(watcher.check_watches())
    ha.states["media_player.tv"] = "off"
    asyncio.run(watcher.check_watches())  # turning off isn't what was asked
    assert sent == [("app:me", "🔔 TV is now on."), ("note", "🔔 TV is now on.")]
    assert "TV is now on" in asyncio.run(toolbox.run("recent_alerts", {"hours": 24}, "app:me"))


def test_device_alerts_check_the_entity_and_belong_to_their_chat() -> None:
    _, toolbox, _, _ = _setup()
    with pytest.raises(ToolError, match="Home Assistant has no light.nope"):
        asyncio.run(toolbox.run("watch_device", {"entity_id": "light.nope"}, "app:me"))
    asyncio.run(toolbox.run("watch_device", {"entity_id": "light.bed"}, "app:me"))
    assert asyncio.run(toolbox.run("list_device_alerts", {}, "telegram:1")) == "No device alerts."
    with pytest.raises(ToolError, match="no device alert #1"):
        asyncio.run(toolbox.run("remove_device_alert", {"id": 1}, "telegram:1"))
    assert asyncio.run(toolbox.run("remove_device_alert", {"id": 1}, "app:me")) == "Removed."


def test_server_trouble_is_reported_once_and_when_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, _, _, sent = _setup(owners=["telegram:1", "app:me"])
    full = {"/": Usage(100, 95, 5)}
    monkeypatch.setattr(alerts.os.path, "isdir", lambda path: path == "/")
    monkeypatch.setattr(alerts.shutil, "disk_usage", lambda path: full[path])
    monkeypatch.setattr(alerts.psutil, "sensors_temperatures", lambda: {})

    asyncio.run(watcher.check_health())
    asyncio.run(watcher.check_health())  # still full: no second message
    full["/"] = Usage(100, 50, 50)
    asyncio.run(watcher.check_health())
    texts = [text for chat, text in sent if chat != "note"]
    assert texts == [
        "⚠️ Disk / is 95% full (0 GB left).", "⚠️ Disk / is 95% full (0 GB left).",
        "✅ Fixed: Disk / is 95% full (0 GB left).", "✅ Fixed: Disk / is 95% full (0 GB left).",
    ]
    assert [text for chat, text in sent if chat == "note"] == [texts[0], texts[2]]  # noted once each
    assert [chat for chat, _ in sent[:2]] == ["telegram:1", "app:me"]


class FakeConnectors:
    def __init__(self) -> None:
        self.failed: dict[str, str] = {"swiggy_food": "Swiggy Food isn't working."}
        self.checks = 0

    async def broken(self) -> dict[str, str]:
        self.checks += 1
        return dict(self.failed)


def test_a_broken_login_is_reported_once_checked_hourly_and_when_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, toolbox, _, sent = _setup()
    connectors = FakeConnectors()
    toolbox.connectors = connectors  # type: ignore[assignment]
    monkeypatch.setattr(alerts.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(alerts.psutil, "sensors_temperatures", lambda: {})

    for _ in range(alerts.LOGIN_EVERY):
        asyncio.run(watcher.check_health())
    connectors.failed = {}
    asyncio.run(watcher.check_health())  # the next hourly check
    assert connectors.checks == 2
    assert [text for chat, text in sent if chat != "note"] == ["⚠️ Swiggy Food isn't working.", "✅ Fixed: Swiggy Food isn't working."]


def test_a_watch_with_a_task_runs_it_once_per_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, toolbox, ha, sent = _setup()
    reply = asyncio.run(toolbox.run(
        "watch_device", {"entity_id": "media_player.tv", "state": "on", "task": "turn on the bed light"}, "voice:speaker"
    ))
    assert "I'll do this: turn on the bed light" in reply
    assert "turn on the bed light" in asyncio.run(toolbox.run("list_device_alerts", {}, "voice:speaker"))
    clock = [1000.0]
    monkeypatch.setattr(alerts.time, "monotonic", lambda: clock[0])
    asyncio.run(watcher.check_watches())  # learns the state
    for state in ("on", "off", "on"):  # flapping: on twice within the cooldown
        ha.states["media_player.tv"] = state
        asyncio.run(watcher.check_watches())
    assert sent == [
        ("run voice:speaker", "Device trigger #1: TV is now on. Do this now: turn on the bed light"),
        ("voice:speaker", "🔔 Lights on."),
    ]
    clock[0] += alerts.TASK_COOLDOWN
    ha.states["media_player.tv"] = "off"
    asyncio.run(watcher.check_watches())
    ha.states["media_player.tv"] = "on"
    asyncio.run(watcher.check_watches())
    assert len([chat for chat, _ in sent if chat.startswith("run")]) == 2


def test_a_task_with_nothing_to_say_stays_quiet() -> None:
    watcher, toolbox, ha, sent = _setup()
    asyncio.run(toolbox.run("watch_device", {"entity_id": "light.bed", "task": "quiet check"}, "app:me"))
    asyncio.run(watcher.check_watches())
    ha.states["light.bed"] = "off"
    asyncio.run(watcher.check_watches())
    assert [chat for chat, _ in sent] == ["run app:me"]


def test_old_databases_get_the_task_column(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    db = tmp_path / "old.db"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE watches (id INTEGER PRIMARY KEY, chat_key TEXT NOT NULL, entity_id TEXT NOT NULL, "
                "state TEXT, created_at REAL NOT NULL)")
    old.execute("INSERT INTO watches (chat_key, entity_id, state, created_at) VALUES ('app:me', 'light.bed', NULL, 0)")
    old.commit()
    old.close()
    store = Store(str(db))
    assert store.watches() == [(1, "app:me", "light.bed", None, None)]
    Store(str(db))  # opening it again doesn't add the column twice


def test_a_restart_doesnt_repeat_an_alert_that_is_still_open(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, toolbox, _, sent = _setup()
    toolbox.connectors = FakeConnectors()  # type: ignore[assignment]
    monkeypatch.setattr(alerts.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(alerts.psutil, "sensors_temperatures", lambda: {})
    asyncio.run(watcher.check_health())
    restarted = Alerts(toolbox, toolbox.store, ["telegram:1"], watcher.send, watcher.note, watcher.run)
    asyncio.run(restarted.check_health())
    assert [text for chat, text in sent if chat != "note"] == ["⚠️ Swiggy Food isn't working."]


class FakeOrders:
    """Answers the Zomato tracking tool with [answer]; Swiggy says it has nothing, as it does in plain text."""

    def __init__(self) -> None:
        self.answer: object = {"order_tracking": {"order_tracking_items": []}, "success": True}

    def handles(self, name: str) -> bool:
        return True

    async def call(self, name: str, args: dict[str, object]) -> str:
        if name.startswith("swiggy"):
            return "No active orders to track"
        if isinstance(self.answer, Exception):
            raise self.answer
        return json.dumps(self.answer)


def _zomato(status: str, message: str) -> dict[str, object]:
    order = {"order_id": "7", "restaurant_name": "Dadi Ka Khazana", "order_status": status, "message": message,
             "rider": {"name": "R", "phone_number": "+910000000000"}}
    return {"order_tracking": {"order_tracking_items": [order]}, "success": True}


def test_an_order_is_told_when_it_starts_changes_status_and_ends() -> None:
    watcher, toolbox, _, sent = _setup()
    orders = FakeOrders()
    toolbox.connectors = orders  # type: ignore[assignment]
    asyncio.run(watcher.check_orders())  # nothing on its way
    orders.answer = _zomato("Your order is in the kitchen", "Arriving in 30 mins")
    asyncio.run(watcher.check_orders())
    orders.answer = _zomato("Your order is in the kitchen", "Arriving in 27 mins")  # only the ETA moved
    asyncio.run(watcher.check_orders())
    orders.answer = ToolError("Zomato didn't respond properly.")  # a failed check isn't a delivery
    asyncio.run(watcher.check_orders())
    orders.answer = _zomato("Your order is out for delivery", "Arriving in 10 mins")
    asyncio.run(watcher.check_orders())
    orders.answer = {"order_tracking": {"order_tracking_items": []}, "success": True}
    asyncio.run(watcher.check_orders())
    texts = [text for chat, text in sent if chat == "telegram:1"]
    assert texts == [
        "🛵 Zomato order from Dadi Ka Khazana: Your order is in the kitchen (Arriving in 30 mins)",
        "🛵 Zomato order from Dadi Ka Khazana: Your order is out for delivery (Arriving in 10 mins)",
        "✅ Your Zomato order from Dadi Ka Khazana is no longer active: delivered or cancelled.",
    ]
    assert [chat for chat, _ in sent[:3]] == ["telegram:1", "app:me/laptop", "note"]  # the laptop speaks it too
    assert not any("+91" in text for _, text in sent)
    assert watcher.orders == {}


def test_an_order_a_minute_away_is_almost_here_and_delivered_needs_no_goodbye() -> None:
    """Today's real Zomato order: "on the way" counted down, then "delivered" with a blank message."""
    watcher, toolbox, _, sent = _setup()
    orders = FakeOrders()
    toolbox.connectors = orders  # type: ignore[assignment]
    for status, message in [
        ("Your order is on the way", "Order is on the way Arriving in 11 mins"),
        ("Your order is on the way", "Order is on the way Arriving in 2 mins"),
        ("Your order is on the way", "Order is on the way Arriving in 1 min"),  # already told
        ("Your order is on the way", "Rider has arrived at your location"),  # new wording is news
        ("Your order is delivered", " "),
    ]:
        orders.answer = _zomato(status, message)
        asyncio.run(watcher.check_orders())
    orders.answer = {"order_tracking": {"order_tracking_items": []}, "success": True}
    asyncio.run(watcher.check_orders())
    assert [text for chat, text in sent if chat == "telegram:1"] == [
        "🛵 Zomato order from Dadi Ka Khazana: Your order is on the way (Order is on the way Arriving in 11 mins)",
        "🛵 Your Zomato order from Dadi Ka Khazana is almost here: Order is on the way Arriving in 2 mins",
        "🛵 Zomato order from Dadi Ka Khazana: Your order is on the way (Rider has arrived at your location)",
        "🛵 Zomato order from Dadi Ka Khazana: Your order is delivered",
    ]
