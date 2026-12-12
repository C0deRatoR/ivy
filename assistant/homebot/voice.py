"""Ivy's voice and ears on the server: Piper speaks, Whisper transcribes voice notes.

Models are downloaded once into the data folder: Piper's from its voice collection, Whisper's from
its model hub.
"""

import asyncio
import io
import logging
import re
import wave
from pathlib import Path

from typing import TYPE_CHECKING

import av
import httpx

if TYPE_CHECKING:
    import numpy as np

log = logging.getLogger(__name__)

# Pinned to a release of the collection, so a voice can't change under us.
VOICES_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0"
VOICE_NAME = re.compile(r"^([a-z]{2,3})_([A-Z]{2})-([a-z0-9_]+)-(x_low|low|medium|high)$")
MAX_SPEECH = 1500  # characters spoken per request: a long reply is cut, not queued
# Whisper "base" transcribes about in real time on the server's old CPU; "small" is over 3x slower.
WHISPER_MODEL = "base"


class VoiceError(Exception):
    """Speech is unavailable; the app falls back to the phone's own voice."""


class Piper:
    """The voices the app may ask for. The first is the default; each loads the first time it's used."""

    def __init__(self, folder: Path, voices: tuple[str, ...], http: httpx.AsyncClient) -> None:
        bad = [v for v in voices if not VOICE_NAME.match(v)]
        if not voices or bad:
            raise ValueError(f"PIPER_VOICES must be Piper voice names like en_US-lessac-medium, got {bad or voices}")
        self.folder = folder
        self.voices = voices
        self.http = http
        self._loaded: dict[str, object] = {}  # piper.PiperVoice, imported lazily: it pulls in onnxruntime
        self._lock = asyncio.Lock()

    async def warm(self) -> None:
        """Downloads and loads the default voice ahead of the first reply, which would otherwise wait."""
        await self._load(self.voices[0])

    async def speak(self, text: str, voice: str | None = None) -> bytes:
        """The text as a WAV file, in [voice] or the default one."""
        name = voice or self.voices[0]
        if name not in self.voices:
            raise ValueError(f"{name} isn't one of this server's voices: {', '.join(self.voices)}")
        loaded = await self._load(name)
        return await asyncio.to_thread(_synthesize, loaded, text[:MAX_SPEECH])

    async def _load(self, name: str) -> object:
        async with self._lock:  # one download and one load, however many requests arrive at once
            if name not in self._loaded:
                model = self.folder / f"{name}.onnx"
                if not model.exists() or not model.with_suffix(".onnx.json").exists():
                    await self._download(name, model)
                from piper import PiperVoice

                self._loaded[name] = await asyncio.to_thread(PiperVoice.load, str(model))
                log.info("Piper voice %s loaded", name)
            return self._loaded[name]

    async def _download(self, name: str, model: Path) -> None:
        lang, region, speaker, quality = VOICE_NAME.match(name).groups()  # type: ignore[union-attr]
        url = f"{VOICES_URL}/{lang}/{lang}_{region}/{speaker}/{quality}/{name}.onnx"
        self.folder.mkdir(parents=True, exist_ok=True)
        for suffix in (".onnx.json", ".onnx"):  # the model last: its presence marks a finished download
            target = model.with_suffix(suffix)
            try:
                response = await self.http.get(url.removesuffix(".onnx") + suffix, follow_redirects=True, timeout=300)
                response.raise_for_status()
            except httpx.HTTPError as e:
                raise VoiceError(f"Couldn't download the Piper voice {name}") from e
            partial = target.with_name(target.name + ".part")
            partial.write_bytes(response.content)
            partial.rename(target)
        log.info("downloaded Piper voice %s", name)


KOKORO_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_FILES = ("voices-v1.0.bin", "kokoro-v1.0.onnx")  # the model last: its presence marks a finished download
KOKORO_VOICE = "af_heart"  # American English; chosen by ear over Piper's voices for the speaker


