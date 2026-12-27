"""The node consumes vesper-node-kit by pinned version + full commit SHA (task 04a)."""

from __future__ import annotations

import re
import tomllib
from importlib.metadata import version
from pathlib import Path

import vesper_node_kit
from vesper_node_kit import brain as kit_brain
from vesper_node_kit import logsafe as kit_logsafe
from vesper_node_kit import stt as kit_stt
from vesper_node_kit import tts as kit_tts

from vesper_node import brain, logsafe, stt, tts

PYPROJECT = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())


def test_kit_pinned_exactly_by_version_and_full_sha() -> None:
    assert "vesper-node-kit==0.1.0" in PYPROJECT["project"]["dependencies"]
    src = PYPROJECT["tool"]["uv"]["sources"]["vesper-node-kit"]
    assert src["git"] == "https://github.com/proton-pidgeon/muse-charm.git"
    assert re.fullmatch(r"[0-9a-f]{40}", src["rev"]), "pin a full commit SHA, not a branch"
    assert src["subdirectory"] == "libs/vesper-node-kit"
    assert "branch" not in src and "tag" not in src
    assert version("vesper-node-kit") == vesper_node_kit.__version__ == "0.1.0"


def test_node_modules_delegate_to_the_kit() -> None:
    assert brain.AskError is kit_brain.AskError and brain.Reply is kit_brain.Reply
    assert issubclass(brain.BrainClient, kit_brain.BrainClient)
    assert issubclass(tts.NodeTTS, kit_tts.ElevenLabsTTS)
    assert tts.truncate_for_tts is kit_tts.truncate_for_tts
    assert issubclass(stt.STT, kit_stt.STT) and stt.STTError is kit_stt.STTError
    assert logsafe.redact_text is kit_logsafe.redact_text
