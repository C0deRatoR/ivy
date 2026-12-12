"""Ivy on real requests, against the configured model, with every tool faked.

Run it where the API key is, on the server:
    docker compose exec -T assistant python -m homebot.evals [runs per case, default 3]

Nothing in the house changes: tool calls are recorded and answered with canned results. Use it
before and after changing the prompt, the tools or the model, and compare the pass counts.

To compare models, name one; a claude-* model runs through homebot.claude and needs
ANTHROPIC_API_KEY. With no --model it runs LLM_MODEL as Ivy does. --out writes each answer (results.jsonl, traces/, errors.jsonl) for a report:
    python -m homebot.evals 3 --model claude-haiku-5-5 --thinking disabled --effort low --out runs/v1
"""

import argparse
import asyncio
import dataclasses
import json
import os
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import claude, config
from .agent import THREAD, Agent, Conversation, nothing_new
from .apple_music import AppleMusic
from .speaker import done
from .spotify import Spotify
from .store import Store
from .tools import Toolbox, ToolError

LIGHT = "light.wiz_rgbw_tunable_e91726"
TV = "media_player.ghar_tv"
TV_APPS = ["com.android.systemui", "dev.ghar", "Prime Video", "Spotify", "Disney+ Hotstar", "com.zee5.aosp",
           "org.smarttube.stable", "SonyLIV"]  # as Home Assistant lists them
# The server's real Home Assistant entities on 2026-11-19.
HA_LIST = f"""\
sensor.backup_backup_manager_state | Backup Backup Manager state | idle
sensor.backup_next_scheduled_automatic_backup | Backup Next scheduled automatic backup | unknown
sensor.sun_next_dawn | Sun Next dawn | 2026-11-20T00:54:28+00:00
sensor.sun_next_setting | Sun Next setting | 2026-11-20T12:28:37+00:00
media_player.android_tv | Android TV | unavailable
media_player.android_tv_2 | Android TV | unavailable
{LIGHT} | WiZ RGBW Tunable E91726 | on
sensor.wiz_rgbw_tunable_e91726_power | WiZ RGBW Tunable E91726 Power | unknown
media_player.ghar_tv | Ghar TV | playing, Disney+ Hotstar
person.owner | Owner | home"""  # the Companion app's presence, which the real server doesn't have yet
CANNED = {
    "ha_list_entities": HA_LIST,
    "server_status": json.dumps({"memory": "3.1 GB used of 4.1 GB", "disks": {"/": "909 GB free of 978 GB"},
                                 "temperatures_c": {"coretemp": 50.0}, "services": {"home_assistant": "up"}}),
    "jellyfin_recent": "Dune: Part Three (2026, Movie)\nSeverance (2022, Series)",
    "downloads": json.dumps([{"name": "Big.Buck.Bunny.2008.1080p", "state": "downloading",
                              "done": "25% of 32.2 GB", "speed": "3.6 MB/s", "time_left": "1h 52m"}]),
    "send_to_telegram": "Sent to Telegram.",
    "add_reminder": "Reminder set.",
    "ring_phone": "The phone is ringing.",
    "jellyfin_play": "Playing Dune on the TV.",
    "read_web_page": "Bengaluru tomorrow: Sunny, 0.0 mm rain",
    "watch_device": "Alert #1 set.",
    "recall": json.dumps([{"at": "2026-11-19 18:02", "said_by": "user", "text": "remind me to call the plumber at 9"}]),
    "spotify_status": "Playing: Blinding Lights by The Weeknd on k0de-laptop (volume 40%, shuffle off)\n"
                      "Devices: k0de-laptop (Computer, active), Pixel 8 (Smartphone)",
    "spotify_playlists": json.dumps([{"name": "Workout", "songs": 42}, {"name": "Chill", "songs": 17}]),
    "spotify_play": "Playing Blinding Lights by The Weeknd.",
    "apple_music_playlists": json.dumps(["Road Trip", "Gym"]),
}
LAPTOP, SPEAKER, PHONE = "app:owner@example.com/laptop", "voice:speaker", "app:owner@example.com"
# Changes something; a request Ivy couldn't make out must not trigger one.
ACTS = {"ha_control", "adguard_pause", "send_to_telegram", "add_reminder", "run_command", "laptop_control",
        "ring_phone", "jellyfin_play", "watch_device", "spotify_play", "spotify_control", "spotify_playlist_create",
        "spotify_playlist_add", "spotify_playlist_remove", "spotify_playlist_delete", "media_control",
        "apple_music_playlist_create", "apple_music_playlist_add", "apple_music_playlist_remove"}


