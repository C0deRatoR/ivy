# Setup guide

How to turn an old PC into the home server Ivy runs on. Written for the hardware this was built on (Intel i3-3210, 4 GB RAM, generic H61 board, 1 TB HDD), but any x86 PC that runs Debian works.

| Service | What it does | Where it runs | Address |
|---|---|---|---|
| Tailscale | Private access from anywhere, no router ports opened | host | `homeserver` on your tailnet |
| AdGuard Home | Network-wide ad and tracker blocking (DNS) | Docker | `http://homeserver` (setup wizard on `:3000`) |
| Samba | Shared folders on the data disk | host | `smb://homeserver/share` |
| Jellyfin | Media server for movies and shows | Docker | `http://homeserver:8096` |
| Home Assistant | Smart-home hub | Docker | `http://homeserver:8123` |
| Ivy | AI chat assistant that controls all of the above | Docker | Telegram / Discord / Bluetooth speaker |

## 0. Hardware prep

- **Discrete GPU:** while a card like a GT 710 is plugged in, many older BIOSes switch off the CPU's built-in graphics, which is what Jellyfin needs for fast video conversion. Remove the card once the server no longer needs a screen.
- **Check the disk first:** `sudo smartctl -A /dev/sda`. Reallocated or pending sectors above 0 mean the drive is wearing out. (The original WD10EZEX in this build failed its long self-test with 1372 reallocated sectors, so an SSD is the planned replacement.)
- **BIOS** (a generic H61 board with an AMI BIOS, entered with `Del`):
  - **Easy Control → PCIE Wake Control = Enabled** turns on Wake on LAN.
  - This board has **no "restore on AC power loss"** and no wake-on-keyboard. As a fallback, **Easy Control → Wake system with Fixed Time** powers the PC on daily if it's off.
  - Windows can't reboot into this BIOS (`shutdown /fw` isn't supported); press `Del` at power-on.
- In your router's DHCP settings (on a TP-Link Archer C50: Advanced → Network → DHCP Server → Address Reservation), give the server a **DHCP reservation** (fixed LAN IP).

## 1. Install Debian 13

Write the `netinst` ISO from debian.org to a USB stick, check it against `SHA512SUMS`, and boot the **UEFI: <stick>** entry. Installer answers:

- Hostname `homeserver`, domain empty. **Root password empty**, so the first user gets `sudo`.
- Partitioning: **Guided – use entire disk** (the big disk, not the stick), **all files in one partition**.
- Software: **SSH server** and **standard system utilities**. Add **Xfce** only if you want to use the PC as a desktop sometimes.
- **Force GRUB installation to the EFI removable media path: Yes.** Old firmware can lose boot entries otherwise.

After the first boot, everything is done over SSH from your laptop:

```sh
ssh-copy-id <user>@<server-ip>                        # from the laptop, once
sudo apt install -y curl git ethtool rsync
sudo systemctl set-default multi-user.target          # boot to text; desktop on demand: sudo systemctl start lightdm
sudo nmcli connection modify "Wired connection 1" 802-3-ethernet.wake-on-lan magic connection.id lan
sudo nmcli connection up lan                          # Wake on LAN stays armed across reboots

# SSH keys only (the local console still takes the password)
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' |
  sudo tee /etc/ssh/sshd_config.d/10-keys-only.conf
sudo sshd -t && sudo systemctl reload ssh
```

## 2. Tailscale

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh
```

Open the login link it prints. In the Tailscale admin console, open the machine's menu and choose **Disable key expiry** so the server never drops off your tailnet.

Install Tailscale on your laptop, phone and Android TV box (Play Store) with the same account.

`ssh <user>@homeserver` goes through **Tailscale SSH**, which asks for a browser approval each time. Plain SSH to the LAN IP uses your key directly.

## 3. Docker

```sh
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # log out and back in afterwards

# Cap container logs so they can't fill the disk
printf '{\n  "log-driver": "local",\n  "log-opts": {"max-size": "10m", "max-file": "3"}\n}\n' |
  sudo tee /etc/docker/daemon.json
