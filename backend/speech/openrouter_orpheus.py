"""OpenRouter Orpheus 3B text-to-speech: Winston's backup voice when Groq's voice is unavailable
(D-028; D-003: adult developer testing only).

Groq's free tier caps Orpheus at a few thousand characters a day. When Groq refuses (for
example HTTP 429), the simulator falls back to this voice instead of the robotic system voice.
Troy is a Groq-only voice, so the backup is a similar Orpheus voice (leo, dan or zac).

Only validated reply text or a predefined template reaches this adapter (invariant 4). Replies
are split at sentence boundaries, never changing or dropping words. No vocal direction is sent:
Orpheus 3B has none, and generated text never steers the voice. Requests ask OpenRouter to route
only to providers that do not collect data. Errors carry status codes only.
"""

import asyncio
import os
import struct
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

import httpx

from backend.speech.base import SpeechError
from backend.speech.groq_orpheus import split_for_speech

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# Measured 2026-12-12: OpenRouter's Orpheus 3B stops after about 7 s of audio and drops the rest
# of the text, mid-word. 70 characters is about 5 s of speech, safely under that.
MAX_INPUT_CHARS = 70
VOICES = ("tara", "leah", "jess", "leo", "dan", "mia", "zac")


@dataclass(frozen=True)
class OpenRouterVoiceConfig:
    api_key: str = field(repr=False)
    tts_model: str = "canopylabs/orpheus-3b-0.1-ft"
    voice: str = "leo"
    sample_rate: int = 24000  # Raw PCM from Orpheus is 16-bit mono at 24 kHz.
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "OpenRouterVoiceConfig":
        if not env.get("OPENROUTER_API_KEY"):
            raise ValueError("missing settings: OPENROUTER_API_KEY")
        defaults = cls(api_key="unused")
        return cls(
            api_key=env["OPENROUTER_API_KEY"],
            tts_model=env.get("OPENROUTER_TTS_MODEL") or defaults.tts_model,
            voice=env.get("OPENROUTER_TTS_VOICE") or defaults.voice,
            sample_rate=int(env.get("OPENROUTER_TTS_SAMPLE_RATE") or defaults.sample_rate),
        )

    @classmethod
    def from_env_if_set(cls, env: Mapping[str, str] = os.environ) -> "OpenRouterVoiceConfig | None":
        """The config when OPENROUTER_API_KEY is set; None means no OpenRouter backup voice."""
        return cls.from_env(env) if env.get("OPENROUTER_API_KEY") else None


WAV_HEADER_BYTES = 44


def pcm16_mono_wav(pcm: bytes, rate: int) -> bytes:
    pcm = pcm[: len(pcm) - len(pcm) % 2]
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        rate,
        rate * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


class OpenRouterOrpheus:
    def __init__(self, config: OpenRouterVoiceConfig, http: httpx.AsyncClient | None = None):
        self._config = config
        self._http = http or httpx.AsyncClient(base_url=OPENROUTER_BASE_URL)

    @property
    def chunk_limit(self) -> int:
        return MAX_INPUT_CHARS

    @property
    def sample_rate(self) -> int:
        return self._config.sample_rate

    async def aclose(self) -> None:
        await self._http.aclose()

    async def synthesize(self, text: str) -> bytes:
        """Return WAV audio for one chunk of at most `chunk_limit` characters."""
        if not text or len(text) > self.chunk_limit:
            raise SpeechError("tts input empty or too long")
        try:
            response = await self._http.post(
                "/audio/speech",
                json={
                    "model": self._config.tts_model,
                    "voice": self._config.voice,
                    "input": text,
                    "response_format": "pcm",
                    "provider": {"data_collection": "deny"},
                },
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                timeout=self._config.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise SpeechError(f"openrouter tts request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SpeechError(f"openrouter tts http {response.status_code}")
        if len(response.content) < 2:
            raise SpeechError("openrouter tts returned no audio")
        return pcm16_mono_wav(response.content, self._config.sample_rate)


Player = Callable[[bytes], Awaitable[None]]


class OpenRouterVoiceSpeaker:
    """Speaks text with OpenRouter Orpheus. All chunks are synthesized before any is played, so
    a failure leaves nothing half-said and the next backup voice can say the whole reply. The
    chunks are joined into one clip, so sentences flow without gaps and the mouth follows the
    whole reply."""

    def __init__(self, tts: OpenRouterOrpheus, player: Player) -> None:
        self._tts = tts
        self._player = player

    async def speak(self, text: str) -> None:
        chunks = split_for_speech(text, self._tts.chunk_limit)
        clips = await asyncio.gather(*(self._tts.synthesize(c) for c in chunks))
        pcm = b"".join(clip[WAV_HEADER_BYTES:] for clip in clips)
        await self._player(pcm16_mono_wav(pcm, self._tts.sample_rate))
