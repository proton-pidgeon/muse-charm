"""Batch speech-to-text for a finished push-to-talk note.

Provider selection follows ``vesper-voice/server/src/vesper_voice/pipeline.py::build_stt``:
``VESPER_STT_PROVIDER`` (``elevenlabs`` | ``deepgram``, default ``elevenlabs``). Two
differences:

* The node uploads a **whole note**, so this module uses the *batch* REST APIs, not the
  streaming ones: ElevenLabs Scribe v2 (``POST /v1/speech-to-text``, ``model_id=scribe_v2``)
  and Deepgram Nova-3 prerecorded (``POST /v1/listen?model=nova-3``). The ElevenLabs endpoint
  and model id were checked against the ElevenLabs API reference on 2026-10-07.
* If the primary fails, the other provider is tried, but only when its key is configured
  (:meth:`vesper_node.config.Settings.stt_chain`).

Shared library (stackchan-vesper task 04a): the provider chain lives in the pinned
``vesper_node_kit.stt``; :class:`STT` runs it under the node's logger (``vesper_node.stt``) on
the node's :class:`vesper_node.wav.Note`.

Logs carry the provider, status codes, byte/char counts and latency. They never carry the
transcript or the key.
"""

from __future__ import annotations

import logging

import httpx
from vesper_node_kit.stt import (
    DEEPGRAM_STT_MODEL,
    DEEPGRAM_STT_URL,
    ELEVENLABS_STT_MODEL,
    ELEVENLABS_STT_URL,
    MAX_TRANSCRIPT_CHARS,
    STT_TIMEOUT_S,
    STTError,
    Transcript,
    deepgram_transcribe,
    elevenlabs_transcribe,
)
from vesper_node_kit.stt import STT as _KitSTT

__all__ = [
    "DEEPGRAM_STT_MODEL",
    "DEEPGRAM_STT_URL",
    "ELEVENLABS_STT_MODEL",
    "ELEVENLABS_STT_URL",
    "MAX_TRANSCRIPT_CHARS",
    "STT",
    "STT_TIMEOUT_S",
    "STTError",
    "Transcript",
    "deepgram_transcribe",
    "elevenlabs_transcribe",
]

log = logging.getLogger("vesper_node.stt")


class STT(_KitSTT):
    """Provider chain with a per-request hard timeout (kit), under the node's logger."""

    def __init__(
        self,
        *,
        chain: list[tuple[str, str]],  # [(provider, api_key)], primary first
        language: str,
        timeout_s: float = STT_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            chain=chain, language=language, timeout_s=timeout_s, transport=transport, logger=log
        )
