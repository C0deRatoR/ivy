import asyncio
import logging
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import httpx

from . import claude, config
from .agent import Agent, nothing_new
from .alerts import Alerts
from .app_api import AppChannel
from .apple_music import AppleMusic
from .connectors import Connectors
from .google import Google
from .music_lights import MusicLights
from .spotify import Spotify
from .channels import DiscordChannel, TelegramChannel
from .store import Store
from .tools import Toolbox, ToolError, next_run
from .trainer import Trainer
from .remote import RemoteAgent
from .voice import Kokoro, Piper, Whisper

log = logging.getLogger("homebot")

Sender = Callable[[str, str], Awaitable[None]]

REMOTE_DEVICE = "laptop"  # the name its reminders come back to (X-Ivy-Device)
MAX_LATE_SECONDS = 60 * 60  # a run missed by more than this (server was off) is skipped, not sent late
WATCH_EVERY = 30  # seconds between looks at watched Home Assistant devices
HEALTH_EVERY = 10  # server health is checked every this many device looks (5 minutes)


async def reminder_loop(
    store: Store, senders: dict[str, Sender], phone: list[str], note: Callable[[str], Awaitable[None]]
) -> None:
    """Each reminder goes off where it was set, and on the owner's phone (app and Telegram) too.
    It's also noted in the conversation, so "snooze 10 minutes" works."""
    while True:
        for reminder_id, chat_key, text in store.due_reminders(time.time()):
            message = f"⏰ Reminder: {text}"
            channel, chat_id = chat_key.split(":", 1)
            try:
                await senders[channel](chat_id, message)
            except Exception:
                # Any failure (network, channel disabled) must not stop the loop; retried next tick.
                log.exception("could not send reminder %s", reminder_id)
                continue
            store.mark_sent(reminder_id)
            for copy in phone:
                if copy == chat_key:
                    continue
                channel, chat_id = copy.split(":", 1)
                try:
                    await senders[channel](chat_id, message)
                except Exception:
                    # The copy is extra; the reminder already went off where it was set.
                    log.exception("could not copy reminder %s to %s", reminder_id, copy)
            try:
                await note(message)
            except Exception:
                log.exception("could not note reminder %s in the conversation", reminder_id)  # it went off anyway
        await asyncio.sleep(30)


