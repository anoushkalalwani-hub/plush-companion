"""Work out when Winston's mouth should open and close from the loudness of a reply (D-027).

The whole reply is synthesized before it plays, so its loudness envelope can be read first and
turned into a schedule of mouth movements: open when a syllable gets loud, close in the quiet
gaps between words and at the dips between syllables. Long sounds are chopped so the mouth keeps
moving. Minimum open and closed times keep each movement long enough for the motor to show it
(tuned on the real plush: shorter pulses were too weak to move the mouth).

Only loudness is read: no words, nothing stored.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # playback imports this module, so only for type hints.
    from device.audio.playback import Audio

WINDOW_SECONDS = 0.02
ANALYSIS_RATE = 6000  # Envelope only: every few samples is plenty and keeps a Pi 3 fast.

Schedule = list[tuple[float, float]]  # (open at, close at) in seconds from the start of audio


@dataclass(frozen=True)
class LipSyncSettings:
    open_ratio: float = 0.35  # Open above this share of the reply's loud level.
    close_ratio: float = 0.2  # Close below this share.
    dip_ratio: float = 0.55  # Close at a dip below this share of the syllable's peak.
    min_open: float = 0.15
    min_closed: float = 0.1
    max_open: float = 0.4
    floor: float = 300.0  # Below this RMS (of 32767) everything counts as silence.


def envelope(audio: Audio) -> list[float]:
    """RMS loudness of the first channel in WINDOW_SECONDS slices."""
    if audio.sample_width != 2 or audio.sample_rate <= 0 or audio.channels <= 0:
        return []
    samples = array("h")
    usable = len(audio.pcm) - len(audio.pcm) % (2 * audio.channels)
    samples.frombytes(audio.pcm[:usable])
    step = audio.channels * max(1, audio.sample_rate // ANALYSIS_RATE)
    picked = samples[::step]
    per_window = max(1, round(WINDOW_SECONDS * audio.sample_rate * audio.channels / step))
    out = []
    for i in range(0, len(picked), per_window):
        chunk = picked[i : i + per_window]
        out.append((sum(s * s for s in chunk) / len(chunk)) ** 0.5)
    return out


DEFAULT_SETTINGS = LipSyncSettings()


def mouth_schedule(audio: Audio, settings: LipSyncSettings = DEFAULT_SETTINGS) -> Schedule:
    """When to open and close the mouth for this audio."""
    env = envelope(audio)
    if not env:
        return []
    loud = sorted(env)[int(0.95 * (len(env) - 1))]
    if loud < settings.floor:
        return []
    open_level = max(settings.floor, settings.open_ratio * loud)
    close_level = max(0.7 * settings.floor, settings.close_ratio * loud)
    total = len(env) * WINDOW_SECONDS

    schedule: Schedule = []
    opened_at: float | None = None
    reopen_at = 0.0
    peak = 0.0
    for i, level in enumerate(env):
        t = i * WINDOW_SECONDS
        if opened_at is None:
            if level >= open_level and t >= reopen_at:
                opened_at, peak = t, level
            continue
        peak = max(peak, level)
        held = t - opened_at
        quiet = level < close_level
        dip = level < settings.dip_ratio * peak
        if quiet or held >= settings.max_open or (dip and held >= settings.min_open):
            close_at = min(total, max(t, opened_at + settings.min_open))
            schedule.append((opened_at, close_at))
            opened_at, reopen_at = None, close_at + settings.min_closed
    if opened_at is not None:
        schedule.append((opened_at, total))
    return schedule
