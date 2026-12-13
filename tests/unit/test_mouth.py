"""The mouth motor runs exactly while a reply plays (D-027). A mock motor; no hardware, no sound."""

import asyncio
import math
import threading
import time
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend.speech.base import SpeechError
from device.audio import playback
from device.audio.lipsync import LipSyncSettings, mouth_schedule
from device.audio.microphone import pcm_to_wav
from device.audio.mouth import L293DMouth, MouthConfig, NoMouth, mouth_from_env, moving
from device.audio.playback import decode_wav, player_for

CONTINUOUS = MouthConfig(style="continuous")


def synthetic_wav(seconds: float, rate: int = 8000) -> bytes:
    return pcm_to_wav(b"\x00\x00" * int(rate * seconds), rate)


class MockMouth:
    def __init__(self, fail_start: bool = False) -> None:
        self.running = False
        self.events: list[str] = []
        self.fail_start = fail_start

    def start(self) -> None:
        self.events.append("start")
        if self.fail_start:
            raise RuntimeError("motor fault")
        self.running = True

    def stop(self) -> None:
        self.events.append("stop")
        self.running = False

    def close(self) -> None:
        self.events.append("close")


# ------------------------------------------------------------------ moving()


async def test_mouth_runs_only_inside_the_block():
    mouth = MockMouth()
    async with moving(mouth, max_seconds=5):
        assert mouth.running
    assert not mouth.running and mouth.events == ["start", "stop"]


async def test_mouth_stops_when_playback_raises():
    mouth = MockMouth()
    with pytest.raises(SpeechError):
        async with moving(mouth, max_seconds=5):
            raise SpeechError("speaker refused the audio")
    assert not mouth.running


async def test_mouth_stops_when_playback_is_cancelled():
    mouth = MockMouth()
    started = asyncio.Event()

    async def speak():
        async with moving(mouth, max_seconds=5):
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(speak())
    await started.wait()
    assert mouth.running
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not mouth.running


async def test_watchdog_stops_the_mouth_even_if_playback_hangs():
    mouth = MockMouth()
    async with moving(mouth, max_seconds=0.05):
        await asyncio.sleep(0.2)
        assert not mouth.running  # Stopped by the watchdog while still "playing".


async def test_motor_fault_does_not_silence_the_reply(capsys):
    mouth, played = MockMouth(fail_start=True), []
    async with moving(mouth, max_seconds=5):
        played.append(True)
    assert played == [True] and mouth.events[-1] == "stop"
    assert "failed to start" in capsys.readouterr().err


# ------------------------------------------------------------------ local speaker


