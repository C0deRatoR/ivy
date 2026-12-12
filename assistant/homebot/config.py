import os
import re
from dataclasses import dataclass

from .voice import VOICE_NAME


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    llm_api_key: str
    llm_base_url: str
    llm_models: tuple[str, ...]
    llm_reasoning: str
    timezone: str
    db_path: str
    telegram_token: str
    telegram_users: frozenset[int]
    discord_token: str
    discord_users: frozenset[int]
    app_logins: frozenset[str]
    app_port: int
    ha_url: str
    ha_token: str
    jellyfin_url: str
    jellyfin_key: str
    adguard_url: str
    adguard_user: str
    adguard_password: str
    piper_voices: tuple[str, ...] = ("en_GB-jenny_dioco-medium",)
    commands_user: str = ""  # empty: Ivy can't run server commands
    voice_wake_word: str = ""  # empty: no speaker channel
    voice_source: str = ""  # empty: the system's default microphone
    voice_sink: str = ""  # empty: the system's default speaker
    server_url: str = ""  # set on a device like the laptop: the server thinks, this device only talks
    ha_phone_notify: str = ""  # the phone's Home Assistant notify service; empty: no ring_phone
    whisper_model: str = "base"  # the i3 server manages base in real time; a faster device can hear better
    whisper_device: str = "cpu"  # cuda: an NVIDIA GPU, with the gpu extra installed
    spotify_client_id: str = ""  # empty: no Spotify tools
    apple_music_token: str = ""  # the web player's media-user-token cookie; empty: no Apple Music tools
    anthropic_api_key: str = ""  # for claude-* models in LLM_MODEL or TRAINER_MODEL
    trainer_models: tuple[str, ...] = ()  # empty: the trainer uses LLM_MODEL
    music_lights: tuple[str, ...] = ()  # lights Starsong colours with the music; empty: off
    qbittorrent_url: str = "http://localhost:8080"
    qbittorrent_user: str = ""  # empty: no downloads tool
    qbittorrent_password: str = ""

    @property
    def all_models(self) -> tuple[str, ...]:
        """Every model Ivy may call: the chat's and the trainer's."""
        return self.llm_models + self.trainer_models


def _user_ids(name: str) -> frozenset[int]:
    raw = os.environ.get(name, "")
    try:
        return frozenset(int(part) for part in raw.split(",") if part.strip())
    except ValueError as e:
        raise ConfigError(f"{name} must be comma-separated numeric user IDs") from e


def _port(raw: str) -> int:
    if not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise ConfigError(f"APP_PORT must be a port number, got {raw!r}")
    return int(raw)


