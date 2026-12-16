"""Listening start/stop blips (D-029): short, distinct, and never break a turn."""

import ast
from pathlib import Path

from device.audio.cues import CUE_RATE, listen_start_wav, listen_stop_wav, play_cue
from device.audio.playback import decode_wav


def test_blips_are_short_wavs_at_the_speaker_rate():
    for wav in (listen_start_wav(), listen_stop_wav()):
        audio = decode_wav(wav)
        assert audio.sample_rate == CUE_RATE == 48000
        assert len(audio.pcm) / 2 / audio.sample_rate < 0.3


def test_start_and_stop_blips_sound_different():
    assert listen_start_wav() != listen_stop_wav()


async def test_a_failing_speaker_never_breaks_a_turn():
    async def broken(wav: bytes) -> None:
        raise RuntimeError("speaker unplugged")

    await play_cue(broken, listen_start_wav())


async def test_play_cue_waits_for_the_blip():
    played = []

    async def player(wav: bytes) -> None:
        played.append(wav)

    await play_cue(player, listen_stop_wav())
    assert played == [listen_stop_wav()]


def test_the_volume_handler_is_never_the_typed_line():
    """Regression: the Enter path stored its typed line in `command`, the volume handler's name."""
    source = Path("device/simulator/__main__.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword) and node.arg == "command":
            assert isinstance(node.value, ast.Name) and node.value.id == "device_command"


def test_voice_turns_play_no_thinking_chime_after_the_stop_blip():
    """Releasing the button gives one sound, not the stop blip and then the chime."""
    source = Path("device/simulator/__main__.py").read_text(encoding="utf-8")
    assert source.count("await play_thinking_cue(play)") == 1  # typed mode only
