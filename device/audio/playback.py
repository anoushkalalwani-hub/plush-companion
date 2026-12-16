"""Play WAV audio from memory on the chosen speaker (D-022, D-026). Nothing is written to disk.

USB speakers often accept only 44.1 or 48 kHz. If the speaker refuses the audio's own rate, the
audio is resampled to the speaker's preferred rate before playback starts, so the mouth only
starts moving once the sound is ready to play.

For adult developer testing, WINSTON_WINDOWS_AUDIO_URL can send the audio to a Windows computer
on the private network instead of the Pi's own speaker (temporary bridge, D-027).
"""

import asyncio
import os
import struct
import urllib.error
import urllib.request
from array import array
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from backend.speech.base import SpeechError
from device.audio.devices import Device, default_rate
from device.audio.lipsync import LipSyncSettings, mouth_schedule
from device.audio.mouth import (
    BRIDGE_DELAY_SECONDS,
    WATCHDOG_MARGIN_SECONDS,
    Mouth,
    MouthConfig,
    following,
)

WINDOWS_AUDIO_URL_ENV = "WINSTON_WINDOWS_AUDIO_URL"
WINDOWS_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class Audio:
    pcm: bytes
    sample_rate: int
    channels: int
    sample_width: int


def decode_wav(data: bytes) -> Audio:
    """Read a PCM WAV in memory. Tolerates streaming headers whose sizes are 0xFFFFFFFF."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise SpeechError("not a wav file")
    position, fmt = 12, None
    while position + 8 <= len(data):
        chunk_id = data[position : position + 4]
        (size,) = struct.unpack_from("<I", data, position + 4)
        body = position + 8
        if chunk_id == b"fmt ":
            audio_format, channels, rate = struct.unpack_from("<HHI", data, body)
            (bits,) = struct.unpack_from("<H", data, body + 14)
            if audio_format != 1:
                raise SpeechError("wav is not pcm")
            fmt = (rate, channels, bits // 8)
        elif chunk_id == b"data":
            if fmt is None:
                raise SpeechError("wav data before format")
            end = len(data) if size == 0xFFFFFFFF else min(len(data), body + size)
            rate, channels, width = fmt
            return Audio(data[body:end], rate, channels, width)
        if size == 0xFFFFFFFF:
            break
        position = body + size + (size % 2)
    raise SpeechError("wav has no audio data")


def resample_pcm16(pcm: bytes, channels: int, src_rate: int, dst_rate: int) -> bytes:
    """Linear-interpolation resampling of interleaved 16-bit PCM.

    Uses numpy when it is installed (about 100 times faster on a Pi 3: a pure-Python pass over
    8 s of speech takes about 3 s there), and the same arithmetic in pure Python otherwise.
    """
    if src_rate == dst_rate:
        return pcm
    try:
        import numpy
    except ImportError:
        return _resample_pure(pcm, channels, src_rate, dst_rate)
    usable = len(pcm) - len(pcm) % (2 * channels)
    samples = numpy.frombuffer(pcm[:usable], dtype="<i2").reshape(-1, channels)
    frames = samples.shape[0]
    if frames == 0:
        return b""
    out_frames = max(1, round(frames * dst_rate / src_rate))
    positions = numpy.arange(out_frames) * (src_rate / dst_rate)
    source = numpy.arange(frames)
    out = numpy.empty((out_frames, channels), dtype=numpy.float64)
    for c in range(channels):
        out[:, c] = numpy.interp(positions, source, samples[:, c])
    return numpy.rint(out).astype("<i2").tobytes()


def _resample_pure(pcm: bytes, channels: int, src_rate: int, dst_rate: int) -> bytes:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % (2 * channels)])
    frames = len(samples) // channels
    if frames == 0:
        return b""
    out_frames = max(1, round(frames * dst_rate / src_rate))
    step = src_rate / dst_rate
    out = array("h", bytes(2 * out_frames * channels))
    for i in range(out_frames):
        position = i * step
        left = min(int(position), frames - 1)
        right = min(left + 1, frames - 1)
        fraction = position - left
        for c in range(channels):
            a, b = samples[left * channels + c], samples[right * channels + c]
            out[i * channels + c] = round(a + (b - a) * fraction)
    return out.tobytes()


def _play_blocking(audio: Audio, device: Device) -> None:
    import sounddevice  # Optional "voice" dependency group.

    if audio.sample_width != 2:
        raise SpeechError("unsupported sample width")

    def play(pcm: bytes, rate: int) -> None:
        with sounddevice.RawOutputStream(
            samplerate=rate, channels=audio.channels, dtype="int16", device=device
        ) as stream:
            stream.write(pcm)

    try:
        play(audio.pcm, audio.sample_rate)
    except sounddevice.PortAudioError:
        rate = default_rate(device, "output")
        if rate == audio.sample_rate:
            raise SpeechError("speaker refused the audio") from None
        try:
            play(resample_pcm16(audio.pcm, audio.channels, audio.sample_rate, rate), rate)
        except sounddevice.PortAudioError:
            raise SpeechError("speaker refused the audio") from None


def ready_for_speaker(audio: Audio, device: Device) -> Audio:
    """The audio at a rate the local speaker accepts, resampled now if it has to be.

    Done before the mouth starts so it never moves while the audio is still being prepared.
    If the speaker cannot be asked, the audio is returned unchanged and _play_blocking still
    resamples on refusal.
    """
    try:
        import sounddevice

        try:
            sounddevice.check_output_settings(
                device=device,
                samplerate=audio.sample_rate,
                channels=audio.channels,
                dtype="int16",
            )
            return audio
        except sounddevice.PortAudioError:
            rate = default_rate(device, "output")
    except Exception:
        return audio
    if rate == audio.sample_rate or audio.sample_width != 2:
        return audio
    pcm = resample_pcm16(audio.pcm, audio.channels, audio.sample_rate, rate)
    return Audio(pcm=pcm, sample_rate=rate, channels=audio.channels, sample_width=2)


async def play_wav(data: bytes, device: Device = None) -> None:
    await asyncio.to_thread(_play_blocking, decode_wav(data), device)


def duration_seconds(audio: Audio) -> float:
    frame = audio.channels * audio.sample_width
    return len(audio.pcm) / (frame * audio.sample_rate) if frame and audio.sample_rate else 0.0


def _post_wav(url: str, data: bytes, timeout: float) -> None:
    """Send the WAV to the Windows receiver, which replies 200 only once playback has finished."""
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "audio/wav"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise SpeechError("Windows playback failed")
    except urllib.error.HTTPError as exc:
        raise SpeechError("Windows playback failed") from exc
    except OSError as exc:  # URLError, timeouts and refused connections.
        raise SpeechError("Windows speaker unavailable") from exc


Player = Callable[[bytes], Awaitable[None]]


def player_for(
    device: Device, mouth: Mouth | None = None, config: MouthConfig | None = None
) -> Player:
    """A player for one speaker. With a mouth, the motor moves while the audio is heard (D-027).

    The mouth follows the audio from a short delay that matches when the sound actually comes
    out: in the "words" style it opens and closes with each syllable, in the "continuous" style
    it runs until playback ends. It always stops when playback ends (both routes return only once
    the last sound has played), and a watchdog stops it after the audio's length plus a margin.

    WINDOWS_AUDIO_URL_ENV, when set, sends the audio to a Windows computer on the private
    network instead (temporary developer bridge); the receiver answers only after playback ends.
    """
    config = config or MouthConfig()

    async def play(data: bytes) -> None:
        audio = decode_wav(data)  # Reject bad audio before the mouth moves.
        url = os.environ.get(WINDOWS_AUDIO_URL_ENV)
        if not url:
            audio = await asyncio.to_thread(ready_for_speaker, audio, device)
        delay = config.delay_seconds
        if delay is None:
            delay = BRIDGE_DELAY_SECONDS if url else 0.0
        limit = min(config.max_seconds, duration_seconds(audio) + WATCHDOG_MARGIN_SECONDS)
        if mouth is None:
            schedule = []
        elif config.style == "words":
            # Open and close with each syllable.
            schedule = mouth_schedule(
                audio,
                LipSyncSettings(
                    min_open=config.min_open,
                    min_closed=config.min_closed,
                    max_open=config.max_open,
                ),
            )
        else:
            schedule = [(0.0, limit)]  # Continuous: until playback ends.
        async with following(mouth, schedule, limit, delay):
            if url:
                await asyncio.to_thread(_post_wav, url, data, WINDOWS_TIMEOUT_SECONDS)
            else:
                await asyncio.to_thread(_play_blocking, audio, device)

    return play