sudo systemctl restart docker
```

## Maintenance basics

```sh
sudo apt install -y unattended-upgrades smartmontools   # smartd starts watching the disk
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' |
  sudo tee /etc/apt/apt.conf.d/20auto-upgrades           # security updates, daily
```

## 4. Samba file share

```sh
sudo apt install -y samba
sudo mkdir -p /srv/share/media/movies /srv/share/media/shows /srv/share/files
sudo chown -R $USER:$USER /srv/share

sudo tee -a /etc/samba/smb.conf >/dev/null <<EOF

[share]
   path = /srv/share
   valid users = $USER
   read only = no
EOF

sudo smbpasswd -a $USER   # the password you'll type when connecting
sudo systemctl restart smbd
```

Connect from Windows with `\\homeserver\share`, from Linux and macOS with `smb://homeserver/share`, and from a phone with any SMB file manager. Files you put in `media/movies` and `media/shows` show up in Jellyfin.

## 5. Start the containers

Clone this repository onto the server as `~/homeserver`, then run:

```sh
cd ~/homeserver
sudo ss -lunp | grep ':53 '   # must print nothing, or AdGuard can't take DNS
mkdir -p data/jellyfin/config data/jellyfin/cache   # Jellyfin runs as uid 1000; Docker would create these as root
cp assistant/.env.example assistant/.env && chmod 600 assistant/.env
docker compose up -d adguard jellyfin homeassistant
docker compose ps
```

Time zone defaults to `Asia/Kolkata`. To change it, put `TZ=Your/Zone` in a `.env` file next to `docker-compose.yml`, and set `TZ` in `assistant/.env` too.

## 6. Configure

**AdGuard Home**
1. Open `http://<server-ip>:3000` and complete the wizard. Web UI on all interfaces, port 80; DNS on all interfaces, port 53.
2. Add a stronger block list next to the default AdGuard DNS filter: Filters → DNS blocklists → Add → custom list
   `https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/pro.txt` (HaGeZi Pro).
3. Tailscale admin console → **DNS** → Add nameserver → Custom → the server's Tailscale IP (`100.x.y.z`; no Split DNS, no exit node) → turn on **Override DNS servers**. Every device on the tailnet then gets ad blocking anywhere, including a phone on mobile data and an Android TV box running the Tailscale app.
4. On Android, set **Settings → Private DNS** to Off or Automatic, otherwise Android bypasses it.
5. Leave the router's own DNS (whole house, devices without Tailscale) alone until the server is reliable (SSD and UPS): when the server is down, every device using it can't look up any websites.

If a server problem breaks browsing on a device, disconnect Tailscale on that device. If an app breaks on the TV box, find the blocked domain in AdGuard's Query Log and unblock it.

**Jellyfin.** Open `http://<server-ip>:8096`, create the admin user (keep **automatic port mapping off**), then add libraries pointing at `/media/movies` and `/media/shows`. Under Dashboard → Networking → LAN networks, add your LAN subnet (for example `<lan-subnet>/24`) and `100.64.0.0/10`, so Tailscale devices count as local and aren't throttled. On an Android TV box, use the **Jellyfin for Android TV** app with server `http://homeserver:8096`.

**Home Assistant.** Open `http://<server-ip>:8123` and complete onboarding. Integrations used here:
- **Android TV Remote:** the TV box (pairing code shown on the TV).
- **WiZ:** Philips WiZ bulbs. First turn on **Allow local communication** in the WiZ app (Settings → Security).
- Skipped: the router's UPnP/IGD (UPnP should be off on the router anyway).

## 7. Ivy, the AI assistant

A chat bot (`assistant/`) that answers in Telegram or Discord and uses tools to:

