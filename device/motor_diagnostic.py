"""Mouth-motor diagnostic for the L293D driver on a Raspberry Pi. Adult supervised.

Modes
  inspect   Read-only. Changes no pins. Reports the PWM controller, pin functions and power.
  signals   Motor battery DISCONNECTED. Holds each control signal for a few seconds so it can
            be measured with a multimeter at the L293D pins. Nothing can move.
  run       Powered movement for a bounded time (at most 5 s). Supervising adult only, after
            the motor and driver ratings and the wiring have been checked.
  stop      Forces every motor output off. Use it if a motor is ever left running.

Add --dry-run to signals, run or stop to print the steps without touching any hardware.

    uv run --no-sync python -m device.motor_diagnostic inspect
    uv run --no-sync python -m device.motor_diagnostic signals --channel 0
    uv run --no-sync python -m device.motor_diagnostic run --channel 0 --duty 70 --seconds 1
    uv run --no-sync python -m device.motor_diagnostic stop

Every mode that drives pins turns the motor off on exit, on an exception, on Ctrl+C, and on
SIGTERM or SIGHUP (an SSH session dropping). A SIGKILL or power loss cannot be caught: run
the stop mode, or unplug the motor battery.
"""

from __future__ import annotations

import argparse
import grp
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PWM_CHIP = 0
SYSFS = Path(f"/sys/class/pwm/pwmchip{PWM_CHIP}")
MAX_RUN_SECONDS = 5.0
MAX_HOLD_SECONDS = 20.0


@dataclass(frozen=True)
class ChannelPins:
    name: str
    forward: int
    reverse: int
    enable: int
    pwm: int
    l293d: str


CHANNELS = {
    0: ChannelPins(
        "mouth", 22, 23, 18, 0, "EN1,2 = pin 1, IN1 = pin 2, IN2 = pin 7, OUT1/OUT2 = pins 3/6"
    ),
    1: ChannelPins(
        "body", 24, 25, 19, 1, "EN3,4 = pin 9, IN3 = pin 10, IN4 = pin 15, OUT3/OUT4 = pins 11/14"
    ),
}
HEADER_PIN = {18: 12, 19: 35, 22: 15, 23: 16, 24: 18, 25: 22}


def say(tag: str, message: str) -> None:
    print(f"[{tag:<4}] {message}", flush=True)


def gpio_label(gpio: int) -> str:
    return f"GPIO{gpio} (header pin {HEADER_PIN[gpio]})"


# ---------------------------------------------------------------- read-only probes


def _run(command: list[str]) -> str | None:
    if shutil.which(command[0]) is None:
        return None
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (done.stdout or done.stderr).strip() or None


def pin_state(gpio: int) -> str:
    return (
        _run(["pinctrl", "get", str(gpio)])
        or _run(["raspi-gpio", "get", str(gpio)])
        or "unavailable (no pinctrl or raspi-gpio)"
    )


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError as exc:
        return f"unreadable ({exc.strerror})"


def pwm_state(channel: int) -> str:
    folder = SYSFS / f"pwm{channel}"
    if not folder.exists():
        return "not exported (normal before the first use)"
    period, duty, enable = (_read(folder / n) for n in ("period", "duty_cycle", "enable"))
    try:
        percent = f"{100 * int(duty) / int(period):.0f}%"
    except (ValueError, ZeroDivisionError):
        percent = "?"
    return f"enable={enable} period={period}ns duty={duty}ns ({percent})"


def report_pins(pins: ChannelPins) -> None:
    for gpio in (pins.enable, pins.forward, pins.reverse):
        say("PIN", f"{gpio_label(gpio):<26} {pin_state(gpio)}")
    say("PWM", f"channel {pins.pwm}: {pwm_state(pins.pwm)}")


def inspect(channels: list[int]) -> int:
    say("INFO", f"Board: {_read(Path('/proc/device-tree/model')).rstrip(chr(0))}")
    config = Path("/boot/firmware/config.txt")
    lines = config.read_text().splitlines() if config.exists() else []
    active = [ln.strip() for ln in lines if "pwm" in ln and not ln.strip().startswith("#")]
    say("OK" if active else "WARN", f"config.txt PWM lines: {active or 'none found'}")
    npwm = _read(SYSFS / "npwm")
    say("OK" if npwm == "2" else "FAIL", f"{SYSFS} npwm = {npwm}")
    throttled = _run(["vcgencmd", "get_throttled"])
    if throttled:
        healthy = throttled.endswith("=0x0")
        say(
            "OK" if healthy else "WARN",
            f"Power: {throttled}"
            + (
                "" if healthy else "  (non-zero: under-voltage now or since boot; check the Pi PSU)"
            ),
        )
    groups = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    say("OK" if "gpio" in groups else "WARN", f"User in gpio group: {'gpio' in groups}")
    for module in ("gpiozero", "lgpio", "rpi_hardware_pwm"):
        try:
            imported = __import__(module)
            say("OK", f"import {module} {getattr(imported, '__version__', '')}".rstrip())
        except Exception as exc:  # noqa: BLE001 - report any import failure
            say("FAIL", f"import {module}: {exc}")
    for number in channels:
        pins = CHANNELS[number]
        say("INFO", f"Channel {number} ({pins.name}) -> L293D {pins.l293d}")
        report_pins(pins)
    return 0


