"""Push-to-talk button (D-029). gpiozero's mock pins; no hardware, no sound."""

import asyncio
import threading
import time

import pytest
from gpiozero.pins.mock import MockFactory

from device.audio.microphone import record_until
from device.controls.button import (
    DEFAULT_PIN,
    RELEASE_SECONDS,
    TalkButton,
    pin_from_env,
)


@pytest.fixture
def rig():
    factory = MockFactory()
    button = TalkButton(DEFAULT_PIN, pin_factory=factory)
    pin = factory.pin(DEFAULT_PIN)
    yield button, pin
    button.close()


def later(seconds: float, action) -> threading.Timer:
    timer = threading.Timer(seconds, action)
    timer.start()
    return timer


def test_pin_from_env_defaults_and_rejects_motor_pins():
    assert pin_from_env({}) == 17
    assert pin_from_env({"WINSTON_BUTTON_PIN": "27"}) == 27
    for bad in ("18", "22", "25", "1", "40"):
        with pytest.raises(ValueError):
            pin_from_env({"WINSTON_BUTTON_PIN": bad})


def test_pressed_means_pin_pulled_to_ground(rig):
    button, pin = rig
    assert not button.is_pressed
    pin.drive_low()
    assert button.is_pressed
    pin.drive_high()
    assert not button.is_pressed


def test_wait_for_press_returns_when_pressed(rig):
    button, pin = rig
    later(0.1, pin.drive_low)
    started = time.monotonic()
    assert asyncio.run(asyncio.wait_for(button.wait_for_press(), 2)) is True
    assert time.monotonic() - started >= 0.09


def test_held_from_before_needs_a_fresh_press(rig):
    """Holding the button through Winston's reply must not start a new turn by itself."""
    button, pin = rig
    pin.drive_low()  # Still held from the last turn.
    later(0.15, pin.drive_high)
    later(0.3, pin.drive_low)
    started = time.monotonic()
    asyncio.run(asyncio.wait_for(button.wait_for_press(), 2))
    assert time.monotonic() - started >= 0.28


def test_release_ends_recording_but_bounce_does_not(rig):
    button, pin = rig
    pin.drive_low()
    later(0.1, pin.drive_high)  # A bounce shorter than RELEASE_SECONDS...
    later(0.1 + RELEASE_SECONDS / 4, pin.drive_low)  # ...then still held.
    later(0.4, pin.drive_high)  # The real release.
    started = time.monotonic()
    button.wait_for_release(timeout=5)
    assert 0.4 <= time.monotonic() - started < 1.0


def test_held_forever_stops_at_the_timeout(rig):
    button, pin = rig
    pin.drive_low()
    started = time.monotonic()
    button.wait_for_release(timeout=0.3)
    assert 0.3 <= time.monotonic() - started < 0.6


def test_close_stops_every_wait(rig):
    button, pin = rig
    later(0.1, button.close)
    assert asyncio.run(asyncio.wait_for(button.wait_for_press(), 2)) is False


def test_record_until_stops_when_wait_returns(monkeypatch):
    """The microphone stream is open exactly while wait() blocks, and audio is kept in memory."""
    events = []

    class FakeStream:
        def __init__(self, samplerate, channels, dtype, device, callback):
            self.callback = callback

        def __enter__(self):
            events.append("open")
            self.callback(b"\x01\x00" * 160, 160, None, None)
            return self

        def __exit__(self, *exc):
            events.append("closed")

    import sys
    import types

    monkeypatch.setitem(
        sys.modules, "sounddevice", types.SimpleNamespace(RawInputStream=FakeStream)
    )
    monkeypatch.setattr("device.audio.devices.default_rate", lambda device, kind: 16000)
    pcm, rate = record_until(lambda: events.append("wait"))
    assert events == ["open", "wait", "closed"]
    assert rate == 16000 and len(pcm) == 320