- list and switch smart-home devices (Home Assistant), and run the TV box through Home Assistant's ADB integration: open an app (only names from the TV's own app list), play/pause, volume and mute, and say what's on
- search the media library, list recent additions, and play a movie or show on the TV box ("play Severance on the TV": the next unwatched episode, or a movie from where it was left; Ivy opens Jellyfin on the TV first, so add Jellyfin to Home Assistant's Android Debug Bridge app list) (Jellyfin)
- show ad-blocking stats and pause blocking (AdGuard)
- report server health: load, memory, disks, temperatures, service status
- save notes and send reminders at a set time; reminders and alerts are part of the conversation, so "snooze 10 minutes" or "restart it" work as replies
- ring your phone out loud, even on silent ("Ivy, ring my phone"), through the Home Assistant Companion app (setup below)
- colour the room lights with the music: Starsong on the laptop sends its album colour, and the lights go back as they were when the music stops (`MUSIC_LIGHTS`, below)
- send things to your Telegram when you ask ("check the RAM and send it to my Telegram"), from any device; only to the IDs in `TELEGRAM_ALLOWED_USER_IDS`
- run tasks on a repeating schedule in your chat, e.g. a weekday morning briefing (runs over an hour late are skipped); a task can ask to hear only what's new ("tell me only if a new movie lands on Jellyfin"), and a run with nothing new stays quiet
- read public web pages, weather (wttr.in) and headlines (Google News RSS); private, LAN and Tailscale addresses are refused
- search, read and send Gmail, and read and change Google Calendar (sending and every calendar change ask first; see below)
- play, pause, skip and search-and-play on Spotify on any device with Spotify open (laptop, phone, TV), move playback between them, and list, create and add songs to your playlists; removing songs or deleting a playlist asks first (see below)
- list your Apple Music playlists, search Apple Music, create playlists and add or remove songs, through the web player's unofficial API (removing asks first; see below)
- look at photos sent in Telegram, with the caption as the question
- answer Telegram voice notes (up to a minute): Whisper `base` transcribes them on this server, and Ivy replies with a voice note in its Piper voice, captioned with what it heard
- chat commands: `/new` (fresh chat, memory kept), `/status` (model, uptime, this chat), `/rules` (your rules and allows), `/actions` (what Ivy did in the last day), `/help`
- alert you on its own: once when a disk passes 90%, the CPU passes 85 °C or Home Assistant, Jellyfin or AdGuard stops answering, and once when it's fixed (checked every 5 minutes); when the Swiggy, Google, Spotify or Apple Music login stops working, with how to log in again (checked hourly; a Swiggy login that works again needs no restart); when a Swiggy or Zomato order starts, changes status and is done (checked every 5 minutes, then every 30 s while an order is on its way; only the restaurant and status are sent, never the rider's number; the laptop's speaker says them out loud too); and, when you ask, whenever a Home Assistant device changes or reaches a state (checked every 30 s). Such a watch can also run a task instead, like "when I get home, turn on the lights and tell me what I missed" (at most once every 10 minutes per watch). Alerts are logged for summaries
- run shell commands on this server as an ordinary user, each shown to you and run only after your yes (`SERVER_COMMANDS_USER`, setup below)
- talk in the Android app: tap the mic and Ivy listens (Android speech recognition) and answers out loud in a British Piper voice from this server (Jenny or Alan: `PIPER_VOICES`; the phone's own voice if the server can't). It listens again only when its answer is a question
- recall anything said before, in any chat ("what did I ask you yesterday?"): every request and reply is kept in a full-text index in the database
- remember lasting facts about you (up to 100, shared by every chat and sent with every message, so keep secrets out)
- follow rules you set ("always ask before messaging Mom"); saving a rule asks first, and rules go with every message
- run one tool that normally asks first without asking, a few times a day, when you say so ("pause ads without asking, twice a day"). Only from a chat that hasn't read any outside text, only after your yes to the exact rule, and you get a Telegram notice. Server commands, sending email, payments and the rules themselves always ask
- keep an audit log of every tool call (what ran, the result, and whether you said yes, a rule allowed it, it needed no yes, or you declined); ask "what did you do today?" or send `/actions`

Design points:

- **Claude or any OpenAI-compatible model.** Ivy runs on Claude Haiku 5.5 with light thinking (`ANTHROPIC_API_KEY`), falling back to OpenAI's `gpt-6-luna` and then `gpt-5.4-mini` (`LLM_API_KEY`) when it's overloaded. In the evals (2026-11-29) Haiku 5.5 matched gpt-6-luna on 147 requests and answered sooner, at about $0.12 for all of them. `LLM_MODEL` lists them in order: `claude-*` names go to Anthropic, the rest to `LLM_BASE_URL`. Nutrioto's trainer uses `TRAINER_MODEL` when set (Claude Sonnet 5.5 here, falling back to Haiku): its answers are read rather than spoken, and coaching gains more from a stronger model than "turn on the light" does. A trainer reply follows a JSON schema, which Claude enforces as structured output. gpt-6 models only take tools with `LLM_REASONING_EFFORT=none`; for Gemini set it empty. The model runs at the provider; the server only runs the agent.
- **Allowlist.** Only user IDs in `*_ALLOWED_USER_IDS` are served. Anyone else is told their ID and nothing more.
- **Confirmation.** Actions that change the house (switching devices, pausing ad blocking) wait for you to reply "yes".
- **Bounded.** At most 6 model calls per message. Conversations restart after 30 idle minutes or 60 messages, and are saved in SQLite so a server restart doesn't lose them. Locks and alarms can't be controlled from chat.
- **Untrusted model output.** Every tool argument is validated before use.
- **Outside text is data.** Results that carry text from outside (emails, web pages, WhatsApp, another app's screen, shops, command output, recall) are marked as such. Once a conversation holds one, remembering, forgetting, schedules, device watches, reminders and phone calls ask first too, and no allow rule applies. Outgoing email or WhatsApp text that looks like an OTP, card, Aadhaar or PAN number always asks first, with a warning (`homebot/safety.py`).

Setup:

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) and/or a Discord bot at <https://discord.com/developers/applications>. For Discord, invite the bot to a server you're in, then DM it or @mention it.
2. Get an LLM key. For OpenAI, use <https://platform.openai.com/api-keys>, and set a monthly spend limit there.
3. `cp assistant/.env.example assistant/.env` and fill it in. Leave the allowed IDs empty at first if you don't know them, then message the bot: it replies with your ID.
   The services need their own credentials: a Home Assistant long-lived access token, a Jellyfin API key and the AdGuard admin login.
4. `docker compose up -d --build assistant`, then `docker compose logs -f assistant`.
5. After changing the prompt, the tools or `LLM_MODEL`, compare Ivy on real requests before and after: `docker compose exec -T assistant python -m homebot.evals` (every tool is faked, so nothing in the house changes; it costs a fraction of a cent). To compare models, add `--model claude-sonnet-5-5` (or any model) and `--out runs/<name>`, which writes each answer and its transcript for a report.

### The Ivy app (Android, Linux, Windows)

The Ivy app (Flutter, kept in a separate repository) talks to Ivy through `tailscale serve`, which adds the caller's Tailscale login to every request, so the app needs no password of its own.

1. Tailscale admin → DNS → **Enable HTTPS**.
2. Add your Tailscale login to `assistant/.env`: `APP_ALLOWED_LOGINS=you@example.com`, then `docker compose up -d --force-recreate assistant`.
3. `sudo tailscale serve --bg 8787` gives Ivy the private address `https://<server>.<tailnet>.ts.net`.
4. Install the app's APK, open it, enter the address. The device must have Tailscale connected; on Android, turn on **Always-on VPN** for Tailscale.

Updating the Android app without a cable: the app's publish script builds the release APK (version code = build time) and copies it to the server's `/data/app`. The app checks `/api/app/version` when it opens and offers **Install**; Android asks once to allow Ivy to install apps, and only accepts builds signed with the same release key. For the very first install, or if the app is broken, open `https://<server>.<tailnet>.ts.net/api/app/apk` in the phone's browser. CI builds have a lower version code, so install those only after uninstalling.

Ivy's voice in the app: the app speaks in Kokoro's "Heart", the laptop speaker's voice, run on the phone with [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) (arm64 phones; the server's i3 is too slow to make it). The first time the app opens on Wi-Fi it downloads the English model from the server (125 MB, 160 MB unpacked), and until then it speaks with the phone's own voice. Put the model on the server once:

