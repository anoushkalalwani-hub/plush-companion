"""Spoken volume commands for the Pi's own speaker: "volume up", "quieter" and so on (D-030).

A command is acted on only when the whole utterance is the command: a short request made only
of volume words ("turn volume up", "adjust the volume down a little bit"). Anything else,
including a sentence that merely contains "louder", goes to the conversation pipeline as usual.
A command never reaches the LLM and
Winston says nothing back: a short rising (louder) or falling (quieter) beep plays at the new
volume instead, so no reply wording is involved.

The volume is the ALSA mixer of the sound card whose name matches the output device
(AUDIO_OUTPUT_DEVICE, e.g. "USB2.0"). It moves in steps and stays between a floor, so Winston
can always be heard, and a ceiling, to protect ears and the small speaker.

    WINSTON_VOLUME_STEP   percent per command (default 10)
    WINSTON_VOLUME_MAX    highest percent a command can reach (default 90)
    WINSTON_VOLUME_FILE   where the last level is kept (default ~/.config/winston/volume)

The level a command sets is written to that file and set again when Winston starts, because
the USB speaker can come back at its own default after a restart or a replug.
"""

from __future__ import annotations

import os
import re
import subprocess
import wave
from array import array
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BytesIO
from math import pi, sin
from pathlib import Path

UP, DOWN = "up", "down"
MIN_PERCENT = 20
DEFAULT_MAX_PERCENT = 90
DEFAULT_STEP = 10

# A command is a short utterance made only of these words (D-030). It needs exactly one
# direction, plus a volume word, a "louder"/"quieter" word or a verb, so "up" alone is not one.
_DIRECTION = {
    UP: {"up", "louder", "increase", "raise", "higher", "boost", "crank", "pump"},
    DOWN: {"down", "quieter", "softer", "decrease", "lower", "reduce", "drop"},
}
_COMPARATIVES = {"louder", "quieter", "softer"}
_VOLUME_WORDS = {"volume", "sound", "speaker", "voice"}
_VERBS = {
    "turn",
    "adjust",
    "make",
    "set",
    "put",
    "change",
    "bring",
    "go",
    "talk",
    "speak",
    "be",
    "get",
    "increase",
    "decrease",
    "raise",
    "lower",
    "reduce",
    "boost",
    "crank",
    "pump",
    "drop",
}
_GLUE = {
    "winston",
    "please",
    "hey",
    "ok",
    "okay",
    "can",
    "you",
    "could",
    "would",
    "will",
    "the",
    "your",
    "it",
    "a",
    "an",
    "little",
    "bit",
    "lot",
    "tad",
    "notch",
    "slightly",
    "just",
    "by",
    "percent",
    "more",
    "some",
    "again",
    "for",
    "me",
    "of",
    "level",
}
_NUMBERS = {"one", "two", "five", "ten", "fifteen", "twenty", "thirty"}


def volume_command(heard: str) -> str | None:
    """UP or DOWN when the whole utterance is a volume command, otherwise None."""
    text = heard.lower().replace("'", "").replace("%", " percent ")
    words = re.sub(r"[^a-z0-9 ]+", " ", text).split()
    if not words or len(words) > 12:
        return None
    known = _VOLUME_WORDS | _VERBS | _GLUE | _NUMBERS | _DIRECTION[UP] | _DIRECTION[DOWN]
    if any(word not in known and not word.isdigit() for word in words):
        return None  # Something else was said, so it goes to the conversation.
    directions = {d for d, ws in _DIRECTION.items() if any(word in ws for word in words)}
    if len(directions) != 1:
        return None
    anchored = any(word in _VOLUME_WORDS | _COMPARATIVES | _VERBS for word in words)
    return directions.pop() if anchored else None


FOLLOW_UP_SECONDS = 30.0
_FOLLOW_UP_DIRECTION = {
    UP: {"up", "louder", "higher"},
    DOWN: {"down", "quieter", "softer", "lower"},
}


def follow_up_command(heard: str) -> str | None:
    """UP or DOWN for a bare follow-up such as "a little more down" or "up again".

    Only used right after a volume command (see VolumeListener): on its own, "up" means nothing.
    """
    text = heard.lower().replace("'", "").replace("%", " percent ")
    words = re.sub(r"[^a-z0-9 ]+", " ", text).split()
    if not words or len(words) > 8:
        return None
    known = _GLUE | _NUMBERS | _FOLLOW_UP_DIRECTION[UP] | _FOLLOW_UP_DIRECTION[DOWN]
    if any(word not in known and not word.isdigit() for word in words):
        return None
    directions = {d for d, ws in _FOLLOW_UP_DIRECTION.items() if any(w in ws for w in words)}
    return directions.pop() if len(directions) == 1 else None


