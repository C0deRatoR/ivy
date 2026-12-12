import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from homebot import config
from homebot.app_api import LOGIN_HEADER, AppChannel
from homebot.music_lights import MusicLights
from homebot.store import Store

ME = {LOGIN_HEADER: "me@example.com"}
BULB = "light.bulb"


class FakeHA:
    def __init__(self, state: str = "on") -> None:
        self.state = {"entity_id": BULB, "state": state,
                      "attributes": {"color_mode": "color_temp", "color_temp_kelvin": 2700, "brightness": 128}}
        self.calls: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.fail = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(500)
        if request.method == "GET":
            return httpx.Response(200, json=self.state)
        self.calls.append(json.loads(request.content))
        self.paths.append(request.url.path)
        return httpx.Response(200, json=[])


def _run(ha: FakeHA, steps: list[tuple[object, int]], saved: Path | None = None, url: str = "/api/music-lights") -> None:
    """Posts each body to url (a step's url can be given as (url, body)) and checks the status."""
    path = saved or Path(tempfile.mkdtemp()) / "music_lights.json"
    lights = MusicLights(httpx.AsyncClient(transport=httpx.MockTransport(ha)), "http://ha", "token", (BULB,), path)
    channel = AppChannel(frozenset({"me@example.com"}), None, Store(":memory:"), 0, lights=lights)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            for body, status in steps:
                to, body = body if isinstance(body, tuple) else (url, body)
                r = await client.post(to, headers=ME, json=body)
                assert r.status == status, await r.text()

    asyncio.run(go())


def test_colours_the_light_then_puts_it_back() -> None:
    ha = FakeHA()
    _run(ha, [({"color": "#ff8000"}, 200), ({"color": "#0000ff"}, 200), ({"color": None}, 200), ({"color": None}, 200)])
    assert ha.calls == [
        {"entity_id": BULB, "rgb_color": [255, 128, 0], "brightness_pct": 100},
        {"entity_id": BULB, "rgb_color": [0, 0, 255], "brightness_pct": 100},
        {"entity_id": BULB, "color_temp_kelvin": 2700, "brightness": 128},  # as it was before the music
    ]


def test_colours_are_vivid_with_the_white_led_off() -> None:
    ha = FakeHA()
    ha.state["attributes"]["supported_color_modes"] = ["color_temp", "rgbw"]
    _run(ha, [({"color": "#996633"}, 200), ({"color": "#808080"}, 200)])  # a muted brown, then a grey
    assert ha.calls == [
        {"entity_id": BULB, "rgbw_color": [255, 128, 0, 0], "brightness_pct": 100},  # its hue, saturated
        {"entity_id": BULB, "color_temp_kelvin": 6500, "brightness_pct": 100},  # no hue: daylight white
    ]


def test_how_it_was_survives_a_restart_mid_song(tmp_path: Path) -> None:
    saved = tmp_path / "music_lights.json"
    ha = FakeHA()
    _run(ha, [({"color": "#ff8000"}, 200)], saved)
    ha.state["attributes"] = {"color_mode": "rgb", "rgb_color": [255, 128, 0], "brightness": 255}  # coloured now
    _run(ha, [({"color": "#0000ff"}, 200), ({"color": None}, 200)], saved)  # a new server process
    assert ha.calls[-1] == {"entity_id": BULB, "color_temp_kelvin": 2700, "brightness": 128}  # from before the music
    assert json.loads(saved.read_text()) == {}


def test_turns_on_a_light_that_is_off() -> None:
    ha = FakeHA(state="off")
    ha.state["attributes"] = {"supported_color_modes": ["color_temp", "rgbw"]}  # an off light has no colour
    _run(ha, [({"color": "#ff8000"}, 200)])
    assert ha.calls == [{"entity_id": BULB, "rgbw_color": [255, 128, 0, 0], "brightness_pct": 100}]


def test_rejects_bad_colours_and_reports_home_assistant_failures() -> None:
    ha = FakeHA()
    _run(ha, [({"color": "red"}, 400), ({}, 400), ({"color": "#ff800"}, 400)])
    ha.fail = True
    _run(ha, [({"color": "#ff8000"}, 502)])
    assert ha.calls == []