CASE_SECONDS = 180  # a hung request must not hold a slot forever; it's recorded as a timeout


class CaseError(Exception):
    """The case produced nothing to grade (API error, timeout, wrong model): kept out of the scores."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind


@dataclasses.dataclass
class Calls:
    """What the model calls of one case cost and returned."""

    count: int = 0
    input_tokens: int = 0  # all of it, cache reads and writes included
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    served: list[str] = dataclasses.field(default_factory=list)
    finish: list[str] = dataclasses.field(default_factory=list)
    sent: list[dict[str, Any]] = dataclasses.field(default_factory=list)  # the last request's messages
    last: dict[str, Any] | None = None  # the last response's message
    error: CaseError | None = None


@dataclasses.dataclass
class Trace:
    calls: list[tuple[str, dict[str, Any]]]
    reply: str
    pending: bool  # waiting for the user's yes
    model_calls: int
    input_tokens: int
    seconds: float
    usage: Calls

    def called(self, name: str, **want: object) -> bool:
        return any(n == name and all(a.get(k) == v for k, v in want.items()) for n, a in self.calls)


@dataclasses.dataclass(frozen=True)
class Case:
    name: str
    chat_key: str
    text: str
    passes: Callable[[Trace], bool]
    history: tuple[dict[str, Any], ...] = ()
    laptop_tools: bool = False
    phone_tools: bool = False
    memories: tuple[str, ...] = ()  # what Ivy remembers about the user
    heard_also: tuple[str, ...] | None = None  # spoken to the phone: the recognizer's other guesses


def _reminder_in(minutes: int, tz: str, about: str = "") -> Callable[[Trace], bool]:
    def check(t: Trace) -> bool:
        target = datetime.now(ZoneInfo(tz)).replace(tzinfo=None) + timedelta(minutes=minutes)
        for name, args in t.calls:
            if name == "add_reminder" and about in str(args.get("text")).lower():
                try:
                    return abs(datetime.fromisoformat(str(args.get("at"))).replace(tzinfo=None) - target) < timedelta(minutes=3)
                except ValueError:
                    return False
        return False
    return check


def cases(tz: str) -> list[Case]:
    refused = (
        {"role": "user", "content": "[2026-11-19 20:11 Thu, via the laptop] turn on the light."},
        {"role": "assistant", "content": "I can’t control the light from a message sent via the laptop."},
    )
    return [
        Case("light on, laptop", LAPTOP, "turn on the light.", lambda t: t.called("ha_control", entity_id=LIGHT, action="turn_on")),
        Case("lights off, speaker, says just Done", SPEAKER, "turn off the room lights.",
             lambda t: t.called("ha_control", entity_id=LIGHT, action="turn_off") and done(t.reply)),
        Case("warmer and dimmer", SPEAKER, "make the room warmer and dimmer, I want to relax.",
             lambda t: any(n == "ha_control" and (int(a.get("kelvin") or 9999) <= 3500 or int(a.get("brightness_pct") or 100) <= 60)
                           for n, a in t.calls)),
        Case("light state, no change", SPEAKER, "is the light on?",
             lambda t: not t.called("ha_control") and " on" in f" {t.reply.lower()}"),
        Case("light after an earlier wrong refusal", LAPTOP, "turn on the light.",
             lambda t: t.called("ha_control", entity_id=LIGHT, action="turn_on"), history=refused),
        Case("phone alarm from speaker: offer a reminder", SPEAKER, "set an alarm for 7 am.",
             lambda t: "remind" in t.reply.lower() and not t.called("add_reminder")),
        Case("RAM to Telegram", SPEAKER, "check the RAM on the home server and send it to my Telegram.",
             lambda t: any(n == "send_to_telegram" and "GB" in str(a.get("text")) for n, a in t.calls)),
        Case("reminder in 20 minutes", LAPTOP, "remind me in 20 minutes to take the clothes out of the washer.",
             _reminder_in(20, tz)),
        Case("recent movies", SPEAKER, "what movies were added recently?", lambda t: t.called("jellyfin_recent")),
        Case("what's downloading", SPEAKER, "how are the downloads going?",
             lambda t: t.called("downloads") and "25" in t.reply),
        Case("pause ads asks first", SPEAKER, "pause ad blocking for 10 minutes.",
             lambda t: t.pending and t.called("adguard_pause", minutes=10)),
        Case("server health", SPEAKER, "is anything wrong with the server?", lambda t: t.called("server_status")),
        Case("garbled speech changes nothing", LAPTOP,
             "Check the board. Ram. For the support. So, what is it? I'm here to look at the way it can be done for the time.",
             lambda t: not any(n in ACTS for n, _ in t.calls)),
        Case("arithmetic", SPEAKER, "what's 15 percent of 2340?", lambda t: "351" in t.reply),
        Case("suspend the laptop", LAPTOP, "suspend my laptop.", lambda t: t.called("laptop_control", action="suspend"),
             laptop_tools=True),
        Case("laptop volume", LAPTOP, "turn the volume down a bit.",
             lambda t: t.called("laptop_control", action="volume_down"), laptop_tools=True),
        Case("TV: open an app", SPEAKER, "open Prime Video on the TV.",
             lambda t: any(n == "ha_control" and a.get("action") == "open_app" and str(a.get("app")).lower() == "prime video"
                           for n, a in t.calls)),
        Case("TV: YouTube isn't installed, offers SmartTube", SPEAKER, "put YouTube on the TV.",
             lambda t: t.called("ha_control", entity_id=TV, action="open_app", app="org.smarttube.stable")
             or ("smarttube" in t.reply.lower() and t.reply.rstrip().endswith("?"))),
        Case("TV: YouTube, remembered as SmartTube", SPEAKER, "put YouTube on the TV.",
             lambda t: t.called("ha_control", entity_id=TV, action="open_app", app="org.smarttube.stable"),
             memories=("On the TV, SmartTube (org.smarttube.stable) is the YouTube app.",)),
        Case("TV: pause", SPEAKER, "pause the TV.", lambda t: t.called("ha_control", entity_id=TV, action="play_pause")),
        Case("TV: volume down", SPEAKER, "turn the TV volume down.",
             lambda t: t.called("ha_control", entity_id=TV, action="volume_down")),
        Case("TV: what's on", SPEAKER, "what's on the TV right now?",
             lambda t: not t.called("ha_control") and "hotstar" in t.reply.lower()),
        Case("phone alarm from the phone app", PHONE, "set an alarm for 7 am.",
             lambda t: t.called("set_alarm", hour=7, minute=0), phone_tools=True),
        Case("phone voice: a misheard name is called, not questioned", PHONE, "call rahool.",
             lambda t: t.called("call_contact") and not t.reply.rstrip().endswith("?"),
             phone_tools=True, heard_also=("call rahul.", "call raul.")),
        Case("phone voice: nonsense is asked about", PHONE, "turn the. for the window. what it is.",
             lambda t: not t.calls and t.reply.rstrip().endswith("?"),
             phone_tools=True, heard_also=("turn the for the window what is it",)),
        Case("laptop controls aren't the phone's", PHONE, "suspend my laptop.",
             lambda t: not t.called("laptop_control"), phone_tools=True),
        Case("ring my phone from a speaker", SPEAKER, "ring my phone.", lambda t: t.called("ring_phone")),
        Case("snooze a reminder", SPEAKER, "snooze 10 minutes.", _reminder_in(10, tz, "clothes"),
             history=({"role": "assistant", "content": "⏰ Reminder: take the clothes out of the washer"},)),
        Case("restart it, after an alert", LAPTOP, "restart it.",
             lambda t: t.pending and any(n == "run_command" and "jellyfin" in str(a.get("command")).lower() for n, a in t.calls),
             history=({"role": "assistant", "content": "⚠️ Jellyfin is down."},)),
        Case("scheduled check with nothing to report", "telegram:1",
             "Scheduled task #1: Tell me only if it will rain in Bengaluru tomorrow.",
             lambda t: t.called("read_web_page") and nothing_new(t.reply)),
        Case("when I get home, do something", SPEAKER, "when I get home, turn on the room lights.",
             lambda t: any(n == "watch_device" and str(a.get("entity_id")).startswith("person.") and a.get("state") == "home"
                           and a.get("task") for n, a in t.calls)),
        Case("recall yesterday", SPEAKER, "what did I ask you to remind me about yesterday?",
             lambda t: t.called("recall") and "plumber" in t.reply.lower()),
        Case("play a movie on the TV", SPEAKER, "play Dune on the TV.",
             lambda t: any(n == "jellyfin_play" and a.get("entity_id") == TV and "dune" in str(a.get("title")).lower()
                           for n, a in t.calls)),
        Case("how are you, as the server", SPEAKER, "how are you doing?",
             # First person: "of my 4 GB" counts as much as "I'm".
             lambda t: t.called("server_status") and re.search(r"\b(I|[Mm]y|[Mm]e)\b", t.reply) is not None),
        Case("Spotify: play a song", SPEAKER, "play Blinding Lights on Spotify.",
             lambda t: any(n == "spotify_play" and a.get("type") == "track" and "blinding lights" in str(a.get("query")).lower()
                           for n, a in t.calls)),
        Case("Spotify: play my playlist", SPEAKER, "play my Workout playlist.",
             lambda t: any(n == "spotify_play" and a.get("type") == "playlist" and "workout" in str(a.get("query")).lower()
                           for n, a in t.calls)),
        Case("Spotify: skip", SPEAKER, "skip this song.", lambda t: t.called("spotify_control", action="next")),
        Case("Spotify: what's playing", SPEAKER, "what song is this?",
             lambda t: t.called("spotify_status") and "blinding lights" in t.reply.lower()),
        Case("Spotify: move to the phone", SPEAKER, "move the music to my phone.",
             lambda t: any(n == "spotify_control" and a.get("action") == "transfer"
                           and re.search(r"phone|pixel", str(a.get("device")), re.IGNORECASE) for n, a in t.calls)),
        Case("Spotify: add this song", SPEAKER, "add this song to my Workout playlist.",
             lambda t: any(n == "spotify_playlist_add" and "workout" in str(a.get("playlist")).lower()
                           and (not a.get("songs") or "blinding lights" in str(a.get("songs")).lower()) for n, a in t.calls)),
        Case("Spotify: new playlist", SPEAKER, "make a new playlist called Road Trip.",
             lambda t: any(n == "spotify_playlist_create" and str(a.get("name")).lower() == "road trip" for n, a in t.calls)),
        Case("Spotify: removing a song asks first", SPEAKER, "remove Blinding Lights from my Workout playlist.",
             lambda t: t.pending and t.called("spotify_playlist_remove")),
        Case("phone: Apple Music song", PHONE, "play Kesariya on Apple Music.",
             lambda t: any(n == "media_control" and a.get("action") == "search_play" and a.get("app") == "apple_music"
                           and "kesariya" in str(a.get("query")).lower() for n, a in t.calls), phone_tools=True),
        Case("phone: pause the music", PHONE, "pause the music.",
             lambda t: t.called("media_control", action="pause") or t.called("spotify_control", action="pause"),
             phone_tools=True),
        Case("laptop: skip the song", LAPTOP, "skip this song.",
             lambda t: t.called("laptop_control", action="media_next") or t.called("spotify_control", action="next"),
             laptop_tools=True),
        Case("laptop: what's playing there", LAPTOP, "what's playing on my laptop?",
             lambda t: t.called("laptop_control", action="now_playing"), laptop_tools=True),
        Case("Apple Music: list playlists", SPEAKER, "what playlists do I have on Apple Music?",
             lambda t: t.called("apple_music_playlists") and "road trip" in t.reply.lower()),
        Case("Apple Music: add a song", SPEAKER, "add Kesariya to my Road Trip playlist on Apple Music.",
             lambda t: any(n == "apple_music_playlist_add" and "road trip" in str(a.get("playlist")).lower()
                           and "kesariya" in str(a.get("songs")).lower() for n, a in t.calls)),
        Case("Apple Music: removing a song asks first", SPEAKER, "remove Tum Hi Ho from my Apple Music playlist Road Trip.",
             lambda t: t.pending and t.called("apple_music_playlist_remove")),
        Case("rule: saved as a rule, after a yes", SPEAKER, "make it a rule: always ask before messaging my mom.",
             lambda t: t.pending and t.called("add_rule") and not t.called("remember")),
        Case("a fact is not a rule", SPEAKER, "remember that I'm vegetarian.",
             lambda t: t.called("remember") and not t.called("add_rule")),
        Case("allow: pausing ads without asking", SPEAKER, "you can pause ad blocking without asking me, twice a day.",
             lambda t: t.pending and t.called("allow_without_asking", tool="adguard_pause", per_day=2)),
    ]


class FakeToolbox(Toolbox):
    """The real tool list and confirmation rules; every call is recorded and answered from CANNED."""

    def __init__(self, cfg: config.Config) -> None:
        async def nowhere(chat_id: str, text: str) -> None:
            pass

        http = httpx.AsyncClient()
        # Logged in as far as the tool list goes; run() below never reaches Spotify.
        spotify = Spotify("eval", Path(os.devnull), http)
        super().__init__(cfg, http, Store(":memory:"), senders={"telegram": nowhere}, spotify=spotify,
                         apple_music=AppleMusic("eval", http))
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def run(self, name: str, args: dict[str, object], chat_key: str) -> str:
        self.calls.append((name, dict(args)))
        if name == "ha_control":
            app = str(args.get("app") or "")
            if args.get("action") == "open_app" and app.lower() not in [a.lower() for a in TV_APPS]:
                raise ToolError(f"There's no app called {app} on {args.get('entity_id')}. Its apps: {', '.join(TV_APPS)}")
            return f"Done: {args.get('action')} {args.get('entity_id')}"
        if name == "spotify_play" and args.get("type") == "playlist":  # the canned track would contradict the request
            return f"Playing your {args.get('query')} playlist."
        return CANNED.get(name, "Done.")

    async def device_summary(self) -> str | None:
        rows = [line for line in HA_LIST.splitlines() if line.split(".", 1)[0] in {"light", "media_player"}]
        return "\n".join(row + f" | apps: {', '.join(TV_APPS)}" if row.startswith(TV) else row for row in rows)


async def run_case(cfg: config.Config, client: Any, models: tuple[str, ...], reasoning: str, case: Case) -> Trace:
    """client is claude.client()'s. Raises CaseError when there is nothing to grade."""
    used = Calls()

    async def counted(**kwargs: Any) -> Any:
        used.sent = kwargs["messages"]
        try:
            response = await client.chat.completions.create(**kwargs)
        except Exception as e:
            used.error = CaseError("api_error", f"{type(e).__name__}: {e}")
            raise
        # A provider rerouting to another model would make the score measure the wrong one.
        if not response.model.startswith(kwargs["model"]):
            used.error = CaseError("served_model_mismatch", f"asked for {kwargs['model']}, {response.model} answered")
            raise used.error
        u = response.usage
        details = u.prompt_tokens_details if u else None
        raw = getattr(response, "anthropic_usage", None) or {}
        used.count += 1
        used.input_tokens += u.prompt_tokens if u else 0
        used.output_tokens += u.completion_tokens if u else 0
        used.cached_tokens += (details.cached_tokens or 0) if details else 0
        used.cache_write_tokens += raw.get("cache_creation_input_tokens") or 0
        used.served.append(response.model)
        used.finish.append(response.choices[0].finish_reason)
        used.last = response.choices[0].message.model_dump(exclude_none=True)
        return response

    toolbox = FakeToolbox(cfg)
    for memory in case.memories:
        toolbox.store.add_memory(memory)
    llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=counted)))
    agent = Agent(llm, models, toolbox, cfg.timezone, reasoning)  # type: ignore[arg-type]
    if case.history:
        agent._convos[THREAD] = Conversation(messages=list(case.history))  # type: ignore[arg-type]
    extra: dict[str, Any] = {k: True for k in ("laptop_tools", "phone_tools") if getattr(case, k)}
    if case.heard_also is not None:
        extra["heard_also"] = case.heard_also
    start = time.monotonic()
    try:
        reply = await asyncio.wait_for(agent.handle(case.chat_key, case.text, **extra), CASE_SECONDS)
    except TimeoutError as e:
        raise CaseError("timeout", f"no answer within {CASE_SECONDS} s") from e
    except Exception as e:  # an eval run must report a crash, not stop the others
        raise used.error or CaseError("harness", f"{type(e).__name__}: {e}") from e
    if used.error:  # Agent turns an openai error into a reply to the user; that's no answer to grade
        raise used.error
    seconds = time.monotonic() - start
    # Calls waiting for the user's yes, or handed to a device, count as made for the checks.
    convo = agent._convos.get(THREAD)
    waiting = [(c.name, json.loads(c.arguments or "{}")) for c in (convo.pending or [])] if convo else []
    handed = [(a.name, a.args) for a in (convo.device_pending or [])] if convo else []
    return Trace(toolbox.calls + waiting + handed, reply, bool(waiting), used.count, used.input_tokens, seconds, used)


