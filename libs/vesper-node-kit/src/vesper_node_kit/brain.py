"""Client for the Vesper brain's ``POST /ask`` (the agent turn): a thin client, no agent code.

The contract every node body keeps (extracted from ``vesper_node/brain.py``):

* request ``{"text", "device_id", "channel": "node"}`` with ``Authorization: Bearer <token>``.
* client timeout 30 s, above the brain's 25 s ``ASK_DEADLINE_S``. The brain does not cancel a
  turn when its client disconnects, so a shorter timeout could report failure while Lobe
  mutations are still running.
* **no retries and no redirects**, because a retried ask could toggle a device twice.
* a text over the ``/ask`` 1000-char limit (:data:`MAX_TEXT_CHARS`) is refused by the caller
  rather than clipped; the client itself sends what it is given.
* logs carry status codes, exception class names, char counts and latency. They never carry
  the token, the request text or the reply.

Room context: callers prepend their room with :func:`with_room_context` before
:meth:`BrainClient.ask`, so ``text`` here is already the final turn text.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

__all__ = [
    "ASK_TIMEOUT_S",
    "MAX_TEXT_CHARS",
    "NODE_CHANNEL",
    "AskError",
    "BrainClient",
    "Reply",
    "with_room_context",
]

ASK_TIMEOUT_S = 30.0
MAX_TEXT_CHARS = 1000  # brain_service.MAX_TEXT_CHARS
NODE_CHANNEL = "node"

_default_log = logging.getLogger("vesper_node_kit.brain")


def with_room_context(text: str, room: str | None) -> str:
    """Prepend the node's room (operator-set, charset-restricted by the caller's registry)."""
    if not room:
        return text
    return f"[Vesper node in the {room}] {text}"


class AskError(RuntimeError):
    """The brain could not produce a reply. The message is a short label:
    ``timeout``, ``unreachable``, ``http_<status>`` or ``no_text``."""


@dataclass(frozen=True)
class Reply:
    text: str
    actions: int
    latency_s: float


class BrainClient:
    """``/ask`` client. One ``httpx.AsyncClient``, no redirects, no retries anywhere."""

    def __init__(
        self,
        *,
        ask_url: str,
        token: str,
        timeout_s: float = ASK_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._ask_url = ask_url
        self._token = token
        self._log = logger or _default_log
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s), follow_redirects=False, transport=transport
        )

    @property
    def ask_url(self) -> str:
        return self._ask_url

    async def post_json(
        self, url: str, payload: dict[str, Any], *, timeout_s: float | None = None
    ) -> httpx.Response:
        """One bearer-authenticated POST on the shared client (no redirects, no retry).
        For brain endpoints beside ``/ask`` that a consumer owns (e.g. the node's
        announcements claim). Exceptions are httpx's own."""
        kwargs: dict[str, Any] = {} if timeout_s is None else {"timeout": timeout_s}
        return await self._client.post(
            url, json=payload, headers={"Authorization": f"Bearer {self._token}"}, **kwargs
        )

    async def ask(self, text: str, *, node_id: str) -> Reply:
        log = self._log
        started = time.monotonic()
        try:
            resp = await self.post_json(
                self._ask_url, {"text": text, "device_id": node_id, "channel": NODE_CHANNEL}
            )
        except httpx.TimeoutException:
            log.warning("ask timed out: node=%s after=%.1fs", node_id, time.monotonic() - started)
            raise AskError("timeout") from None
        except httpx.HTTPError as e:  # class name only: messages can embed URLs
            log.warning("ask failed: node=%s reason=%s", node_id, type(e).__name__)
            raise AskError("unreachable") from None
        latency = time.monotonic() - started
        if resp.status_code != 200:
            log.warning("ask failed: node=%s status=%d", node_id, resp.status_code)
            raise AskError(f"http_{resp.status_code}")
        try:
            payload = resp.json()
            spoken = payload.get("text")
            actions = payload.get("actions") or []
        except (ValueError, AttributeError):
            spoken, actions = None, []
        if not isinstance(spoken, str) or not spoken.strip():
            log.warning("ask failed: node=%s reason=no_text", node_id)
            raise AskError("no_text")
        n_actions = len(actions) if isinstance(actions, list) else 0
        log.info(
            "ask ok: node=%s chars_in=%d chars_out=%d actions=%d latency=%.2fs",
            node_id,
            len(text),
            len(spoken),
            n_actions,
            latency,
        )
        return Reply(spoken.strip(), n_actions, latency)

    async def aclose(self) -> None:
        await self._client.aclose()
