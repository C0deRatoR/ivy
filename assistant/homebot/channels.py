import asyncio

import discord
from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import av

from .agent import Agent
from .voice import Piper, VoiceError, Whisper, voice_note

MAX_VOICE_SECONDS = 60  # Whisper takes about as long as the note on the server's CPU
MAX_CAPTION = 1024  # Telegram's limit for text under a voice note


def chunks(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class TelegramChannel:
    def __init__(
        self,
        token: str,
        allowed: frozenset[int],
        agent: Agent,
        voice: Piper | None = None,
        ears: Whisper | None = None,
    ) -> None:
        self.allowed = allowed
        self.agent = agent
        self.voice = voice  # speaks answers to voice notes
        self.ears = ears  # transcribes voice notes
        self.app = Application.builder().token(token).build()
        # Commands (/new, /status) go to the agent like any message; it answers them itself.
        self.app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO | filters.VOICE, self._on_message))

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user, chat, message = update.effective_user, update.effective_chat, update.message
        if user is None or chat is None or message is None:
            return
        if message.text is None and not message.photo and message.voice is None:
            return
        if user.id not in self.allowed:
            # Telling strangers their ID is how the owner finds theirs for the allowlist.
            await message.reply_text(f"Not authorized. Your Telegram user ID is {user.id}.")
            return
        await chat.send_action(ChatAction.TYPING)
        if message.voice is not None:
            await self._on_voice(message, f"telegram:{chat.id}")
            return
        photo = None
        if message.photo:  # Telegram sends several sizes, largest last, always JPEG
            photo = bytes(await (await message.photo[-1].get_file()).download_as_bytearray())
        text = message.text or message.caption or "What's in this photo?"
        reply = await self.agent.handle(f"telegram:{chat.id}", text, photo=photo)
        for part in chunks(reply, 4096):
            await message.reply_text(part)

    async def _on_voice(self, message: Message, chat_key: str) -> None:
        """A voice note: transcribe it, answer it, and answer out loud too."""
        assert message.voice is not None
        if self.ears is None:
            await message.reply_text("Voice notes aren't set up on the server.")
            return
        if (message.voice.duration or 0) > MAX_VOICE_SECONDS:
            await message.reply_text(f"That's over {MAX_VOICE_SECONDS} seconds. Send a shorter voice note.")
            return
        audio = bytes(await (await message.voice.get_file()).download_as_bytearray())
        try:
            heard = await self.ears.transcribe(audio)
        except VoiceError:
            heard = ""
        if not heard:
            await message.reply_text("I couldn't make out any words in that voice note.")
            return
        reply = await self.agent.handle(chat_key, heard)
        text = f"🎤 “{heard}”\n\n{reply}"  # what Ivy heard, so a mishearing is easy to spot
        spoken = None
        if self.voice is not None:
            try:
                spoken = voice_note(await self.voice.speak(reply))
            except (VoiceError, av.error.FFmpegError):
                spoken = None  # the text answer still goes out
        if spoken is not None and len(text) <= MAX_CAPTION:
            await message.reply_voice(spoken, caption=text)
            return
        for part in chunks(text, 4096):
            await message.reply_text(part)
        if spoken is not None:
            await message.reply_voice(spoken)

    async def send(self, chat_id: str, text: str) -> None:
        for part in chunks(text, 4096):
            await self.app.bot.send_message(chat_id=int(chat_id), text=part)

    async def run(self) -> None:
        async with self.app:
            await self.app.start()
            # The menu Telegram shows when you type "/".
            await self.app.bot.set_my_commands([
                ("new", "Start a fresh chat"),
                ("status", "Model, uptime and this chat"),
                ("help", "What I can do"),
            ])
            assert self.app.updater is not None
            await self.app.updater.start_polling()
            await asyncio.Event().wait()


class DiscordChannel(discord.Client):
    """Answers DMs, and messages that @mention the bot in servers.

    Default intents are enough: Discord delivers message content for DMs and mentions
    without the privileged Message Content intent.
    """

    def __init__(self, allowed: frozenset[int], agent: Agent) -> None:
        super().__init__(intents=discord.Intents.default())
        self.allowed = allowed
        self.agent = agent

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        if message.guild is not None and self.user not in message.mentions:
            return
        if message.author.id not in self.allowed:
            await message.channel.send(f"Not authorized. Your Discord user ID is {message.author.id}.")
            return
        text = message.content.replace(self.user.mention, "").strip()
        async with message.channel.typing():
            reply = await self.agent.handle(f"discord:{message.channel.id}", text)
        for part in chunks(reply, 2000):
            await message.channel.send(part)

    async def send(self, channel_id: str, text: str) -> None:
        channel = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        if not isinstance(channel, discord.abc.Messageable):
            raise TypeError(f"Discord channel {channel_id} can't receive messages")
        for part in chunks(text, 2000):
            await channel.send(part)