class VolumeListener:
    """Recognises volume commands, and bare follow-ups within 30 s of the last one."""

    def __init__(self, window: float = FOLLOW_UP_SECONDS) -> None:
        self._window = window
        self._last: float | None = None

    def direction(self, heard: str, now: float) -> str | None:
        found = volume_command(heard)
        if found is None and self._last is not None and now - self._last <= self._window:
            found = follow_up_command(heard)
        self._last = now if found is not None else None
        return found


Runner = Callable[[list[str]], str]


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=5).stdout


def card_for(device_text: str | None, cards_text: str) -> str | None:
    """The ALSA card index whose name contains the output device text, e.g. "USB2.0"."""
    if not device_text or device_text.strip().isdigit():
        return None
    needle = device_text.strip().lower()
    for line in cards_text.splitlines():
        match = re.match(r"\s*(\d+)\s+\[", line)
        if match and needle in line.lower():
            return match.group(1)
    return None


@dataclass
class Volume:
    """The playback mixer of one ALSA card, read and set with amixer."""

    card: str
    control: str
    step: int = DEFAULT_STEP
    maximum: int = DEFAULT_MAX_PERCENT
    run: Runner = _run
    saved: Path | None = None

    def percent(self) -> int:
        out = self.run(["amixer", "-c", self.card, "sget", self.control])
        values = [int(v) for v in re.findall(r"\[(\d+)%\]", out)]
        if not values:
            raise RuntimeError("mixer has no playback level")
        return max(values)

    def change(self, direction: str) -> tuple[int, int]:
        """Move one step up or down; return (before, after) in percent."""
        before = self.percent()
        delta = self.step if direction == UP else -self.step
        after = min(max(before + delta, MIN_PERCENT), max(self.maximum, MIN_PERCENT))
        if after != before:
            self._set(after)
        self._remember(after)
        return before, after

    def restore(self) -> int | None:
        """Set the level last chosen by a command; return it, or None if there is none."""
        try:
            level = int(self.saved.read_text().strip()) if self.saved else None
        except (OSError, ValueError):
            return None
        if level is None:
            return None
        level = min(max(level, MIN_PERCENT), max(self.maximum, MIN_PERCENT))
        self._set(level)
        return level

    def _set(self, level: int) -> None:
        self.run(["amixer", "-c", self.card, "-q", "sset", self.control, f"{level}%"])

    def _remember(self, level: int) -> None:
        if self.saved is None:
            return
        try:
            self.saved.parent.mkdir(parents=True, exist_ok=True)
            self.saved.write_text(f"{level}\n")
        except OSError:
            pass  # Best effort: the level still changed for this run.


def volume_from_env(
    env: Mapping[str, str] = os.environ,
    run: Runner = _run,
    cards_path: str = "/proc/asound/cards",
) -> Volume | None:
    """The speaker's volume control, or None when there is no local speaker to control."""
    try:
        card = card_for(env.get("AUDIO_OUTPUT_DEVICE"), Path(cards_path).read_text())
        if card is None:
            return None
        controls = re.findall(r"'([^']+)'", run(["amixer", "-c", card, "scontrols"]))
        if not controls:
            return None
        control = "PCM" if "PCM" in controls else controls[0]
        step = int(env.get("WINSTON_VOLUME_STEP") or DEFAULT_STEP)
        maximum = int(env.get("WINSTON_VOLUME_MAX") or DEFAULT_MAX_PERCENT)
        if not 1 <= step <= 50 or not MIN_PERCENT <= maximum <= 100:
            raise ValueError("WINSTON_VOLUME_STEP must be 1-50 and WINSTON_VOLUME_MAX 20-100")
        saved = Path(env.get("WINSTON_VOLUME_FILE") or Path.home() / ".config/winston/volume")
        return Volume(card, control, step, maximum, run, saved)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def confirmation_wav(direction: str, changed: bool = True, rate: int = 24000) -> bytes:
    """Two short beeps, rising for louder and falling for quieter; one low beep at a limit."""
    notes = [660.0, 880.0] if direction == UP else [880.0, 660.0]
    if not changed:
        notes = [330.0]
    samples = array("h")
    for freq in notes:
        n = int(rate * 0.12)
        for i in range(n):
            fade = min(1.0, i / (rate * 0.01), (n - i) / (rate * 0.01))
            samples.append(int(0.35 * 32767 * fade * sin(2 * pi * freq * i / rate)))
        samples.extend([0] * int(rate * 0.04))
    buffer = BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buffer.getvalue()