async def test_local_playback_moves_the_mouth_only_while_audio_plays(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth, seen = MockMouth(), []

    def fake_play(audio, device):
        seen.append(mouth.running)
        time.sleep(0.05)
        seen.append(mouth.running)

    monkeypatch.setattr(playback, "_play_blocking", fake_play)
    play = player_for(None, mouth, CONTINUOUS)
    assert not mouth.running
    await play(synthetic_wav(0.5))
    assert seen == [True, True] and not mouth.running


async def test_local_playback_failure_stops_the_mouth(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth = MockMouth()

    def broken(audio, device):
        raise SpeechError("speaker refused the audio")

    monkeypatch.setattr(playback, "_play_blocking", broken)
    with pytest.raises(SpeechError):
        await player_for(None, mouth, CONTINUOUS)(synthetic_wav(0.2))
    assert not mouth.running and mouth.events == ["start", "stop"]


async def test_bad_audio_never_moves_the_mouth():
    mouth = MockMouth()
    with pytest.raises(SpeechError):
        await player_for(None, mouth, CONTINUOUS)(b"not a wav")
    assert mouth.events == []


async def test_mouth_keeps_moving_until_playback_really_ends(monkeypatch):
    """Playback that runs a little past the audio's length keeps the mouth moving to the end."""
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth, seen = MockMouth(), []

    def plays_late(audio, device):
        time.sleep(0.3)  # Longer than the 0.1 s of audio, within the watchdog margin.
        seen.append(mouth.running)

    monkeypatch.setattr(playback, "_play_blocking", plays_late)
    await player_for(None, mouth, CONTINUOUS)(synthetic_wav(0.1))
    assert seen == [True] and not mouth.running


async def test_watchdog_follows_the_length_of_the_reply(monkeypatch):
    """A 0.1 s reply whose playback hangs stops the mouth after about 0.1 s plus the margin."""
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    monkeypatch.setattr(playback, "WATCHDOG_MARGIN_SECONDS", 0.05)
    mouth, seen = MockMouth(), []

    def hangs(audio, device):
        time.sleep(0.4)
        seen.append(mouth.running)

    monkeypatch.setattr(playback, "_play_blocking", hangs)
    await player_for(None, mouth, CONTINUOUS)(synthetic_wav(0.1))
    assert seen == [False]


async def test_mouth_waits_for_the_delay_before_moving(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth, seen = MockMouth(), []

    def plays(audio, device):
        seen.append(mouth.running)
        time.sleep(0.3)
        seen.append(mouth.running)

    monkeypatch.setattr(playback, "_play_blocking", plays)
    await player_for(None, mouth, MouthConfig(delay_seconds=0.15, style="continuous"))(
        synthetic_wav(1.0)
    )
    assert seen == [False, True] and not mouth.running


async def test_cancelled_during_the_delay_the_mouth_never_moves():
    mouth = MockMouth()

    async def speak():
        async with moving(mouth, max_seconds=5, delay=0.2):
            await asyncio.sleep(10)

    task = asyncio.create_task(speak())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    assert "start" not in mouth.events and not mouth.running


async def test_player_without_a_mouth_still_plays(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    played = []
    monkeypatch.setattr(playback, "_play_blocking", lambda audio, device: played.append(audio))
    await player_for(None)(synthetic_wav(0.1))
    assert len(played) == 1


# ------------------------------------------------------------------ Windows bridge


class Receiver:
    """A stand-in for winston_receiver.py: answers only after 'playing' for `delay` seconds."""

    def __init__(self, delay: float, status: int = 200) -> None:
        self.delay, self.status, self.bodies = delay, status, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
                time.sleep(outer.delay)
                self.send_response(outer.status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/audio"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    made = []

    def make(delay=0.1, status=200):
        made.append(Receiver(delay, status))
        return made[-1]

    yield make
    for r in made:
        r.close()


async def test_bridge_moves_the_mouth_until_the_receiver_finishes(monkeypatch, receiver):
    r = receiver(delay=0.2)
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", r.url)
    mouth, wav = MockMouth(), synthetic_wav(1.0)
    task = asyncio.create_task(
        player_for(None, mouth, MouthConfig(delay_seconds=0, style="continuous"))(wav)
    )
    await asyncio.sleep(0.1)
    assert mouth.running  # Still "playing" on Windows.
    await task
    assert not mouth.running and r.bodies == [wav]


async def test_bridge_error_status_stops_the_mouth(monkeypatch, receiver):
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", receiver(delay=0, status=500).url)
    mouth = MockMouth()
    with pytest.raises(SpeechError):
        await player_for(None, mouth, CONTINUOUS)(synthetic_wav(0.2))
    assert not mouth.running


async def test_bridge_unreachable_stops_the_mouth(monkeypatch, receiver):
    r = receiver()
    url = r.url
    r.close()  # Nothing listening any more.
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", url)
    mouth = MockMouth()
    with pytest.raises(SpeechError):
        await player_for(None, mouth, CONTINUOUS)(synthetic_wav(0.2))
    assert not mouth.running


async def test_bridge_network_timeout_stops_the_mouth(monkeypatch, receiver):
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", receiver(delay=1.0).url)
    monkeypatch.setattr(playback, "WINDOWS_TIMEOUT_SECONDS", 0.1)
    mouth = MockMouth()
    with pytest.raises(SpeechError):
        await player_for(None, mouth, CONTINUOUS)(synthetic_wav(5.0))
    assert not mouth.running


async def test_bridge_cancellation_stops_the_mouth_at_once(monkeypatch, receiver):
    monkeypatch.setenv("WINSTON_WINDOWS_AUDIO_URL", receiver(delay=1.0).url)
    mouth = MockMouth()
    task = asyncio.create_task(player_for(None, mouth, CONTINUOUS)(synthetic_wav(2.0)))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not mouth.running


# ------------------------------------------------------------------ settings and hardware


def test_mouth_is_off_unless_enabled():
    assert isinstance(mouth_from_env({}), NoMouth)
    assert isinstance(mouth_from_env({"WINSTON_MOUTH_ENABLED": "0"}), NoMouth)


def test_settings_are_read_and_checked():
    config = MouthConfig.from_env(
        {"WINSTON_MOUTH_ENABLED": "true", "WINSTON_MOUTH_CHANNEL": "1", "WINSTON_MOUTH_DUTY": "55"}
    )
    assert (config.enabled, config.channels, config.duty, config.hz) == (True, (1,), 55.0, 1000)
    assert config.delay_seconds is None  # Chosen by the playback route.
    both = MouthConfig.from_env(
        {"WINSTON_MOUTH_CHANNEL": "both", "WINSTON_MOUTH_DELAY_SECONDS": "0.3"}
    )
    assert (both.channels, both.delay_seconds) == ((0, 1), 0.3)
    for bad in (
        {"WINSTON_MOUTH_CHANNEL": "2"},
        {"WINSTON_MOUTH_DUTY": "0"},
        {"WINSTON_MOUTH_DELAY_SECONDS": "5"},
    ):
        with pytest.raises(ValueError):
            MouthConfig.from_env(bad)


def test_bad_settings_leave_the_mouth_off(capsys):
    mouth = mouth_from_env({"WINSTON_MOUTH_ENABLED": "1", "WINSTON_MOUTH_CHANNEL": "7"})
    assert isinstance(mouth, NoMouth) and "must be 0, 1 or both" in capsys.readouterr().err


def test_missing_hardware_means_talking_without_the_mouth(capsys):
    def no_hardware(*args):
        raise OSError("no PWM controller")

    mouth = mouth_from_env({"WINSTON_MOUTH_ENABLED": "1"}, hardware=no_hardware)
    assert isinstance(mouth, NoMouth) and "unavailable" in capsys.readouterr().err


class FakePin:
    def __init__(self, gpio):
        self.gpio, self.value, self.closed = gpio, False, False

    def on(self):
        self.value = True

    def off(self):
        self.value = False

    def close(self):
        self.closed = True


class FakePWM:
    def __init__(self, channel, hz):
        self.channel, self.hz, self.duty, self.enabled = channel, hz, None, False

    def start(self, duty):
        self.duty, self.enabled = duty, True

    def change_duty_cycle(self, duty):
        self.duty = duty

    def stop(self):
        self.enabled = False


def fake_board(boards):
    def hardware(forward, reverse, pwm_channel, hz):
        board = {"fwd": FakePin(forward), "rev": FakePin(reverse), "pwm": FakePWM(pwm_channel, hz)}
        boards.append(board)
        return board["fwd"], board["rev"], board["pwm"]

    return hardware


@pytest.mark.parametrize(("channel", "pins"), [(0, (22, 23, 0)), (1, (24, 25, 1))])
def test_l293d_mouth_drives_the_right_pins(channel, pins):
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True, channels=(channel,), duty=70), fake_board(boards))
    [board] = boards
    assert (board["fwd"].gpio, board["rev"].gpio, board["pwm"].channel) == pins
    assert board["pwm"].duty == 0  # Off from the first moment.
    mouth.start()
    assert board["fwd"].value and not board["rev"].value and board["pwm"].duty == 100  # Kick.
    mouth.stop()
    assert board["pwm"].duty == 0 and not board["fwd"].value
    mouth.close()
    assert not board["pwm"].enabled and board["fwd"].closed and board["rev"].closed
    mouth.start()  # Closed: never runs again.
    assert board["pwm"].duty == 0


def test_both_channels_move_and_stop_together():
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True, channels=(0, 1)), fake_board(boards))
    mouth.start()
    assert [b["pwm"].duty for b in boards] == [100, 100]  # Both kick together.
    mouth.stop()
    assert [b["pwm"].duty for b in boards] == [0, 0]
    mouth.close()


def test_a_channel_that_fails_to_open_releases_the_other():
    boards = []
    board = fake_board(boards)

    def second_fails(forward, reverse, pwm_channel, hz):
        if pwm_channel == 1:
            raise OSError("PWM1 missing")
        return board(forward, reverse, pwm_channel, hz)

    with pytest.raises(OSError):
        L293DMouth(MouthConfig(enabled=True, channels=(0, 1)), second_fails)
    assert boards[0]["fwd"].closed and not boards[0]["pwm"].enabled


def test_l293d_stop_and_close_are_safe_to_repeat():
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True), fake_board(boards))
    mouth.stop()
    mouth.stop()
    mouth.close()
    mouth.close()
    assert boards[0]["pwm"].duty == 0


