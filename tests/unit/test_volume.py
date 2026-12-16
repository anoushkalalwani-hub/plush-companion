"""Spoken volume commands (D-030). A fake amixer; no sound card, no network."""

import re

import pytest

from device.audio.volume import (
    DOWN,
    UP,
    Volume,
    card_for,
    confirmation_wav,
    volume_command,
    volume_from_env,
)
from device.simulator.chat import Turn, voice_turn

CARDS = """\
 0 [vc4hdmi        ]: vc4-hdmi - vc4-hdmi
                      vc4-hdmi
 1 [Device         ]: USB-Audio - USB PnP Sound Device
                      C-Media Electronics Inc. USB PnP Sound Device at usb-3f980000.usb-1.2
 2 [Device_1       ]: USB-Audio - USB2.0 Device
                      Generic USB2.0 Device at usb-3f980000.usb-1.1.2, full speed
"""


class FakeMixer:
    def __init__(self, percent: int) -> None:
        self.percent = percent
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[-1] == "scontrols":
            return "Simple mixer control 'PCM',0\n"
        if "sset" in args:
            self.percent = int(args[-1].rstrip("%"))
            return ""
        return f"  Mono: Playback {self.percent} [{self.percent}%] [on]\n"


@pytest.mark.parametrize(
    "heard",
    [
        "Increase volume.",
        "increase the volume",
        "Volume up!",
        "Louder.",
        "Winston, louder please.",
        "Can you turn it up?",
        "Turn the volume up, Winston.",
        "Can you increase the volume by 10%?",
        "Increase the volume by ten percent.",
        "Winston, can you make it louder?",
        "A little louder please.",
        "Turn it up a bit.",
        "Could you turn up your volume?",
        "Turn volume up.",
        "Adjust volume up.",
        "Turn the sound up please.",
        "Speak louder.",
        "Raise your voice a little.",
    ],
)
def test_up_commands(heard):
    assert volume_command(heard) == UP


@pytest.mark.parametrize(
    "heard",
    [
        "Decrease volume.",
        "Quieter, please.",
        "Volume down",
        "turn it down",
        "Can you lower the volume by 20%?",
        "A bit quieter.",
        "Adjust volume down a little bit.",
        "Turn volume down.",
        "Lower the sound.",
    ],
)
def test_down_commands(heard):
    assert volume_command(heard) == DOWN


@pytest.mark.parametrize(
    "heard",
    [
        "Why is the music louder at night?",
        "Can you sing louder than a lion?",
        "My brother is quieter than me.",
        "What is volume in math?",
        "",
        "Winston",
        "Can you make the dog louder in the story?",
        "Turn it up to eleven and tell me a joke.",
        "What does volume mean?",
        "Louder, I can't hear you.",
        "Up",
        "Turn the volume up and down.",
        "Can you turn up the music in the story?",
        "Increased sound, I can't hear you.",
    ],
)
def test_other_sentences_are_not_commands(heard):
    assert volume_command(heard) is None


def test_card_is_found_by_the_output_device_name():
    assert card_for("USB2.0", CARDS) == "2"
    assert card_for("PnP", CARDS) == "1"
    assert card_for("", CARDS) is None
    assert card_for("Bluetooth", CARDS) is None


def test_steps_and_limits():
    mixer = FakeMixer(55)
    volume = Volume("2", "PCM", step=10, maximum=90, run=mixer)
    assert volume.change(UP) == (55, 65)
    assert volume.change(DOWN) == (65, 55)
    mixer.percent = 85
    assert volume.change(UP) == (85, 90)
    assert volume.change(UP) == (90, 90)  # Ceiling: no further.
    mixer.percent = 25
    assert volume.change(DOWN) == (25, 20)
    assert volume.change(DOWN) == (20, 20)  # Floor: Winston can still be heard.


def test_only_the_speaker_card_is_touched(tmp_path):
    cards = tmp_path / "cards"
    cards.write_text(CARDS)
    mixer = FakeMixer(50)
    volume = volume_from_env({"AUDIO_OUTPUT_DEVICE": "USB2.0"}, run=mixer, cards_path=str(cards))
    assert volume is not None
    volume.change(UP)
    assert all(call[:3] == ["amixer", "-c", "2"] for call in mixer.calls)


def test_no_local_speaker_means_no_volume_control(tmp_path):
    cards = tmp_path / "cards"
    cards.write_text(CARDS)
    assert volume_from_env({}, run=FakeMixer(50), cards_path=str(cards)) is None
    assert volume_from_env({"AUDIO_OUTPUT_DEVICE": "USB2.0"}, cards_path="/nonexistent") is None


def test_beeps_are_short_wavs():
    for wav in (confirmation_wav(UP), confirmation_wav(DOWN), confirmation_wav(UP, False)):
        assert wav[:4] == b"RIFF" and len(wav) < 24000 * 2


class FakeSTT:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, wav: bytes) -> str:
        return self.text


class NeverManager:
    async def handle_message(self, session, text):
        raise AssertionError("a volume command must not reach the pipeline")


class NeverSpeaker:
    async def speak(self, text: str) -> None:
        raise AssertionError("nothing is spoken for a volume command")


async def _command(heard: str):
    if volume_command(heard) is None:
        return None
    return Turn(heard=heard, reply=None, source=None, note="volume 55% -> 65%")


async def test_a_command_never_reaches_the_pipeline_or_the_voice():
    turn = await voice_turn(
        b"", FakeSTT("Louder, please."), NeverManager(), None, NeverSpeaker(), command=_command
    )
    assert turn.reply is None and re.search(r"volume \d+% -> \d+%", turn.note)
    assert "speech_to_text" in turn.timings_ms


async def test_a_sentence_with_louder_still_goes_to_the_pipeline():
    seen = []

    class Manager:
        async def handle_message(self, session, text):
            seen.append(text)
            from backend.conversation.manager import FALLBACK_REPLY

            return FALLBACK_REPLY

    class Speaker:
        async def speak(self, text: str) -> None:
            pass

    await voice_turn(
        b"",
        FakeSTT("Can you sing louder than a lion?"),
        Manager(),
        None,
        Speaker(),
        command=_command,
    )
    assert seen == ["Can you sing louder than a lion?"]


def test_level_is_remembered_and_restored(tmp_path):
    saved = tmp_path / "winston" / "volume"
    mixer = FakeMixer(50)
    volume = Volume("2", "PCM", step=10, maximum=90, run=mixer, saved=saved)
    assert volume.restore() is None  # Nothing chosen yet: the speaker is left alone.
    assert mixer.percent == 50
    volume.change(UP)
    assert saved.read_text().strip() == "60"
    mixer.percent = 40  # The speaker came back at its own default after a restart.
    assert volume.restore() == 60
    assert mixer.percent == 60


def test_restored_level_stays_within_limits(tmp_path):
    saved = tmp_path / "volume"
    for written, expected in (("100", 90), ("5", 20)):
        saved.write_text(written)
        mixer = FakeMixer(50)
        assert Volume("2", "PCM", maximum=90, run=mixer, saved=saved).restore() == expected
        assert mixer.percent == expected
    saved.write_text("loud")
    assert Volume("2", "PCM", run=FakeMixer(50), saved=saved).restore() is None
