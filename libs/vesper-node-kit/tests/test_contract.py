"""Kit-level contract tests: the brain /ask contract, TTS discipline, STT chain and redaction,
exercised directly on ``vesper_node_kit`` (the node's characterization suite covers the same
behaviour through ``vesper_node``). No network: ``httpx.MockTransport`` only."""

from __future__ import annotations

import asyncio
import json
import logging
import tomllib
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

import vesper_node_kit
from vesper_node_kit import brain, logsafe, stt, tts

ASK_URL = "http://127.0.0.1:8795/ask"
TOKEN = "brain-token-" + "b" * 40
T30 = {"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}


def test_version_matches_pyproject() -> None:
    meta = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert vesper_node_kit.__version__ == meta["project"]["version"] == "0.1.0"


def test_contract_constants() -> None:
    assert brain.ASK_TIMEOUT_S == 30.0
    assert brain.MAX_TEXT_CHARS == 1000
    assert brain.NODE_CHANNEL == "node"
    assert (tts.TTS_TIMEOUT_S, tts.MAX_TTS_CHARS, tts.DEFAULT_MODEL) == (
        4.0,
        500,
        "eleven_flash_v2_5",
    )
    assert stt.STT_TIMEOUT_S == 10.0


def _client(handler, **kw) -> brain.BrainClient:
    return brain.BrainClient(
        ask_url=ASK_URL, token=TOKEN, transport=httpx.MockTransport(handler), **kw
    )


async def test_ask_wire_contract() -> None:
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"text": "hi", "actions": []})

    c = _client(handler)
    try:
        reply = await c.ask("q", node_id="stackchan-aabbccddeeff")
    finally:
        await c.aclose()
    assert reply.text == "hi"
    (req,) = seen
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {
        "text": "q",
        "device_id": "stackchan-aabbccddeeff",
        "channel": "node",
    }
    assert req.extensions["timeout"] == T30


@pytest.mark.parametrize(
    ("respond", "label"),
    [
        (lambda r: httpx.Response(500), "http_500"),
        (lambda r: httpx.Response(307, headers={"Location": "http://evil/ask"}), "http_307"),
        (lambda r: httpx.ReadTimeout("t"), "timeout"),
        (lambda r: httpx.ConnectError("c"), "unreachable"),
        (lambda r: httpx.Response(200, json={"text": " "}), "no_text"),
    ],
)
async def test_ask_no_retry_no_redirect(respond, label) -> None:
    calls = 0

    def handler(r):
        nonlocal calls
        calls += 1
        out = respond(r)
        if isinstance(out, Exception):
            raise out
        return out

    c = _client(handler)
    try:
        with pytest.raises(brain.AskError) as ei:
            await c.ask("q", node_id="n")
    finally:
        await c.aclose()
    assert (str(ei.value), calls) == (label, 1)


async def test_logger_is_injectable(caplog) -> None:
    caplog.set_level(logging.INFO)
    c = _client(
        lambda r: httpx.Response(200, json={"text": "secret reply"}),
        logger=logging.getLogger("consumer.brain"),
    )
    try:
        await c.ask("secret question", node_id="n")
    finally:
        await c.aclose()
    assert [r.name for r in caplog.records if r.name != "httpx"] == ["consumer.brain"]
    assert "secret" not in caplog.text and TOKEN not in caplog.text


async def test_post_json_carries_bearer_and_timeout_override() -> None:
    seen: list[httpx.Request] = []

    def handler(r):
        seen.append(r)
        return httpx.Response(204)

    c = _client(handler)
    try:
        r = await c.post_json("http://127.0.0.1:8795/x", {"a": 1}, timeout_s=3.0)
    finally:
        await c.aclose()
    assert r.status_code == 204
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert seen[0].extensions["timeout"]["read"] == 3.0


def test_room_context() -> None:
    assert brain.with_room_context("x", "office") == "[Vesper node in the office] x"
    assert brain.with_room_context("x", None) == "x"


async def test_tts_pcm_format_and_byte_cap() -> None:
    seen: list[httpx.Request] = []
    pcm = b"\x00\x01" * 400_000  # 800 KB: over the MP3 cap, inside a PCM cap

    def handler(r):
        seen.append(r)
        return httpx.Response(200, content=pcm)

    t = tts.ElevenLabsTTS(
        api_key="k",
        voice_id="v",
        enabled=True,
        transport=httpx.MockTransport(handler),
        output_format="pcm_24000",
        accept="*/*",
        max_audio_bytes=4 * 1024 * 1024,
    )
    try:
        assert await t.synthesize("hello") == pcm
    finally:
        await t.aclose()
    assert seen[0].url.params["output_format"] == "pcm_24000"
    assert seen[0].headers["accept"] == "*/*"
    assert seen[0].extensions["timeout"]["read"] == 4.0
    default = tts.ElevenLabsTTS(
        api_key="k", voice_id="v", enabled=True, transport=httpx.MockTransport(handler)
    )
    try:
        assert await default.synthesize("other") is None  # 800 KB > the 512 KB MP3 cap
    finally:
        await default.aclose()


async def test_tts_timeout_and_dedup() -> None:
    calls = 0

    async def handler(r):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=b"ID3")

    t = tts.ElevenLabsTTS(
        api_key="k", voice_id="v", enabled=True, transport=httpx.MockTransport(handler)
    )
    try:
        a, b = await asyncio.gather(t.synthesize("same"), t.synthesize("same"))
    finally:
        await t.aclose()
    assert a == b == b"ID3" and calls == 1
    slow = tts.ElevenLabsTTS(
        api_key="k",
        voice_id="v",
        enabled=True,
        timeout_s=0.01,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await slow.synthesize("x") is None
    finally:
        await slow.aclose()


def test_truncate() -> None:
    out = tts.truncate_for_tts("word " * 150)
    assert len(out) <= 500 and out.endswith("...")


@dataclass(frozen=True)
class _Note:
    pcm: bytes
    duration_ms: int = 100

    def canonical_wav(self) -> bytes:
        return b"RIFF" + self.pcm


async def test_stt_chain_with_structural_note() -> None:
    def handler(r):
        if r.url.host == "api.deepgram.com":
            body = {"results": {"channels": [{"alternatives": [{"transcript": "ok"}]}]}}
            return httpx.Response(200, json=body)
        return httpx.Response(500)

    s = stt.STT(
        chain=[("elevenlabs", "e"), ("deepgram", "d")],
        language="en",
        transport=httpx.MockTransport(handler),
    )
    try:
        out = await s.transcribe(_Note(b"\x00" * 3200))
    finally:
        await s.aclose()
    assert (out.text, out.provider, out.fallback_used) == ("ok", "deepgram", True)


def test_logsafe() -> None:
    assert logsafe.redact_text("Authorization: Bearer abcdefgh1234") == "Authorization: [REDACTED]"
    logsafe.register_secret("a-kit-registered-secret")
    assert logsafe.redact_text("x a-kit-registered-secret") == "x [REDACTED]"
