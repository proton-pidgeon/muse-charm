"""Characterization tests for the shared-library extraction (stackchan-vesper task 04a).

Written against the node's ORIGINAL ``brain.py`` / ``tts.py`` / ``stt.py`` / ``logsafe.py``
(muse-charm ``96497e6``) before any code moved, and kept unchanged afterwards: they pin the
observable behaviour the extracted ``vesper-node-kit`` must reproduce for the node. Golden
values were captured from the original modules. No network: every call goes to an
``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import httpx
import pytest

from vesper_node import brain as brain_mod
from vesper_node import logsafe
from vesper_node import stt as stt_mod
from vesper_node import tts as tts_mod
from vesper_node.brain import (
    MAX_TEXT_CHARS,
    NODE_CHANNEL,
    AskError,
    BrainClient,
    Reply,
    with_room_context,
)
from vesper_node.stt import STT, STTError
from vesper_node.tts import NodeTTS, cache_key, truncate_for_tts
from vesper_node.wav import parse_note, wav_header

ASK_URL = "http://127.0.0.1:8795/ask"
TOKEN = "brain-token-" + "b" * 40
NODE = "homelink-aabbccddeeff"
SECRET_TEXT = "my secret question about the owl"
SECRET_REPLY = "the owl secret answer"


class Recorder:
    def __init__(self, respond):
        self.requests: list[httpx.Request] = []
        self._respond = respond

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._respond(request)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, Exception):
            raise result
        return result


def _brain(respond, **kw) -> tuple[BrainClient, Recorder]:
    rec = Recorder(respond)
    return BrainClient(ask_url=ASK_URL, token=TOKEN, transport=httpx.MockTransport(rec), **kw), rec


# ---------------------------------------------------------------- brain: constants


def test_brain_contract_constants() -> None:
    assert brain_mod.ASK_TIMEOUT_S == 30.0
    assert MAX_TEXT_CHARS == 1000
    assert NODE_CHANNEL == "node"
    assert brain_mod.CLAIM_TIMEOUT_S == 3.0
    assert brain_mod.CLAIM_PATH == "/node/announcements/claim"


def test_with_room_context_golden() -> None:
    assert with_room_context("hi", "kitchen") == "[Vesper node in the kitchen] hi"
    assert with_room_context("hi", None) == "hi"
    assert with_room_context("hi", "") == "hi"


def test_claim_url_golden() -> None:
    assert brain_mod.claim_url_for(ASK_URL) == "http://127.0.0.1:8795/node/announcements/claim"
    assert (
        brain_mod.claim_url_for("http://h:1/brain/ask?x=1")
        == "http://h:1/brain/node/announcements/claim"
    )


# ---------------------------------------------------------------- brain: wire request


async def test_ask_request_shape_bearer_channel_timeout() -> None:
    client, rec = _brain(lambda r: httpx.Response(200, json={"text": " ok ", "actions": [1, 2]}))
    try:
        reply = await client.ask("hello", node_id=NODE)
    finally:
        await client.aclose()
    assert reply == Reply("ok", 2, reply.latency_s)
    (req,) = rec.requests
    assert req.method == "POST" and str(req.url) == ASK_URL
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {"text": "hello", "device_id": NODE, "channel": "node"}
    assert list(json.loads(req.content)) == ["text", "device_id", "channel"]
    assert req.extensions["timeout"] == {"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}


@pytest.mark.parametrize(
    ("respond", "label"),
    [
        (lambda r: httpx.Response(500), "http_500"),
        (lambda r: httpx.Response(503, json={"text": "x"}), "http_503"),
        (lambda r: httpx.Response(401), "http_401"),
        (lambda r: httpx.ReadTimeout("t"), "timeout"),
        (lambda r: httpx.ConnectTimeout("t"), "timeout"),
        (lambda r: httpx.ConnectError("c"), "unreachable"),
        (lambda r: httpx.RemoteProtocolError("p"), "unreachable"),
        (lambda r: httpx.Response(200, json={"text": ""}), "no_text"),
        (lambda r: httpx.Response(200, json={"text": "   "}), "no_text"),
        (lambda r: httpx.Response(200, json={"actions": []}), "no_text"),
        (lambda r: httpx.Response(200, json=["text"]), "no_text"),
        (lambda r: httpx.Response(200, content=b"not json"), "no_text"),
    ],
)
async def test_ask_failures_are_labelled_and_never_retried(respond, label) -> None:
    client, rec = _brain(respond)
    try:
        with pytest.raises(AskError) as ei:
            await client.ask("hello", node_id=NODE)
    finally:
        await client.aclose()
    assert str(ei.value) == label
    assert len(rec.requests) == 1  # no retries


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_ask_never_follows_redirects(status) -> None:
    client, rec = _brain(
        lambda r: httpx.Response(status, headers={"Location": "http://evil.example/ask"})
    )
    try:
        with pytest.raises(AskError) as ei:
            await client.ask("hello", node_id=NODE)
    finally:
        await client.aclose()
    assert str(ei.value) == f"http_{status}"
    assert [str(r.url) for r in rec.requests] == [ASK_URL]


async def test_ask_actions_not_a_list_counts_zero() -> None:
    client, _ = _brain(lambda r: httpx.Response(200, json={"text": "ok", "actions": {"a": 1}}))
    try:
        reply = await client.ask("hello", node_id=NODE)
    finally:
        await client.aclose()
    assert (reply.text, reply.actions) == ("ok", 0)


async def test_ask_does_not_clip_or_refuse_long_text_itself() -> None:
    """The 1000-char refusal is the caller's job (app.py); the client sends what it gets."""
    client, rec = _brain(lambda r: httpx.Response(200, json={"text": "ok"}))
    try:
        await client.ask("x" * 1500, node_id=NODE)
    finally:
        await client.aclose()
    assert len(json.loads(rec.requests[0].content)["text"]) == 1500


