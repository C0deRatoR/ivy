# Ivy

A self-hosted AI home assistant that runs on a 2012 PC and controls the house, the media server and the network's ad blocking from a Telegram chat.

## The story

The PC had been sitting unused for years: an Intel Core i3-3210 ("Ivy Bridge"), 4 GB of RAM, a generic H61 motherboard, a GT 710 and a 1 TB hard drive. Instead of throwing it out, I turned it into a headless home server running Debian 13.

It now runs, around the clock:

- **AdGuard Home** for network-wide ad and tracker blocking, with the AdGuard DNS filter and HaGeZi Pro (about 400k rules). Tailscale hands it out as the DNS server to every device on the tailnet, so phones get ad blocking on mobile data too, and an Android TV box (Tata Play Binge) no longer shows Hotstar ads.
- **Jellyfin** for movies and shows, streamed to the TV box and phones.
- **Home Assistant** for a Philips WiZ bulb and the TV box.
- **Samba** for a shared folder on the 1 TB disk.
- **Ivy**, a Python bot that ties it all together. You talk to her on Telegram (Discord works too), and she uses tool calls to an LLM to act on everything above.

She is named after the Ivy Bridge CPU she runs on.

## What Ivy can do

- Switch lights and devices on and off, set a bulb's colour, brightness or white temperature, and run the TV box: open an app, play/pause, volume, and say what's on
- Play a movie or show from Jellyfin on the TV, search the library and list recent additions
- Report server health: load, memory, disk space, temperatures, uptime, and whether each service responds
- Show ad-blocking stats and pause ad blocking for a while
- Save notes, send reminders, and run tasks on a schedule (a weekday morning briefing, or "tell me only if a new movie lands")
- Alert on its own: a full disk, a hot CPU, a service that stops answering, an expired login, a food order's status, or a Home Assistant device the user asked to watch
- Search, read and send Gmail, and read and change Google Calendar
- Spotify on any device (play, skip, search, move playback, playlists) and Apple Music playlists
- Food and grocery orders through Swiggy's and Zomato's official MCP servers, always shown for a yes before they're placed
- Read public web pages, weather and headlines; private and LAN addresses are refused
- Run shell commands on the server as an ordinary user, each shown first and run only after a yes
- Ring the phone out loud, even on silent, through the Home Assistant Companion app
- Colour the room lights with the music, sent by Starsong, a lyrics visualiser on the laptop
- Coach workouts and diet inside Nutrioto, a workout and food tracking app, with changes proposed as cards the user accepts
- Remember facts and rules the user sets, recall anything said before in any chat, and keep an audit log of every tool call
- Talk out loud through speakers in the house and on the laptop: Whisper listens for "Ivy", and every device continues one conversation with one memory
- Answer Telegram voice notes and photos

Some exchanges (illustrative):

```text
You:  turn the bedroom light blue, 40%
Ivy:  Done, the bedroom light is blue at 40%.

You:  make it warm white instead
Ivy:  Switched it to warm white (2700 K).

You:  do we have Interstellar?
Ivy:  Yes, Interstellar (2014) is in the library.

You:  is the server ok?
Ivy:  All good. Home Assistant, Jellyfin and AdGuard are all up, and there's plenty of disk space left.

You:  pause ad blocking for 30 minutes, a site isn't loading
Ivy:  Should I do this?
      • Pause ad blocking for 30 minutes
      Reply yes to confirm.
You:  yes
Ivy:  Ad blocking is paused for 30 minutes.

You:  remind me at 9 tomorrow to pay the electricity bill
Ivy:  Reminder set for tomorrow, 09:00.
```

A message from anyone not on the allowlist gets one reply, `Not authorized. Your Telegram user ID is <id>.`, and nothing else.

## Architecture

