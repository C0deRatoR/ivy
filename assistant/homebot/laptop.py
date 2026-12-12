"""Controls for the laptop that runs Ivy's speaker: suspend, lock, volume and what's playing.

Like the phone's actions: the server's agent offers laptop_control only for messages from the
laptop, checks the arguments and hands the action back; the laptop runs it and reports.
"""

import asyncio
import os

from openai.types.chat import ChatCompletionToolParam

from .tools import ToolError, _arg, _text, _tool

ACTIONS = ("suspend", "lock", "volume_up", "volume_down", "set_volume", "mute", "unmute",
           "media_play", "media_pause", "media_next", "media_previous", "now_playing")
VOLUME_STEP = "10%"  # "a bit louder"
SUSPEND_DELAY = "3s"  # the reply's chime plays before the laptop sleeps
COMMAND_TIMEOUT = 10  # seconds

LAPTOP_TOOLS: list[ChatCompletionToolParam] = [
    _tool(
        "laptop_control",
        "Control the laptop this message came from: suspend it, lock its screen, or change its volume. "
        "volume_up and volume_down change it by 10%; set_volume takes a percent. The media_ actions and "
        "now_playing work on whatever plays on the laptop: the Spotify app, Apple Music or YouTube in the browser.",
        {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "percent": {"type": "integer", "description": "0 to 100, only for set_volume"},
        },
        optional=("percent",),
    ),
]
LAPTOP_TOOL_NAMES = frozenset(t["function"]["name"] for t in LAPTOP_TOOLS)


def check(name: str, args: dict[str, object]) -> dict[str, object]:
    """Validate model-written arguments before they reach the laptop. Returns the clean arguments."""
    if name != "laptop_control":
        raise ToolError(f"Unknown laptop action {name}")
    action = _text(args, "action")
    if action not in ACTIONS:
        raise ToolError(f"action must be one of {', '.join(ACTIONS)}")
    if action != "set_volume":
        return {"action": action}
    percent = int(str(_arg(args, "percent", int)))
    if not 0 <= percent <= 100:
        raise ToolError("percent must be between 0 and 100")
    return {"action": action, "percent": percent}


def label(name: str, args: dict[str, object]) -> str:
    action = str(args.get("action"))
    if action == "set_volume":
        return f"Set the laptop's volume to {args.get('percent')}%"
    return {"suspend": "Suspend the laptop", "lock": "Lock the laptop", "mute": "Mute the laptop",
            "unmute": "Unmute the laptop", "volume_up": "Turn the laptop up",
            "volume_down": "Turn the laptop down", "media_play": "Play on the laptop",
            "media_pause": "Pause the laptop", "media_next": "Next track on the laptop",
            "media_previous": "Previous track on the laptop", "now_playing": "What's playing on the laptop"}.get(action, name)


async def run(action: object) -> dict[str, object]:
    """Run one action the server handed over; the result is what /api/actions takes."""
    if not isinstance(action, dict) or not isinstance(action.get("id"), str):
        return {"id": "?", "ok": False, "detail": "The server sent a malformed action."}
    try:
        args = check(str(action.get("name")), action.get("args") if isinstance(action.get("args"), dict) else {})
        ok, detail = await _perform(args)
    except ToolError as e:
        ok, detail = False, str(e)
    return {"id": action["id"], "ok": ok, "detail": detail}


async def _perform(args: dict[str, object]) -> tuple[bool, str]:
    sink = "@DEFAULT_SINK@"
    match args["action"]:
        case "suspend":
            # A transient timer instead of suspending now, so the reply is spoken first.
            ok, detail = await _exec("systemd-run", "--user", f"--on-active={SUSPEND_DELAY}", "systemctl", "suspend")
            return ok, "suspending in a few seconds" if ok else detail
        case "lock":
            # A user service has no session of its own; lock the graphical one (hypridle runs the locker).
            ok, session = await _exec("loginctl", "show-user", str(os.getuid()), "-p", "Display", "--value")
            if not ok or not session:
                return False, f"no graphical session to lock ({session or 'none found'})"
            ok, detail = await _exec("loginctl", "lock-session", session)
            return ok, "locked" if ok else detail
        case "volume_up" | "volume_down" as direction:
            step = ("+" if direction == "volume_up" else "-") + VOLUME_STEP
            ok, detail = await _exec("pactl", "set-sink-volume", sink, step)
        case "set_volume":
            ok, detail = await _exec("pactl", "set-sink-volume", sink, f"{args['percent']}%")
        case "mute" | "unmute" as mute:
            ok, detail = await _exec("pactl", "set-sink-mute", sink, "1" if mute == "mute" else "0")
        case "media_play" | "media_pause" | "media_next" | "media_previous" | "now_playing":
            return await _media(str(args["action"]))
        case _:
            return False, f"unknown action {args['action']}"
    return ok, detail or "done"


async def _media(action: str) -> tuple[bool, str]:
    """Through playerctl (MPRIS), which sees the Spotify app and every browser tab with sound."""
    ok, listed = await _exec("playerctl", "-a", "metadata", "--format", "{{playerInstance}}|{{status}}|{{artist}}|{{title}}")
    players = [line.split("|", 3) for line in listed.splitlines() if line.count("|") >= 3] if ok else []
    if not players:
        return False, "nothing is open that plays media on the laptop"
    if action == "now_playing":
        return True, "; ".join(f"{status}: {_track(artist, title)} ({instance.split('.')[0]})" for instance, status, artist, title in players)
    if action == "media_pause":
        ok, detail = await _exec("playerctl", "-a", "pause")
        return ok, "paused" if ok else detail
    # The player that's playing, else the first paused one (playerctl's own pick is just the first listed).
    instance, _, artist, title = min(players, key=lambda p: {"Playing": 0, "Paused": 1}.get(p[1], 2))
    verb = {"media_play": "play", "media_next": "next", "media_previous": "previous"}[action]
    ok, detail = await _exec("playerctl", "-p", instance, verb)
    done = f"playing {_track(artist, title)}" if verb == "play" else f"skipped to the {verb} track"
    return ok, f"{done} ({instance.split('.')[0]})" if ok else detail


def _track(artist: str, title: str) -> str:
    return f"{title} by {artist}" if artist else title or "untitled"


async def _exec(*cmd: str) -> tuple[bool, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as e:
        return False, f"{cmd[0]} failed: {e}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), COMMAND_TIMEOUT)
    except TimeoutError:
        proc.kill()
        return False, f"{cmd[0]} took too long"
    if proc.returncode:
        return False, (err or out).decode(errors="replace").strip()[:300] or f"{cmd[0]} exited {proc.returncode}"
    return True, out.decode(errors="replace").strip()
