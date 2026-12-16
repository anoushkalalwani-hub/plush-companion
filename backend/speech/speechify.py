"""Speechify text-to-speech: Winston's voice (D-031; D-003: adult developer testing only).

Uses the streaming endpoint with raw 16-bit PCM, because it is much faster than the JSON one on a
slow link (measured on the Pi over a phone hotspot, 2026-12-15: about 0.7-1.2 s for 8 s of speech,
against 1.3-1.8 s). The whole reply is collected before anything plays, so a failure leaves
nothing half-said and the mouth can follow the whole clip. The audio is requested at the speaker's
own rate (48 kHz by default), so nothing has to be resampled on the Pi.

Only validated reply text or a predefined template reaches this adapter (invariant 4). The text is
sent as plain text: angle brackets are replaced by spaces so generated text can never be read as
SSML markup and steer the voice. Errors carry status codes only, and the key never appears in a
repr.
"""

import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

import httpx

from backend.speech.base import SpeechError
from backend.speech.openrouter_orpheus import pcm16_mono_wav

SPEECHIFY_BASE_URL = "https://api.speechify.ai"
MAX_INPUT_CHARS = 2000
SAMPLE_RATES = (16000, 22050, 24000, 44100, 48000)


@dataclass(frozen=True)
class SpeechifyVoiceConfig:
    api_key: str = field(repr=False)
    voice: str = "george"
    model: str = "simba-3.2"  # Speechify's English model.
    sample_rate: int = 48000
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "SpeechifyVoiceConfig":
        if not env.get("SPEECHIFY_API_KEY"):
            raise ValueError("missing settings: SPEECHIFY_API_KEY")
        defaults = cls(api_key="unused")
        rate = int(env.get("SPEECHIFY_TTS_SAMPLE_RATE") or defaults.sample_rate)
        if rate not in SAMPLE_RATES:
            raise ValueError(f"SPEECHIFY_TTS_SAMPLE_RATE must be one of {SAMPLE_RATES}")
        return cls(
            api_key=env["SPEECHIFY_API_KEY"],
            voice=env.get("SPEECHIFY_TTS_VOICE") or defaults.voice,
            model=env.get("SPEECHIFY_TTS_MODEL") or defaults.model,
            sample_rate=rate,
        )


def plain_text(text: str) -> str:
    """The reply as plain text: no character can open SSML markup."""
    return text.replace("<", " ").replace(">", " ").strip()


class SpeechifyTTS:
    def __init__(self, config: SpeechifyVoiceConfig, http: httpx.AsyncClient | None = None):
        self._config = config
        self._http = http or httpx.AsyncClient(base_url=SPEECHIFY_BASE_URL)

    @property
    def sample_rate(self) -> int:
        return self._config.sample_rate

    async def aclose(self) -> None:
        await self._http.aclose()

    async def synthesize(self, text: str) -> bytes:
        """Return WAV audio (16-bit mono) for the whole text."""
        text = plain_text(text)
        if not text or len(text) > MAX_INPUT_CHARS:
            raise SpeechError("tts input empty or too long")
        pcm = bytearray()
        try:
            async with self._http.stream(
                "POST",
                "/v1/audio/stream",
                json={
                    "input": text,
                    "voice_id": self._config.voice,
                    "model": self._config.model,
                    "output_format": f"pcm_{self._config.sample_rate}",
                    "options": {"text_normalization": True, "loudness_normalization": True},
                },
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Accept": "audio/pcm",
                },
                timeout=self._config.timeout_seconds,
            ) as response:
                if response.status_code != 200:
                    raise SpeechError(f"speechify tts http {response.status_code}")
                kind = response.headers.get("content-type", "").lower()
                if not kind.startswith("audio/l16"):
                    raise SpeechError("speechify tts returned no pcm audio")
                async for chunk in response.aiter_bytes():
                    pcm.extend(chunk)
        except httpx.HTTPError as exc:
            raise SpeechError(f"speechify tts request failed: {type(exc).__name__}") from None
        if len(pcm) < 2:
            raise SpeechError("speechify tts returned no audio")
        return pcm16_mono_wav(bytes(pcm), self._config.sample_rate)


Player = Callable[[bytes], Awaitable[None]]


class SpeechifySpeaker:
    """Speaks text with Speechify: the whole clip is fetched first, then played."""

    def __init__(self, tts: SpeechifyTTS, player: Player) -> None:
        self._tts = tts
        self._player = player

    async def speak(self, text: str) -> None:
        await self._player(await self._tts.synthesize(text))
