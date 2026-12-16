"""Bare volume follow-ups ("a little more down") right after a volume command (D-030)."""

import pytest

from device.audio.volume import DOWN, UP, VolumeListener, follow_up_command


@pytest.mark.parametrize(
    ("heard", "expected"),
    [
        ("A little more down.", DOWN),
        ("More up.", UP),
        ("Up a bit more please", UP),
        ("Down", DOWN),
        ("Louder", UP),
        ("A little bit lower.", DOWN),
        ("Up and down", None),
        ("Tell me a joke", None),
        ("Why is the sky up there?", None),
        ("", None),
    ],
)
def test_follow_up_words(heard, expected):
    assert follow_up_command(heard) == expected


def test_follow_up_counts_only_right_after_a_volume_command():
    listener = VolumeListener(window=30)
    assert listener.direction("A little more down.", now=0) is None  # Nothing before it.
    assert listener.direction("Turn volume down.", now=10) == DOWN
    assert listener.direction("A little more down.", now=25) == DOWN
    assert listener.direction("Up a bit.", now=40) == UP  # Each command restarts the window.
    assert listener.direction("Down.", now=200) is None  # Too long after.


def test_any_other_turn_ends_the_follow_up_window():
    listener = VolumeListener(window=30)
    assert listener.direction("Turn volume up.", now=0) == UP
    assert listener.direction("Tell me a joke.", now=5) is None
    assert listener.direction("Up.", now=8) is None
