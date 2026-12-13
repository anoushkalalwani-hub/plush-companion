"""Winston's mouth motor: it runs while a reply plays and is stopped at every other time (D-027).

The mouth is a DC motor and linkage on one channel of an L293D driver. Driving the motor forward
makes the mouth open and close over and over, so "talking" is simply "motor on".

Off by default. Settings (environment variables):

    WINSTON_MOUTH_ENABLED      1/true/yes/on to move the mouth (default off)
    WINSTON_MOUTH_CHANNEL      L293D channel the motor is wired to: 0 or 1 (default 0)
    WINSTON_MOUTH_DUTY         enable duty cycle in percent, 1-100 (default 70)
    WINSTON_MOUTH_HZ           PWM frequency in Hz (default 1000)
    WINSTON_MOUTH_MAX_SECONDS  longest the motor may run for one reply (default 60)

Channel 0 is GPIO22/GPIO23 with hardware PWM0 on GPIO18; channel 1 is GPIO24/GPIO25 with PWM1 on
GPIO19 (needs dtoverlay=pwm-2chan). `python -m device.motor_diagnostic` tests the wiring.

The motor is stopped when playback ends, fails, times out or is cancelled; by a watchdog after
the reply's own length plus a margin; when the program exits; and on SIGTERM or SIGHUP. A SIGKILL
or a crash of the Pi cannot be caught: `python -m device.motor_diagnostic stop` turns it off.
If the motor hardware cannot be opened, a warning is printed and Winston talks without it.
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


@dataclass(frozen=True)
class MouthConfig:
    enabled: bool = False
    channel: int = 0
    duty: float = 70.0
    hz: int = 1000
    max_seconds: float = 60.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> MouthConfig:
        enabled = env.get("WINSTON_MOUTH_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
        config = cls(
            enabled=enabled,
            channel=int(env.get("WINSTON_MOUTH_CHANNEL", "0")),
            duty=float(env.get("WINSTON_MOUTH_DUTY", "70")),
            hz=int(env.get("WINSTON_MOUTH_HZ", "1000")),
            max_seconds=float(env.get("WINSTON_MOUTH_MAX_SECONDS", "60")),
        )
        if config.channel not in CHANNEL_PINS:
            raise ValueError("WINSTON_MOUTH_CHANNEL must be 0 or 1")
        if not 1 <= config.duty <= 100:
            raise ValueError("WINSTON_MOUTH_DUTY must be between 1 and 100")
        if not 100 <= config.hz <= 20000:
            raise ValueError("WINSTON_MOUTH_HZ must be between 100 and 20000")
        if not 1 <= config.max_seconds <= 300:
            raise ValueError("WINSTON_MOUTH_MAX_SECONDS must be between 1 and 300")
        return config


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
    """One L293D channel, driven forward while talking. Thread-safe; start and stop repeat."""

    def __init__(self, config: MouthConfig, hardware: Callable = _default_hardware) -> None:
        forward, reverse, pwm_channel = CHANNEL_PINS[config.channel]
        self._duty = config.duty
        self._lock = threading.Lock()
        self._closed = False
        self._running = False
        self._fwd, self._rev, self._pwm = hardware(forward, reverse, pwm_channel, config.hz)
        self._pwm.start(0)  # Enable low: the motor is off from the first moment.
        atexit.register(self.close)

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        with self._lock:
            if self._closed or self._running:
                return
            self._rev.off()
            self._fwd.on()
            self._pwm.change_duty_cycle(self._duty)
            self._running = True

    def stop(self) -> None:
        with self._lock:
            self._off()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._off()
            self._closed = True
            for step in (self._pwm.stop, self._fwd.close, self._rev.close):
                try:
                    step()
                except Exception:
                    pass
        atexit.unregister(self.close)

    def _off(self) -> None:
        # Enable to 0 first: that alone stops the motor, whatever the direction pins do.
        self._running = False
        for step in (lambda: self._pwm.change_duty_cycle(0), self._fwd.off, self._rev.off):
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
    print(f"Mouth motor on: channel {config.channel}, {config.duty:.0f}% duty.")
    return mouth


@asynccontextmanager
async def moving(mouth: Mouth | None, max_seconds: float) -> AsyncIterator[None]:
    """Run the mouth for the body of the block, never longer than max_seconds.

    The motor stops when the block ends for any reason: success, an exception, a timeout or
    cancellation. A watchdog stops it at max_seconds even if the block is still waiting.
    """
    if mouth is None:
        yield
        return
    watchdog = asyncio.get_running_loop().call_later(max_seconds, mouth.stop)
    try:
        try:
            mouth.start()
        except Exception as exc:  # A motor fault must never silence the reply.
            print(f"Mouth motor failed to start ({exc!r}).", file=sys.stderr)
        yield
    finally:
        watchdog.cancel()
        mouth.stop()