class Kokoro:
    """The speaker's voice: Kokoro, which sounds far more natural than Piper at a few times the CPU."""

    def __init__(self, folder: Path, http: httpx.AsyncClient) -> None:
        self.folder = folder
        self.http = http
        self._model: object | None = None  # a kokoro_onnx.Kokoro, imported lazily: it pulls in onnxruntime
        self._lock = asyncio.Lock()

    async def warm(self) -> None:
        await self._load()

    async def speak(self, text: str) -> bytes:
        """The text as a WAV file."""
        model = await self._load()

        def run() -> bytes:
            audio, rate = model.create(text[:MAX_SPEECH], voice=KOKORO_VOICE, lang="en-us")  # type: ignore[attr-defined]
            out = io.BytesIO()
            with wave.open(out, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(rate)
                wav.writeframes((audio.clip(-1, 1) * 32767).astype("int16").tobytes())
            return out.getvalue()

        return await asyncio.to_thread(run)

    async def _load(self) -> object:
        async with self._lock:
            if self._model is None:
                self.folder.mkdir(parents=True, exist_ok=True)
                for name in KOKORO_FILES:
                    if not (self.folder / name).exists():
                        await self._download(name)
                from kokoro_onnx import Kokoro as KokoroModel

                voices, model = (str(self.folder / name) for name in KOKORO_FILES)
                self._model = await asyncio.to_thread(KokoroModel, model, voices)
                log.info("Kokoro voice %s loaded", KOKORO_VOICE)
            return self._model

    async def _download(self, name: str) -> None:
        partial = self.folder / f"{name}.part"
        try:
            # Streamed: the model is 311 MB.
            async with self.http.stream("GET", f"{KOKORO_URL}/{name}", follow_redirects=True, timeout=300) as response:
                response.raise_for_status()
                with partial.open("wb") as f:
                    async for block in response.aiter_bytes():
                        f.write(block)
        except httpx.HTTPError as e:
            raise VoiceError(f"Couldn't download Kokoro's {name}") from e
        partial.rename(self.folder / name)
        log.info("downloaded Kokoro's %s", name)


class Whisper:
    """Speech to text for voice notes, on the server: no quota, and the audio stays home."""

    def __init__(self, folder: Path, model: str = WHISPER_MODEL, device: str = "cpu") -> None:
        self.folder = folder
        self.name = model
        self.device = device
        self._model: object | None = None  # a faster_whisper.WhisperModel, imported lazily: it's heavy
        self._lock = asyncio.Lock()

    async def warm(self) -> None:
        await self._load()

    async def transcribe(self, audio: bytes) -> str:
        """The words in an audio file (any format FFmpeg reads, e.g. a Telegram OGG voice note)."""
        model = await self._load()
        try:
            return await asyncio.to_thread(_transcribe, model, audio)
        except av.error.FFmpegError as e:
            raise VoiceError("Couldn't read that audio") from e

    async def listen(self, audio: "np.ndarray", hint: str | None) -> tuple[str, float]:
        """English words in 16 kHz mono PCM from a microphone; `hint` primes names like the wake word.
        Also returns the first segment's average log probability (0 is sure; below -1 is a guess)."""
        model = await self._load()

        def run() -> tuple[str, float]:
            segments, _ = model.transcribe(  # type: ignore[attr-defined]
                audio.astype("float32") / 32768, language="en", vad_filter=True, initial_prompt=hint
            )
            segments = list(segments)
            text = " ".join(s.text.strip() for s in segments).strip()
            return text, segments[0].avg_logprob if segments else 0.0

        return await asyncio.to_thread(run)

    async def _load(self) -> object:
        async with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                if self.device == "cuda":
                    _load_cuda_libraries()
                self._model = await asyncio.to_thread(
                    WhisperModel, self.name, device=self.device, download_root=str(self.folder),
                    compute_type="int8_float16" if self.device == "cuda" else "int8",
                )
                log.info("Whisper model %s loaded on the %s", self.name, self.device)
            return self._model


def _load_cuda_libraries() -> None:
    """CTranslate2 opens CUDA 12's cuBLAS and cuDNN by name, whatever CUDA the system has. The gpu
    extra installs them as wheels, outside the loader's search path, so they're loaded here first."""
    import ctypes

    import nvidia.cublas
    import nvidia.cudnn

    for package, names in ((nvidia.cublas, ("libcublasLt.so.12", "libcublas.so.12")), (nvidia.cudnn, ("libcudnn.so.9",))):
        for name in names:
            ctypes.CDLL(str(Path(next(iter(package.__path__))) / "lib" / name), mode=ctypes.RTLD_GLOBAL)


def _transcribe(model: object, audio: bytes) -> str:
    segments, _ = model.transcribe(io.BytesIO(audio), beam_size=1)  # type: ignore[attr-defined]
    return " ".join(segment.text.strip() for segment in segments).strip()


def voice_note(wav: bytes) -> bytes:
    """WAV to OGG Opus, the format Telegram plays as a voice note."""
    out = io.BytesIO()
    with av.open(io.BytesIO(wav)) as source, av.open(out, "w", format="ogg") as target:
        stream = target.add_stream("libopus", rate=48000)
        stream.layout = "mono"
        resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
        for frame in source.decode(audio=0):
            for resampled in resampler.resample(frame):
                for packet in stream.encode(resampled):
                    target.mux(packet)
        for packet in stream.encode(None):
            target.mux(packet)
    return out.getvalue()


def _synthesize(voice: object, text: str) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        voice.synthesize_wav(text, wav)  # type: ignore[attr-defined]
    return out.getvalue()