# ---------------------------------------------------------------- one H-bridge channel


class Driver:
    """One L293D channel: two direction pins and one hardware-PWM enable pin."""

    def __init__(self, pins: ChannelPins, hz: int, dry_run: bool) -> None:
        self.pins, self.hz, self.dry_run = pins, hz, dry_run
        self.fwd = self.rev = self.pwm = None

    def open(self) -> None:
        p = self.pins
        if self.dry_run:
            say("DRY", f"would claim GPIO{p.forward}, GPIO{p.reverse}, PWM{p.pwm} at {self.hz} Hz")
            return
        from gpiozero import DigitalOutputDevice
        from rpi_hardware_pwm import HardwarePWM

        self.fwd = DigitalOutputDevice(p.forward, initial_value=False)
        self.rev = DigitalOutputDevice(p.reverse, initial_value=False)
        self.pwm = HardwarePWM(pwm_channel=p.pwm, hz=self.hz, chip=PWM_CHIP)
        self.pwm.start(0)
        say("OK", f"Channel {p.pwm}: claimed pins, PWM started at 0% duty")

    def set(self, direction: str, duty: float) -> None:
        say("DRV", f"channel {self.pins.pwm}: direction={direction} enable duty={duty:.0f}%")
        if self.dry_run:
            return
        # Enable goes to 0 before any direction change, so the bridge never switches live.
        self.pwm.change_duty_cycle(0)
        self.fwd.off()
        self.rev.off()
        if direction == "forward":
            self.fwd.on()
        elif direction == "reverse":
            self.rev.on()
        self.pwm.change_duty_cycle(duty)

    def close(self) -> None:
        """Turn the channel off. Every step runs even if an earlier one fails."""
        if self.dry_run:
            say("DRY", f"would stop channel {self.pins.pwm}")
            return
        steps: list[tuple[str, Callable[[], object] | None]] = [
            ("pwm duty 0", self.pwm and (lambda: self.pwm.change_duty_cycle(0))),
            ("pwm disable", self.pwm and self.pwm.stop),
            ("forward low", self.fwd and self.fwd.off),
            ("reverse low", self.rev and self.rev.off),
            ("release forward", self.fwd and self.fwd.close),
            ("release reverse", self.rev and self.rev.close),
        ]
        for name, step in steps:
            if step is None:
                continue
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - keep stopping whatever else we can
                say("WARN", f"channel {self.pins.pwm}: {name} failed: {exc!r}")
        self.fwd = self.rev = self.pwm = None


