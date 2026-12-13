"""Winston's mouth motor: it runs while a reply plays and is stopped at every other time (D-027).

The mouth is a DC motor and linkage on an L293D driver. In the default "words" style the motor
is pulsed in time with the syllables of the reply (see device/audio/lipsync.py), so the mouth
opens and closes like a real one; in the "continuous" style it simply runs while the reply plays.

Off by default. Settings (environment variables):

    WINSTON_MOUTH_ENABLED        1/true/yes/on to move the mouth (default off)
    WINSTON_MOUTH_STYLE          words (open and close with each syllable) or continuous
    WINSTON_MOUTH_CHANNEL        L293D channel the motor is wired to: 0, 1 or both (default 0)
    WINSTON_MOUTH_DUTY           enable duty cycle in percent, 1-100 (default 70)
    WINSTON_MOUTH_KICK_SECONDS   each movement starts at full power for this long, to get the
                                 motor moving from a standstill (default 0.08; 0 turns it off)
    WINSTON_MOUTH_MIN_OPEN_SECONDS / _MAX_OPEN_SECONDS / _MIN_CLOSED_SECONDS
                                 words style: how long each movement lasts (defaults 0.15, 0.4
                                 and 0.1); raise them if the motor runs but the mouth barely moves
    WINSTON_MOUTH_HZ             PWM frequency in Hz (default 1000)
    WINSTON_MOUTH_DELAY_SECONDS  wait before moving, to match when sound is heard (default
                                 0.45 with the Windows audio bridge, 0 on the Pi's own speaker)
    WINSTON_MOUTH_MAX_SECONDS    longest the motor may run for one reply (default 60)

Channel 0 is GPIO22/GPIO23 with hardware PWM0 on GPIO18; channel 1 is GPIO24/GPIO25 with PWM1 on
GPIO19 (needs dtoverlay=pwm-2chan). `python -m device.motor_diagnostic` tests the wiring.

The motor stops when playback really ends (both players return only once the last sound has
played), or if it fails, times out or is cancelled; by a watchdog after the reply's own length
plus a margin; when the program exits; and on SIGTERM or SIGHUP. A SIGKILL or
a crash of the Pi cannot be caught: `python -m device.motor_diagnostic stop` turns it off. If the
motor hardware cannot be opened, a warning is printed and Winston talks without it.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import signal
import sys
import threading
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

# channel -> (forward GPIO, reverse GPIO, hardware PWM channel)
CHANNEL_PINS = {0: (22, 23, 0), 1: (24, 25, 1)}
PWM_CHIP = 0
# Measured on the Windows bridge: upload plus Windows output latency comes to about 0.45 s.
BRIDGE_DELAY_SECONDS = 0.45
WATCHDOG_MARGIN_SECONDS = 1.5


class Mouth(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def close(self) -> None: ...


class NoMouth:
    """Used when the mouth is disabled or its hardware is unavailable."""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass


def _channels(text: str) -> tuple[int, ...]:
    text = text.strip().lower()
    if text == "both":
        return (0, 1)
    if text in {"0", "1"}:
        return (int(text),)
    raise ValueError("WINSTON_MOUTH_CHANNEL must be 0, 1 or both")


@dataclass(frozen=True)
class MouthConfig:
    enabled: bool = False
    channels: tuple[int, ...] = (0,)
    duty: float = 70.0
    hz: int = 1000
    delay_seconds: float | None = None  # None: chosen by the playback route.
    max_seconds: float = 60.0
    style: str = "words"
    kick_seconds: float = 0.08
    # Words style: how long each movement lasts. Longer is clearer on a stiff or slack linkage.
    min_open: float = 0.15
    min_closed: float = 0.1
    max_open: float = 0.4

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> MouthConfig:
        enabled = env.get("WINSTON_MOUTH_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
        delay = env.get("WINSTON_MOUTH_DELAY_SECONDS", "").strip()
        config = cls(
            enabled=enabled,
            channels=_channels(env.get("WINSTON_MOUTH_CHANNEL", "0")),
            duty=float(env.get("WINSTON_MOUTH_DUTY", "70")),
            hz=int(env.get("WINSTON_MOUTH_HZ", "1000")),
            delay_seconds=float(delay) if delay else None,
            max_seconds=float(env.get("WINSTON_MOUTH_MAX_SECONDS", "60")),
            style=env.get("WINSTON_MOUTH_STYLE", "words").strip().lower() or "words",
            kick_seconds=float(env.get("WINSTON_MOUTH_KICK_SECONDS", "0.08")),
            min_open=float(env.get("WINSTON_MOUTH_MIN_OPEN_SECONDS", "0.15")),
            min_closed=float(env.get("WINSTON_MOUTH_MIN_CLOSED_SECONDS", "0.1")),
            max_open=float(env.get("WINSTON_MOUTH_MAX_OPEN_SECONDS", "0.4")),
        )
        if not 0.05 <= config.min_open <= config.max_open <= 2:
            raise ValueError(
                "WINSTON_MOUTH_MIN_OPEN_SECONDS and _MAX_OPEN_SECONDS must satisfy "
                "0.05 <= min <= max <= 2"
            )
        if not 0.05 <= config.min_closed <= 2:
            raise ValueError("WINSTON_MOUTH_MIN_CLOSED_SECONDS must be between 0.05 and 2")
        if not 0 <= config.kick_seconds <= 0.5:
            raise ValueError("WINSTON_MOUTH_KICK_SECONDS must be between 0 and 0.5")
        if config.style not in {"words", "continuous"}:
            raise ValueError("WINSTON_MOUTH_STYLE must be words or continuous")
        if not 1 <= config.duty <= 100:
            raise ValueError("WINSTON_MOUTH_DUTY must be between 1 and 100")
        if not 100 <= config.hz <= 20000:
            raise ValueError("WINSTON_MOUTH_HZ must be between 100 and 20000")
        if config.delay_seconds is not None and not 0 <= config.delay_seconds <= 2:
            raise ValueError("WINSTON_MOUTH_DELAY_SECONDS must be between 0 and 2")
        if not 1 <= config.max_seconds <= 300:
            raise ValueError("WINSTON_MOUTH_MAX_SECONDS must be between 1 and 300")
        return config

    @classmethod
    def from_env_or_default(cls, env: Mapping[str, str] = os.environ) -> MouthConfig:
        try:
            return cls.from_env(env)
        except ValueError:
            return cls()


def _default_hardware(forward: int, reverse: int, pwm_channel: int, hz: int):
    from gpiozero import DigitalOutputDevice
    from rpi_hardware_pwm import HardwarePWM

    fwd = DigitalOutputDevice(forward, initial_value=False)
    try:
        rev = DigitalOutputDevice(reverse, initial_value=False)
        try:
            pwm = HardwarePWM(pwm_channel=pwm_channel, hz=hz, chip=PWM_CHIP)
        except BaseException:
            rev.close()
            raise
    except BaseException:
        fwd.close()
        raise
    return fwd, rev, pwm


class L293DMouth:
    """L293D channels driven forward while talking. Thread-safe; start and stop repeat."""

    def __init__(self, config: MouthConfig, hardware: Callable = _default_hardware) -> None:
        self._duty = config.duty
        self._kick_seconds = config.kick_seconds
        self._pulse = 0  # Counts movements, so a late kick timer never touches a newer one.
        self._kick_timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._running = False
        self._channels: list[tuple] = []
        try:
            for channel in config.channels:
                forward, reverse, pwm_channel = CHANNEL_PINS[channel]
                fwd, rev, pwm = hardware(forward, reverse, pwm_channel, config.hz)
                self._channels.append((fwd, rev, pwm))
                pwm.start(0)  # Enable low: the motor is off from the first moment.
        except BaseException:
            self.close()  # Release any channel already opened.
            raise
        atexit.register(self.close)

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        with self._lock:
            if self._closed or self._running:
                return
            self._running = True
            self._pulse += 1
            kick = self._kick_seconds > 0 and self._duty < 100
            for fwd, rev, pwm in self._channels:
                rev.off()
                fwd.on()
                pwm.change_duty_cycle(100 if kick else self._duty)
            if kick:
                self._kick_timer = threading.Timer(
                    self._kick_seconds, self._end_kick, args=(self._pulse,)
                )
                self._kick_timer.daemon = True
                self._kick_timer.start()

    def _end_kick(self, pulse: int) -> None:
        with self._lock:
            if self._running and pulse == self._pulse:
                for _, _, pwm in self._channels:
                    _quietly(lambda pwm=pwm: pwm.change_duty_cycle(self._duty))

    def stop(self) -> None:
        with self._lock:
            self._off()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._off()
            self._closed = True
            for fwd, rev, pwm in self._channels:
                for step in (pwm.stop, fwd.close, rev.close):
                    _quietly(step)
        atexit.unregister(self.close)

    def _off(self) -> None:
        # Enable to 0 first: that alone stops the motor, whatever the direction pins do.
        self._running = False
        if self._kick_timer is not None:
            self._kick_timer.cancel()
            self._kick_timer = None
        for fwd, rev, pwm in self._channels:
            _quietly(lambda pwm=pwm: pwm.change_duty_cycle(0))
            _quietly(fwd.off)
            _quietly(rev.off)


def _quietly(step: Callable[[], object]) -> None:
    try:
        step()
    except Exception:
        pass


def _exit_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def _stop_on_termination_signals() -> None:
    """Turn SIGTERM/SIGHUP into a normal exit so cleanup runs. Leaves custom handlers alone."""
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None and signal.getsignal(sig) == signal.SIG_DFL:
            signal.signal(sig, _exit_on_signal)


def mouth_from_env(env: Mapping[str, str] = os.environ, hardware: Callable | None = None) -> Mouth:
    """The configured mouth, or NoMouth if it is disabled, misconfigured or unavailable."""
    try:
        config = MouthConfig.from_env(env)
    except ValueError as exc:
        print(f"Mouth motor off: {exc}", file=sys.stderr)
        return NoMouth()
    if not config.enabled:
        return NoMouth()
    try:
        mouth = L293DMouth(config, hardware or _default_hardware)
    except Exception as exc:
        print(f"Mouth motor unavailable, talking without it ({exc!r}).", file=sys.stderr)
        return NoMouth()
    _stop_on_termination_signals()
    channels = " and ".join(str(c) for c in config.channels)
    print(f"Mouth motor on: channel {channels}, {config.duty:.0f}% duty.")
    return mouth


def _start_safely(mouth: Mouth) -> None:
    try:
        mouth.start()
    except Exception as exc:  # A motor fault must never silence the reply.
        print(f"Mouth motor failed to start ({exc!r}).", file=sys.stderr)


@asynccontextmanager
async def following(
    mouth: Mouth | None, schedule: list[tuple[float, float]], max_seconds: float, delay: float = 0.0
) -> AsyncIterator[None]:
    """Open and close the mouth on `schedule` (seconds from when the sound is heard).

    The sound is heard `delay` seconds after the block starts. Nothing runs past
    `delay + max_seconds`, and the motor stops when the block ends for any reason: success, an
    exception, a timeout or cancellation, even between two movements.
    """
    if mouth is None:
        yield
        return
    loop = asyncio.get_running_loop()
    heard = loop.time() + delay
    handles = []
    for opens, closes in schedule:
        if opens >= max_seconds:
            break
        if opens <= 0 and delay <= 0:
            _start_safely(mouth)
        else:
            handles.append(loop.call_at(heard + opens, _start_safely, mouth))
        handles.append(loop.call_at(heard + min(closes, max_seconds), mouth.stop))
    handles.append(loop.call_at(heard + max_seconds, mouth.stop))  # Watchdog.
    try:
        yield
    finally:
        for handle in handles:
            handle.cancel()
        mouth.stop()


def moving(mouth: Mouth | None, max_seconds: float, delay: float = 0.0):
    """Run the mouth from `delay` seconds until the block ends, never past `delay + max_seconds`."""
    return following(mouth, [(0.0, max_seconds)], max_seconds, delay)