```sh
curl -LO https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-int8-multi-lang-v1_0.tar.bz2
tar -xjf kokoro-int8-multi-lang-v1_0.tar.bz2 && mkdir kokoro-en && d=kokoro-int8-multi-lang-v1_0
cp $d/model.int8.onnx $d/voices.bin $d/tokens.txt $d/lexicon-us-en.txt $d/LICENSE kokoro-en/ && cp -r $d/espeak-ng-data kokoro-en/
zip -qr kokoro-en.zip kokoro-en
ssh <user>@<server-ip> 'cd ~/homeserver && docker compose exec -T assistant sh -c "cat > /data/app/kokoro-en.zip"' < kokoro-en.zip
```

The app's build fetches sherpa-onnx's release AAR (pinned, hash-checked). sherpa-onnx 2.x speaks only lexicon words with Kokoro and skips the rest ("Jellyfin", "2,000"), so it stays on 1.12.40, which falls back to espeak-ng.

Wake word ("Ivy"): the app listens on the phone with [Vosk](https://alphacephei.com/vosk/), an offline speech recognizer, so saying "Ivy" or "Hey Ivy" opens Ivy and starts a voice conversation. No account or key: in the app, tap the ear button in the top bar → **Listen for "Ivy"**, and allow the microphone and notifications. The first time it downloads Vosk's small English model (40 MB) into the app's storage. It only knows "ivy", "hey ivy" and "something else", which keeps false wakes down; when it hears "Ivy" it lets go of the mic so the phone's own speech recognition can take the request. A quiet "Listening for "Ivy"" notification stays while it listens; tap it to open Ivy, or **Turn off**.

Notifications: reminders, alerts and scheduled reports that Ivy sends the phone also show as Android notifications ("Messages from Ivy") while the app is closed. Android's job scheduler checks the server's inbox about every 15 minutes (later in battery saver), so one can arrive up to ~15 minutes late; that was chosen over a permanent notification. Telegram gets them at once. Messages the chat already showed aren't notified again, and the first check skips older ones.

Music on the phone: asked in the app, Ivy plays, pauses, skips or says what's playing in whichever app has a player open (Apple Music, Spotify, YouTube), through Android's media sessions, which need the same notification access as WhatsApp. "Play X on Apple Music" hands the search to the app the way Google Assistant does (`MEDIA_PLAY_FROM_SEARCH`); the app picks the match. If an app ignores that, Ivy can still work its screen.

Android only lets an app start using the mic in the background from the open app, so after a reboot the wake word comes back the next time you open Ivy. Ivy can come to the front on its own only while its accessibility service (screen control, below) is on.

### Find my phone (Home Assistant Companion app)

Install **Home Assistant** (the Companion app) on the phone, sign in to `http://homeserver:8123` and allow notifications. In Home Assistant, Developer tools → Actions lists the phone as `notify.mobile_app_<phone>`: put `HA_PHONE_NOTIFY=mobile_app_<phone>` in `assistant/.env` and recreate the assistant. "Ivy, ring my phone" then makes the phone say so on the alarm stream at full volume, even on silent. The app also gives Home Assistant your presence (`person.*`), which device alerts and their tasks can use ("when I get home, turn on the lights").

**Music lights.** Put the Home Assistant lights to colour in `MUSIC_LIGHTS=light.bedroom` (comma-separated) in `assistant/.env` and recreate the assistant. Then in Starsong's settings, under Room lights, turn on "Room lights in album colours" and paste Ivy's `tailscale serve` address. Starsong posts its lead colour to `/api/music-lights` while music plays, and `null` half a minute after it stops, which restores each light. A light that's off is turned on, and stays on when the music stops.

The same lights back Starsong's `lights` menu (SUPER + I) when the laptop can't reach the bulb itself, away from home or on Wi-Fi: `GET /api/lights` gives each light's state, and `POST /api/lights` makes one change to all of them, `{"on": true}`, `{"brightness": 40}`, `{"color": "#ff8000"}`, `{"kelvin": 2700}` or `{"effect": "Cozy"}` (one of the light's Home Assistant effects). A change made there outlasts the music: when the music stops, the light isn't put back.

