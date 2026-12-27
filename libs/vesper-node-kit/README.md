# vesper-node-kit

Shared discipline for Vesper node bodies (Mini-Vesper `vesper_node` backend, StackChan shim):
brain `/ask` client (bearer, 30 s, no retries, no redirects, 1000-char limit, channel `node`),
ElevenLabs TTS (4 s, 500-char cap, cache, in-flight dedup), cloud STT chain, log redaction.
Decision record: `stackchan-vesper/docs/shared-library.md` (task 04a).

    cd libs/vesper-node-kit
    uv venv && uv pip install -e '.[dev]'
    .venv/bin/pytest

## Versioning and pinning

Semver (`pyproject.toml` version == `vesper_node_kit.__version__`, tested). Breaking change =
major bump; consumer-specific needs are additive (new optional parameter whose default is the
existing behaviour). Release tags `vesper-node-kit-vX.Y.Z` are created by Kev at rollout; until
then consumers pin the full commit SHA:

```toml
dependencies = ["vesper-node-kit==0.1.0"]

[tool.uv.sources]
vesper-node-kit = { git = "https://github.com/proton-pidgeon/muse-charm.git", rev = "<full sha>", subdirectory = "libs/vesper-node-kit" }
```

Nothing upgrades automatically; each consumer moves its own pin in a reviewed commit, with
its own suite green on the new version.
