"""OpenRouter Orpheus backup voice against simulated HTTP, and the voice fallback chain (D-028).

No network, no sound.
"""

import json

import httpx
import pytest

from backend.speech.base import SpeechError
from backend.speech.openrouter_orpheus import (
    MAX_INPUT_CHARS,
    OpenRouterOrpheus,
    OpenRouterVoiceConfig,
    OpenRouterVoiceSpeaker,
)
from device.audio.playback import decode_wav
from device.simulator.voices import FallbackSpeaker

CONFIG = OpenRouterVoiceConfig(api_key="test-key", voice="leo")
PCM = b"\x01\x00\x02\x00" * 100


def _tts(handler, config=CONFIG) -> OpenRouterOrpheus:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test/api/v1"
    )
    return OpenRouterOrpheus(config, http=http)


async def test_request_asks_for_raw_audio_from_no_data_collection_providers():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=PCM)

    tts = _tts(handler)
    await tts.synthesize("Woof! Hello.")
    request = seen[0]
    body = json.loads(request.content)
    assert request.url.path == "/api/v1/audio/speech"
    assert request.headers["Authorization"] == "Bearer test-key"
    assert body == {
        "model": "canopylabs/orpheus-3b-0.1-ft",
        "voice": "leo",
        "input": "Woof! Hello.",  # Exactly the validated text: no direction, nothing added.
        "response_format": "pcm",
        "provider": {"data_collection": "deny"},
    }


async def test_raw_audio_becomes_a_playable_wav():
    tts = _tts(lambda request: httpx.Response(200, content=PCM))
    audio = decode_wav(await tts.synthesize("Woof!"))
    assert (audio.sample_rate, audio.channels, audio.sample_width) == (24000, 1, 2)
    assert audio.pcm == PCM


@pytest.mark.parametrize("status", [400, 401, 402, 429, 500])
async def test_http_errors_are_speech_errors_with_the_status_only(status):
    tts = _tts(lambda request: httpx.Response(status, json={"error": {"message": "secret"}}))
    with pytest.raises(SpeechError) as raised:
        await tts.synthesize("Woof!")
    assert str(raised.value) == f"openrouter tts http {status}"


async def test_network_failure_is_a_speech_error():
    def handler(request):
        raise httpx.ConnectError("offline")

    with pytest.raises(SpeechError, match="ConnectError"):
        await _tts(handler).synthesize("Woof!")


async def test_empty_audio_is_an_error():
    with pytest.raises(SpeechError, match="no audio"):
        await _tts(lambda request: httpx.Response(200, content=b"")).synthesize("Woof!")


async def test_overlong_or_empty_input_is_refused_before_any_request():
    calls = []
    tts = _tts(lambda request: calls.append(request) or httpx.Response(200, content=PCM))
    for text in ("", "a" * (MAX_INPUT_CHARS + 1)):
        with pytest.raises(SpeechError):
            await tts.synthesize(text)
    assert calls == []


async def test_long_reply_is_split_synthesized_first_then_played_as_one_clip():
    inputs, played = [], []

    def handler(request):
        inputs.append(json.loads(request.content)["input"])
        return httpx.Response(200, content=PCM)

    async def player(wav):
        played.append(wav)

    reply = " ".join(f"Sentence number {i} is here." for i in range(20))
    await OpenRouterVoiceSpeaker(_tts(handler), player).speak(reply)
    assert " ".join(inputs).split() == reply.split()
    assert all(len(text) <= MAX_INPUT_CHARS for text in inputs)
    assert len(inputs) > 1
    # One clip with every chunk's audio, in order: no gaps, and the mouth follows all of it.
    [wav] = played
    assert decode_wav(wav).pcm == PCM * len(inputs)


def test_chunks_stay_short_enough_for_orpheus_3b():
    """Longer requests were cut off after about 7 s of audio (measured 2026-12-12)."""
    assert MAX_INPUT_CHARS <= 80


async def test_one_failed_chunk_plays_nothing():
    played = []

    def handler(request):
        text = json.loads(request.content)["input"]
        return httpx.Response(500 if "13" in text else 200, content=PCM)

    async def player(wav):
        played.append(wav)

    reply = " ".join(f"Sentence number {i} is here." for i in range(20))
    with pytest.raises(SpeechError):
        await OpenRouterVoiceSpeaker(_tts(handler), player).speak(reply)
    assert played == []


def test_config_from_env():
    assert OpenRouterVoiceConfig.from_env_if_set({}) is None
    config = OpenRouterVoiceConfig.from_env_if_set(
        {"OPENROUTER_API_KEY": "k", "OPENROUTER_TTS_VOICE": "zac"}
    )
    assert (config.voice, config.tts_model, config.sample_rate) == (
        "zac",
        "canopylabs/orpheus-3b-0.1-ft",
        24000,
    )
    assert "k" not in repr(config)  # The key never shows up in logs or errors.
    with pytest.raises(ValueError):
        OpenRouterVoiceConfig.from_env({})


class Voice:
    def __init__(self, name, error=None):
        self.name, self.error, self.spoken = name, error, []

    async def speak(self, text):
        if self.error:
            raise self.error
        self.spoken.append(text)


async def test_groq_limit_falls_back_to_openrouter_then_the_system_voice(capsys):
    groq = Voice("groq", SpeechError("groq tts http 429"))
    openrouter, system = Voice("openrouter"), Voice("system")
    speaker = FallbackSpeaker(groq, FallbackSpeaker(openrouter, system))
    await speaker.speak("Woof! Hello.")
    assert openrouter.spoken == ["Woof! Hello."] and system.spoken == []
    assert "429" in capsys.readouterr().out

    openrouter.error = SpeechError("openrouter tts http 402")
    await speaker.speak("Woof again.")
    assert system.spoken == ["Woof again."]