### Swiggy (Food + Instamart) and Zomato

Ivy uses Swiggy's official MCP servers. Log in once from a machine with a browser; the token refreshes itself afterwards (re-run this only if Ivy says the login expired):

```sh
cd assistant && uv run python -m homebot.connectors login swiggy_food   # browser opens: Swiggy OTP login
cp ~/.config/ivy/connectors/swiggy_food.json ~/.config/ivy/connectors/swiggy_im.json  # same login covers Instamart
# copy both files into the assistant's /data/connectors (owned by app, chmod 600), then restart the assistant
```

Zomato works the same way: `uv run python -m homebot.connectors login zomato`, then copy `zomato.json` into `/data/connectors` and restart the assistant.

Placing, confirming, checking out or cancelling an order always goes through "Should I do this?". Zepto's connector (mcp.zepto.co.in) only accepts allowlisted clients such as Claude and ChatGPT, so Ivy can't use it.

### Server commands

Ivy lives in a container, so it reaches the server over SSH to `127.0.0.1` with its own key, limited to connections from the server itself:

```sh
docker compose exec assistant sh -c 'mkdir -p /data/ssh && ssh-keygen -q -t ed25519 -N "" -C ivy-assistant -f /data/ssh/id_ed25519'
echo "from=\"127.0.0.1,::1\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $(docker compose exec -T assistant cat /data/ssh/id_ed25519.pub)" >> ~/.ssh/authorized_keys
echo "127.0.0.1 $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" | docker compose exec -T assistant sh -c 'cat > /data/ssh/known_hosts'
# then SERVER_COMMANDS_USER=<your user> in assistant/.env and recreate the assistant
```

