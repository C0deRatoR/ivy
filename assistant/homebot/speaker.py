"""Ivy on a speaker: Whisper listens for her name, the agent answers, and Kokoro (on the laptop) or
Piper (on the server, whose CPU is too slow for Kokoro) speaks.

Audio goes through pacat (PulseAudio's client; PipeWire serves the same protocol). Everything
runs locally: room speech is transcribed on this machine, and only a request that starts with
the wake word reaches the LLM.

There is no separate wake-word model: off-the-shelf ones barely recognised the owner's voice,
while Whisper heard "Ivy" fine. The cost is that every sentence said in the room is transcribed.
"""

import asyncio
import io
import json
import logging
import re
import time
import unicodedata
import wave
from collections import deque
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
from faster_whisper.vad import VadOptions, get_speech_timestamps

from .agent import Agent
from .remote import RemoteAgent, ServerError
from .voice import MAX_SPEECH, Kokoro, Piper, Whisper

log = logging.getLogger(__name__)

CHAT_KEY = "voice:speaker"
RATE = 16000
CHUNK = 1280  # 80 ms of audio per read
VAD_EVERY = 2  # chunks between speech checks (160 ms): the end of a sentence is noticed this soon
VAD_WINDOW = 19  # chunks (1.5 s) each check looks at, so a check costs the same however long the sentence
LEAD_CHUNKS = 5  # kept while nobody speaks, so the first word isn't cut off
MAX_CHUNKS = 125  # 10 s cap on one sentence
END_SILENCE = int(0.6 * RATE)  # quiet after speech that ends a sentence
# Quiet after speech that starts transcribing early, so the words are ready when END_SILENCE is up.
# If speech resumes, that transcript is dropped.
EARLY_SILENCE = int(0.3 * RATE)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# How alike the first word heard without the hint must be to the wake word: "Ivey" (0.86) passes,
# "I've" (0.67) doesn't.
SAME_NAME = 0.75
MAX_CLIPS = 500  # wake clips kept for training (about 50 MB at the 10 s most)
# Words and confidence, and what Whisper heard without the hint for a sentence starting with the wake word.
Heard = tuple[str, float, str | None]
NO_REPLY_CHUNKS = 32  # after the chime, give up this soon (2.5 s) if nobody speaks
SOURCE_CHECK_CHUNKS = 375  # 30 s: how often to check the mic in use is still the best one plugged in
# Turns in a row without the wake word (answers, then follow-ups). TV speech caught after a "Sorry?"
# would otherwise keep the conversation going on its own.
MAX_TURNS = 3
# Primes Whisper with the wake word and the names it mishears. It has no command in it, because on TV
# audio Whisper sometimes repeats its hint, and a repeat is dropped (see echo).
HINT = "Hey {}. Lights, TV, ad blocking, Jellyfin, server."
# Below this, the "Ivy" Whisper heard in TV or room noise is a guess. On base and large-v3-turbo,
# real wakes logged -0.28 to -0.70 and false ones -0.81 to -0.98 (Whisper's own -1.0 let those in).
MIN_CONFIDENCE = -0.75
# While music plays, Whisper (primed with "Hey Ivy") hears "Ivy" in lyrics. Over Spotify on 2026-11-29 it
# did so 46 times in 20 min at -0.64 to -1.29, and the -0.64 and -0.66 ones woke her; real wakes in a
# quiet room logged -0.28 to -0.58 that day.
MIN_CONFIDENCE_MUSIC = -0.55
# Lyrics still woke her at -0.44 and -0.47 on 2026-12-05 (laptop mic, music on a Bluetooth speaker), as sure
# as a real wake, so while music plays she also records what the laptop plays and compares the two. That
# day the mic's sound matched the speaker's (see from_speaker) at 0.66 to 0.89, unrelated parts of the
# song at up to 0.54, and a spoken "Ivy, turn off the lights" mixed in as loud as the music at 0.33 to 0.77.
SAME_SOUND = 0.75
# What was played up to 800 ms before the mic's sentence too: the Bluetooth speaker reached the mic 280 to
# 300 ms late.
PLAYED_MARGIN_CHUNKS = 10
MUSIC_CHECK_SECONDS = 5