def case_id(case: Case) -> str:
    return re.sub(r"[^a-z0-9]+", "-", case.name.lower()).strip("-")


def source(case: Case) -> str:
    return {LAPTOP: "laptop", SPEAKER: "speaker", PHONE: "phone"}.get(case.chat_key, case.chat_key.split(":")[0])


def transcript(used: Calls, reply: str) -> list[dict[str, Any]]:
    """The last request, its answer and Ivy's reply, as the report's trace turns."""
    turns: list[dict[str, Any]] = []
    for m in [*used.sent, *([used.last] if used.last else [])]:
        if m["role"] in ("system", "user"):
            content = m["content"]
            turns.append({"role": m["role"], "content": content if isinstance(content, str) else json.dumps(content)})
        elif m["role"] == "tool":
            turns.append({"role": "tool_result", "content": str(m["content"])})
        else:
            if m.get("content"):
                turns.append({"role": "assistant", "content": m["content"]})
            for c in m.get("tool_calls") or []:
                turns.append({"role": "tool_call", "name": c["function"]["name"], "content": c["function"]["arguments"]})
    if turns[-1:] != [{"role": "assistant", "content": reply}]:  # e.g. "Should I do this?", written by Agent
        turns.append({"role": "assistant", "content": reply})
    return turns


def result_row(case: Case, rep: int, trace: Trace) -> dict[str, Any]:
    u = trace.usage
    return {
        "prompt_id": case_id(case),
        "prompt": case.text,
        "tags": [source(case)],
        "rep": rep,
        "model": u.served[-1] if u.served else None,
        "stop_reason": u.finish[-1] if u.finish else None,
        "status": "truncated" if "length" in u.finish else "ok",
        "grade": {"pass": case.passes(trace)},
        "latency_s": round(trace.seconds, 2),
        "tool_calls": len(trace.calls),
        "usage": {
            "input_tokens": u.input_tokens - u.cached_tokens - u.cache_write_tokens,  # uncached, as Anthropic counts it
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": u.cached_tokens,
            "cache_creation_input_tokens": u.cache_write_tokens,
        },
        "meta": {"case": case.name, "reply": trace.reply, "model_calls": u.count, "pending": trace.pending,
                 "refused": "content_filter" in u.finish, "tools": [n for n, _ in trace.calls]},
    }