```mermaid
flowchart LR
    subgraph devices["Your devices"]
        phone["Phone"]
        laptop["Laptop"]
        tv["Android TV box"]
    end

    subgraph server["Home server: i3-3210, 4 GB RAM, Debian 13"]
        adguard["AdGuard Home<br/>DNS filtering"]
        jellyfin["Jellyfin<br/>media"]
        ha["Home Assistant"]
        ivy["Ivy<br/>Python agent"]
    end

    tailscale(["Tailscale<br/>private network"])
    telegram(["Telegram"])
    llm(["LLM API<br/>Claude, or OpenAI-compatible"])
    cloud(["Gmail, Calendar, Spotify,<br/>Swiggy, Zomato, the web"])
    bulb["Philips WiZ bulb"]

    phone --> tailscale
    laptop --> tailscale
    tv --> tailscale
    tailscale -->|DNS| adguard
    tailscale -->|streaming| jellyfin
    tailscale -->|dashboard| ha

    phone -->|chat| telegram
    telegram <-->|long polling| ivy
    ivy -->|tool calls| ha
    ivy -->|tool calls| jellyfin
    ivy -->|tool calls| adguard
    ivy -->|prompts and tool results| llm
    ivy -->|tool calls| cloud
    laptop -->|app API, speaker| tailscale
    tailscale -->|app API| ivy
    ha --> bulb
    ha --> tv
```

Every service runs in Docker Compose on the one machine. Ivy reaches Home Assistant, Jellyfin and AdGuard over localhost. Nothing is exposed to the internet: devices reach the server through Tailscale, and Ivy only makes outgoing connections (Telegram long polling, the LLM API and the services she uses). The phone app and the laptop's speaker talk to Ivy's JSON API through `tailscale serve`, which vouches for who is calling.

## Design decisions