# ------------------------------------------------------------------ words style (lip sync)


def bursts(pattern: list[tuple[float, float]], rate: int = 8000) -> bytes:
    """A WAV of (seconds, loudness 0-1) pieces of a 200 Hz tone; loudness 0 is silence."""
    samples = array("h")
    for seconds, level in pattern:
        for i in range(int(rate * seconds)):
            samples.append(int(level * 12000 * math.sin(2 * math.pi * 200 * i / rate)))
    return pcm_to_wav(samples.tobytes(), rate)


def test_silence_never_opens_the_mouth():
    assert mouth_schedule(decode_wav(synthetic_wav(1.0))) == []


def test_each_word_opens_and_closes_the_mouth():
    words = bursts([(0.2, 0), (0.2, 1), (0.2, 0), (0.2, 1), (0.2, 0), (0.2, 1), (0.2, 0)])
    schedule = mouth_schedule(decode_wav(words))
    assert len(schedule) == 3
    for (opens, closes), word_start in zip(schedule, (0.2, 0.6, 1.0), strict=True):
        assert abs(opens - word_start) <= 0.04 and abs(closes - (word_start + 0.2)) <= 0.04


def test_a_long_sound_is_chopped_so_the_mouth_keeps_moving():
    settings = LipSyncSettings()
    schedule = mouth_schedule(decode_wav(bursts([(1.5, 1)])), settings)
    assert len(schedule) >= 3
    for opens, closes in schedule:
        assert settings.min_open - 1e-9 <= closes - opens <= settings.max_open + 0.03
    for (_, closed), (reopened, _) in zip(schedule, schedule[1:], strict=False):
        assert reopened - closed >= settings.min_closed - 1e-9


