"""Client for the Vesper brain's ``POST /ask`` (the agent turn): a thin shim, no agent code.

It mirrors ``vesper-voice/server/src/vesper_voice/brain_llm.py::BrainLLM.ask``:

* request ``{"text", "device_id": node_id, "channel": "node"}`` with
  ``Authorization: Bearer <VESPER_BRAIN_TOKEN>``. The node token is never forwarded.
* client timeout 30 s, above the brain's 25 s ``ASK_DEADLINE_S``. The brain does not cancel
  a turn when its client disconnects, so a shorter timeout could report failure while Lobe
  mutations are still running.
* **no retries and no redirects**, because a retried ask could toggle a device twice.
* a text over the ``/ask`` 1000-char limit is refused rather than clipped.
* logs carry status codes, exception class names, char counts and latency. They never carry
  the token, the request text or the reply.

Shared library (stackchan-vesper task 04a): the ``/ask`` contract above lives in the pinned
``vesper_node_kit.brain`` (shared with the StackChan shim). This module re-exports it, runs it
under the node's logger name (``vesper_node.brain``) and adds the node-only announcements claim.

Announcements (task 18): :meth:`BrainClient.claim_announcements` calls the brain's
``POST /node/announcements/claim`` (same host, port and bearer as ``/ask``) for the node's due
timers and reminders. The brain marks what it returns as delivered (at most once), so the call
is never retried. Any failure is an empty list and a warning (status or exception class only);
the announcement text is never logged. Its timeout is :data:`CLAIM_TIMEOUT_S` (3 s): the
firmware waits a bounded time for the whole ``GET /announcements`` (claim + TTS), and the brain
has already marked an item delivered by the time it answers, so a slow claim must still leave
room for the TTS budget (``app.ANNOUNCE_TTS_BUDGET_S``) inside the node's wait.

Room context (task 08): the caller prepends the node's registry room with
:func:`with_room_context` before calling :meth:`BrainClient.ask`, so ``text`` here is already
the final turn text.
"""

from __future__ import annotations

import logging
import time
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

import httpx
from vesper_node_kit.brain import (
    ASK_TIMEOUT_S,
    MAX_TEXT_CHARS,
    NODE_CHANNEL,
    AskError,
    Reply,
    with_room_context,
)
from vesper_node_kit.brain import BrainClient as _KitBrainClient

__all__ = [
    "ASK_TIMEOUT_S",
    "CLAIM_PATH",
    "CLAIM_TIMEOUT_S",
    "MAX_ANNOUNCEMENTS",
    "MAX_ANNOUNCEMENT_CHARS",
    "MAX_TEXT_CHARS",
    "NODE_CHANNEL",
    "AskError",
    "BrainClient",
    "ParsedAnnouncements",
    "Reply",
    "claim_url_for",
    "parse_announcements",
    "with_room_context",
]

log = logging.getLogger("vesper_node.brain")

CLAIM_PATH = "/node/announcements/claim"
CLAIM_TIMEOUT_S = 3.0  # + the app's 2 s TTS budget stays inside the firmware's response wait
MAX_ANNOUNCEMENTS = 5  # the brain returns at most 5 per claim
MAX_ANNOUNCEMENT_CHARS = 200  # the brain's template cap


def claim_url_for(ask_url: str) -> str:
    """The brain's claim URL: the ``/ask`` URL with its ``/ask`` path replaced by
    :data:`CLAIM_PATH` (any prefix the brain is mounted under is kept)."""
    parts = urlsplit(ask_url)
    path = parts.path[: -len("/ask")] if parts.path.endswith("/ask") else ""
    return urlunsplit((parts.scheme, parts.netloc, path.rstrip("/") + CLAIM_PATH, "", ""))


ANNOUNCEMENT_KINDS = frozenset({"timer", "reminder"})


class ParsedAnnouncements(NamedTuple):
    texts: list[str]
    dropped: int  # entries that weren't a usable announcement (no usable text, or past the cap)
    unlabeled: int  # kept, but without the contract's string ``id`` / ``kind`` (schema drift)


def parse_announcements(payload: Any) -> ParsedAnnouncements:
    """``(texts, dropped, unlabeled)`` from a claim response body. Strict on what is spoken:
    the body must be an object whose ``announcements`` is a list; only its first
    :data:`MAX_ANNOUNCEMENTS` entries are looked at, and each must be an object with a
    non-empty string ``text`` of at most :data:`MAX_ANNOUNCEMENT_CHARS` chars. Anything else
    is dropped (and counted). A kept entry missing the contract's ``id`` (non-empty string) or
    ``kind`` (``timer`` / ``reminder``) is still spoken (the brain already marked it delivered,
    and only ``text`` reaches the node) but counted as ``unlabeled`` so drift shows in the log."""
    items = payload.get("announcements") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return ParsedAnnouncements([], 0, 0)
    texts: list[str] = []
    unlabeled = 0
    for item in items[:MAX_ANNOUNCEMENTS]:
        text = item.get("text") if isinstance(item, dict) else None
        if isinstance(text, str) and text.strip() and len(text) <= MAX_ANNOUNCEMENT_CHARS:
            texts.append(" ".join(text.split()))
            ident, kind = item.get("id"), item.get("kind")
            if not (isinstance(ident, str) and ident.strip()) or kind not in ANNOUNCEMENT_KINDS:
                unlabeled += 1
    return ParsedAnnouncements(texts, len(items) - len(texts), unlabeled)


class BrainClient(_KitBrainClient):
    """The kit's ``/ask`` client under the node's logger, plus the announcements claim."""

    def __init__(
        self,
        *,
        ask_url: str,
        token: str,
        timeout_s: float = ASK_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            ask_url=ask_url, token=token, timeout_s=timeout_s, transport=transport, logger=log
        )
        self._claim_url = claim_url_for(ask_url)

    async def claim_announcements(self, *, node_id: str) -> list[str]:
        """Due announcements for ``node_id`` (spoken sentences), oldest first. Never raises:
        any failure is ``[]`` plus a warning. No retries (the claim is at-most-once)."""
        started = time.monotonic()
        try:
            resp = await self.post_json(
                self._claim_url, {"device_id": node_id}, timeout_s=CLAIM_TIMEOUT_S
            )
        except httpx.TimeoutException:
            log.warning("announcements claim timed out: node=%s", node_id)
            return []
        except httpx.HTTPError as e:  # class name only: messages can embed URLs
            log.warning("announcements claim failed: node=%s reason=%s", node_id, type(e).__name__)
            return []
        if resp.status_code != 200:
            log.warning("announcements claim failed: node=%s status=%d", node_id, resp.status_code)
            return []
        try:
            payload = resp.json()
        except ValueError:
            log.warning("announcements claim failed: node=%s reason=bad_json", node_id)
            return []
        texts, dropped, unlabeled = parse_announcements(payload)
        malformed = not isinstance(payload, dict) or not isinstance(
            payload.get("announcements"), list
        )
        if malformed or dropped or unlabeled:
            log.warning(
                "announcements claim: node=%s malformed=%s dropped=%d unlabeled=%d",
                node_id,
                malformed,
                dropped,
                unlabeled,
            )
        if texts:
            log.info(
                "announcements claim ok: node=%s count=%d latency=%.2fs",
                node_id,
                len(texts),
                time.monotonic() - started,
            )
        return texts
