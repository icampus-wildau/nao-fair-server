# NAO Fair server

For domain changes, read [GLOSSARY.md](GLOSSARY.md) and the affected section of
[docs/behavior.md](docs/behavior.md). For an architectural change, consult the
[ADR index](docs/adr/README.md). Setup and test commands are in [README.md](README.md).

## Change boundaries

- `app.py` exposes the HTTP/WebSocket API; `models.py` defines strict payloads.
  Update frontend API types and consumers when changing that contract.
- `runtime.py` owns applied state, connection and conversation lifecycle, event
  publication, and action dispatch. `store.py` owns SQLite persistence and legacy
  scenario migration; `compose.py` composes the conversation's Zuruf project from
  the packaged `zuruf.toml`, the applied snapshot and the secrets (and still builds
  the booth's prompt sections).
- `conversation.py` wraps the robot's one embedded Zuruf session; `runtime.py` opens
  and closes it and turns its events into the conversation state and lines.
  `operator_gateway.py` mounts Zuruf's control/watch gateway on that session
  ([Operator channels](docs/behavior.md#operator-channels)).
  `robot/device.py` is the `Nao` Zuruf device; `robot/live.py` adapts real NAOqi and
  the microphone stream. `browser_test.py` owns the browser
  microphone test (its own Zuruf session and Realtime gateway). `booth/` is the old
  pipeline; F1 deletes what is left of it. The standalone
  `nao-pipe-cat-devcontainer` is not imported.
- `touch.py` and `dialog.py` have Python 2.7 counterparts in
  `nao-fair-autostart`. Assignment changes also affect `robot/autostart.py` and
  the robot's `contract.py`, `engine.py`, and `service.py`.
- Built-in defaults in `seed.py` and `defaults.py` affect new databases only;
  `booth/config.py` is the old pipeline's own config. Setting ranges live only in
  `catalog.py` (`TIMING_RANGES`, `SPEECH_SPEED_RANGE`, `GLADIA_REGIONS`, `LANGUAGE_PATTERN`). Use temporary test data to verify them;
  preserve the operator's `data/` directory and secrets.
- `active_setup_id`, legacy preset/setup models, and store methods remain for
  compatibility. The current API exposes scenarios; these names are not a reason
  to reintroduce setup activation.

## Verification

Use the existing tests for the affected behavior, then the server suite for
runtime/API changes. API tests use temporary stores and the test driver;
`test_server.py` is a test-only entry point. A browser test runs the real cloud
pipeline and is distinct from that driver. Report hardware or cloud validation
only when it was actually performed.

Dependencies are registry releases in `pyproject.toml` and `uv.lock`, except
Zuruf: it is pinned by full commit SHA from Git in `[tool.uv.sources]` (approved in
vschroeter/Zuruf#476/#482) and brings the only Pipecat; do not add `pipecat-ai`
directly. Python is 3.12 only. The frontend's `zuruf-client` pin uses the same SHA;
move both together. Do not commit an editable or sibling Zuruf. From this
checkout, a temporary sibling overlay is `uv add --editable ../../naoqi-control`
(likewise for the bridge client or protocol); restore both files afterward.