def test_a_dip_between_syllables_closes_the_mouth():
    syllables = bursts([(0.2, 0), (0.2, 1), (0.08, 0.3), (0.2, 1), (0.2, 0)])
    assert len(mouth_schedule(decode_wav(syllables))) == 2


def test_quiet_words_still_move_the_mouth_relative_to_the_reply():
    soft = bursts([(0.2, 0), (0.2, 0.15), (0.2, 0), (0.2, 0.15), (0.2, 0)])
    assert len(mouth_schedule(decode_wav(soft))) == 2


async def test_words_style_pulses_the_motor_in_time_with_the_audio(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth, samples = MockMouth(), []
    wav = bursts([(0.1, 0), (0.2, 1), (0.25, 0), (0.2, 1), (0.25, 0)])

    def plays(audio, device):
        start = time.monotonic()
        while time.monotonic() - start < 1.0:
            samples.append((time.monotonic() - start, mouth.running))
            time.sleep(0.01)

    monkeypatch.setattr(playback, "_play_blocking", plays)
    await player_for(None, mouth, MouthConfig(delay_seconds=0))(wav)
    assert mouth.events.count("start") == 2 and not mouth.running

    def running_at(t):
        return min(samples, key=lambda s: abs(s[0] - t))[1]

    assert [running_at(t) for t in (0.05, 0.2, 0.42, 0.65, 0.9)] == [
        False,
        True,
        False,
        True,
        False,
    ]


async def test_words_style_stops_at_once_when_playback_fails_between_words(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    mouth = MockMouth()

    def fails(audio, device):
        time.sleep(0.15)
        raise SpeechError("speaker unplugged")

    monkeypatch.setattr(playback, "_play_blocking", fails)
    wav = bursts([(0.1, 1), (0.1, 0), (0.1, 1), (0.1, 0), (0.3, 1)])
    with pytest.raises(SpeechError):
        await player_for(None, mouth, MouthConfig(delay_seconds=0))(wav)
    starts = mouth.events.count("start")
    await asyncio.sleep(0.5)
    assert mouth.events.count("start") == starts and not mouth.running  # No later pulses.


def test_style_setting():
    assert MouthConfig.from_env({}).style == "words"
    assert MouthConfig.from_env({"WINSTON_MOUTH_STYLE": "continuous"}).style == "continuous"
    with pytest.raises(ValueError):
        MouthConfig.from_env({"WINSTON_MOUTH_STYLE": "dance"})


def test_each_movement_starts_with_a_full_power_kick():
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True, duty=70, kick_seconds=0.05), fake_board(boards))
    mouth.start()
    assert boards[0]["pwm"].duty == 100  # Kick to break the motor free.
    time.sleep(0.15)
    assert boards[0]["pwm"].duty == 70  # Then the normal speed.
    mouth.close()