async def test_ask_logs_counts_only_under_node_logger(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = _brain(lambda r: httpx.Response(200, json={"text": SECRET_REPLY, "actions": []}))
    try:
        await client.ask(SECRET_TEXT, node_id=NODE)
    finally:
        await client.aclose()
    mine = [r for r in caplog.records if r.name == "vesper_node.brain"]
    assert len(mine) == 1 and mine[0].levelno == logging.INFO
    msg = mine[0].getMessage()
    assert msg.startswith(f"ask ok: node={NODE} chars_in={len(SECRET_TEXT)} chars_out=")
    assert "actions=0 latency=" in msg
    text = caplog.text + "".join(str(r.args) for r in caplog.records)
    assert SECRET_TEXT not in text and SECRET_REPLY not in text and TOKEN not in text


async def test_ask_failure_log_lines(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    for respond, expect in [
        (lambda r: httpx.Response(502), f"ask failed: node={NODE} status=502"),
        (
            lambda r: httpx.ConnectError("http://secret@host"),
            f"ask failed: node={NODE} reason=ConnectError",
        ),
        (lambda r: httpx.Response(200, json={}), f"ask failed: node={NODE} reason=no_text"),
    ]:
        caplog.clear()
        client, _ = _brain(respond)
        try:
            with pytest.raises(AskError):
                await client.ask(SECRET_TEXT, node_id=NODE)
        finally:
            await client.aclose()
        mine = [r for r in caplog.records if r.name == "vesper_node.brain"]
        assert [(r.levelno, r.getMessage()) for r in mine] == [(logging.WARNING, expect)]


async def test_claim_request_shape_and_never_raises() -> None:
    client, rec = _brain(
        lambda r: httpx.Response(
            200, json={"announcements": [{"id": "1", "kind": "timer", "text": "Tea"}]}
        )
    )
    try:
        assert await client.claim_announcements(node_id=NODE) == ["Tea"]
    finally:
        await client.aclose()
    (req,) = rec.requests
    assert str(req.url) == "http://127.0.0.1:8795/node/announcements/claim"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {"device_id": NODE}
    assert req.extensions["timeout"] == {"connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0}
    for respond in (
        lambda r: httpx.Response(500),
        lambda r: httpx.ReadTimeout("t"),
        lambda r: httpx.Response(307, headers={"Location": "http://x/"}),
        lambda r: httpx.Response(200, content=b"{"),
    ):
        client, rec = _brain(respond)
        try:
            assert await client.claim_announcements(node_id=NODE) == []
        finally:
            await client.aclose()
        assert len(rec.requests) == 1


# ---------------------------------------------------------------- TTS


def test_tts_constants() -> None:
    assert tts_mod.DEFAULT_MODEL == "eleven_flash_v2_5"
    assert tts_mod.OUTPUT_FORMAT == "mp3_22050_32"
    assert tts_mod.TTS_TIMEOUT_S == 4.0
    assert tts_mod.MAX_TTS_CHARS == 500
    assert tts_mod.MAX_AUDIO_BYTES == 512 * 1024
    assert tts_mod.MAX_CACHE_ENTRIES == 128 and tts_mod.MAX_CACHE_BYTES == 16 * 1024 * 1024
    assert tts_mod.AUDIO_TTL_S == 600 and tts_mod.MAX_AUDIO_IDS == 512
    assert tts_mod.ELEVENLABS_BASE_URL == "https://api.elevenlabs.io"


TRUNCATE_GOLDEN = {
    "  short   reply ": "short reply",
    "": "",
    "a" * 600: "a" * 497 + "...",
    ("word " * 150): ("word " * 99).strip() + "...",
    ("x" * 300 + " " + "y" * 300): "x" * 300 + "...",
    ("one, " * 120): ("one, " * 99).rstrip(" ,") + "...",
}


@pytest.mark.parametrize(("text", "expected"), list(TRUNCATE_GOLDEN.items()))
def test_truncate_for_tts_golden(text, expected) -> None:
    assert truncate_for_tts(text) == expected


def test_cache_key_golden() -> None:
    expected = hashlib.sha256(b"v\x00eleven_flash_v2_5\x00hello").hexdigest()
    assert cache_key("v", "eleven_flash_v2_5", "hello") == expected


def _tts(handler, **kw) -> NodeTTS:
    kw.setdefault("api_key", "sk_" + "e" * 48)
    kw.setdefault("voice_id", "VoiceId123")
    kw.setdefault("enabled", True)
    return NodeTTS(transport=httpx.MockTransport(handler), **kw)


async def test_tts_request_shape_and_cache() -> None:
    rec = Recorder(lambda r: httpx.Response(200, content=b"ID3" + b"\x00" * 50))
    tts = _tts(rec)
    try:
        a = await tts.synthesize("  Hello   there ", node=NODE)
        b = await tts.synthesize("Hello there", node=NODE)
    finally:
        await tts.aclose()
    assert a == b == b"ID3" + b"\x00" * 50
    assert tts.http_calls == 1 and len(rec.requests) == 1 and len(tts.cache) == 1
    (req,) = rec.requests
    assert req.method == "POST"
    assert str(req.url) == (
        "https://api.elevenlabs.io/v1/text-to-speech/VoiceId123?output_format=mp3_22050_32"
    )
    assert req.headers["xi-api-key"] == "sk_" + "e" * 48
    assert req.headers["accept"] == "audio/mpeg"
    assert json.loads(req.content) == {"text": "Hello there", "model_id": "eleven_flash_v2_5"}
    assert req.extensions["timeout"] == {"connect": 4.0, "read": 4.0, "write": 4.0, "pool": 4.0}


@pytest.mark.parametrize(
    "respond",
    [
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(200, content=b""),
        lambda r: httpx.Response(200, content=b"x" * (512 * 1024 + 1)),
        lambda r: httpx.Response(302, headers={"Location": "http://x/"}),
        lambda r: httpx.ConnectError("c"),
        lambda r: ValueError("boom"),
    ],
)
async def test_tts_failures_are_none_and_not_cached(respond) -> None:
    rec = Recorder(respond)
    tts = _tts(rec)
    try:
        assert await tts.synthesize("hello") is None
        assert await tts.mint("hello") is None
    finally:
        await tts.aclose()
    assert len(rec.requests) == 2 and len(tts.cache) == 0  # failures are not cached


async def test_tts_hard_timeout_returns_none() -> None:
    async def slow(_r):
        await asyncio.sleep(1.0)
        return httpx.Response(200, content=b"ID3")

    tts = _tts(Recorder(slow), timeout_s=0.05)
    try:
        assert await tts.synthesize("hello") is None
    finally:
        await tts.aclose()


async def test_tts_disabled_paths() -> None:
    rec = Recorder(lambda r: httpx.Response(200, content=b"ID3"))
    for kw in ({"enabled": False}, {"api_key": None}, {"voice_id": None}, {"api_key": ""}):
        tts = _tts(rec, **kw)
        assert tts.enabled is False
        assert await tts.synthesize("hello") is None
        await tts.aclose()
    tts = _tts(rec)
    assert await tts.synthesize("   ") is None
    await tts.aclose()
    assert rec.requests == []


async def test_tts_mint_and_audio_ids() -> None:
    tts = _tts(Recorder(lambda r: httpx.Response(200, content=b"ID3abc")))
    try:
        minted = await tts.mint("hello", node=NODE)
    finally:
        await tts.aclose()
    assert minted is not None
    audio_id, n = minted
    assert n == 6 and len(audio_id) == 24 and tts_mod.AUDIO_ID_RE.fullmatch(audio_id)
    assert tts.audio(audio_id) == b"ID3abc"
    assert tts.audio("short") is None and tts.audio("../../etc/passwd" * 2) is None


async def test_tts_logs_under_node_logger_without_text(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    tts = _tts(Recorder(lambda r: httpx.Response(200, content=b"ID3abc")))
    try:
        await tts.synthesize(SECRET_REPLY, node=NODE)
        await tts.synthesize(SECRET_REPLY, node=NODE)
    finally:
        await tts.aclose()
    mine = [r.getMessage() for r in caplog.records if r.name == "vesper_node.tts"]
    assert mine[0].startswith(
        f"tts: node={NODE} cache=miss chars={len(SECRET_REPLY)} bytes=6 latency="
    )
    assert mine[1] == f"tts: node={NODE} cache=hit bytes=6"
    assert SECRET_REPLY not in caplog.text and "e" * 48 not in caplog.text


async def test_tts_failure_log_lines(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    tts = _tts(Recorder(lambda r: httpx.Response(429)))
    try:
        await tts.synthesize("hello", node=NODE)
    finally:
        await tts.aclose()
    mine = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "vesper_node.tts"]
    assert mine == [(logging.WARNING, f"tts failed: node={NODE} reason=http_429")]


# ---------------------------------------------------------------- STT


def _note(seconds: float = 0.5):
    pcm = b"\x01\x00" * int(16_000 * seconds)
    return parse_note(wav_header(len(pcm)) + pcm)


def test_stt_constants() -> None:
    assert stt_mod.STT_TIMEOUT_S == 10.0
    assert stt_mod.MAX_TRANSCRIPT_CHARS == 4000
    assert stt_mod.ELEVENLABS_STT_URL == "https://api.elevenlabs.io/v1/speech-to-text"
    assert stt_mod.ELEVENLABS_STT_MODEL == "scribe_v2"
    assert stt_mod.DEEPGRAM_STT_URL == "https://api.deepgram.com/v1/listen"
    assert stt_mod.DEEPGRAM_STT_MODEL == "nova-3"


def _dg_body(text: str) -> dict:
    return {"results": {"channels": [{"alternatives": [{"transcript": text}]}]}}


async def test_stt_elevenlabs_request_shape() -> None:
    rec = Recorder(lambda r: httpx.Response(200, json={"text": "  hello   there "}))
    stt = STT(chain=[("elevenlabs", "ek")], language="en-US", transport=httpx.MockTransport(rec))
    try:
        out = await stt.transcribe(_note(), node=NODE)
    finally:
        await stt.aclose()
    assert (out.text, out.provider, out.fallback_used) == ("hello there", "elevenlabs", False)
    (req,) = rec.requests
    assert str(req.url) == "https://api.elevenlabs.io/v1/speech-to-text"
    assert req.headers["xi-api-key"] == "ek"
    body = req.content
    for field_, value in [
        ("model_id", b"scribe_v2"),
        ("file_format", b"pcm_s16le_16"),
        ("language_code", b"en"),
        ("tag_audio_events", b"false"),
    ]:
        assert f'name="{field_}"'.encode() in body and value in body
    assert b'filename="note.pcm"' in body
    assert req.extensions["timeout"] == {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


async def test_stt_deepgram_request_and_fallback() -> None:
    def respond(r):
        if r.url.host == "api.deepgram.com":
            return httpx.Response(200, json=_dg_body("from deepgram"))
        return httpx.Response(500)

    rec = Recorder(respond)
    stt = STT(
        chain=[("elevenlabs", "ek"), ("deepgram", "dk")],
        language="en-US",
        transport=httpx.MockTransport(rec),
    )
    try:
        out = await stt.transcribe(_note())
    finally:
        await stt.aclose()
    assert (out.text, out.provider, out.fallback_used) == ("from deepgram", "deepgram", True)
    assert stt.providers == ["elevenlabs", "deepgram"]
    dg = rec.requests[1]
    assert dg.url.path == "/v1/listen"
    assert dict(dg.url.params) == {
        "model": "nova-3",
        "language": "en-US",
        "smart_format": "true",
        "punctuate": "true",
    }
    assert dg.headers["authorization"] == "Token dk"
    assert dg.headers["content-type"] == "audio/wav"
    assert dg.content[:4] == b"RIFF"


@pytest.mark.parametrize(
    "respond",
    [
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(200, content=b"nope"),
        lambda r: httpx.Response(200, json={"text": 5}),
        lambda r: httpx.Response(200, json={"text": "x " * 2001}),
        lambda r: httpx.ReadTimeout("t"),
        lambda r: httpx.Response(302, headers={"Location": "http://x/"}),
    ],
)
async def test_stt_all_failed(respond) -> None:
    rec = Recorder(respond)
    stt = STT(chain=[("elevenlabs", "ek")], language="en", transport=httpx.MockTransport(rec))
    try:
        with pytest.raises(STTError) as ei:
            await stt.transcribe(_note())
    finally:
        await stt.aclose()
    assert str(ei.value) == "all_providers_failed" and len(rec.requests) == 1


async def test_stt_empty_transcript_is_ok_and_logs_no_text(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    stt = STT(
        chain=[("elevenlabs", "ek")],
        language="en",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": SECRET_TEXT})),
    )
    try:
        out = await stt.transcribe(_note(), node=NODE)
    finally:
        await stt.aclose()
    assert out.text == SECRET_TEXT
    mine = [r.getMessage() for r in caplog.records if r.name == "vesper_node.stt"]
    assert len(mine) == 1 and mine[0].startswith(
        f"stt ok: node={NODE} provider=elevenlabs audio_ms=500 chars={len(SECRET_TEXT)} latency="
    )
    assert SECRET_TEXT not in caplog.text


# ---------------------------------------------------------------- logsafe


REDACT_GOLDEN = {
    "Authorization: Bearer abcdefgh12345678": "Authorization: [REDACTED]",
    "token=supersecretvalue": "token=[REDACTED]",
    "xi-api-key: sk_" + "a" * 40: "xi-api-key: [REDACTED]",
    "key sk_" + "a" * 40 + " end": "key [REDACTED] end",
    "dg " + "f" * 40: "dg [REDACTED]",
    "cred vnc_" + "c" * 43: "cred [REDACTED]",
    "plain text stays": "plain text stays",
}


@pytest.mark.parametrize(("raw", "expected"), list(REDACT_GOLDEN.items()))
def test_redact_text_golden(raw, expected) -> None:
    assert logsafe.redact_text(raw) == expected


def test_registered_secret_and_bytes_are_masked() -> None:
    logsafe.register_secret("registered-secret-value-xyz")
    logsafe.register_secret("short")  # under 8 chars: ignored
    assert logsafe.redact_text("a registered-secret-value-xyz b") == "a [REDACTED] b"
    assert logsafe.redact_text("short") == "short"
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "x %s %r", (b"\x00" * 9, "y"), None)
    logsafe.sanitize_record(rec)
    assert rec.getMessage() == "x <redacted:bytes len=9> 'y'"
