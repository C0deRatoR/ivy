import json
from collections import deque
from pathlib import Path

import numpy as np
import pytest

from homebot.agent import question
from homebot.speaker import CHUNK, HINT, PLAYED_MARGIN_CHUNKS, RATE, addressed, done, echo, from_speaker, pick_source


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("Ivy, turn on the bedroom light.", "turn on the bedroom light."),
        ("Hey Ivy what time is it", "what time is it"),
        ("Hi Ivy. It was hand blocking.", "It was hand blocking."),
        ("okay, ivy... lights off", "lights off"),
        ("Ivy.", ""),
        # Not talking to Ivy: room talk, a mention mid-sentence, or a near miss.
        ("I return on the bedroom light.", None),
        ("I told Ivy to turn the light on", None),
        ("The light is the light.", None),
        ("Ivyleague results are out", None),
        ("", None),
    ],
)
def test_addressed(text: str, command: str | None) -> None:
    assert addressed(text, "ivy") == command


def test_confirmations_are_one_short_question() -> None:
    assert question(["Pause ad blocking for 1 minute"]) == "Do you want to pause ad blocking for 1 minute?"
    assert question(["Pause ad blocking for 5 minutes", "Run on the server: df -h"]) == (
        "Do you want to pause ad blocking for 5 minutes and run on the server: df -h?"
    )


@pytest.mark.parametrize(
    ("reply", "chime"),
    [("Done.", True), ("done", True), (" Done! ", True),
     ("Done, but the bed light didn't answer.", False), ("It's 10:35 pm.", False), ("", False)],
)
def test_only_a_bare_done_becomes_the_chime(reply: str, chime: bool) -> None:
    assert done(reply) is chime


@pytest.mark.parametrize(
    ("heard", "repeat"),
    [
        # Whisper repeating its hint on TV audio, whole or in part.
        ("Hey Ivy. Lights, TV, ad blocking, Jellyfin, server.", True),
        ("Ivy, lights, TV, ad blocking.", True),
        ("Hey Ivy, Lights TV", True),
        ("Ivy, lights, TV, ad blocking, server.", True),  # heard live on 2026-11-20, Jellyfin skipped
        ("Ivy, Lights, TV, ad blocking, server. Hey Ivy. Lights, TV, ad blocking, server.", True),
        ("Hey Ivy. Hey Ivy.", True),
        ("Ivy, TV lights", True),  # the hint's words in another order: no request of its own
        # Real requests, including short ones and ones that name the same things.
        ("Ivy, turn on the light.", False),
        ("Ivy, lights off", False),
        ("Ivy, TV volume down", False),
        ("Ivy, lights blue", False),
        ("Ivy, server status", False),
        ("Ivy, lights.", False),
        ("Ivy.", False),
    ],
)
def test_whisper_repeating_its_hint_is_not_a_request(heard: str, repeat: bool) -> None:
    command = addressed(heard, "ivy")
    assert command is not None and echo(command, HINT.format("Ivy"), "ivy") is repeat


def test_a_sentence_ends_after_its_silence_and_room_quiet_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import numpy as np

    from homebot import speaker

    speech = np.full(speaker.CHUNK, 1, np.int16)
    quiet = np.zeros(speaker.CHUNK, np.int16)
    # Stand-in VAD: speech is wherever the samples are 1; it ends after the last such chunk.
    monkeypatch.setattr(speaker, "speech_end", lambda a: int(np.nonzero(a)[0][-1]) + 1 if a.any() else None)
    class Whisper:
        async def listen(self, audio: np.ndarray, hint: str) -> tuple[str, float]:
            return f"{int(audio.astype(bool).sum()) // speaker.CHUNK} chunks of speech", -0.3

    channel = speaker.VoiceChannel.__new__(speaker.VoiceChannel)
    channel._chunks, channel.whisper, channel.hint, channel.wake_word = asyncio.Queue(), Whisper(), "Hey Ivy.", "ivy"
    channel.clips = None
    # 2.4 s of quiet, then 3.2 s of speech with a 0.4 s pause in it, then quiet.
    for chunk in [quiet] * 30 + [speech] * 20 + [quiet] * 5 + [speech] * 20 + [quiet] * 20:
        channel._chunks.put_nowait(chunk)

    async def hear_and_transcribe() -> tuple[np.ndarray, str]:
        heard = await channel._hear()
        early = channel._early
        assert early is not None  # transcribing began in the quiet, before the sentence ended
        return heard, (await channel._transcribe(heard))[0]

    heard, words = asyncio.run(hear_and_transcribe())
    # The early transcript from the mid-sentence pause was dropped: the one used has every word.
    assert words == "40 chunks of speech"
    assert int(heard.astype(bool).sum()) == 40 * speaker.CHUNK  # the whole sentence, never cut short
    silence = len(heard) - int(np.nonzero(heard)[0][-1]) - 1
    assert speaker.END_SILENCE <= silence < speaker.END_SILENCE + speaker.VAD_EVERY * speaker.CHUNK  # ends 0.6-0.76 s after
    # Of the 30 quiet chunks before it, only the lead-in kept so the first word isn't cut is left.
    assert len(heard) - 45 * speaker.CHUNK - silence <= (speaker.LEAD_CHUNKS + speaker.VAD_EVERY) * speaker.CHUNK


