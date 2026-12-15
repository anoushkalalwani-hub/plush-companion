"""Push-to-talk button: hold it to talk to Winston, let go to send (D-029).

The button is wired between a GPIO pin and ground; the Pi's internal pull-up keeps the pin high
until the button is pressed. Nothing is recorded until the button is held, and recording stops
when it is released (PRD: push-to-talk rather than continuous listening, D-022).

    WINSTON_BUTTON_PIN   BCM GPIO number the button is wired to (default 17, header pin 11)
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Mapping

BUTTON_PIN_ENV = "WINSTON_BUTTON_PIN"
DEFAULT_PIN = 17
# GPIO18/19/22/23/24/25 drive the L293D (D-027).
MOTOR_PINS = frozenset({18, 19, 22, 23, 24, 25})
POLL_SECONDS = 0.02
# A release must last this long to count, so contact bounce never ends a recording early.
RELEASE_SECONDS = 0.08


def pin_from_env(env: Mapping[str, str] = os.environ) -> int:
    text = env.get(BUTTON_PIN_ENV, "").strip()
    pin = int(text) if text else DEFAULT_PIN
    if not 2 <= pin <= 27 or pin in MOTOR_PINS:
        raise ValueError(f"{BUTTON_PIN_ENV} must be a free GPIO between 2 and 27, not {pin}")
    return pin


class TalkButton:
    """A momentary button on one GPIO pin, read by polling so nothing ever blocks forever."""

    def __init__(self, pin: int = DEFAULT_PIN, pin_factory=None) -> None:
        from gpiozero import Button

        self.pin = pin
        self._button = Button(pin, pull_up=True, pin_factory=pin_factory)
        self._closed = threading.Event()

    @property
    def is_pressed(self) -> bool:
        return bool(self._button.is_pressed)

    async def wait_for_press(self) -> bool:
        """Wait for a fresh press: one that starts after any earlier press has been let go.

        Holding the button while Winston is still talking does not start a new turn: it has to
        be let go and pressed again. Returns False if the button was closed while waiting.
        """
        while self.is_pressed and not self._closed.is_set():
            await asyncio.sleep(POLL_SECONDS)
        while not self.is_pressed and not self._closed.is_set():
            await asyncio.sleep(POLL_SECONDS)
        return not self._closed.is_set()

    def wait_for_release(self, timeout: float) -> None:
        """Block (in a worker thread) until the button has really been let go, or timeout."""
        deadline = time.monotonic() + timeout
        released_at: float | None = None
        while not self._closed.is_set() and time.monotonic() < deadline:
            now = time.monotonic()
            if self.is_pressed:
                released_at = None
            elif released_at is None:
                released_at = now
            elif now - released_at >= RELEASE_SECONDS:
                return
            time.sleep(POLL_SECONDS)

    def close(self) -> None:
        self._closed.set()
        self._button.close()