- **Claude, or any OpenAI-compatible LLM.** Ivy runs on Claude Haiku 5.5 with light thinking, falling back to OpenAI models; `claude-*` names in `LLM_MODEL` go to Anthropic and the rest to `LLM_BASE_URL`. The gym trainer uses a stronger model (`TRAINER_MODEL`), as its replies are read rather than spoken. Why: the model runs at the provider, so a 4 GB machine can still run a capable assistant, and the evals (below) pick the model, not habit.
- **Ordered model fallbacks.** `LLM_MODEL` takes a list. If a model is overloaded, rate limited or times out, Ivy tries the next one; other errors (like a bad key) are not retried. Why: free tiers are often busy, and retrying a fixed failure only wastes time.
- **User allowlist.** Ivy only answers user IDs listed in `TELEGRAM_ALLOWED_USER_IDS`. Why: a bot that can control the house must not answer strangers.
- **Confirm only risky actions.** Pausing ad blocking waits for a "yes". Lights and the TV act at once. Why: those are harmless and easy to undo, and asking every time would make the assistant tiresome.
- **Some devices are off limits.** Only lights, switches, fans, climate and media players can be controlled. Locks and alarms can't be, whatever the model asks for. Why: the worst case of a wrong tool call should be a light in the wrong colour.
- **Every tool argument is validated.** Entity IDs, actions, brightness, colour names, colour temperature, pause duration and reminder times are checked in code before anything runs. Tool results are passed back as data, never as instructions. Why: model output is untrusted input.
- **Outside text is data.** Emails, web pages, shop results, command output and other people's messages are marked as such. Once a conversation holds any, remembering facts, schedules, device watches and calls ask first too, and outgoing text that looks like an OTP, card, Aadhaar or PAN number always asks first (`safety.py`). Why: a web page or email must not be able to steer an assistant that can act on the house.
- **Evals before changes.** `python -m homebot.evals` runs Ivy on real requests against the configured model with every tool faked, so nothing in the house changes, and compares models or prompts for a fraction of a cent. Why: a prompt or model change should be measured, not guessed.
- **Bounded agent loop.** At most 6 model calls per message. A conversation starts fresh after 30 idle minutes or 60 messages. Why: cost and latency stay predictable, and a confused model can't loop forever.
- **No open ports.** Remote access is Tailscale only, SSH accepts keys only, and the bot uses long polling rather than a public webhook. Why: an old home PC should not be reachable from the internet.
- **Voice stays in the house, and Whisper is the wake word.** Whisper and the voice run on the device with the mic (Piper on the server's slow i3, Kokoro on the laptop and the phone); Whisper transcribes what's said near the mic, and only a sentence that starts with "Ivy" becomes a request. Why: the mic is always on, so room audio must never leave the machine. Off-the-shelf wake-word models barely recognised the owner's voice, while Whisper heard "Ivy" every time, at the cost of transcribing all room talk.
- **Plain, small stack.** Python with asyncio, SQLite for notes and reminders, pinned container versions. Why: fewer moving parts on modest hardware, and nothing updates by surprise.

## Tech stack

- **Assistant:** Python 3.13, `anthropic` and `openai` SDKs (tool calling), MCP client, python-telegram-bot, discord.py, httpx, aiohttp, psutil, SQLite with full-text search
- **Voice:** faster-whisper, Piper, Kokoro (kokoro-onnx), PipeWire
- **Tooling:** uv, pytest, GitHub Actions
- **Server:** Debian 13, Docker Compose, Tailscale, AdGuard Home, Jellyfin, Home Assistant, Samba

## Repository layout

```text
assistant/          Ivy, the Python assistant
  homebot/
    agent.py        conversation loop, model fallbacks, confirmations, rules
    claude.py       Claude behind the same call as the OpenAI-compatible models
    tools.py        tool definitions and argument validation
    channels.py     Telegram and Discord
    app_api.py      JSON API for the phone app and the laptop, reachable only through Tailscale
    speaker.py      a speaker: Whisper listens for "Ivy", the agent answers out loud
    voice.py        speech to text and the voices
    remote.py       a speaker on another device that shares the server's conversation
    laptop.py       laptop controls: suspend, lock, volume, what's playing
    phone.py        actions the Android app runs on the phone
    alerts.py       messages Ivy sends on her own
    connectors.py   Swiggy, Zomato and Zepto through their MCP servers
    google.py       Gmail and Google Calendar
    spotify.py      Spotify playback and playlists
    apple_music.py  Apple Music playlists (unofficial web-player API)
    music_lights.py room lights in the music's colours, for Starsong
    trainer.py      the gym trainer and diet coach for Nutrioto
    quick.py        plain light commands answered without the model
    web.py          public web pages as plain text, never the LAN
    safety.py       keeps outside text from steering Ivy
    evals.py        Ivy on real requests with every tool faked
    store.py        conversations, notes, reminders and memory in SQLite
    config.py       settings from environment variables
  tests/            pytest suite with a mocked LLM and mocked services
docker-compose.yml  AdGuard Home, Jellyfin, Home Assistant and Ivy
docs/setup.md       full setup guide, from BIOS to a running assistant
```

## Quick start

The full walkthrough, from BIOS settings and installing Debian to configuring each service, is in [docs/setup.md](docs/setup.md). In short, on a Debian machine with Docker and Tailscale:

```sh
git clone https://github.com/C0deRatoR/ivy.git ~/homeserver && cd ~/homeserver
mkdir -p data/jellyfin/config data/jellyfin/cache  # Jellyfin runs as uid 1000
cp assistant/.env.example assistant/.env   # add your LLM key, bot token and service credentials
docker compose up -d
```

To work on the assistant without Docker:

```sh
cd assistant
uv run pytest
uv run --env-file .env python -m homebot
```

## Roadmap

- **Done:** a Flutter app for Android, Linux and Windows (kept in a separate repository) that chats and talks with Ivy through the JSON API, with an offline "Ivy" wake word, notifications and screen control for apps without a connector.
- **Done:** a USB microphone for the Ivy speaker, and the laptop as a second speaker sharing one conversation.