Every command goes through "Should I do this?" with the exact command line; the user has no passwordless sudo. Commands time out after 60 s and Ivy sees the last 4000 characters of output.

### Gmail and Google Calendar

One-time setup in Google Cloud (signed in as the account Ivy should use): create a project, enable **Gmail API** and **Google Calendar API**, run **Google Auth Platform → Get started** (External), **Audience → Publish app** (a login in Testing expires after 7 days), then **Clients → Create client → Desktop app** and download the JSON. Then, on a machine with a browser:

```sh
cd assistant && uv run python -m homebot.google login ~/Downloads/client_secret_....json
# copy ~/.config/ivy/connectors/google.json into the assistant's /data/connectors (owned by app, chmod 600), then restart the assistant
```

Google warns that the app isn't verified: Advanced → Go to Ivy. Sending email and adding, changing or deleting events always go through "Should I do this?", and changes must name the event's current title, which the server checks. Email text is passed to the model as other people's data.

### Spotify

Needs Spotify Premium. At <https://developer.spotify.com/dashboard>, create an app (Web API) with the redirect URI `http://127.0.0.1:8765/callback` (Spotify refuses `localhost`), and put its Client ID in `assistant/.env` as `SPOTIFY_CLIENT_ID`. Then log in once on a machine with a browser, and copy the token into the assistant's `/data/connectors` (no restart needed; Ivy refreshes the token herself and keeps the file up to date):

```sh
cd assistant && uv run python -m homebot.spotify login <client id>   # browser opens: Spotify login
ssh <you>@<server> 'cd ~/homeserver && docker compose exec -T assistant sh -c "umask 077 && cat > /data/connectors/spotify.json"' \
  < ~/.config/ivy/connectors/spotify.json
```

Playback goes to the device where Spotify is active; if none is, open Spotify somewhere first. Since February 2026 a development-mode app only sees playlists you own or collaborate on, searches return at most 10 results, and the app's owner must keep Premium. Removing songs from a playlist or deleting one goes through "Should I do this?", and a song name that matches more than one song in the playlist removes nothing.

### Apple Music (unofficial)

Apple has no free API for your own library, so Ivy makes the same requests as the web player at music.apple.com, with the public token the web player embeds (Ivy reads it from the page) and your session cookie. **This is undocumented and can break whenever Apple changes the web player.** Setup, once:

