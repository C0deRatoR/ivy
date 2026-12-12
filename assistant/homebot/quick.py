"""Plain light commands ("lights off", "turn the lights blue", "set the light to 40%"), recognised
without the model: it adds a round trip of a second or more to the commands said most often.
Anything else, or anything less plain, goes to the model as before.
"""

import re

# Whisper often hears "turn" as "turned".
_VERB = r"(?:turn|turned|switch|switched|set|make|change|put|dim)"
_LIGHTS = r"(?:the )?(?:room )?lights?"
# Plain CSS colour names Home Assistant knows; white and warm white are temperatures instead.
COLOURS = frozenset({
    "red", "green", "blue", "yellow", "orange", "purple", "pink", "cyan", "magenta", "violet",
    "lime", "teal", "indigo", "gold", "lavender", "turquoise", "crimson", "coral",
})
WHITES = {"white": 6500, "cool white": 6500, "warm white": 2700, "warm": 2700}
_ON_OFF = re.compile(rf"^(?:{_VERB} )?(?:(on|off) {_LIGHTS}|{_LIGHTS} (on|off))$")
_SETTING = re.compile(rf"^(?:{_VERB} )?{_LIGHTS} (?:to |in )?(.+)$")
_PERCENT = re.compile(r"^(\d{1,3}) percent(?: brightness)?$")
_POLITE = re.compile(r"^(?:please |can you |could you )+|(?: please| thanks| thank you| now)+$")


def light_command(text: str) -> dict[str, object] | None:
    """ha_control's arguments, less the entity, for a plain command to the light; else None."""
    said = " ".join(re.sub(r"[^\w\s%]", " ", text.lower().replace("%", " percent")).split())
    said = _POLITE.sub("", said)
    if match := _ON_OFF.match(said):
        return {"action": "turn_on" if (match[1] or match[2]) == "on" else "turn_off"}
    if not (match := _SETTING.match(said)):
        return None
    setting = match[1]
    if setting in COLOURS:
        return {"action": "turn_on", "color": setting}
    if setting in WHITES:
        return {"action": "turn_on", "kelvin": WHITES[setting]}
    if (percent := _PERCENT.match(setting)) and 1 <= int(percent[1]) <= 100:
        return {"action": "turn_on", "brightness_pct": int(percent[1])}
    return None