def load() -> Config:
    env = os.environ.get
    cfg = Config(
        llm_api_key=env("LLM_API_KEY", ""),
        # Any OpenAI-compatible endpoint works. OpenAI is the default: Gemini's free tier timed out
        # for minutes at a time, too slow for a spoken answer.
        llm_base_url=env("LLM_BASE_URL", "https://api.openai.com/v1/"),
        # Comma-separated; later models are fallbacks for when the first is overloaded. claude-*
        # models go to Anthropic with ANTHROPIC_API_KEY, the rest to LLM_BASE_URL with LLM_API_KEY.
        anthropic_api_key=env("ANTHROPIC_API_KEY", ""),
        llm_models=tuple(m.strip() for m in env("LLM_MODEL", "gpt-6-luna,gpt-5.4-mini").split(",") if m.strip()),
        # Nutrioto's trainer can use a smarter model: its replies are read, not spoken, so a slower
        # answer costs less there. Same format as LLM_MODEL.
        trainer_models=tuple(m.strip() for m in env("TRAINER_MODEL", "").split(",") if m.strip()),
        # gpt-6-luna is several times cheaper than gpt-5.4-mini, but on chat completions it only
        # takes tools with reasoning off. Empty sends nothing (Gemini and older models refuse it).
        llm_reasoning=env("LLM_REASONING_EFFORT", "none").strip(),
        timezone=env("TZ", "Asia/Kolkata"),
        db_path=env("DB_PATH", "homebot.db"),
        telegram_token=env("TELEGRAM_BOT_TOKEN", ""),
        telegram_users=_user_ids("TELEGRAM_ALLOWED_USER_IDS"),
        discord_token=env("DISCORD_BOT_TOKEN", ""),
        discord_users=_user_ids("DISCORD_ALLOWED_USER_IDS"),
        app_logins=frozenset(x.strip() for x in env("APP_ALLOWED_LOGINS", "").split(",") if x.strip()),
        app_port=_port(env("APP_PORT", "8787")),
        ha_url=env("HOME_ASSISTANT_URL", "http://localhost:8123").rstrip("/"),
        ha_token=env("HOME_ASSISTANT_TOKEN", ""),
        jellyfin_url=env("JELLYFIN_URL", "http://localhost:8096").rstrip("/"),
        jellyfin_key=env("JELLYFIN_API_KEY", ""),
        adguard_url=env("ADGUARD_URL", "http://localhost").rstrip("/"),
        adguard_user=env("ADGUARD_USERNAME", ""),
        adguard_password=env("ADGUARD_PASSWORD", ""),
        commands_user=env("SERVER_COMMANDS_USER", ""),
        ha_phone_notify=env("HA_PHONE_NOTIFY", "").strip().removeprefix("notify."),
        piper_voices=tuple(
            v.strip()
            # Telegram voice notes speak with the first.
            for v in env("PIPER_VOICES", "en_GB-jenny_dioco-medium").split(",")
            if v.strip()
        ),
        voice_wake_word=env("VOICE_WAKE_WORD", "").strip(),
        voice_source=env("VOICE_SOURCE", ""),
        voice_sink=env("VOICE_SINK", ""),
        server_url=env("IVY_SERVER_URL", "").strip().rstrip("/"),
        whisper_model=env("WHISPER_MODEL", "base").strip(),
        whisper_device=env("WHISPER_DEVICE", "cpu").strip(),
        spotify_client_id=env("SPOTIFY_CLIENT_ID", "").strip(),
        apple_music_token=env("APPLE_MUSIC_USER_TOKEN", "").strip(),
        music_lights=tuple(e.strip() for e in env("MUSIC_LIGHTS", "").split(",") if e.strip()),
        qbittorrent_url=env("QBITTORRENT_URL", "http://localhost:8080").rstrip("/"),
        qbittorrent_user=env("QBITTORRENT_USERNAME", ""),
        qbittorrent_password=env("QBITTORRENT_PASSWORD", ""),
    )
    if cfg.whisper_device not in {"cpu", "cuda"}:
        raise ConfigError(f"WHISPER_DEVICE must be cpu or cuda, got {cfg.whisper_device!r}")
    # A model name from faster-whisper's list (base, small.en, large-v3-turbo...); it becomes a download.
    if not re.match(r"^[a-z0-9][a-z0-9.-]{0,40}$", cfg.whisper_model):
        raise ConfigError(f"WHISPER_MODEL must be a Whisper model name like small.en, got {cfg.whisper_model!r}")
    if cfg.server_url:
        if not cfg.server_url.startswith("https://"):
            raise ConfigError(f"IVY_SERVER_URL must be the https:// address tailscale serve gave, got {cfg.server_url!r}")
        if not cfg.voice_wake_word.isalpha():
            raise ConfigError("IVY_SERVER_URL runs only the speaker here, so VOICE_WAKE_WORD must be set, like ivy")
        return cfg
    if not cfg.llm_models:
        raise ConfigError("LLM_MODEL is empty")
    if not cfg.llm_api_key and any(not m.startswith("claude-") for m in cfg.all_models):
        raise ConfigError("LLM_API_KEY is not set")
    if not cfg.anthropic_api_key and any(m.startswith("claude-") for m in cfg.all_models):
        raise ConfigError("ANTHROPIC_API_KEY is not set, and LLM_MODEL or TRAINER_MODEL lists a Claude model")
    if cfg.commands_user and not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", cfg.commands_user):
        raise ConfigError(f"SERVER_COMMANDS_USER {cfg.commands_user!r} isn't a Linux user name")
    if cfg.ha_phone_notify and not re.match(r"^mobile_app_[a-z0-9_]+$", cfg.ha_phone_notify):
        raise ConfigError(f"HA_PHONE_NOTIFY must be a Companion app notify service like mobile_app_pixel_8, got {cfg.ha_phone_notify!r}")
    if cfg.spotify_client_id and not re.match(r"^[0-9a-f]{32}$", cfg.spotify_client_id):
        raise ConfigError("SPOTIFY_CLIENT_ID must be the 32-character Client ID from the Spotify developer dashboard")
    if cfg.apple_music_token and not re.match(r"^[\x21-\x7e]{20,}$", cfg.apple_music_token):
        raise ConfigError("APPLE_MUSIC_USER_TOKEN must be the media-user-token cookie's value, copied whole")
    if not all(re.match(r"^light\.[a-z0-9_]+$", e) for e in cfg.music_lights):
        raise ConfigError(f"MUSIC_LIGHTS must be Home Assistant lights like light.bedroom, got {cfg.music_lights}")
    if cfg.music_lights and not cfg.app_logins:
        raise ConfigError("MUSIC_LIGHTS needs APP_ALLOWED_LOGINS: Starsong reaches Ivy through the app API")
    if cfg.music_lights and not cfg.ha_token:
        raise ConfigError("MUSIC_LIGHTS needs HOME_ASSISTANT_TOKEN")
    if not cfg.piper_voices or not all(VOICE_NAME.match(v) for v in cfg.piper_voices):
        raise ConfigError(f"PIPER_VOICES must be Piper voice names like en_US-lessac-medium, got {cfg.piper_voices}")
    if cfg.voice_wake_word and not cfg.voice_wake_word.isalpha():
        raise ConfigError(f"VOICE_WAKE_WORD must be one word, like ivy, got {cfg.voice_wake_word!r}")
    if not cfg.telegram_token and not cfg.discord_token and not cfg.app_logins and not cfg.voice_wake_word:
        raise ConfigError("Enable at least one of TELEGRAM_BOT_TOKEN, DISCORD_BOT_TOKEN, APP_ALLOWED_LOGINS, VOICE_WAKE_WORD")
    return cfg