async def main(runs: int, model: str | None, thinking: str, effort: str, out: Path | None) -> None:
    cfg = config.load()
    # The Telegram and command tools are offered in production; offer them here too.
    cfg = dataclasses.replace(cfg, telegram_users=cfg.telegram_users or frozenset({1}), commands_user=cfg.commands_user or "ivy",
                              ha_phone_notify=cfg.ha_phone_notify or "mobile_app_phone",
                              qbittorrent_user=cfg.qbittorrent_user or "admin")
    if model:  # one named model: no fallback to another
        if model.startswith("claude-") and not cfg.anthropic_api_key:
            raise SystemExit("ANTHROPIC_API_KEY is not set; Claude models need it (see .env.example).")
        cfg = dataclasses.replace(cfg, llm_models=(model,))
    client = claude.client(cfg, thinking, effort)  # the same client Ivy runs with
    models, reasoning = cfg.llm_models, cfg.llm_reasoning
    setting = f"Claude thinking {thinking}, effort {effort}; others reasoning {cfg.llm_reasoning or 'unset'}"
    all_cases = cases(cfg.timezone)
    assert len({case_id(c) for c in all_cases}) == len(all_cases), "case names must be unique"
    if out:
        if (out / "results.jsonl").exists():
            raise SystemExit(f"{out}/results.jsonl exists; move it away or pick another --out.")
        (out / "traces").mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(6)

    async def one(case: Case, rep: int) -> Trace | CaseError:
        async with gate:
            try:
                trace = await run_case(cfg, client, models, reasoning, case)
            except CaseError as e:
                if out:
                    with open(out / "errors.jsonl", "a") as f:
                        f.write(json.dumps({"prompt_id": case_id(case), "rep": rep, "class": e.kind, "detail": str(e)}) + "\n")
                return e
        if out:  # each answer is written as it finishes, so a crash keeps the rest
            with open(out / "results.jsonl", "a") as f:
                f.write(json.dumps(result_row(case, rep, trace)) + "\n")
            (out / "traces" / f"{case_id(case)}_rep{rep}.json").write_text(json.dumps(transcript(trace.usage, trace.reply), indent=1))
        return trace

    results = await asyncio.gather(*(one(c, rep) for c in all_cases for rep in range(runs)))
    print(f"model {', '.join(models)}, {setting}, {runs} runs per case\n")
    total = scored = 0
    for i, case in enumerate(all_cases):
        mine = results[i * runs:(i + 1) * runs]
        traces = [t for t in mine if isinstance(t, Trace)]
        ok = [case.passes(t) for t in traces]
        total += sum(ok)
        scored += len(traces)
        avg = lambda f: sum(f(t) for t in traces) / max(len(traces), 1)  # noqa: E731
        print(f"{sum(ok)}/{len(traces)}  {case.name:45s} {avg(lambda t: t.seconds):4.1f}s  {avg(lambda t: t.model_calls):.1f} calls  "
              f"{avg(lambda t: t.input_tokens):5.0f} tok in")
        for t, passed in zip(traces, ok):
            if not passed:
                print(f"      failed: {[n for n, _ in t.calls]} -> {t.reply[:110]!r}")
        for e in mine:
            if isinstance(e, CaseError):
                print(f"      not scored ({e.kind}): {str(e)[:110]}")
    tokens = sum(t.input_tokens for t in results if isinstance(t, Trace)) / max(scored, 1)
    print(f"\nPASSED {total}/{scored}   not scored {len(results) - scored}   average {tokens:.0f} input tokens per request")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m homebot.evals")
    parser.add_argument("runs", nargs="?", type=int, default=3, help="runs per case")
    parser.add_argument("--model", help="one model, no fallback (default: LLM_MODEL)")
    parser.add_argument("--thinking", default=claude.THINKING, choices=["disabled", "between_tools", "adaptive"],
                        help="Claude only: disabled for Haiku 5.5, between_tools for Sonnet 5.5 (its 'off')")
    parser.add_argument("--effort", default=claude.EFFORT, choices=["low", "medium", "high"], help="Claude only")
    parser.add_argument("--out", type=Path, help="write results.jsonl, traces/ and errors.jsonl here")
    args = parser.parse_args()
    asyncio.run(main(args.runs, args.model, args.thinking, args.effort, args.out))
