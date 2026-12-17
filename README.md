# nao-fair-server

*Operator backend of the NAO Fair app for one NAO.*

![Python](https://img.shields.io/badge/python-3.12-blue?style=flat-square)
![CI](https://img.shields.io/github/actions/workflow/status/icampus-wildau/nao-fair-server/ci.yml?style=flat-square&label=CI)
![License: Apache 2.0](https://img.shields.io/badge/license-Apache%20License%202.0-blue)

App to manage the features of the NAO Fair app for one NAO:

- Run the robot's conversation on embedded [Zuruf](https://github.com/vschroeter/Zuruf)
- Store scenarios, load them into a draft, and explicitly apply configuration
- Connect to the robot and control its features
- Control autostart assignments for the NAO

It listens on `127.0.0.1:8000` and can be accessed via the [NAO Fair frontend](https://github.com/icampus-wildau/nao-fair-frontend). The combined install with the frontend is at [nao-fair](https://github.com/icampus-wildau/nao-fair). The steps below are for this repository on its own.

The server supports Python **3.12** only. The robot extra also needs Linux x86-64: `naoqi-control` requires Python 3.12, and the locked [`qi`](https://pypi.org/project/qi/) wheel has no Windows or Linux ARM build. On Windows, use WSL or the Dev Container in [INSTALL.md](INSTALL.md).

The conversation engine is [Zuruf](https://github.com/vschroeter/Zuruf) with its `webrtc` extra, embedded in this process and used through its public Python API; there is no other conversation path ([architecture](docs/behavior.md#architecture)). Zuruf is not on PyPI yet: `pyproject.toml` takes it from Git at a full commit SHA (`[tool.uv.sources]`), and Pipecat comes only through Zuruf. Installing therefore needs Git, and, while the Zuruf repository is private, a GitHub account that can read it (for example `gh auth login` and `gh auth setup-git`). To move the pin, change the `rev` there to the new full SHA and run `uv lock`; the frontend pins `zuruf-client` to the same SHA.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. uv uses a Python 3.12 from `PATH` or installs its own.

```bash
git clone https://github.com/icampus-wildau/nao-fair-server.git
cd nao-fair-server
uv sync --locked --extra dev                  # API, browser test and tests, no robot
# uv sync drops extras that this command does not name:
uv sync --locked --extra dev --extra robot
```

The robot libraries come from PyPI, Zuruf from Git (see above). OpenAI and Gladia keys are set in the app under **System → Schlüssel**, or with `OPENAI_API_KEY` and `GLADIA_API_KEY` in the process environment (no `.env` file is read). The app never receives the stored value. `NAO_BRIDGE_TOKEN` is the microphone-bridge path token.

## Start

```bash
uv run nao-fair   # http://127.0.0.1:8000 ; Ctrl+C stops it
```

The process starts with no robot connected. Prompts, scenarios, dialogs, and settings can be edited before a connection. Loading or saving a scenario leaves the runtime unchanged; **Lokal speichern** applies configuration on the server. With a robot connected, **Speichern und übertragen** also sends it to the robot. A successful connection sends the applied configuration and opens the robot's Zuruf session. The microphone bridge is required for a conversation, while other robot controls work over NAOqi alone. A conversation starts only on an operator action (manual activation); what is retained, cleared and spoken on failures is in [behavior](docs/behavior.md#conversation-behavior-at-a-glance).

Latency and announcements have their own fields: **LLM-Studio → Modell / Generierung** sets the reasoning effort, preparing the request at activation, the conversation history length and the limit per model request; **Roboter → Sprache & Audio** switches follow-up questions without activation; **Roboter → Ansagen & Befehle** sets holding phrases (on/off, delay, German texts), spoken error messages (a switch and German text per error class, the pause between them) and the voice commands `repeat` and `start_over` with their phrases (`stop` is always on). Empty fields use Zuruf's defaults, shown as placeholders ([behavior](docs/behavior.md#the-conversations-zuruf-project)).

**System → Erweitert** sets Zuruf settings without a form of their own (session timings, other phrases, another STT or LLM provider or model) through a form generated from Zuruf's schema or a TOML editor. The server allows only `answer`, `phrases`, `session` (without activation, commands, recordings and traces), `services.stt` and `services.llm`, checks every draft and refuses an Apply with errors; keys never go there. Details and limits: [behavior](docs/behavior.md#advanced-zuruf-settings).

The log shows Fair at info (one timing line per turn, no visitor words) and everything else at warning, with Zuruf's key mask.

The first start initializes a database with built-in settings, a German system
prompt, and a short, friendly personality. Knowledge, local context, pronunciation
rules, recognition vocabulary, dialogs, scenarios, and sensor actions start empty.
Local context is optional. Edit and apply content through the app/API; existing
databases retain their configuration when the server is updated. Defaults live
in `nao_fair/defaults.py` and `nao_fair/seed.py`;
no external config or prompt files are needed.

To serve the app from this process, build [nao-fair-frontend](https://github.com/icampus-wildau/nao-fair-frontend) and set `NAO_FAIR_FRONTEND_DIR` to its `dist` directory. The default is `../nao-fair-frontend/dist`. Without that build, the API still starts. For live frontend updates, run `pnpm run dev` in the frontend checkout and open [http://127.0.0.1:5173](http://127.0.0.1:5173). From a [nao-fair](https://github.com/icampus-wildau/nao-fair) checkout, `./start-nao-fair.sh` and `./start-nao-fair-dev.sh` do this.

## Test the conversation without a NAO

```bash
uv sync --locked --extra dev --extra robot   # omit --extra robot for a browser-only setup
```

Restart the server, open **System → Tests**, and click **Mikrofontest starten**. Browsers allow the microphone on `http://127.0.0.1:8000` or `http://localhost:8000`; the test admits only those names or an IP address. Set the Gladia key, and the OpenAI key when the LLM is enabled. Only one browser test can run at a time. Disconnect a connected robot first. The page talks to an isolated Zuruf session of the applied scenario over OpenAI Realtime and WebRTC and speaks the answers with the browser's own speech synthesis.

```bash
uv run pytest   # simulated: fake NAOqi, fake bridge, Zuruf's fake services; no cloud calls
```

CI on Linux installs every extra. The Windows job checks the API-only environment. Robot support on Windows still needs WSL or the Dev Container, and a hardware check.

## Development documentation

- [AGENTS.md](AGENTS.md): change boundaries and verification guidance.
- [GLOSSARY.md](GLOSSARY.md): domain terms shared with the UI and Standby.
- [Current behavior](docs/behavior.md): configuration, connection, speech, dialogs, and robot handoff.
- [Migration baseline](docs/migration-baseline.md): the workflow tests of the Zuruf migration and the tickets that changed them.
- [ADR index](docs/adr/README.md): decision reasons and superseded history.
