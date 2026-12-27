"""Reply TTS for nodes, following the ``phone_tts.py`` discipline.

Mirrors ``vesper-voice/server/src/vesper_voice/phone_tts.py``. Per Kevin's Q1 decision it uses
the phone brain's ElevenLabs voice (``VESPER_PHONE_TTS_VOICE_ID``):

* ElevenLabs ``eleven_flash_v2_5``, ``output_format=mp3_22050_32``, a 4 s hard timeout, and
  input capped at 500 chars (cut at a word boundary, plus ``...``);
* :class:`AudioCache`: an in-memory LRU keyed by ``sha256(voice|model|text)``, bounded in
  entries and bytes, with in-flight de-duplication of identical texts;
* :class:`AudioStore`: capability ids (``secrets.token_urlsafe(18)``, 144 bits) mapped to MP3
  bytes, with a 10-minute TTL, at most 512 ids and 64 MiB of clip bytes. **Memory only, never
  on disk.** Unlike the
  phone door, the ``GET /audio`` route is *also* bearer-gated, because the firmware can send
  headers;
* ``VESPER_NODE_TTS=off`` is the kill switch. Any failure means ``audio_url`` is null and the
  turn still succeeds.

Shared library (stackchan-vesper task 04a): synthesis, truncation, the cache and the 4 s
timeout live in the pinned ``vesper_node_kit.tts`` (shared with the StackChan shim);
:class:`NodeTTS` runs it under the node's logger (``vesper_node.tts``) and adds the node-only
capability-id :class:`AudioStore` behind ``GET /audio``.

Logs carry sizes, timings, cache hits, and at most the last 4 chars of an audio id. They never
carry the reply text, a full id, or the API key.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from vesper_node_kit.tts import (
    DEFAULT_MODEL,
    ELEVENLABS_BASE_URL,
    ELLIPSIS,
    MAX_AUDIO_BYTES,
    MAX_CACHE_BYTES,
    MAX_CACHE_ENTRIES,
    MAX_TTS_CHARS,
    OUTPUT_FORMAT,
    TTS_TIMEOUT_S,
    AudioCache,
    ElevenLabsTTS,
    TTSError,
    cache_key,
    synthesize_once,
    truncate_for_tts,
)

__all__ = [
    "AUDIO_ID_BYTES",
    "AUDIO_ID_RE",
    "AUDIO_TTL_S",
    "DEFAULT_MODEL",
    "ELEVENLABS_BASE_URL",
    "ELLIPSIS",
    "MAX_AUDIO_BYTES",
    "MAX_AUDIO_IDS",
    "MAX_CACHE_BYTES",
    "MAX_CACHE_ENTRIES",
    "MAX_STORE_BYTES",
    "MAX_TTS_CHARS",
    "OUTPUT_FORMAT",
    "TTS_TIMEOUT_S",
    "AudioCache",
    "AudioStore",
    "NodeTTS",
    "TTSError",
    "cache_key",
    "id_tail",
    "synthesize_once",
    "truncate_for_tts",
]

log = logging.getLogger("vesper_node.tts")

AUDIO_TTL_S = 10 * 60
MAX_AUDIO_IDS = 512
MAX_STORE_BYTES = 64 * 1024 * 1024
AUDIO_ID_BYTES = 18  # -> 24 url-safe chars, 144 bits
AUDIO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{22,64}$")


def id_tail(audio_id: str) -> str:
    return audio_id[-4:]


@dataclass
class _Clip:
    audio: bytes
    expires: float


class AudioStore:
    def __init__(
        self,
        *,
        ttl_s: float = AUDIO_TTL_S,
        max_ids: int = MAX_AUDIO_IDS,
        max_bytes: int = MAX_STORE_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_ids = max_ids
        self._max_bytes = max_bytes
        self._clock = clock
        self._clips: dict[str, _Clip] = {}
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._clips)

    def sweep(self) -> None:
        now = self._clock()
        for aid in [k for k, c in self._clips.items() if c.expires <= now]:
            self._bytes -= len(self._clips.pop(aid).audio)

    @property
    def total_bytes(self) -> int:
        return self._bytes

    def mint(self, audio: bytes) -> str | None:
        """New id, or ``None`` when full by count or bytes (an id stays live for its TTL)."""
        self.sweep()
        if len(self._clips) >= self._max_ids or self._bytes + len(audio) > self._max_bytes:
            return None
        audio_id = secrets.token_urlsafe(AUDIO_ID_BYTES)
        self._clips[audio_id] = _Clip(audio, self._clock() + self._ttl_s)
        self._bytes += len(audio)
        return audio_id

    def get(self, audio_id: str) -> bytes | None:
        if not AUDIO_ID_RE.fullmatch(audio_id):
            return None
        self.sweep()
        clip = self._clips.get(audio_id)
        return clip.audio if clip is not None else None


class NodeTTS(ElevenLabsTTS):
    """Synthesis + cache (kit) + capability-id hosting (node) for node replies."""

    def __init__(
        self,
        *,
        api_key: str | None,
        voice_id: str | None,
        enabled: bool,
        model: str = DEFAULT_MODEL,
        timeout_s: float = TTS_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            api_key=api_key,
            voice_id=voice_id,
            enabled=enabled,
            model=model,
            timeout_s=timeout_s,
            transport=transport,
            logger=log,
        )
        self.store = AudioStore(clock=clock)

    async def mint(self, text: str, *, node: str = "-") -> tuple[str, int] | None:
        """``(audio_id, n_bytes)`` for ``text``, or ``None`` (disabled / failed / store full)."""
        audio = await self.synthesize(text, node=node)
        if audio is None:
            return None
        audio_id = self.store.mint(audio)
        if audio_id is None:
            log.warning("tts: node=%s audio store full", node)
            return None
        return audio_id, len(audio)

    def audio(self, audio_id: str) -> bytes | None:
        return self.store.get(audio_id)
