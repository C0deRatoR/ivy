import asyncio
import io
import wave
from types import SimpleNamespace

import av

from homebot.channels import TelegramChannel
from homebot.voice import voice_note


def _wav(seconds: float = 0.5) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\0\0" * int(22050 * seconds))
    return out.getvalue()


def test_voice_notes_are_ogg_opus() -> None:
    with av.open(io.BytesIO(voice_note(_wav()))) as note:
        assert note.format.name == "ogg"
        assert note.streams.audio[0].codec_context.name == "opus"


class FakeAgent:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    async def handle(self, chat_key: str, text: str, **_: object) -> str:
        self.seen.append((chat_key, text))
        return "The bed light is on."


class FakeEars:
    async def transcribe(self, audio: bytes) -> str:
        assert audio == b"OggS"
        return "turn on the bed light"


class FakeVoice:
    async def speak(self, text: str) -> bytes:
        return _wav()


def _voice_message(duration: int) -> tuple[SimpleNamespace, list[tuple[str, object]]]:
    replies: list[tuple[str, object]] = []

    async def get_file() -> SimpleNamespace:
        async def download() -> bytearray:
            return bytearray(b"OggS")

        return SimpleNamespace(download_as_bytearray=download)

    async def reply_text(text: str) -> None:
        replies.append(("text", text))

    async def reply_voice(voice: bytes, caption: str | None = None) -> None:
        replies.append(("voice", caption))

    message = SimpleNamespace(
        text=None, photo=[], caption=None,
        voice=SimpleNamespace(duration=duration, get_file=get_file),
        reply_text=reply_text, reply_voice=reply_voice,
    )
    return message, replies


def _update(message: SimpleNamespace) -> SimpleNamespace:
    async def send_action(_: object) -> None:
        pass

    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1, send_action=send_action),
        message=message,
    )


def test_a_voice_note_is_heard_answered_and_answered_aloud() -> None:
    agent = FakeAgent()
    channel = TelegramChannel("123:abc", frozenset({1}), agent, FakeVoice(), FakeEars())  # type: ignore[arg-type]
    message, replies = _voice_message(duration=5)
    asyncio.run(channel._on_message(_update(message), None))  # type: ignore[arg-type]
    assert agent.seen == [("telegram:1", "turn on the bed light")]
    assert replies == [("voice", "🎤 “turn on the bed light”\n\nThe bed light is on.")]


def test_a_long_voice_note_is_refused() -> None:
    agent = FakeAgent()
    channel = TelegramChannel("123:abc", frozenset({1}), agent, FakeVoice(), FakeEars())  # type: ignore[arg-type]
    message, replies = _voice_message(duration=300)
    asyncio.run(channel._on_message(_update(message), None))  # type: ignore[arg-type]
    assert agent.seen == []
    assert "over 60 seconds" in str(replies[0][1])