def with_drivers(
    channels: list[int], hz: int, dry_run: bool, body: Callable[[list[Driver]], None]
) -> int:
    drivers = [Driver(CHANNELS[n], hz, dry_run) for n in channels]
    try:
        for driver in drivers:
            driver.open()
        body(drivers)
        return 0
    except KeyboardInterrupt:
        say("STOP", "Interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 - report, then fall through to cleanup
        say("FAIL", f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        for driver in drivers:
            driver.close()
        say("OK", "Motor outputs off: enable duty 0%, PWM disabled, direction pins low")
        if not dry_run:
            for driver in drivers:
                say("PWM", f"channel {driver.pins.pwm} after stop: {pwm_state(driver.pins.pwm)}")


def hold(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        time.sleep(min(0.1, left))


# ---------------------------------------------------------------- modes


def signals(args: argparse.Namespace) -> int:
    print(
        "\nSIGNALS MODE: disconnect the motor battery (the wire to L293D pin 8) first.\n"
        "Keep the Pi's 5 V on L293D pin 16 and the shared ground connected.\n"
        "Measure each step with a multimeter: black probe on ground, red probe on the pin.\n"
        "A meter shows PWM as its average: a 70% duty reads about 2.3 V.\n"
    )
    if not args.dry_run and not args.yes:
        if input("Motor battery disconnected? Type yes: ").strip().lower() != "yes":
            say("STOP", "Not confirmed; nothing was changed")
            return 1

    def body(drivers: list[Driver]) -> None:
        for driver in drivers:
            p = driver.pins
            steps = [
                ("idle", 0, "pins 1/2/7 (or 9/10/15) all ~0 V; pin 16 ~5 V; pin 8 ~0 V"),
                ("forward", 0, f"IN (forward, {gpio_label(p.forward)}) ~3.3 V; enable ~0 V"),
                ("reverse", 0, f"IN (reverse, {gpio_label(p.reverse)}) ~3.3 V; enable ~0 V"),
                (
                    "forward",
                    args.duty,
                    f"enable ({gpio_label(p.enable)}) ~{3.3 * args.duty / 100:.1f} V",
                ),
            ]
            say("INFO", f"Channel {p.pwm} ({p.name}) -> L293D {p.l293d}")
            for number, (direction, duty, expect) in enumerate(steps, 1):
                say("STEP", f"{number}/{len(steps)}: hold {args.hold:.0f} s. Expect: {expect}")
                driver.set(direction, duty)
                if not args.dry_run:
                    report_pins(p)
                    hold(args.hold)
            driver.set("off", 0)

    return with_drivers(args.channels, args.hz, args.dry_run, body)


def run(args: argparse.Namespace) -> int:
    names = ", ".join(f"{n} ({CHANNELS[n].name})" for n in args.channels)
    say(
        "INFO",
        f"Powered run: channel {names}, {args.direction}, {args.duty:.0f}% at "
        f"{args.hz} Hz for {args.seconds:.1f} s",
    )
    if not args.dry_run and not args.yes:
        print(
            "Check: motor and driver ratings confirmed, wiring checked, hands clear of the mouth."
        )
        if input("Type RUN to power the motor: ").strip() != "RUN":
            say("STOP", "Not confirmed; nothing was changed")
            return 1

    def body(drivers: list[Driver]) -> None:
        started = time.monotonic()
        for driver in drivers:
            driver.set(args.direction, args.duty)
        say("RUN", "Motor should be moving now")
        if not args.dry_run:
            hold(min(0.3, args.seconds / 2))
            for driver in drivers:
                report_pins(driver.pins)
            hold(args.seconds - (time.monotonic() - started))

    return with_drivers(args.channels, args.hz, args.dry_run, body)


def force_stop(args: argparse.Namespace) -> int:
    """Turn everything off without trusting any earlier state. Works on both channels."""
    for number, pins in CHANNELS.items():
        folder = SYSFS / f"pwm{pins.pwm}"
        if args.dry_run:
            say(
                "DRY",
                f"would zero and disable {folder}, drive GPIO{pins.forward}/{pins.reverse} low",
            )
            continue
        if folder.exists():
            for name, value in (("duty_cycle", "0"), ("enable", "0")):
                try:
                    (folder / name).write_text(value)
                except OSError as exc:
                    say("WARN", f"{folder / name}: {exc.strerror}")
        try:
            from gpiozero import DigitalOutputDevice

            for gpio in (pins.forward, pins.reverse):
                DigitalOutputDevice(gpio, initial_value=False).close()
        except Exception as exc:  # noqa: BLE001
            say("WARN", f"direction pins on channel {number}: {exc!r}")
        report_pins(pins)
    say("OK", "Stop complete")
    return 0


# ---------------------------------------------------------------- entry point


def _exit_on_signal(signum: int, _frame: object) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("mode", choices=["inspect", "signals", "run", "stop"])
    parser.add_argument(
        "--channel",
        default="0",
        choices=["0", "1", "both"],
        help="0 = mouth pins (22/23/18), 1 = body pins (24/25/19), both",
    )
    parser.add_argument("--direction", default="forward", choices=["forward", "reverse"])
    parser.add_argument(
        "--duty", type=float, default=70.0, help="enable duty cycle %% (default 70)"
    )
    parser.add_argument("--hz", type=int, default=1000, help="PWM frequency (default 1000)")
    parser.add_argument(
        "--seconds",
        type=float,
        default=1.0,
        help=f"run time, at most {MAX_RUN_SECONDS:.0f} s (default 1)",
    )
    parser.add_argument(
        "--hold",
        type=float,
        default=8.0,
        help=f"signals mode: seconds per step, at most {MAX_HOLD_SECONDS:.0f} (default 8)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the steps; touch no hardware")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = parser.parse_args(argv)

    if not 0 <= args.duty <= 100:
        parser.error("--duty must be between 0 and 100")
    if not 100 <= args.hz <= 20000:
        parser.error("--hz must be between 100 and 20000")
    if not 0.1 <= args.seconds <= MAX_RUN_SECONDS:
        parser.error(f"--seconds must be between 0.1 and {MAX_RUN_SECONDS}")
    if not 1 <= args.hold <= MAX_HOLD_SECONDS:
        parser.error(f"--hold must be between 1 and {MAX_HOLD_SECONDS}")
    args.channels = [0, 1] if args.channel == "both" else [int(args.channel)]

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)

    if args.mode == "inspect":
        return inspect([0, 1])  # Read-only, so always show both channels.
    return {"signals": signals, "run": run, "stop": force_stop}[args.mode](args)


if __name__ == "__main__":
    sys.exit(main())
