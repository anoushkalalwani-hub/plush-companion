"""Speech is compressed before upload, and always falls back to the WAV (synthetic audio only)."""

import math
import shutil
import sys
from array import array

import httpx
import pytest

from backend.speech.groq_whisper import GroqSpeechConfig, GroqWhisper
from device.audio.microphone import SpeechEncoder, speech_wav


def _wav() -> bytes:
    n = 16000
    tone = array("h", (int(3000 * math.sin(2 * math.pi * 300 * i / 16000)) for i in range(n)))
    return speech_wav(tone.tobytes(), 16000)


def test_missing_ffmpeg_sends_the_wav_unchanged():
    wav = _wav()
    assert SpeechEncoder(["/nonexistent/ffmpeg"]).encode(wav) == wav


def test_a_failing_encoder_sends_the_wav_unchanged():
    wav = _wav()
    assert SpeechEncoder([sys.executable, "-c", "import sys; sys.exit(3)"]).encode(wav) == wav


def test_garbage_output_is_not_sent():
    wav = _wav()
    command = [sys.executable, "-c", "import sys; sys.stdin.read(); print('not audio')"]
    assert SpeechEncoder(command).encode(wav) == wav


def test_close_stops_an_unused_encoder():
    encoder = SpeechEncoder([sys.executable, "-c", "import sys; sys.stdin.read()"])
    encoder.close()
    wav = _wav()
    assert encoder.encode(wav) == wav


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ffmpeg_makes_a_much_smaller_ogg_opus_clip():
    wav = _wav()
    out = SpeechEncoder().encode(wav)
    assert out.startswith(b"OggS")
    assert len(out) < len(wav) / 4


@pytest.mark.parametrize(
    ("audio", "name", "kind"),
    [
        (b"OggS" + b"\0" * 20, "speech.ogg", "audio/ogg"),
        (b"RIFF" + b"\0" * 40, "speech.wav", "audio/wav"),
    ],
)
async def test_whisper_upload_is_labelled_by_its_format(audio, name, kind):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen["name"] = f'filename="{name}"'.encode() in body
        seen["kind"] = f"Content-Type: {kind}".encode() in body
        return httpx.Response(200, json={"text": "hi"})

    http = httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    )
    stt = GroqWhisper(GroqSpeechConfig(api_key="test", stt_model="m"), http=http)
    assert await stt.transcribe(audio) == "hi"
    assert seen == {"name": True, "kind": True}
    await stt.aclose()
