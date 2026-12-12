"""Actions that run on the user's Android phone, not on the server.

The agent offers these only to the Android app. When the model calls one, the server checks the
arguments, then hands the action to the app, which performs it and reports back.
"""

from openai.types.chat import ChatCompletionToolParam

from .tools import ToolError, _arg, _text, _tool

MAX_TEXT = 1000
MAX_NAME = 100
MEDIA_ACTIONS = ("play", "pause", "next", "previous", "now_playing", "search_play")
MEDIA_APPS = ("apple_music", "spotify")  # the app knows their package names

# Screen steps carry Ivy's own one-line reason, which the app shows so the user can follow along.
_WHY = {"why": {"type": "string", "description": "One short sentence for the user on what you are doing "
                "and why, e.g. 'Searching Zepto for Pink Monster'"}}

PHONE_TOOLS: list[ChatCompletionToolParam] = [
    _tool("open_app", "Open an app on the user's phone by its name, e.g. YouTube, Spotify, Swiggy.",
          {"name": {"type": "string"}}),
    _tool(
        "call_contact",
        "Call someone now: the call starts straight away. When several contacts match, ask which one first.",
        {"who": {"type": "string", "description": "A contact name from the phone, or a phone number"}},
    ),
    _tool(
        "whatsapp_message",
        "Write a WhatsApp message. Opens the chat with the text typed in; the user taps send.",
        {
            "who": {"type": "string", "description": "A contact name from the phone, or a phone number"},
            "text": {"type": "string"},
        },
    ),
    _tool(
        "set_alarm",
        "Set an alarm on the phone.",
        {"hour": {"type": "integer", "description": "0 to 23"}, "minute": {"type": "integer"},
         "label": {"type": "string"}},
        optional=("label",),
    ),
    _tool(
        "set_timer",
        "Start a countdown timer on the phone.",
        {"seconds": {"type": "integer", "description": "1 to 86400"}, "label": {"type": "string"}},
        optional=("label",),
    ),
    _tool("navigate", "Open turn-by-turn directions in Maps to a place or address.",
          {"destination": {"type": "string"}}),
    _tool("web_search", "Search the web in the phone's browser.", {"query": {"type": "string"}}),
    _tool(
        "screen_read",
        "Read what is on the phone's screen now: a numbered list of buttons, texts and fields in the "
        "app in front. Use it to work in apps that have no tools of their own (Zepto, Zomato, Blinkit...).",
        _WHY,
    ),
    _tool("screen_tap", "Tap a numbered element from the latest screen_read.",
          {"element": {"type": "integer"}, **_WHY}),
    _tool("screen_type", "Type text into a numbered field from the latest screen_read.",
          {"element": {"type": "integer"}, "text": {"type": "string"}, **_WHY}),
    _tool("screen_scroll", "Scroll the screen.",
          {"direction": {"type": "string", "enum": ["up", "down"]}, **_WHY}),
    _tool("screen_back", "Press the phone's back button.", _WHY),
    _tool(
        "media_control",
        "Control what's playing on the phone, in any app (Apple Music, Spotify, YouTube): play, pause, next, "
        "previous, now_playing, or search_play to play 'query' in 'app'.",
        {
            "action": {"type": "string", "enum": list(MEDIA_ACTIONS)},
            "query": {"type": "string", "description": "For search_play: a song, album, artist or playlist"},
            "app": {"type": "string", "enum": list(MEDIA_APPS)},
        },
        optional=("query", "app"),
    ),
    _tool(
        "whatsapp_unread",
        "Read the user's unread WhatsApp messages (those still in the phone's notifications).",
    ),
    _tool(
        "whatsapp_reply",
        "Reply in a WhatsApp chat that has unread messages. The app shows the reply to the user and sends "
        "it only if they confirm.",
        {"chat": {"type": "string", "description": "The chat's name as shown by whatsapp_unread"},
         "text": {"type": "string"}},
    ),
]

PHONE_TOOL_NAMES = frozenset(t["function"]["name"] for t in PHONE_TOOLS)

# Actions the app runs only after the user taps to confirm: they send something for real.
NEEDS_USER_OK = frozenset({"whatsapp_reply"})


def _short(args: dict[str, object], name: str, limit: int) -> str:
    value = _text(args, name)
    if len(value) > limit:
        raise ToolError(f"'{name}' is longer than {limit} characters")
    return value


