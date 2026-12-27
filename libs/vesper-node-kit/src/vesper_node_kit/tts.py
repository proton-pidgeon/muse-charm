"""ElevenLabs reply TTS discipline shared by node bodies (extracted from ``vesper_node/tts.py``).

* ElevenLabs ``eleven_flash_v2_5``, ``output_format=mp3_22050_32`` by default, a 4 s hard
  timeout, and input capped at 500 chars (cut at a word boundary, plus ``...``);
* :class:`AudioCache`: an in-memory LRU keyed by ``sha256(voice|model|text)``, bounded in
  entries and bytes, with in-flight de-duplication of identical texts;
* any failure is ``None``: :meth:`ElevenLabsTTS.synthesize` never raises;
* no redirects; one HTTP call per uncached text, never retried.

``output_format``, ``accept`` and ``max_audio_bytes`` are parameters (defaults = the node's
values) so a body that needs PCM (the StackChan shim re-encodes to Opus) uses the same code.

Logs carry sizes, timings and cache hits. They never carry the text or the API key.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict

import httpx

__all__ = [
    "DEFAULT_MODEL",
    "ELEVENLABS_BASE_URL",
    "ELLIPSIS",
    "MAX_AUDIO_BYTES",
    "MAX_CACHE_BYTES",
    "MAX_CACHE_ENTRIES",
    "MAX_TTS_CHARS",
    "OUTPUT_FORMAT",
    "TTS_TIMEOUT_S",
    "AudioCache",
    "ElevenLabsTTS",
    "TTSError",
    "cache_key",
    "synthesize_once",
    "truncate_for_tts",
]

ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"
DEFAULT_MODEL = "eleven_flash_v2_5"
OUTPUT_FORMAT = "mp3_22050_32"
TTS_TIMEOUT_S = 4.0
MAX_TTS_CHARS = 500
ELLIPSIS = "..."
# A 500-char reply is ~120 KB at 32 kbps; anything near this cap is a provider anomaly.
MAX_AUDIO_BYTES = 512 * 1024
MAX_CACHE_ENTRIES = 128
MAX_CACHE_BYTES = 16 * 1024 * 1024

_default_log = logging.getLogger("vesper_node_kit.tts")


def truncate_for_tts(text: str, limit: int = MAX_TTS_CHARS) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    room = limit - len(ELLIPSIS)
    cut = text[: room + 1]
    space = cut.rfind(" ")
    head = cut[:space] if space >= room // 2 else text[:room]
    return head.rstrip(" ,;:-.") + ELLIPSIS


def cache_key(voice_id: str, model: str, text: str) -> str:
    return hashlib.sha256(f"{voice_id}\x00{model}\x00{text}".encode()).hexdigest()


class AudioCache:
    def __init__(
        self, max_entries: int = MAX_CACHE_ENTRIES, max_bytes: int = MAX_CACHE_BYTES
    ) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._items: OrderedDict[str, bytes] = OrderedDict()
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: str) -> bytes | None:
        audio = self._items.get(key)
        if audio is not None:
            self._items.move_to_end(key)
        return audio

    def put(self, key: str, audio: bytes) -> None:
        if len(audio) > self._max_bytes:
            return
        old = self._items.pop(key, None)
        if old is not None:
            self._bytes -= len(old)
        self._items[key] = audio
        self._bytes += len(audio)
        while len(self._items) > self._max_entries or self._bytes > self._max_bytes:
            _k, dropped = self._items.popitem(last=False)
            self._bytes -= len(dropped)


class TTSError(RuntimeError):
    """ElevenLabs refused or returned something unusable. The message is a short label."""


async def synthesize_once(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    voice_id: str,
    model: str,
    text: str,
    output_format: str = OUTPUT_FORMAT,
    accept: str = "audio/mpeg",
    max_audio_bytes: int = MAX_AUDIO_BYTES,
) -> bytes:
    resp = await client.post(
        f"{ELEVENLABS_BASE_URL}/v1/text-to-speech/{voice_id}",
        params={"output_format": output_format},
        headers={"xi-api-key": api_key, "Accept": accept},
        json={"text": text, "model_id": model},
    )
    if resp.status_code != 200:
        raise TTSError(f"http_{resp.status_code}")
    audio = resp.content
    if not audio:
        raise TTSError("empty")
    if len(audio) > max_audio_bytes:
        raise TTSError("too_large")
    return audio


class ElevenLabsTTS:
    """Synthesis + cache + in-flight de-duplication. ``synthesize`` never raises."""

    def __init__(
        self,
        *,
        api_key: str | None,
        voice_id: str | None,
        enabled: bool,
        model: str = DEFAULT_MODEL,
        timeout_s: float = TTS_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        output_format: str = OUTPUT_FORMAT,
        accept: str = "audio/mpeg",
        max_audio_bytes: int = MAX_AUDIO_BYTES,
        cache: AudioCache | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.enabled = bool(enabled and api_key and voice_id)
        self._api_key = api_key or ""
        self._voice_id = voice_id or ""
        self._model = model
        self._timeout_s = timeout_s
        self._transport = transport
        self._output_format = output_format
        self._accept = accept
        self._max_audio_bytes = max_audio_bytes
        self._log = logger or _default_log
        self.cache = cache if cache is not None else AudioCache()
        self._client: httpx.AsyncClient | None = None
        self._inflight: dict[str, asyncio.Future[bytes | None]] = {}
        self.http_calls = 0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_s),
                transport=self._transport,
                follow_redirects=False,
            )
        return self._client

    async def synthesize(self, text: str, *, node: str = "-") -> bytes | None:
        """Audio bytes for ``text`` (cache first). ``None`` on any failure; never raises."""
        log = self._log
        if not self.enabled:
            return None
        spoken = truncate_for_tts(text)
        if not spoken:
            return None
        key = cache_key(self._voice_id, self._model, spoken)
        if (hit := self.cache.get(key)) is not None:
            log.info("tts: node=%s cache=hit bytes=%d", node, len(hit))
            return hit
        pending = self._inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        fut: asyncio.Future[bytes | None] = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        started = time.monotonic()
        audio: bytes | None = None
        try:
            self.http_calls += 1
            audio = await asyncio.wait_for(
                synthesize_once(
                    self._http(),
                    api_key=self._api_key,
                    voice_id=self._voice_id,
                    model=self._model,
                    text=spoken,
                    output_format=self._output_format,
                    accept=self._accept,
                    max_audio_bytes=self._max_audio_bytes,
                ),
                timeout=self._timeout_s,
            )
        except TimeoutError:
            log.warning("tts failed: node=%s reason=timeout", node)
        except TTSError as e:
            log.warning("tts failed: node=%s reason=%s", node, e)
        except Exception as e:  # noqa: BLE001 - a TTS failure only means no audio
            log.warning("tts failed: node=%s reason=%s", node, type(e).__name__)
        finally:
            self._inflight.pop(key, None)
            if not fut.done():
                fut.set_result(audio)
        if audio is not None:
            self.cache.put(key, audio)
            log.info(
                "tts: node=%s cache=miss chars=%d bytes=%d latency=%.2fs",
                node,
                len(spoken),
                len(audio),
                time.monotonic() - started,
            )
        return audio

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
