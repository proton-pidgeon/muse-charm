"""Log redaction: never log tokens or keys.

A slimmed mirror of ``vesper-voice/server/src/vesper_voice/logsafe.py``. Every log record
is rewritten before it is emitted:

* node credentials (``vnc_…``) and claim secrets (``vcs_…``) by shape (task 08);
* known secret values, registered by :mod:`vesper_node.config`, are masked verbatim;
* credential fields (``Authorization: …``, ``xi-api-key: …``, ``token=…``,
  ``Bearer …``/``Token …``) and ElevenLabs/Deepgram key shapes are masked;
* ``bytes`` arguments (audio) are replaced by a ``<redacted:bytes len=N>`` placeholder.

Redaction is a backstop. The primary rule is that the code never passes transcript or reply
*text* to a logger at all (Kevin's Q4 decision: transcripts are transient). The test-suite
checks that rule against captured logs.

Shared library (stackchan-vesper task 04a): the implementation lives in the pinned
``vesper_node_kit.logsafe``; this module re-exports it (same process-global state).
"""

from __future__ import annotations

from vesper_node_kit.logsafe import (
    REDACTED,
    RedactingFilter,
    install_log_redaction,
    redact_text,
    register_secret,
    sanitize_record,
)

__all__ = [
    "REDACTED",
    "RedactingFilter",
    "install_log_redaction",
    "redact_text",
    "register_secret",
    "sanitize_record",
]
