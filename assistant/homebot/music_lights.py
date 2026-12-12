"""Room lights in the music's colours. Starsong on the laptop sends its lead colour each time the
album changes, and null once the music stops or the option is off, which puts each light back.

A light that is off is turned on: the user wants music to light the room, as Starsong does when it
reaches the bulb itself. It isn't turned back off when the music stops.
"""

import asyncio
import colorsys
import json
import re
from pathlib import Path
from typing import Any

import httpx

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
WHITE_KELVIN = 6500  # white is daylight: rgb 255,255,255 gave the bulb's warm white LED
# The attribute that holds a light's colour in each colour mode, to put it back as it was.
MODE_ATTRIBUTE = {"color_temp": "color_temp_kelvin", "hs": "hs_color", "xy": "xy_color", "rgb": "rgb_color",
                  "rgbw": "rgbw_color", "rgbww": "rgbww_color"}


class LightsError(Exception):
    """Home Assistant couldn't be reached or refused the change."""


class MusicLights:
    def __init__(self, http: httpx.AsyncClient, ha_url: str, ha_token: str, entities: tuple[str, ...], path: Path) -> None:
        self.http = http
        self.ha_url = ha_url
        self.headers = {"Authorization": f"Bearer {ha_token}"}
        self.entities = entities
        # On disk: after a restart mid-song, the next colour would otherwise save the coloured
        # light as how it was, and the music could never be undone.
        self.path = path
        self.saved: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}
        self.lock = asyncio.Lock()  # a restore must not interleave with a colour change

    async def show(self, color: str) -> None:
        rgb = _vivid([int(color[i : i + 2], 16) for i in (1, 3, 5)])
        async with self.lock:
            for entity in self.entities:
                state = await self._state(entity)
                if entity not in self.saved:
                    self.saved[entity] = _restore(state)
                    self._keep()
                # Full brightness: colours look dim on these bulbs next to white.
                await self._turn_on({"entity_id": entity, **_shade(state, rgb), "brightness_pct": 100})

    async def restore(self) -> None:
        async with self.lock:
            for entity, payload in list(self.saved.items()):
                if (await self._state(entity))["state"] == "on":  # switched off meanwhile: stays off
                    await self._turn_on(payload)
                del self.saved[entity]
                self._keep()

    async def states(self) -> list[dict[str, Any]]:
        """Each light as the laptop's lights menu shows it."""
        return [_summary(await self._state(entity)) for entity in self.entities]

    async def set(self, key: str, value: Any) -> None:
        """One change from the laptop's lights menu to every light, validated by the caller: on (bool),
        brightness (1-100), color ("#rrggbb", sent as is), kelvin or effect. ValueError for an effect
        the light doesn't have."""
        async with self.lock:
            for entity in self.entities:
                # A choice made by hand outlasts the music: when it stops, the light isn't put back.
                if self.saved.pop(entity, None) is not None:
                    self._keep()
                if key == "on" and not value:
                    await self._call("POST", "/api/services/light/turn_off", json={"entity_id": entity})
                    continue
                payload: dict[str, Any] = {"entity_id": entity}
                if key == "brightness":
                    payload["brightness_pct"] = value
                elif key == "kelvin":
                    payload["color_temp_kelvin"] = value
                elif key == "color":
                    payload.update(_shade(await self._state(entity), [int(value[i : i + 2], 16) for i in (1, 3, 5)]))
                elif key == "effect":
                    if value not in (await self._state(entity)).get("attributes", {}).get("effect_list", []):
                        raise ValueError(f"{entity} has no effect called {value!r}.")
                    payload["effect"] = value
                await self._turn_on(payload)

    def _keep(self) -> None:
        self.path.write_text(json.dumps(self.saved))

    async def _state(self, entity: str) -> dict[str, Any]:
        r = await self._call("GET", f"/api/states/{entity}")
        return r.json()

    async def _turn_on(self, payload: dict[str, Any]) -> None:
        await self._call("POST", "/api/services/light/turn_on", json=payload)

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            r = await self.http.request(method, self.ha_url + path, headers=self.headers, **kwargs)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise LightsError(f"Home Assistant answered {e.response.status_code} for {path}") from e
        except httpx.HTTPError as e:
            raise LightsError("Couldn't reach Home Assistant") from e
        return r


def _vivid(rgb: list[int]) -> list[int] | None:
    """The colour at full saturation and value, so the bulb shows the hue and not a pastel of it.
    None for a grey or white (an album without colour, or Starsong paused), which gets 6500K white."""
    h, s, _ = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    if s < 0.15:
        return None
    return [round(c * 255) for c in colorsys.hsv_to_rgb(h, 1, 1)]


def _shade(state: dict[str, Any], rgb: list[int] | None) -> dict[str, Any]:
    """rgb in the light's own colour mode, or 6500K white for None. The white LED stays off for a
    colour: Home Assistant would mix it in and wash it out."""
    if rgb is None:
        return {"color_temp_kelvin": WHITE_KELVIN}
    if "rgbw" in state.get("attributes", {}).get("supported_color_modes", []):
        return {"rgbw_color": [*rgb, 0]}
    return {"rgb_color": rgb}


def _summary(state: dict[str, Any]) -> dict[str, Any]:
    attributes = state.get("attributes", {})
    brightness = attributes.get("brightness")
    return {"entity_id": state["entity_id"], "state": state["state"],
            "brightness": round(brightness * 100 / 255) if brightness is not None else None,
            "kelvin": attributes.get("color_temp_kelvin"), "effect": attributes.get("effect")}


def _restore(state: dict[str, Any]) -> dict[str, Any]:
    attributes = state.get("attributes", {})
    payload: dict[str, Any] = {"entity_id": state["entity_id"]}
    attribute = MODE_ATTRIBUTE.get(attributes.get("color_mode", ""))
    if attribute and attributes.get(attribute) is not None:
        payload[attribute] = attributes[attribute]
    if attributes.get("brightness") is not None:
        payload["brightness"] = attributes["brightness"]
    return payload
