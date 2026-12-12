import pytest

from homebot.quick import light_command


@pytest.mark.parametrize(
    ("said", "args"),
    [
        ("Turn off the lights.", {"action": "turn_off"}),
        ("Lights off", {"action": "turn_off"}),
        ("switch the light on please", {"action": "turn_on"}),
        ("Turn the room lights to blue.", {"action": "turn_on", "color": "blue"}),
        ("Turned the lights to white.", {"action": "turn_on", "kelvin": 6500}),  # Whisper's "turned"
        ("make the lights warm white", {"action": "turn_on", "kelvin": 2700}),
        ("Dim the lights to 30%.", {"action": "turn_on", "brightness_pct": 30}),
        ("set the light to 100 percent", {"action": "turn_on", "brightness_pct": 100}),
        # Anything less plain is the model's.
        ("set the light to 0%", None),
        ("dim the lights", None),
        ("make the hall light blue", None),
        ("turn the lights blue and remind me at 9", None),
        ("are the lights on?", None),
        ("turn off the TV", None),
        ("lights", None),
    ],
)
def test_plain_light_commands(said: str, args: dict[str, object] | None) -> None:
    assert light_command(said) == args