def test_lights_menu_changes() -> None:
    ha = FakeHA()
    ha.state["attributes"].update(supported_color_modes=["color_temp", "rgbw"], effect_list=["Cozy", "Ocean"])
    _run(ha, [({"on": False}, 200), ({"on": True}, 200), ({"brightness": 40}, 200), ({"kelvin": 2700}, 200),
              ({"color": "#ff0001"}, 200), ({"effect": "Cozy"}, 200)], url="/api/lights")
    assert list(zip(ha.paths, ha.calls)) == [
        ("/api/services/light/turn_off", {"entity_id": BULB}),
        ("/api/services/light/turn_on", {"entity_id": BULB}),
        ("/api/services/light/turn_on", {"entity_id": BULB, "brightness_pct": 40}),
        ("/api/services/light/turn_on", {"entity_id": BULB, "color_temp_kelvin": 2700}),
        ("/api/services/light/turn_on", {"entity_id": BULB, "rgbw_color": [255, 0, 1, 0]}),  # as sent, not made vivid
        ("/api/services/light/turn_on", {"entity_id": BULB, "effect": "Cozy"}),
    ]


def test_lights_menu_rejects_bad_changes() -> None:
    ha = FakeHA()
    ha.state["attributes"]["effect_list"] = ["Cozy"]
    bad = [{}, {"on": True, "brightness": 50}, {"on": 1}, {"brightness": 0}, {"brightness": True}, {"brightness": 101},
           {"color": "red"}, {"kelvin": 99999}, {"effect": ""}, {"effect": "Disco"}, {"dance": True}, ["on"]]
    _run(ha, [(body, 400) for body in bad], url="/api/lights")
    ha.fail = True
    _run(ha, [({"on": True}, 502)], url="/api/lights")
    assert ha.calls == []


def test_a_choice_by_hand_outlasts_the_music() -> None:
    ha = FakeHA()
    _run(ha, [({"color": "#ff8000"}, 200), (("/api/lights", {"kelvin": 4000}), 200), ({"color": None}, 200)])
    assert ha.calls[-1] == {"entity_id": BULB, "color_temp_kelvin": 4000}  # not put back as before the music


def test_lights_menu_reads_the_lights() -> None:
    ha = FakeHA()
    lights = MusicLights(httpx.AsyncClient(transport=httpx.MockTransport(ha)), "http://ha", "token", (BULB,),
                         Path(tempfile.mkdtemp()) / "music_lights.json")
    channel = AppChannel(frozenset({"me@example.com"}), None, Store(":memory:"), 0, lights=lights)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            r = await client.get("/api/lights", headers=ME)
            assert await r.json() == [{"entity_id": BULB, "state": "on", "brightness": 50, "kelvin": 2700, "effect": None}]
            ha.fail = True
            assert (await client.get("/api/lights", headers=ME)).status == 502

    asyncio.run(go())


def test_off_when_not_set_up() -> None:
    channel = AppChannel(frozenset({"me@example.com"}), None, Store(":memory:"), 0)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            assert (await client.post("/api/music-lights", headers=ME, json={"color": "#ff8000"})).status == 404
            assert (await client.get("/api/lights", headers=ME)).status == 404
            assert (await client.post("/api/lights", headers=ME, json={"on": True})).status == 404

    asyncio.run(go())


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"MUSIC_LIGHTS": "switch.fan"}, "MUSIC_LIGHTS must be"),
        ({"MUSIC_LIGHTS": BULB}, "HOME_ASSISTANT_TOKEN"),
        ({"MUSIC_LIGHTS": BULB, "HOME_ASSISTANT_TOKEN": "t", "APP_ALLOWED_LOGINS": ""}, "APP_ALLOWED_LOGINS"),
        ({"MUSIC_LIGHTS": f"{BULB}, light.lamp", "HOME_ASSISTANT_TOKEN": "t"}, None),
    ],
)
def test_music_lights_config(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], error: str | None) -> None:
    for name in ("IVY_SERVER_URL", "TRAINER_MODEL", "HOME_ASSISTANT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "gpt-6-luna")
    monkeypatch.setenv("APP_ALLOWED_LOGINS", "me@example.com")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if error:
        with pytest.raises(config.ConfigError, match=error):
            config.load()
    else:
        assert config.load().music_lights == (BULB, "light.lamp")