def test_pick_source_takes_the_first_mic_plugged_in():
    wanted = ["jade", "generalplus"]
    assert pick_source(wanted, {"jade", "generalplus", "laptop"}) == "jade"
    assert pick_source(wanted, {"generalplus", "laptop"}) == "generalplus"
    assert pick_source(wanted, {"laptop"}) is None  # the default mic
    assert pick_source([], {"laptop"}) is None
    assert pick_source(wanted, None) == "jade"  # no pactl to tell: try the first


def test_a_mic_that_vanishes_while_recording_is_switched_away_from(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from homebot import speaker

    # The card dropped to an output-only profile: pacat keeps reading silence, so only the check notices.
    present = iter([{"mic"}, set(), set()])
    launched: list[tuple[str, ...]] = []

    class Pacat:
        def __init__(self) -> None:
            self.stdout = self

        async def readexactly(self, n: int) -> bytes:
            await asyncio.sleep(0)
            return bytes(n)

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return 0

    async def start(*cmd: str, **_: object) -> Pacat:
        launched.append(cmd)
        return Pacat()

    async def sources() -> set[str]:
        return next(present)

    monkeypatch.setattr(speaker, "_sources", sources)
    monkeypatch.setattr(speaker, "SOURCE_CHECK_CHUNKS", 2)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    channel = speaker.VoiceChannel.__new__(speaker.VoiceChannel)
    channel.sources = ["mic"]
    channel._chunks = asyncio.Queue()

    async def until_relaunched() -> None:
        task = asyncio.create_task(channel._record())
        while len(launched) < 2:
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(asyncio.wait_for(until_relaunched(), 1))
    # Pinned: PipeWire must not move the stream to another mic behind Ivy's back.
    assert launched[0][-3:] == ("--device", "mic", "--property=node.dont-reconnect=true")
    assert "--device" not in launched[1]  # the default mic, until "mic" is back


@pytest.mark.parametrize(("music", "woke"), [(True, False), (False, True)])
def test_a_wake_heard_in_a_song_is_ignored_while_music_plays(monkeypatch: pytest.MonkeyPatch, music: bool, woke: bool) -> None:
    # Heard live over Spotify on 2026-11-29 at -0.66; that score alone is in the range of a real wake.
    handled = _converse_once(monkeypatch, "Ivy, you're the man.", -0.66, music=music)
    assert handled == (["you're the man."] if woke else [])


def _converse_once(
    monkeypatch: pytest.MonkeyPatch, primed: str, confidence: float, plain: str | None = None, music: bool = False,
    clips: Path | None = None,
) -> list[str]:
    """What the agent is asked after one sentence that Whisper hears as `primed` with the hint and as
    `plain` (default: the same) without it."""
    import asyncio

    from homebot import speaker

    sentences = [np.zeros(speaker.CHUNK, np.int16)]
    handled: list[str] = []

    async def hear() -> np.ndarray:
        if not sentences:
            raise asyncio.CancelledError  # stops the endless listening loop
        return sentences.pop()

    class Whisper:
        async def listen(self, audio: np.ndarray, hint: str | None) -> tuple[str, float]:
            return (primed if hint else plain or primed), confidence

    class Agent:
        async def handle(self, chat_id: str, text: str, room_mic: bool) -> str:
            handled.append(text)
            return "Done."

        def confirmation_question(self, chat_id: str) -> str:
            return ""

    async def playing() -> bool:
        return music

    async def play(pcm: bytes, rate: int) -> None:
        pass

    monkeypatch.setattr(speaker, "_music_playing", playing)
    channel = speaker.VoiceChannel.__new__(speaker.VoiceChannel)
    channel.whisper, channel.agent, channel.wake_word, channel.hint = Whisper(), Agent(), "ivy", HINT.format("Ivy")
    channel._chunks, channel._played, channel._early = asyncio.Queue(), deque(), None
    channel._hear, channel._play, channel.clips = hear, play, clips
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(channel._converse())
    return handled


def _song(seconds: float, seed: int) -> np.ndarray:
    """Noise whose loudness in each of a few bands changes every 100 ms, like music does."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    out = np.zeros(n)
    for low, high in ((100, 800), (800, 2500), (2500, 6500)):  # all the bands _spectrum looks at
        spectrum = np.fft.rfft(rng.normal(size=n))
        freqs = np.fft.rfftfreq(n, 1 / RATE)
        spectrum[(freqs < low) | (freqs > high)] = 0
        out += np.fft.irfft(spectrum, n) * np.repeat(rng.uniform(0.1, 1, n // 1600 + 1), 1600)[:n]
    return (out / np.abs(out).max() * 8000).astype(np.int16)


def test_a_wake_is_the_music_only_when_the_mic_hears_what_the_laptop_played() -> None:
    margin = PLAYED_MARGIN_CHUNKS * CHUNK
    played = _song(3, seed=1)
    delay = int(0.3 * RATE)  # Bluetooth, as measured on 2026-12-05
    room = np.random.default_rng(2).normal(0, 300, 2 * RATE)
    # The song coming back through the room: later, quieter, with noise.
    echo = (played[margin - delay : margin - delay + 2 * RATE] * 0.3 + room).astype(np.int16)
    assert from_speaker(echo, played[: margin + 2 * RATE])
    # Something else entirely, like a voice, or the mic hearing another part of the song.
    assert not from_speaker(_song(2, seed=3), played[: margin + 2 * RATE])
    # Someone talking over the music, louder than it.
    assert not from_speaker((echo + _song(2, seed=3).astype(np.float32) * 2).clip(-32768, 32767).astype(np.int16), played[: margin + 2 * RATE])
    # Music that only just started: too little of it to compare.
    assert not from_speaker(echo, played[: RATE])


def test_the_next_sentence_is_voiced_while_this_one_plays() -> None:
    import asyncio
    import io
    import wave

    from homebot import speaker

    events: list[str] = []

    class Voice:
        async def speak(self, text: str) -> bytes:
            events.append(f"voice {text}")
            out = io.BytesIO()
            with wave.open(out, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(RATE)
                wav.writeframes(text.encode())
            return out.getvalue()

    async def play(pcm: bytes, rate: int) -> None:
        events.append(f"start {pcm.decode()}")
        await asyncio.sleep(0.01)
        events.append(f"end {pcm.decode()}")

    channel = speaker.VoiceChannel.__new__(speaker.VoiceChannel)
    channel.voice, channel._play = Voice(), play
    asyncio.run(channel.say("**Two** lights are on. Both are blue! Is it?"))
    assert events == [
        "voice Two lights are on.", "start Two lights are on.", "voice Both are blue!", "end Two lights are on.",
        "start Both are blue!", "voice Is it?", "end Both are blue!", "start Is it?", "end Is it?",
    ]


def test_every_wake_is_kept_with_its_verdict_for_training(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from homebot import speaker

    # The owner's real request on 2026-12-06: unhinted, Whisper lost the name, so that can't block a wake yet.
    handled = _converse_once(monkeypatch, "Ivy, turn off the lights.", -0.5, plain="I will turn off the lights", clips=tmp_path)
    assert handled == ["turn off the lights."]
    _converse_once(monkeypatch, "Ivy, Birdside.", -0.9, plain="Birdside.", clips=tmp_path)
    _converse_once(monkeypatch, "I said no.", -0.2, clips=tmp_path)  # room talk is never kept
    kept = [json.loads(f.read_text()) for f in sorted(tmp_path.glob("*.json"))]
    assert [(k["woke"], k["doubt"], k["named"]) for k in kept] == [(True, None, False), (False, "Whisper was unsure", False)]
    assert len(list(tmp_path.glob("*.wav"))) == 2

    monkeypatch.setattr(speaker, "MAX_CLIPS", 2)
    speaker.keep_clip(tmp_path, np.zeros(speaker.CHUNK, np.int16), {"woke": True})
    assert len(list(tmp_path.glob("*.wav"))) == 2
    kept = [json.loads(f.read_text()) for f in sorted(tmp_path.glob("*.json"))]
    assert kept == [kept[0], {"woke": True}] and kept[0]["heard"] == "Ivy, Birdside."  # the oldest went, wav and all


@pytest.mark.parametrize(
    ("plain", "is_named"),
    [("Ivey, turn off the lights.", True), ("Hey Ivy, lights off.", True), ("IV server status", True),
     ("I will turn off the lights", False), ("Birdside, King County Sheriff.", False)],
)
def test_named_spots_the_name_however_whisper_spells_it(plain: str, is_named: bool) -> None:
    from homebot.speaker import named

    assert named(plain, "ivy") is is_named