1. In Brave, open <https://music.apple.com> and sign in.
2. DevTools (F12) → Application → Cookies → `https://music.apple.com` → copy the **Value** of `media-user-token`.
3. On the server, add `APPLE_MUSIC_USER_TOKEN=<that value>` to `assistant/.env` (it's your Apple Music login: keep it secret) and run `docker compose up -d assistant`.

When the cookie expires (signing out of the web player ends it too), Ivy says so and the hourly login check alerts you: copy a fresh one the same way. Ivy can add to and remove from your own playlists and the ones she creates. Apple marks some playlists as not editable (Favourite Songs among them); Ivy says so and leaves those alone. Removing songs goes through "Should I do this?". Playing music isn't part of this; Ivy plays Apple Music through the phone and the laptop (above).

### Screen control (Zepto, Zomato, Blinkit and other apps)

For apps without a connector, the Android app reads the screen and taps or types for Ivy through an accessibility service. Turn it on in Settings → Accessibility → Installed apps → Ivy.

- While Ivy works, a card over the other app shows each step with Ivy's reason, plus **Pause**, **Tell Ivy** (stop and type a change in the chat) and **Stop**.
- The phone itself refuses pay, order, checkout, send, post and delete buttons, password fields, and banking, UPI and password-manager apps. You finish those yourself.
- If the exact item isn't there, Ivy asks before picking anything else.

Development on another machine (no Docker needed):

```sh
cd assistant
uv run pytest
uv run --env-file .env python -m homebot
```

## 8. Ivy speaker (voice)

Talk to Ivy like Alexa: say "Ivy, turn on the bedroom light" and she answers out loud through a speaker. Speech to text (Whisper) and Ivy's voice run on the server, so room audio never leaves it. The server speaks with Piper (`PIPER_VOICES`, the Telegram voice-note voice): its i3 takes about 4 s to make 3 s of Kokoro speech, and Piper about 1 s. The laptop and the app speak in Kokoro's "Heart". Whisper transcribes everything said near the mic, but only a sentence that starts with "Ivy" (or "Hey Ivy") goes to the LLM, the same as a Telegram message.

Things to know first:
- **Use a USB microphone.** A Bluetooth speaker's own mic only works in headset mode, which is telephone quality: Whisper still catches "Ivy" through it, but often garbles the request ("pause ad blocking" came out as "one side of looking"). It also makes the speaker mono and call quality. With a USB mic, the Bluetooth speaker stays in music-quality mode and is only used for Ivy's voice.
- Anyone in the room can talk to Ivy. Risky actions still need a spoken "yes".
- Every sentence said near the mic is transcribed, which keeps a CPU core busy while people talk (about 0.5 s of work per sentence on a modern laptop; slower on the i3).
- The H61 board has no Bluetooth. A USB adapter with a **Realtek RTL8761B** chip ("Bluetooth 5.0 USB adapter") works with Debian's `firmware-realtek`.

**Host: the sound server.** The container plays and records through the host's PulseAudio socket. If Xfce was installed, PulseAudio is already there: just run `loginctl enable-linger $USER` so it starts at boot without a login, and skip the install below. Otherwise, or for Bluetooth, install PipeWire, which serves the same socket:

```sh
sudo apt install firmware-realtek bluez pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth pulseaudio-utils
sudo loginctl enable-linger $USER   # start your user services (PipeWire) at boot, without a login
sudo reboot
```

**Pair the speaker.** Put it in pairing mode, then:

```sh
bluetoothctl
  scan on              # wait for the speaker to appear, note its MAC
  pair <MAC>
  trust <MAC>          # so it reconnects by itself after a power cut
  connect <MAC>
  quit
pactl list short sources; pactl list short sinks   # note the mic (alsa_input...) and speaker (bluez_output...) names
```

To use the speaker's own mic instead of a USB one, switch it to headset mode first: `pactl set-card-profile bluez_card.<MAC with _ instead of :> headset-head-unit`, and use its `bluez_input...` source.

**Turn it on.** In `assistant/.env` set `VOICE_WAKE_WORD=ivy`, and `VOICE_SOURCE` / `VOICE_SINK` to the mic and speaker names. `docker-compose.yml` already shares the host's sound socket with the assistant. Then:

```sh
docker compose up -d --build assistant
docker compose logs -f assistant   # the first start downloads Whisper and the Piper voice into the assistant-data volume
```

Say "Ivy, what time is it?". If you say only "Ivy", she chimes and listens for the request. After she asks "Should I do this?", she chimes again for your "yes".

`VOICE_SOURCE` can list several mics, best first, separated by commas. Ivy listens on the first one plugged in, or the default mic if none is, and within 30 s switches to a better one plugged back in, or off one that disappears (a USB glitch can drop the card to an output-only profile; `pactl set-card-profile <card> output:analog-stereo+input:mono-fallback` brings the mic back). The stream is pinned to the chosen mic, so PipeWire can't quietly move it to the default one when the mic blips; name the laptop's own mic last to make it the fallback. Whisper's hint holds names but no command, because on TV audio it sometimes repeats its hint; such a repeat is dropped, and after 3 turns without the wake word she waits for "Ivy" again.

**Ivy on the laptop too.** A laptop with a mic can be another Ivy speaker that shares the server's brain: Whisper and Kokoro run on the laptop, where they're fast, but every request goes to the server, so the phone, Telegram, the laptop and the server's speaker all continue one conversation with one memory. The laptop needs no API keys: it reaches the server's app API through Tailscale, which vouches for who you are (your login must be in `APP_ALLOWED_LOGINS`). Make `~/.config/ivy-laptop/env` (chmod 600) with:

```sh
IVY_SERVER_URL=https://<server>.<tailnet>.ts.net
VOICE_WAKE_WORD=ivy
VOICE_SOURCE=<the mic, from pactl list short sources; several, best first, separated by commas>
# Hears better than base: small.en takes about 1 s a sentence on a laptop CPU, large-v3-turbo
# 0.35 s on an NVIDIA GPU (WHISPER_DEVICE=cuda; add --extra gpu to the uv run below for CUDA 12's libraries):
WHISPER_MODEL=small.en
# Where the voice models are downloaded (about 600 MB):
DB_PATH=/home/<you>/.local/share/ivy-laptop/homebot.db
```

Then run it as a user service that starts at login (`~/.config/systemd/user/ivy.service` runs `uv run --locked --no-dev --env-file ~/.config/ivy-laptop/env python -m homebot` in `assistant/`, with `--extra gpu` after `--no-dev` for Whisper on an NVIDIA GPU; `systemctl --user enable --now ivy`). Reminders set on the laptop are spoken there, and also reach the phone (the app and Telegram). When the laptop and the server's mic both hear one request, only the first to reach the server answers it; the other stays quiet. Asked on the laptop, Ivy can also suspend it (after a 3 s pause, so her reply is heard), lock it (through hypridle's lock command) and change its volume (`pactl`), and play, pause, skip or say what's playing in whatever plays there, the Spotify app or Apple Music or YouTube in the browser (`playerctl`, which picks the player that's playing); the server hands these back for the laptop to run.

When Ivy needs a yes (pausing ad blocking, a server command), she asks one short question, like "Do you want to pause ad blocking for 1 minute?", then chimes and listens for your yes or no.

## Updating

Container versions are pinned in `docker-compose.yml`. To update a service, change its tag to the new version, then:

```sh
docker compose pull && docker compose up -d
```

Debian security updates install themselves daily. For everything else: `sudo apt update && sudo apt upgrade`.

## Backup

From the laptop, copy the service settings (not the media) off the server:

```sh
ssh <user>@<server-ip> 'sudo tar -czf - -C / --exclude=home/<user>/homeserver/data/jellyfin/cache \
  home/<user>/homeserver etc/samba/smb.conf etc/docker/daemon.json etc/NetworkManager/system-connections' \
  > ~/Backups/homeserver/homeserver-$(date +%F).tar.gz
```