def _int(args: dict[str, object], name: str, low: int, high: int) -> int:
    value = int(str(_arg(args, name, int)))
    if not low <= value <= high:
        raise ToolError(f"'{name}' must be between {low} and {high}")
    return value


def _label(args: dict[str, object]) -> dict[str, object]:
    return {"label": _short(args, "label", MAX_NAME)} if args.get("label") else {}


def check(name: str, args: dict[str, object]) -> dict[str, object]:
    """Validate model-written arguments before they reach the phone. Returns the clean arguments."""
    match name:
        case "open_app":
            return {"name": _short(args, "name", MAX_NAME)}
        case "call_contact":
            return {"who": _short(args, "who", MAX_NAME)}
        case "whatsapp_message":
            return {"who": _short(args, "who", MAX_NAME), "text": _short(args, "text", MAX_TEXT)}
        case "set_alarm":
            return {"hour": _int(args, "hour", 0, 23), "minute": _int(args, "minute", 0, 59), **_label(args)}
        case "set_timer":
            return {"seconds": _int(args, "seconds", 1, 86_400), **_label(args)}
        case "navigate":
            return {"destination": _short(args, "destination", MAX_NAME * 2)}
        case "web_search":
            return {"query": _short(args, "query", MAX_NAME * 2)}
        case "whatsapp_unread":
            return {}
        case "screen_read" | "screen_back":
            return {"why": _short(args, "why", MAX_NAME * 2)}
        case "screen_tap":
            return {"element": _int(args, "element", 0, 500), "why": _short(args, "why", MAX_NAME * 2)}
        case "screen_type":
            return {"element": _int(args, "element", 0, 500), "text": _short(args, "text", MAX_NAME * 2),
                    "why": _short(args, "why", MAX_NAME * 2)}
        case "screen_scroll":
            direction = _short(args, "direction", 10)
            if direction not in {"up", "down"}:
                raise ToolError("direction must be up or down")
            return {"direction": direction, "why": _short(args, "why", MAX_NAME * 2)}
        case "whatsapp_reply":
            return {"chat": _short(args, "chat", MAX_NAME), "text": _short(args, "text", MAX_TEXT)}
        case "media_control":
            action = _short(args, "action", 20)
            if action not in MEDIA_ACTIONS:
                raise ToolError(f"action must be one of {', '.join(MEDIA_ACTIONS)}")
            if action != "search_play":
                return {"action": action}
            app = _short(args, "app", 20)
            if app not in MEDIA_APPS:
                raise ToolError(f"app must be one of {', '.join(MEDIA_APPS)}")
            return {"action": action, "query": _short(args, "query", MAX_NAME * 2), "app": app}
        case _:
            raise ToolError(f"Unknown phone action {name}")


def label(name: str, args: dict[str, object]) -> str:
    """What the app shows for the action, e.g. "Alarm at 06:30"."""
    match name:
        case "open_app":
            return f"Open {args['name']}"
        case "call_contact":
            return f"Call {args['who']}"
        case "whatsapp_message":
            return f"WhatsApp {args['who']}: “{args['text']}”"
        case "set_alarm":
            return f"Alarm at {args['hour']:02}:{args['minute']:02}"
        case "set_timer":
            minutes, seconds = divmod(int(str(args["seconds"])), 60)
            if not minutes:
                return f"Timer for {seconds} s"
            return f"Timer for {minutes} min {seconds} s" if seconds else f"Timer for {minutes} min"
        case "navigate":
            return f"Directions to {args['destination']}"
        case "web_search":
            return f"Search for {args['query']}"
        case "whatsapp_unread":
            return "Read unread WhatsApp messages"
        case "screen_read" | "screen_tap" | "screen_type" | "screen_scroll" | "screen_back":
            return str(args["why"])
        case "whatsapp_reply":
            return f"Reply to {args['chat']} on WhatsApp: “{args['text']}”"
        case "media_control":
            if args["action"] == "search_play":
                return f"Play {args['query']} in {str(args['app']).replace('_', ' ').title()}"
            return {"play": "Play", "pause": "Pause", "next": "Next track", "previous": "Previous track",
                    "now_playing": "What's playing"}.get(str(args["action"]), name)
        case _:
            return name