async def run_due_schedules(store: Store, agent: Agent, senders: dict[str, Sender], tz: ZoneInfo, now: float) -> None:
    for schedule_id, chat_key, task, at, days, due in store.due_schedules(now):
        # Move on first, so a crash or a failed send can't run the same task over and over.
        store.set_next_run(schedule_id, next_run(at, days, tz, now))
        if now - due > MAX_LATE_SECONDS:
            log.info("skipped scheduled task %s: %d minutes late", schedule_id, (now - due) // 60)
            continue
        channel, chat_id = chat_key.split(":", 1)
        try:
            # In the user's own chat, so a "Should I do this?" reaches them and their yes works.
            last = store.last_report(schedule_id)
            message = f"Scheduled task #{schedule_id}: {task}" + (f"\nYour last report for it: {last}" if last else "")
            reply = await agent.handle(chat_key, message)
            if nothing_new(reply):
                log.info("scheduled task %s: nothing new", schedule_id)
                continue
            await senders[channel](chat_id, f"🗓️ {reply}")
            store.set_report(schedule_id, reply)
        except Exception:
            # Same as reminders: one failure must not stop the loop.
            log.exception("scheduled task %s failed", schedule_id)


async def schedule_loop(store: Store, agent: Agent, senders: dict[str, Sender], tz: ZoneInfo) -> None:
    while True:
        await run_due_schedules(store, agent, senders, tz, time.time())
        await asyncio.sleep(30)


async def alert_loop(alerts: Alerts) -> None:
    rounds = 0
    while True:
        try:
            await alerts.check_watches()
        except (ToolError, httpx.HTTPError) as e:
            log.warning("device alert check failed: %s", e)
        if alerts.orders or rounds % HEALTH_EVERY == 0:  # every 30 s while an order is on its way, else every 5 minutes
            await alerts.check_orders()
        if rounds % HEALTH_EVERY == 0:
            try:
                await alerts.check_health()
            except httpx.HTTPError as e:
                log.warning("health check failed: %s", e)
        rounds += 1
        await asyncio.sleep(WATCH_EVERY)


async def remote(cfg: config.Config) -> None:
    """A device like the laptop: Whisper and Kokoro run here, where they're fast; the server does
    the thinking and keeps the one shared conversation, and sends back reminders set here."""
    from .speaker import VoiceChannel  # pulls in the VAD

    models = Path(cfg.db_path).resolve().parent
    async with httpx.AsyncClient(timeout=10) as http:
        agent = RemoteAgent(http, cfg.server_url, REMOTE_DEVICE)
        voice, ears = Kokoro(models / "kokoro", http), Whisper(models / "whisper", cfg.whisper_model, cfg.whisper_device)
        await asyncio.gather(voice.warm(), ears.warm())
        speaker = VoiceChannel(agent, voice, ears, cfg.voice_wake_word, cfg.voice_source, cfg.voice_sink, models / "wakes")
        log.info("speaker started; thinking on %s", cfg.server_url)
        await asyncio.gather(speaker.run(), agent.deliver(speaker.say))


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every URL, including the bot token
    # Kokoro's phonemizer warns on most sentences with numbers or times; the speech is fine.
    logging.getLogger("phonemizer").setLevel(logging.ERROR)
    try:
        cfg = config.load()
    except config.ConfigError as e:
        sys.exit(f"Config error: {e}")

    if cfg.server_url:
        await remote(cfg)
        return
    store = Store(cfg.db_path)
    async with httpx.AsyncClient(timeout=10) as http:
        llm = claude.client(cfg)  # claude-* models to Anthropic, the rest to LLM_BASE_URL
        # Swiggy / Zepto logins live next to the database (the /data volume in Docker).
        connectors = Connectors(Path(cfg.db_path).resolve().parent / "connectors")
        await connectors.load()
        google = Google(connectors.folder / "google.json", http, cfg.timezone)
        senders: dict[str, Sender] = {}  # filled below as each channel starts; tools send through it too
        spotify = Spotify(cfg.spotify_client_id, connectors.folder / "spotify.json", http)
        apple_music = AppleMusic(cfg.apple_music_token, http)
        toolbox = Toolbox(cfg, http, store, connectors, google, senders, spotify, apple_music)
        agent = Agent(llm, cfg.llm_models, toolbox, cfg.timezone, cfg.llm_reasoning)
        tasks: list[Coroutine[Any, Any, None]] = []
        data = Path(cfg.db_path).resolve().parent
        voice = Piper(data / "piper", cfg.piper_voices, http)
        ears = Whisper(data / "whisper", cfg.whisper_model, cfg.whisper_device)
        # Not awaited: speech must never hold up the chat. A failure is logged, and replies go out as
        # text (or the phone's voice). The names keep references, since asyncio holds tasks only weakly.
        warm_voice = asyncio.create_task(voice.warm())  # noqa: F841
        warm_ears = asyncio.create_task(ears.warm())  # noqa: F841
        if cfg.telegram_token:
            telegram = TelegramChannel(cfg.telegram_token, cfg.telegram_users, agent, voice, ears)
            senders["telegram"] = telegram.send
            tasks.append(telegram.run())
        if cfg.discord_token:
            discord_bot = DiscordChannel(cfg.discord_users, agent)
            senders["discord"] = discord_bot.send
            tasks.append(discord_bot.start(cfg.discord_token))
        if cfg.app_logins:
            trainer = Trainer(llm, cfg.trainer_models or cfg.llm_models, store, agent.extra)
            lights = MusicLights(http, cfg.ha_url, cfg.ha_token, cfg.music_lights, data / "music_lights.json") if cfg.music_lights else None
            app = AppChannel(cfg.app_logins, agent, store, cfg.app_port, data / "app", trainer, lights)
            senders["app"] = app.send
            tasks.append(app.run())
        if cfg.voice_wake_word:
            from .speaker import VoiceChannel  # pulls in the VAD; load it only when voice is on

            # Piper, not the laptop's Kokoro: the i3 takes about 4 s to make 3 s of Kokoro speech, Piper about 1 s.
            speaker = VoiceChannel(agent, voice, ears, cfg.voice_wake_word, cfg.voice_source, cfg.voice_sink)
            senders["voice"] = speaker.send
            tasks.append(speaker.run())
        tasks.append(schedule_loop(store, agent, senders, ZoneInfo(cfg.timezone)))

        async def send(chat_key: str, text: str) -> None:
            channel, chat_id = chat_key.split(":", 1)
            try:
                await senders[channel](chat_id, text)
            except Exception:
                # Same as reminders: one failed send must not stop the alerts.
                log.exception("could not send an alert to %s", chat_key)

        # Server alerts go to the owner's private chats; device alerts to the chat that asked.
        owners = [f"telegram:{u}" for u in cfg.telegram_users if "telegram" in senders]
        owners += [f"app:{login}" for login in cfg.app_logins if "app" in senders]
        tasks.append(reminder_loop(store, senders, owners, agent.note))
        # The laptop's speaker reads its inbox aloud, so order updates are also heard in the room.
        speakers = [f"app:{login}/{REMOTE_DEVICE}" for login in cfg.app_logins if "app" in senders]
        tasks.append(alert_loop(Alerts(agent.toolbox, store, owners, send, agent.note, agent.handle, speakers)))
        log.info("started with models %s (trainer: %s) on %s", ", ".join(cfg.llm_models),
                 ", ".join(cfg.trainer_models or cfg.llm_models), ", ".join(senders))
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
