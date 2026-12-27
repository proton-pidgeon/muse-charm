"""vesper-node-kit: the discipline every Vesper node body shares.

Extracted from ``backend/src/vesper_node`` (stackchan-vesper task 04a). Consumers pin it by
version + commit (see ``README.md``); nothing here reads env files, keys or tokens itself.
"""

__version__ = "0.1.0"

__all__ = ["__version__", "brain", "logsafe", "stt", "tts"]
