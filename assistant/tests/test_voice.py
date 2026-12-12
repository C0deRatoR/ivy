import asyncio
from pathlib import Path

import httpx
import pytest

from homebot.voice import KOKORO_URL, VOICES_URL, Kokoro, Piper, VoiceError


def test_voice_names_are_checked() -> None:
    with pytest.raises(ValueError, match="must be Piper voice names"):
        Piper(Path("."), ("en_US-lessac-medium", "../../etc/passwd"), httpx.AsyncClient())


def test_only_the_servers_voices_can_be_asked_for() -> None:
    piper = Piper(Path("."), ("en_US-lessac-medium",), httpx.AsyncClient())
    with pytest.raises(ValueError, match="isn't one of this server's voices"):
        asyncio.run(piper.speak("hi", "en_GB-alan-medium"))


def test_downloads_the_model_from_the_pinned_collection(tmp_path: Path) -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"data")

    piper = Piper(tmp_path, ("en_GB-jenny_dioco-medium",), httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    asyncio.run(piper._download("en_GB-jenny_dioco-medium", tmp_path / "en_GB-jenny_dioco-medium.onnx"))
    base = f"{VOICES_URL}/en/en_GB/jenny_dioco/medium/en_GB-jenny_dioco-medium"
    assert seen == [f"{base}.onnx.json", f"{base}.onnx"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["en_GB-jenny_dioco-medium.onnx", "en_GB-jenny_dioco-medium.onnx.json"]


def test_a_failed_download_leaves_no_model_behind(tmp_path: Path) -> None:
    piper = Piper(tmp_path, ("en_US-lessac-medium",), httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404))))
    with pytest.raises(VoiceError, match="Couldn't download"):
        asyncio.run(piper.speak("hi"))
    assert not (tmp_path / "en_US-lessac-medium.onnx").exists()


def test_kokoro_downloads_its_files_once_complete(tmp_path: Path) -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"data")

    kokoro = Kokoro(tmp_path, httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    asyncio.run(kokoro._download("kokoro-v1.0.onnx"))
    assert seen == [f"{KOKORO_URL}/kokoro-v1.0.onnx"]
    assert [p.name for p in tmp_path.iterdir()] == ["kokoro-v1.0.onnx"]


def test_a_failed_kokoro_download_leaves_no_model_behind(tmp_path: Path) -> None:
    kokoro = Kokoro(tmp_path, httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404))))
    with pytest.raises(VoiceError, match="Couldn't download"):
        asyncio.run(kokoro.speak("hi"))
    assert not (tmp_path / "kokoro-v1.0.onnx").exists()