def _tone(hz: float, seconds: float) -> bytes:
    t = np.arange(int(seconds * RATE)) / RATE
    return (np.sin(2 * np.pi * hz * t) * np.hanning(t.size) * 8000).astype(np.int16).tobytes()


CHIME = _tone(880, 0.15)  # one beep: Ivy is waiting for your answer
# A beep and a half, rising: the command worked and there's nothing to say.
DONE = _tone(660, 0.15) + bytes(2 * int(0.06 * RATE)) + _tone(990, 0.075)


def speech_end(audio: np.ndarray) -> int | None:
    """Where the last speech in `audio` ends, or None if there is none."""
    # The default min_silence_duration_ms (2 s) would keep the last segment open past END_SILENCE;
    # min_speech_duration_ms skips clicks and coughs.
    options = VadOptions(min_silence_duration_ms=300, min_speech_duration_ms=250, speech_pad_ms=0)
    speech = get_speech_timestamps(audio.astype(np.float32) / 32768, options)
    return speech[-1]["end"] if speech else None


def done(reply: str) -> bool:
    """The reply is just "Done.": the agent's sign that a command worked with nothing to add."""
    return re.fullmatch(r"\W*done\W*", reply, re.IGNORECASE) is not None


def named(text: str, wake_word: str) -> bool:
    """`text` starts with the wake word or a spelling of it ("Ivey"), maybe after "Hey": the check of
    a transcript made without the hint, which spells the name as it likes."""
    words = _words(text)
    if words[:1] in (["hey"], ["hi"], ["ok"], ["okay"]):
        words = words[1:]
    return bool(words) and SequenceMatcher(None, words[0], wake_word.lower()).ratio() >= SAME_NAME


def addressed(text: str, wake_word: str) -> str | None:
    """The request if `text` starts with the wake word ("Ivy, ..." or "Hey Ivy, ..."), else None."""
    match = re.match(rf"\W*(?:(?:hey|hi|ok|okay)\W+)?{re.escape(wake_word)}\b\W*", text, re.IGNORECASE)
    return text[match.end() :].strip() if match else None


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def echo(command: str, hint: str, wake_word: str) -> bool:
    """`command` is Whisper repeating its own hint back, which it does on TV audio and noise."""
    said = _words(command)
    # Any mix of the hint's words, in any order or repeated: "Lights, TV, server. Hey Ivy." is a
    # repeat too. A real request has a word of its own ("lights blue", "server status").
    return len(said) >= 2 and set(said) <= set(_words(hint))


