"""Push-to-talk microphone capture for the laptop simulator (D-022).

Audio stays in memory: it is captured into a buffer, wrapped as WAV with the standard library,
and never written to disk.
"""

import subprocess
import sys
import wave
from collections.abc import Callable
from io import BytesIO

SAMPLE_RATE = 16000  # Whisper resamples to 16 kHz anyway.
SPEECH_RATE = 16000  # What speech-to-text is sent at.
MAX_SECONDS = 15.0


def pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap 16-bit mono PCM in a WAV header, in memory."""
    buffer = BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buffer.getvalue()


OPUS_COMMAND = [
    "ffmpeg", "-hide_banner", "-loglevel", "error",
    "-f", "wav", "-i", "pipe:0",
    "-ac", "1", "-c:a", "libopus", "-b:a", "24k", "-application", "voip",
    "-f", "ogg", "pipe:1",
]  # fmt: skip
ENCODE_TIMEOUT_SECONDS = 5.0


class SpeechEncoder:
    """Compresses a speech WAV to Ogg Opus (about 7x smaller) for a faster upload.

    ffmpeg is started as soon as recording starts, so it has finished loading by the time
    the child lets go of the button. Everything goes through pipes; nothing is written to
    disk. If ffmpeg is missing, slow or fails, the WAV is sent unchanged.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        try:
            self._process: subprocess.Popen | None = subprocess.Popen(
                command or OPUS_COMMAND,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._process = None

    def encode(self, wav: bytes) -> bytes:
        process, self._process = self._process, None
        if process is None:
            return wav
        try:
            out, _ = process.communicate(wav, timeout=ENCODE_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError):
            process.kill()
            process.wait()
            return wav
        if process.returncode != 0 or not out.startswith(b"OggS"):
            return wav
        return out

    def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.wait()


def speech_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Mono 16-bit PCM as a WAV for speech-to-text, at 16 kHz when recorded faster.

    Whisper works at 16 kHz, so sending a 44.1 or 48 kHz recording only makes the upload
    about three times bigger and slower. A 3-sample average first takes the edge off
    the high frequencies that 16 kHz cannot hold. Stays in memory.
    """
    if sample_rate <= SPEECH_RATE or not pcm:
        return pcm_to_wav(pcm, sample_rate)
    from device.audio.playback import resample_pcm16

    try:
        import numpy

        samples = numpy.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2")
        smooth = numpy.convolve(samples.astype(numpy.float64), numpy.ones(3) / 3, "same")
        pcm = numpy.rint(smooth).astype("<i2").tobytes()
    except ImportError:
        pass
    return pcm_to_wav(resample_pcm16(pcm, 1, sample_rate, SPEECH_RATE), SPEECH_RATE)


def record_until_enter(device=None, max_seconds: float = MAX_SECONDS) -> tuple[bytes, int]:
    """Record 16-bit mono PCM until the user presses Enter; return (pcm, sample_rate)."""
    return record_until(sys.stdin.readline, device, max_seconds)


def record_until(
    wait: Callable[[], object], device=None, max_seconds: float = MAX_SECONDS
) -> tuple[bytes, int]:
    """Record 16-bit mono PCM until wait() returns; return (pcm, sample_rate).

    wait is Enter on the keyboard, or the push-to-talk button being let go (D-029).

    Records at the microphone's preferred rate, which USB microphones always support; Whisper
    accepts any rate. Audio past max_seconds is dropped.
    """
    import sounddevice  # Optional "voice" dependency group; only needed for spoken input.

    from device.audio.devices import default_rate

    sample_rate = default_rate(device, "input")
    limit = int(sample_rate * max_seconds) * 2
    chunks: list[bytes] = []
    size = 0

    def on_audio(data, frames, time, status) -> None:
        nonlocal size
        if size < limit:
            chunk = bytes(data)[: limit - size]
            chunks.append(chunk)
            size += len(chunk)

    with sounddevice.RawInputStream(
        samplerate=sample_rate, channels=1, dtype="int16", device=device, callback=on_audio
    ):
        wait()
    if size >= limit:
        print(f"  (stopped listening after {max_seconds:.0f} seconds)")
    return b"".join(chunks), sample_rate
