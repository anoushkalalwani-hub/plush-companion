"""Speech goes to speech-to-text at 16 kHz, a smaller upload (synthetic audio only)."""

import io
import math
import wave
from array import array

from device.audio.microphone import SPEECH_RATE, speech_wav


def _tone(rate: int, seconds: float, freq: float = 300.0) -> bytes:
    n = int(rate * seconds)
    return array(
        "h", (int(8000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(n))
    ).tobytes()


def _read(wav: bytes) -> tuple[int, int]:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getframerate(), w.getnframes()


def test_a_44k_recording_is_sent_at_16k_and_about_a_third_the_size():
    pcm = _tone(44100, 2.0)
    wav = speech_wav(pcm, 44100)
    rate, frames = _read(wav)
    assert rate == SPEECH_RATE
    assert abs(frames - 2 * SPEECH_RATE) <= 1
    assert len(wav) < len(pcm) / 2.5


def test_speech_band_survives_the_downsampling():
    wav = speech_wav(_tone(44100, 1.0, freq=300.0), 44100)
    samples = array("h")
    samples.frombytes(wav[44:])
    assert max(samples) > 6000  # A 300 Hz voice tone keeps most of its level.


def test_16k_or_slower_recordings_are_unchanged():
    pcm = _tone(16000, 0.5)
    assert _read(speech_wav(pcm, 16000)) == (16000, 8000)
    assert speech_wav(b"", 44100)[:4] == b"RIFF"