def test_a_late_kick_timer_never_restarts_a_stopped_motor():
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True, duty=70, kick_seconds=0.05), fake_board(boards))
    mouth.start()
    mouth.stop()
    time.sleep(0.15)
    assert boards[0]["pwm"].duty == 0
    mouth.close()


def test_no_kick_when_turned_off():
    boards = []
    mouth = L293DMouth(MouthConfig(enabled=True, duty=70, kick_seconds=0), fake_board(boards))
    mouth.start()
    assert boards[0]["pwm"].duty == 70
    mouth.close()


def test_movement_length_settings():
    config = MouthConfig.from_env(
        {"WINSTON_MOUTH_MIN_OPEN_SECONDS": "0.3", "WINSTON_MOUTH_MAX_OPEN_SECONDS": "0.6"}
    )
    assert (config.min_open, config.max_open, config.min_closed) == (0.3, 0.6, 0.1)
    with pytest.raises(ValueError):
        MouthConfig.from_env({"WINSTON_MOUTH_MIN_OPEN_SECONDS": "0.8"})  # Above the max.


async def test_longer_movement_settings_reach_the_schedule(monkeypatch):
    monkeypatch.delenv("WINSTON_WINDOWS_AUDIO_URL", raising=False)
    monkeypatch.setattr(playback, "_play_blocking", lambda audio, device: time.sleep(0.05))
    seen = []
    monkeypatch.setattr(
        playback, "mouth_schedule", lambda audio, settings: seen.append(settings) or []
    )
    config = MouthConfig(min_open=0.3, max_open=0.6, min_closed=0.2)
    await player_for(None, MockMouth(), config)(synthetic_wav(0.1))
    assert (seen[0].min_open, seen[0].max_open, seen[0].min_closed) == (0.3, 0.6, 0.2)
