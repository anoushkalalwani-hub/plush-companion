"""On the Pi's own speaker the audio is made ready before the mouth moves (D-027).

A USB speaker that only takes 48 kHz needs Troy's 24 kHz voice resampled first. If that happened
after the mouth started, the mouth ran ahead of the voice and finished early.
"""

import time
from array import array

import pytest

from device.audio import playback
from device.audio.microphone import pcm_to_wav
from device.audio.mouth import MouthConfig
from device.audio.playback import Audio, _resample_pure, player_for, resample_pcm16

CONTINUOUS = MouthConfig(style="continuous", delay_seconds=0.0)


class MockMouth:
    def __init__(self) -> None:
        self.running = False

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def close(self) -> None:
        pass


def _pcm(values: list[int]) -> bytes:
    return array("h", values).tobytes()


async def test_mouth_waits_until_the_audio_is_ready(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth = MockMouth()
    seen = []

    def slow_prepare(audio, device):
        time.sleep(0.2)  # A slow resample.
        seen.append(("preparing, mouth running", mouth.running))
        return Audio(
            pcm=audio.pcm * 2, sample_rate=audio.sample_rate * 2, channels=1, sample_width=2
        )

    def plays(audio, device):
        seen.append(("playing, mouth running", mouth.running))
        seen.append(("rate", audio.sample_rate))

    monkeypatch.setattr(playback, "ready_for_speaker", slow_prepare)
    monkeypatch.setattr(playback, "_play_blocking", plays)
    await player_for(None, mouth, CONTINUOUS)(pcm_to_wav(b"\x00\x00" * 2400, 24000))
    assert seen == [
        ("preparing, mouth running", False),
        ("playing, mouth running", True),
        ("rate", 48000),
    ]
    assert not mouth.running


async def test_bridge_audio_is_not_resampled_on_the_pi(monkeypatch):
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", "http://127.0.0.1:9/audio")
    calls = []
    monkeypatch.setattr(playback, "ready_for_speaker", lambda a, d: calls.append(1) or a)
    monkeypatch.setattr(playback, "_post_wav", lambda url, data, timeout: None)
    await player_for(None)(pcm_to_wav(b"\x00\x00" * 240, 24000))
    assert calls == []


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("rates", [(24000, 48000), (24000, 44100), (48000, 16000)])
def test_fast_resample_matches_the_pure_python_one(channels, rates):
    values = [((i * 7919) % 20001) - 10000 for i in range(999 * channels)]
    pcm = _pcm(values)
    assert resample_pcm16(pcm, channels, *rates) == _resample_pure(pcm, channels, *rates)


def test_fast_resample_handles_empty_and_odd_lengths():
    assert resample_pcm16(b"", 1, 24000, 48000) == b""
    assert resample_pcm16(b"\x01", 1, 24000, 48000) == b""