def keep_clip(folder: Path, audio: np.ndarray, about: dict[str, object]) -> None:
    """Save `audio` as a WAV with a JSON of what was heard, keeping the newest MAX_CLIPS. A failure
    only logs: the clips are for training later, never worth missing a request over."""
    name = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with wave.open(str(folder / f"{name}.wav"), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(audio.astype(np.int16).tobytes())
        (folder / f"{name}.json").write_text(json.dumps(about))
        for old in sorted(folder.glob("*.wav"))[:-MAX_CLIPS]:
            old.unlink()
            old.with_suffix(".json").unlink(missing_ok=True)
    except OSError as e:
        log.warning("couldn't keep a wake clip in %s: %s", folder, e)


def _spectrum(audio: np.ndarray) -> np.ndarray:
    """Log energy in 28 bands (125 Hz to 6 kHz) every 10 ms, less each band's mean, so a mic's colouring
    doesn't count."""
    frames = np.lib.stride_tricks.sliding_window_view(audio.astype(np.float32), 512)[::160] * np.hanning(512)
    bands = np.log(np.abs(np.fft.rfft(frames))[:, 4:200].reshape(len(frames), 28, 7).sum(2) + 1)
    return bands - bands.mean(0)


def from_speaker(heard: np.ndarray, played: np.ndarray) -> bool:
    """What the mic `heard` is what the laptop `played` (which starts a little earlier) coming back through
    the room, at some delay: the song, not someone talking over it."""
    if len(played) < len(heard):
        return False
    mic, out = _spectrum(heard), _spectrum(played)
    best = -1.0
    for lag in range(len(out) - len(mic) + 1):
        window = out[lag : lag + len(mic)]
        window = window - window.mean(0)
        best = max(best, float((mic * window).sum() / (np.linalg.norm(mic) * np.linalg.norm(window) + 1e-9)))
    return best >= SAME_SOUND


async def _music_playing() -> bool:
    """A media player (Spotify, a browser) is playing, by MPRIS; False without playerctl to tell."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "playerctl", "--all-players", "status", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return False
    out, _ = await proc.communicate()
    return "Playing" in out.decode(errors="replace").split()


async def _sources() -> set[str] | None:
    """The microphones the sound server has now, or None without pactl to tell."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "pactl", "list", "short", "sources", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    out, _ = await proc.communicate()
    return set(out.decode(errors="replace").split())


def pick_source(wanted: list[str], present: set[str] | None) -> str | None:
    """The first wanted mic that's plugged in, or None for the default one. Without pactl to tell,
    the first wanted mic is tried anyway."""
    if present is None:
        return wanted[0] if wanted else None
    return next((name for name in wanted if name in present), None)


class VoiceChannel:
    def __init__(
        self, agent: Agent | RemoteAgent, voice: Kokoro | Piper, whisper: Whisper, wake_word: str, source: str, sink: str,
        clips: Path | None = None,
    ) -> None:
        """clips: a folder that keeps every sentence starting with the wake word, to train a wake-word model."""
        self.agent = agent
        self.clips = clips
        self.voice = voice
        self.whisper = whisper
        self.wake_word = wake_word
        self.hint = HINT.format(wake_word.capitalize())  # without one, "Ivy, turn" comes out as "I return"
        self.sources = [name.strip() for name in source.split(",") if name.strip()]  # best mic first
        self.sink = ["--device", sink] if sink else []
        self._chunks: asyncio.Queue[np.ndarray] = asyncio.Queue()
        self._played: deque[np.ndarray] = deque(maxlen=2 * MAX_CHUNKS)  # what the laptop played, while music plays
        self._speaker = asyncio.Lock()
        self._early: asyncio.Task[Heard] | None = None  # see _hear

    async def run(self) -> None:
        await asyncio.gather(self._record(), self._record_played(), self._converse())

    async def send(self, chat_id: str, text: str) -> None:
        await self.say(text)

    async def say(self, text: str, stopped: float | None = None) -> None:
        """Speak `text` a sentence at a time, voicing the next one while this one plays. `stopped`: when
        the user stopped talking (monotonic), to log how soon Ivy starts answering."""
        # The voice would read markdown out ("asterisk asterisk"), and emoji like ⏰ have no sound.
        spoken = "".join(c for c in text if c not in "*#_`" and unicodedata.category(c) != "So")[:MAX_SPEECH]
        sentences = [s for s in SENTENCE_END.split(spoken) if s.strip()]
        if not sentences:
            return
        upcoming = asyncio.create_task(self.voice.speak(sentences[0]))
        try:
            for i in range(len(sentences)):
                audio = await upcoming
                if i + 1 < len(sentences):
                    upcoming = asyncio.create_task(self.voice.speak(sentences[i + 1]))
                if i == 0 and stopped is not None:
                    log.info("timing: first word %.2f s after you stopped", time.monotonic() - stopped)
                with wave.open(io.BytesIO(audio)) as wav:
                    await self._play(wav.readframes(wav.getnframes()), wav.getframerate())
        finally:
            upcoming.cancel()  # playback failed midway: don't leave the next sentence voicing for nobody

    async def _record(self) -> None:
        cmd = ["pacat", "--record", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=80"]
        while True:
            # An unplugged USB mic would leave Ivy deaf; the next one listed, or else the default one
            # (the laptop's own), hears meanwhile.
            chosen = pick_source(self.sources, await _sources())
            missing = self.sources[: self.sources.index(chosen)] if chosen else self.sources
            if missing:
                log.warning("microphone %s is missing; listening on %s until it's back", ", ".join(missing), chosen or "the default one")
            # Without dont-reconnect, PipeWire quietly moves the stream to the default mic when the
            # chosen one blips, and keeps it there after the mic is back; this way pacat exits instead.
            pinned = ["--device", chosen, "--property=node.dont-reconnect=true"] if chosen else []
            proc = await asyncio.create_subprocess_exec(*cmd, *pinned, stdout=asyncio.subprocess.PIPE)
            assert proc.stdout is not None
            read = 0
            try:
                while True:
                    self._chunks.put_nowait(np.frombuffer(await proc.stdout.readexactly(CHUNK * 2), np.int16))
                    read += 1
                    # A better mic came back, or this one went: a mic that vanishes without unplugging
                    # (the card dropping to an output-only profile) leaves pacat running on silence.
                    if self.sources and read % SOURCE_CHECK_CHUNKS == 0 and (now := pick_source(self.sources, await _sources())) != chosen:
                        log.info("microphones changed; switching from %s to %s", chosen or "the default one", now or "the default one")
                        proc.kill()
                        break
            except asyncio.IncompleteReadError:
                # Usually the mic was unplugged, or a Bluetooth one went out of range.
                log.warning("microphone stopped (pacat exit code %s); retrying in 10 s", await proc.wait())
                await asyncio.sleep(10)
            await proc.wait()

    async def _record_played(self) -> None:
        """Keep the last seconds the default speaker played, only while music plays: recording a
        speaker's monitor keeps it awake."""
        # Without a latency pacat delivers 2 s at a time, so the played audio lagged the mic's and TV dialogue
        # never matched (songs repeat enough that they still did).
        cmd = ["pacat", "--record", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=80", "--device=@DEFAULT_MONITOR@"]
        while True:
            self._played.clear()
            if not await _music_playing():
                await asyncio.sleep(MUSIC_CHECK_SECONDS)
                continue
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)
            assert proc.stdout is not None
            read = 0
            try:
                while True:
                    self._played.append(np.frombuffer(await proc.stdout.readexactly(CHUNK * 2), np.int16))
                    read += 1
                    if read % SOURCE_CHECK_CHUNKS == 0 and not await _music_playing():
                        proc.kill()
                        break
            except asyncio.IncompleteReadError:
                log.warning("recording the speaker stopped (pacat exit code %s); retrying in 10 s", await proc.wait())
                await asyncio.sleep(10)
            await proc.wait()

    def _played_with(self, audio: np.ndarray) -> np.ndarray:
        """What the laptop played while the mic heard `audio`, from a little before; empty without music."""
        # Chunks still queued came after `audio`; the speaker's monitor has those too.
        played = list(self._played)[: len(self._played) - self._chunks.qsize()]
        played = played[-(len(audio) // CHUNK + PLAYED_MARGIN_CHUNKS) :]
        return np.concatenate(played) if played else np.zeros(0, np.int16)

    async def _converse(self) -> None:
        while True:
            audio = await self._hear()
            assert audio is not None  # _hear only gives up when given a patience
            heard_at, backlog = time.monotonic(), self._chunks.qsize()
            played = self._played_with(audio)  # now, before Whisper's time lets the two drift apart
            try:
                text, confidence, plain = await self._transcribe(audio)
                transcribed_at = time.monotonic()
                command = addressed(text, self.wake_word)
                if command is None:  # not talking to Ivy; the transcript isn't logged, it's room talk
                    continue
                doubt = await self._doubt(audio, played, command, confidence, plain)
                if self.clips:
                    keep_clip(self.clips, audio, {
                        "woke": not doubt, "doubt": doubt, "confidence": round(confidence, 2), "heard": text, "plain": plain,
                        "named": named(plain or "", self.wake_word),
                    })
                if doubt:
                    log.info("ignored a wake: %s (%.2f)", doubt, confidence)
                    continue
                log.info("wake sentence confidence %.2f", confidence)  # to tune MIN_CONFIDENCE
                # When the user stopped talking: before the quiet _hear waited for, and the chunks still queued.
                stopped: float | None = heard_at - (len(audio) - (speech_end(audio) or len(audio)) + backlog * CHUNK) / RATE
                if not command:  # just "Ivy", then a pause
                    command, stopped = await self._listen_again(), None
                turns = 0
                while command and turns < MAX_TURNS:
                    turns += 1
                    log.info("heard request: %s", command)
                    asked_at = time.monotonic()
                    reply = await self.agent.handle(CHAT_KEY, command, room_mic=True)
                    if stopped is not None:
                        log.info(
                            "timing: words ready %.2f s after you stopped, server answered in %.2f s",
                            transcribed_at - stopped, time.monotonic() - asked_at,
                        )
                    if not reply:  # another Ivy in the room heard this too, and answers it
                        break
                    # Out loud, the chat's "Should I do this? • ... Reply yes" becomes one short question.
                    ask = self.agent.confirmation_question(CHAT_KEY)
                    if not ask and done(reply):
                        if stopped is not None:
                            log.info("timing: chime %.2f s after you stopped", time.monotonic() - stopped)
                        await self._play(DONE, RATE)
                        break
                    await self.say(ask or reply, stopped)
                    stopped = None  # follow-up turns aren't timed
                    # A yes or no, or a question back ("Which light?"): one beep, then the answer.
                    command = await self._listen_again() if ask or reply.rstrip().endswith("?") else ""
            except ServerError as e:
                log.warning("voice request failed: %s", e)
                await self.say("I can't reach the server right now.")
            except Exception:
                # One failed request must not stop the speaker from listening.
                log.exception("voice request failed")
            self._flush()  # drop what the mic heard meanwhile, including Ivy's own voice

    async def _doubt(self, audio: np.ndarray, played: np.ndarray, command: str, confidence: float, plain: str | None) -> str | None:
        """Why a sentence that starts with the wake word isn't really meant for Ivy, or None if it is."""
        if echo(command, self.hint, self.wake_word):
            return "Whisper repeated its hint"
        if confidence < MIN_CONFIDENCE:
            return "Whisper was unsure"
        if confidence < MIN_CONFIDENCE_MUSIC and await _music_playing():
            return "Whisper was unsure over music"
        if from_speaker(audio, played):
            return "the laptop played it"
        # Not a check yet: unhinted, Whisper heard the owner's "Ivy, turn off the lights" as "I will turn
        # off the lights" on 2026-12-06. The clips record it ("named") to tune it on the owner's voice.
        return None

    async def _hear(self, patience: int | None = None) -> np.ndarray | None:
        """Record the next sentence, until END_SILENCE of quiet. With a patience (in chunks),
        give up and return None if nobody starts speaking by then."""
        chunks: list[np.ndarray] = []
        waited = 0
        started = False
        self._early = None
        while True:
            chunks.append(await self._chunks.get())
            if len(chunks) % VAD_EVERY:
                continue
            tail = np.concatenate(chunks[-VAD_WINDOW:])
            end = speech_end(tail)
            if end is None:
                if started:  # speech before the window, quiet all through it
                    return np.concatenate(chunks)
                waited += VAD_EVERY
                if patience is not None and waited >= patience:
                    return None
                chunks = chunks[-LEAD_CHUNKS:]
                continue
            started = True
            quiet = len(tail) - end
            if quiet > END_SILENCE or len(chunks) >= MAX_CHUNKS:
                return np.concatenate(chunks)
            if quiet < EARLY_SILENCE:
                if self._early:  # still talking: the early transcript would miss these words
                    self._early.cancel()
                self._early = None
            elif self._early is None:
                self._early = asyncio.create_task(self._listen(np.concatenate(chunks)))

    async def _transcribe(self, audio: np.ndarray) -> Heard:
        """_listen for what _hear just returned, from its early transcript if nothing was said after
        that started."""
        early, self._early = self._early, None
        return await (early or self._listen(audio))

    async def _listen(self, audio: np.ndarray) -> Heard:
        """Whisper's words and confidence and, for a sentence that starts with the wake word, what it
        hears without the hint, kept with the clip: the hint makes Whisper hear "Ivy" in TV dialogue too."""
        text, confidence = await self.whisper.listen(audio, self.hint)
        wake = self.clips and addressed(text, self.wake_word) is not None  # only clips use it: a slow CPU skips it
        plain = (await self.whisper.listen(audio, None))[0] if wake else None
        return text, confidence, plain

    async def _listen_again(self) -> str:
        """Chime, then hear the next thing said, with no wake word needed."""
        await self._play(CHIME, RATE)
        self._flush()
        audio = await self._hear(patience=NO_REPLY_CHUNKS)
        return (await self._transcribe(audio))[0] if audio is not None else ""

    async def _play(self, pcm: bytes, rate: int) -> None:
        cmd = ["pacat", "--playback", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1", *self.sink]
        async with self._speaker:
            proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE)
            await proc.communicate(pcm)

    def _flush(self) -> None:
        while not self._chunks.empty():
            self._chunks.get_nowait()
