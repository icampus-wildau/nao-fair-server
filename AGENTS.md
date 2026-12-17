# NAO Fair server

For domain changes, read [GLOSSARY.md](GLOSSARY.md) and the affected section of
[docs/behavior.md](docs/behavior.md). For an architectural change, consult the
[ADR index](docs/adr/README.md). Setup and test commands are in [README.md](README.md).

## Change boundaries

- `app.py` exposes the HTTP/WebSocket API; `models.py` defines strict payloads.
  Update frontend API types and consumers when changing that contract.
- `runtime.py` owns applied state, connection and conversation lifecycle, event
  publication, and action dispatch. `store.py` owns SQLite persistence (no
  migrations: never rewrite an existing database); `compose.py` composes the
  conversation's Zuruf project from the packaged `zuruf.toml`, the applied snapshot
  and the secrets. `advanced.py` owns the allowlist, schema and check of the advanced
  Zuruf settings (System → Erweitert); keep its allowlist and
  [behavior](docs/behavior.md#advanced-zuruf-settings) in step.
- `conversation.py` wraps the robot's one embedded Zuruf session; `runtime.py` opens
  and closes it and turns its events into the conversation state and lines.
  `operator_gateway.py` mounts Zuruf's control/watch gateway on that session
  ([Operator channels](docs/behavior.md#operator-channels)).
  `robot/device.py` is the `Nao` Zuruf device; `robot/live.py` adapts real NAOqi and
  the microphone stream, `robot/eyes.py` the face LEDs. `browser_test.py` owns the
  browser microphone test (its own Zuruf session and Realtime gateway). There is one
  conversation implementation ([ADR 0014](docs/adr/0014-one-embedded-zuruf-conversation.md)):
  use Zuruf's public API (`zuruf`, `zuruf.homeassistant`, `zuruf.voice`,
  `zuruf.hermes`), never its submodules or Pipecat; `tests/test_boundaries.py` checks
  it. File a missing piece in Zuruf instead of rebuilding it here.
- `touch.py` and `dialog.py` have Python 2.7 counterparts in
  `nao-fair-autostart`. Assignment changes also affect `robot/autostart.py` and
  the robot's `contract.py`, `engine.py`, and `service.py`.
- Built-in defaults in `seed.py` and `defaults.py` affect new databases only.
  Setting ranges live only in `catalog.py` (`TIMING_RANGES`, `SPEECH_SPEED_RANGE`,
  `GLADIA_REGIONS`, `LANGUAGE_PATTERN`). Use temporary test data to verify them;
  preserve the operator's `data/` directory and secrets.
- Scenarios are the only stored combinations. Presets, setups and `active_setup_id`
  were removed (no aliases); older databases keep their tables unread.

## Verification

Use the existing tests for the affected behavior, then the server suite for
runtime/API changes. API tests use temporary stores and the test driver;
`test_server.py` is a test-only entry point whose robot runs a real Zuruf session with
fake services. A browser microphone test runs the applied project against the real
cloud services and is distinct from that driver. Report hardware or cloud validation
only when it was actually performed.

Dependencies are registry releases in `pyproject.toml` and `uv.lock`, except
Zuruf: it is pinned by full commit SHA from Git in `[tool.uv.sources]` (approved in
vschroeter/Zuruf#476/#482) and brings the only Pipecat; do not add `pipecat-ai`
directly. Python is 3.12 only. The frontend's `zuruf-client` pin uses the same SHA;
move both together. Do not commit an editable or sibling Zuruf. From this
checkout, a temporary sibling overlay is `uv add --editable ../../naoqi-control`
(likewise for the bridge client or protocol); restore both files afterward.
