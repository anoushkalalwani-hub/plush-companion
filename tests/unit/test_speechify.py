"""Speechify voice adapter (D-031). A mock HTTP transport; no network, no sound."""

import json

import httpx
import pytest

from backend.speech.base import SpeechError
from backend.speech.speechify import (
    SpeechifySpeaker,
    SpeechifyTTS,
    SpeechifyVoiceConfig,
    plain_text,
)

PCM = b"\x01\x00\x02\x00" * 480


def _tts(handler, **config) -> SpeechifyTTS:
    http = httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    )
    return SpeechifyTTS(SpeechifyVoiceConfig(api_key="sk_test", **config), http=http)


def _ok(seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["accept"] = request.headers.get("accept")
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.read())
        return httpx.Response(
            200, headers={"content-type": "audio/L16;rate=48000;channels=1"}, content=PCM
        )

    return handler


async def test_streams_raw_pcm_at_the_speaker_rate_and_wraps_it_as_wav():
    seen = {}
    tts = _tts(_ok(seen))
    wav = await tts.synthesize("Woof woof! Hello there.")
    assert seen["path"] == "/v1/audio/stream"
    assert seen["accept"] == "audio/pcm"
    assert seen["auth"] == "Bearer sk_test"
    body = seen["body"]
    assert body["input"] == "Woof woof! Hello there."
    assert body["voice_id"] == "george" and body["model"] == "simba-3.2"
    assert body["output_format"] == "pcm_48000"
    assert body["options"]["text_normalization"] is True
    assert wav[:4] == b"RIFF" and int.from_bytes(wav[24:28], "little") == 48000
    assert wav[44:] == PCM
    await tts.aclose()


async def test_generated_text_cannot_become_ssml():
    seen = {}
    tts = _tts(_ok(seen))
    await tts.synthesize('<speak><prosody rate="x-slow">hi</prosody></speak>')
    assert "<" not in seen["body"]["input"] and ">" not in seen["body"]["input"]
    await tts.aclose()


@pytest.mark.parametrize("status", [400, 401, 402, 429, 500])
async def test_http_errors_carry_the_status_only(status):
    tts = _tts(lambda request: httpx.Response(status, text="secret words in the body"))
    with pytest.raises(SpeechError) as info:
        await tts.synthesize("Hello.")
    assert str(info.value) == f"speechify tts http {status}"
    await tts.aclose()


async def test_non_audio_or_empty_replies_are_errors():
    tts = _tts(
        lambda r: httpx.Response(200, headers={"content-type": "application/json"}, text="{}")
    )
    with pytest.raises(SpeechError):
        await tts.synthesize("Hello.")
    tts = _tts(lambda r: httpx.Response(200, headers={"content-type": "audio/L16"}, content=b""))
    with pytest.raises(SpeechError):
        await tts.synthesize("Hello.")


async def test_network_failure_is_a_speech_error():
    def fails(request):
        raise httpx.ConnectError("offline")

    with pytest.raises(SpeechError, match="ConnectError"):
        await _tts(fails).synthesize("Hello.")


async def test_empty_text_is_refused_before_any_request():
    calls = []
    tts = _tts(lambda r: calls.append(r) or httpx.Response(500))
    with pytest.raises(SpeechError):
        await tts.synthesize("  <> ")
    assert calls == []


async def test_speaker_plays_the_whole_clip_once():
    played = []

    async def player(wav: bytes) -> None:
        played.append(wav)

    await SpeechifySpeaker(_tts(_ok({})), player).speak("Hi there.")
    assert len(played) == 1 and played[0][44:] == PCM


def test_config_from_env_and_the_key_stays_out_of_repr():
    config = SpeechifyVoiceConfig.from_env(
        {"SPEECHIFY_API_KEY": "sk_secret", "SPEECHIFY_TTS_VOICE": "carter"}
    )
    assert config.voice == "carter" and config.sample_rate == 48000
    assert "sk_secret" not in repr(config)
    with pytest.raises(ValueError):
        SpeechifyVoiceConfig.from_env({})
    with pytest.raises(ValueError):
        SpeechifyVoiceConfig.from_env(
            {"SPEECHIFY_API_KEY": "k", "SPEECHIFY_TTS_SAMPLE_RATE": "8000"}
        )


def test_plain_text_keeps_the_words():
    assert plain_text("I like 3 < 5 and cats > dogs!") == "I like 3   5 and cats   dogs!"
