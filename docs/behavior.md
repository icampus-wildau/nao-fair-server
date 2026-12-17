# Current NAO Fair behavior

Reference for changes to configuration, runtime, and Standby. Definitions belong
in [the glossary](../GLOSSARY.md); reasons belong in [ADRs](adr/README.md).
Payload fields and validation ranges are defined by `nao_fair/models.py` and
`catalog.py`; HTTP and WebSocket routes are in `app.py`.

## Architecture

There is one conversation implementation: [Zuruf](https://github.com/vschroeter/Zuruf),
embedded in this FastAPI process and used only through its public Python API
(`zuruf`, pinned by commit in `pyproject.toml`). Pipecat comes only through Zuruf; Fair
imports neither Pipecat nor Zuruf internals (`tests/test_boundaries.py`). The former
booth pipeline, its browser PCM socket (`/api/browser-audio`), Fair's transcript store
and relay, its second history timer, and presets/setups are gone (vschroeter/Zuruf#500).

| Part | Fair | Zuruf |
|---|---|---|
| Content, scenarios, drafts, Apply, revisions | SQLite (`store.py`), `runtime.py` | — |
| The conversation's settings | `compose.py`: packaged `zuruf.toml` plus a `ProjectOverlay` of the applied state | `ZurufProject`, its validation and `check()` |
| The robot's conversation | `conversation.py` opens one session per robot connection | `ZurufSession`: activation gate, STT, turn end, answers, tools, follow-up, history, idle reset, spoken feedback |
| The robot as a device | `robot/device.py` `Nao(ZurufDevice)`: bridge microphone, native TTS by sentence, eyes, four gesture `@action`s | device contract, sentence delivery, delivery timeout |
| NAOqi, bridge socket, Standby, buttons, dialogs, phrases | `robot/live.py`, `robot/bridge_audio.py`, `dialog.py`, `touch.py` | `WebSocketAudioSource` (redial), `external_speech` for scripted lines |
| Operator windows | Fair channel `/api/events` | `ZurufGateway` control/watch on `/api/zuruf`, read with `zuruf-client` |
| Browser microphone test | `browser_test.py`: owner socket, isolated session, client secrets | `RemoteDevice(delivery="text")`, Realtime over WebRTC |
| Diagnostics | `GET /api/system`, a per-turn timing line | `turn_finished` spans, `LogFilter` |

The rules below say what an operator sees; the [operator channels](#operator-channels)
say which socket carries what.

### Conversation behavior at a glance

- **Manual activation.** A robot conversation starts only on an operator action: the
  start button, a typed message, or a bound sensor (tap, double tap, long press). There
  is no wakeword and no barge-in (the robot's own voice would trigger them); while the
  robot speaks, a voice interruption is not possible, only stop, stop speech or a
  dialog action. After an answer the follow-up window listens once more without a new
  activation (`follow_up_delay_seconds` after the last sentence).
- **Stop phrases and name aliases.** Zuruf's spoken stop command (the stop words of its
  German phrase pack, e.g. "NAO stopp") works while the robot listens; it ends the turn and clears the history
  (`stop_clears_history`). The command matcher accepts the robot's name and the aliases
  `NAO`, `Nau` and `Now` (minus the robot's own name). Aliases match commands only;
  transcripts and the visible lines keep what the visitor said.
- **Retention.** The visible conversation is Zuruf's history of the robot's session,
  nothing else. It is cleared by a robot or language Apply, stop-and-clear, a spoken
  stop, the idle reset (`history_reset_seconds` without a turn), a disconnect or robot
  switch, and a server restart. Ordinary stop, stop speech, interaction Apply, the
  volume and speed sliders and a dialog reset keep it. A window that reloads or rejoins
  gets what Zuruf still retains (`ready.snapshot`). Interim transcripts and
  transcription-only lines (model off) are shown live and are not retained. The browser
  test has its own history, which ends with the test.
- **Default feedback.** Failed turns (no speech, a lost STT connection, a model error,
  a timeout) get Zuruf's default spoken feedback through the robot's own voice, once per
  cooldown (10 s); the operator sees `action.failed` `conversation`. The robot's own
  speech failures (`device_error`) and delivery timeouts stay silent. Fair adds no
  phrases of its own.

### Remaining limits

- No physical NAO and no live cloud have run this build yet; hardware timings (voice
  tail, `stopAll` to silence, characters per second) are listed under
  [Answer speech](#answer-speech) and wait for #503.
- No acoustic echo reference: the robot cannot be interrupted by voice; manual
  activation and the follow-up delay keep its own voice out of the microphone.
- The operator channel has no token and no login; it trusts loopback and the app's
  origin. The browser test admits only `localhost` and IP-address origins.
- The browser test's Realtime gateway admits the Realtime device under Zuruf's
  `device` role name (Zuruf d6ee334f requires it for `/v1/realtime`); nothing uses
  Zuruf's own-protocol device clients (vschroeter/Zuruf#434).
- Direct audio changes carry no revision (last write wins); the robot language
  select offers de and en.

## Configuration and scenarios

- The browser holds drafts. With a robot connected, **Speichern und übertragen**
  applies them and sends them to the robot. Without a robot, **Lokal speichern**
  applies them on the server only; the next successful connection sends that
  applied configuration. **Zurücksetzen** returns to the applied values.
- A scenario stores the language draft and interaction mappings, including
  dialogs, the active dialog, and Armed. Robot/audio settings stay outside it.
  Prompt selections refer to content ids: loading uses the latest saved wording.
  Other scenario values are captured at save time.
- Loading a scenario replaces the Studio drafts and selects it. Saving or
  updating a scenario stores those drafts. Neither operation applies them.
  The selected scenario can differ from both the draft and the applied state.
- Saving content changes the library. Applying the language draft captures the
  selected wording; later library edits do not silently retune the conversation.
- The prompt order is personality, system prompt, selected knowledge in order,
  then local context. HTML comments are stripped and `{robot_name}` becomes Zuruf's
  `{assistant_name}`, which Zuruf fills. Zuruf's clock provider adds the time. TTS
  replacements and STT vocabulary are processing inputs, not prompt sections.

| Operation | Runtime effect |
|---|---|
| Apply `robot` or `llm` | Switch the running Zuruf session to the new project (`session.apply(when="now")`, which interrupts a running turn), close the follow-up window, forget the conversation and its visible lines even when no setting changed, set the microphone/speech-recognition input, return to Idle; stop a browser microphone test. Also without a session (test driver, failed session) the lines go |
| Apply `advanced` | As `robot` and `llm`, after the check of the [advanced settings](#advanced-zuruf-settings) |
| Apply `interactions` | Update mappings and reconcile dialog position; keep the conversation and context |
| Direct volume/speed slider | Persist on release and retune audio, keeping the conversation and context |
| Load/save scenario or save library text | No change to applied runtime configuration |

Apply checks `expected_revision` before anything changes; a stale revision returns
HTTP 409. A robot or language Apply that the session cannot take (a missing key, an
invalid service) returns HTTP 502 with `action.failed` (`apply`) and changes nothing:
no stored row, no `config.applied`, the old configuration and conversation run on.
Events update the applied state in all windows. The exact transitions are in
[Conversation transitions](#conversation-transitions). A dirty draft in another window is retained
with a notice; a clean draft follows the new state. Studio applies language and
interactions through their separate API calls, so a combined Studio Apply is not
one atomic request.

### Settings contract

One table, `catalog.TIMING_RANGES`, with `GLADIA_REGIONS` and `LANGUAGE_PATTERN`,
defines the limits for the server models, scenario save, Apply and the Studio. The
server publishes them with `/api/robot/capabilities` (`timing_ranges`,
`gladia_regions`, `language_pattern`); the Studio takes its input limits and
checks from there. They lie inside what the pinned Zuruf commit accepts, so a
valid applied configuration never fails when it is later mapped to a Zuruf overlay.
Nothing is clamped: an invalid value is a HTTP 422 whose message names the field
and the range, returned before any applied state, session or stored row changes.
Messages carry no submitted value, so they cannot echo a key.

The applied fields carry Zuruf's names (no aliases):

| Field | Accepted | Zuruf setting and range |
|---|---|---|
| `listen_seconds` | 0.1 to 60 s | `[session] listen_seconds`, above 0 to 60 |
| `follow_up_delay_seconds` | 0 to 2 s | `[session] follow_up_delay_seconds`, 0 to 2 |
| `history_reset_seconds` | 1 to 3600 s | `[session] history_reset_seconds`, 0 to 86400 |
| `response_timeout_seconds` | 1 to 180 s | `[session] response_timeout_seconds`, above 0 to 300 |
| `region` | `eu-west`, `us-west` | `[services.stt.options] region` |
| `endpointing_seconds` | 0.01 to 10 s | `[services.stt.options] endpointing_seconds` |
| `max_utterance_seconds` | whole number 5 to 60 s (no `10.0`, no `10.5`) | `[services.stt.options] max_utterance_seconds` |
| `audio_enhancer` | true/false | `[services.stt.options] audio_enhancer` |
| `language` | two lowercase letters, e.g. `de` | `language` (ISO 639-1) |
| `tts_language` | two lowercase letters | the NAO's own TTS, stays with Fair |
| `speech_speed` | whole number 50 to 400 % (`catalog.SPEECH_SPEED_RANGE`) | the NAO's own TTS, stays with Fair |
| `temperature`, `max_tokens` | 0 to 2; whole number 1 to 128000 | `[services.llm]` |
| `holding_late_seconds` | empty or 0.1 to 10 s | `[session.holding_phrases] late_seconds`, above 0 to 10 |
| `feedback_cooldown_seconds` | empty or 0 to 3600 s | `[session.feedback] cooldown_seconds`, 0 to 3600 |
| `answer_timeout_seconds` | empty or 1 to 300 s | `[answer] timeout_seconds`, above 0 |
| `history_turns` | empty or whole number 0 to 1000 | `[answer] history_turns`, 0 and more |
| `reasoning_effort` | empty, `none`, `low`, `medium`, `high` (`catalog.REASONING_EFFORTS`) | `[services.llm] reasoning_effort` |
| `feedback` | switches of `catalog.FEEDBACK_CLASSES` only | `[session.feedback] <class>` |
| `voice_commands` | `repeat`, `start_over` (`catalog.VOICE_COMMANDS`) | `[session.commands] enabled`, after `stop` |
| `phrases` | the keys of `catalog.PHRASE_KEYS`; lists for holding phrases and commands | `[phrases.de]` |

The optional fields of vschroeter/Zuruf#632 are empty (`null`, or no key) by default,
which means Zuruf's default. `/api/robot/capabilities` also lists `reasoning_efforts`,
`feedback_classes` and `voice_commands`; `GET /api/config/zuruf-defaults` names
Zuruf's values for empty fields (answer limits, holding delay, feedback switches and
cooldown, and the built-in German phrases), which the screens show as placeholders.
Phrases are trimmed, and an empty text or list is unset.

`speech_speed` has one range for Apply, the audio slider and the Studio: NAO's
ALTextToSpeech accepts its `speed` parameter from 50 to 400 %, and the browser test
maps it to a speech rate of 0.5 to 4. Zuruf's cross-field rule (`listen_seconds`
below `max_input_seconds`, default 120 s) holds for every accepted value. Data
written under older names or wider ranges (for example `listening_timeout_secs` or
region `eu`) is not upgraded: an old database is recreated.

### The conversation's Zuruf project

`compose.py` builds the one project for the robot and the browser test
(`Runtime.project(robot_name)`, `Runtime.credentials()`): the packaged base
`nao_fair/zuruf.toml` with a `ProjectOverlay` from the applied state and the content
captured at the last language Apply.

| Applied | Zuruf |
|---|---|
| personality, system prompt | `[prompt] personality`, `system_prompt` |
| selected knowledge in order, then local context | `[knowledge] documents` `knowledge-1`… and `local-context`, all `always = true` |
| `{robot_name}` in that text | `{assistant_name}`, filled by Zuruf from `[assistant] name` |
| robot name (NAO without a robot) | `[assistant] name`; aliases `NAO`, `Nau`, `Now` match the name in voice commands, never rewrite a transcript |
| enabled STT vocabulary | `[services.stt] vocabulary` (Zuruf adds the name) |
| `llm_model`, `temperature`, `max_tokens`, `reasoning_effort` | `[services.llm]` OpenAI Responses; `llm_enabled = false` is provider `none` |
| `prompt_warmup` (Studio → Modell) | `[answer] prompt_warmup`: `on_activation` or `off` |
| `history_turns`, `answer_timeout_seconds` (Studio → Modell) | `[answer] history_turns`, `timeout_seconds`, when set |
| `follow_up` (Roboter → Sprache & Audio) | `[session] follow_up` |
| `holding_phrases_enabled`, `holding_late_seconds` (Roboter → Ansagen & Befehle) | `[session.holding_phrases]` with `mode = "delay"` (Fair has no intent classes) and `prewarm = false` (nothing to synthesize); without the switch no section |
| `feedback`, `feedback_cooldown_seconds` | `[session.feedback]`: the set switches and the cooldown |
| `voice_commands` | `[session.commands] enabled = ["stop", ...]`; `stop` is always on |
| `phrases` | `[phrases.de]`: holding phrases, the feedback texts and the command phrases |
| timing and Gladia fields | as in the table above |

The base fixes manual activation, Smart Turn, `barge_in = false`, no wakeword, the
stop command with `stop_clears_history` and one clock provider (`[providers.clock]`,
Europe/Berlin). The defaults of the fields of vschroeter/Zuruf#632 keep the behaviour
from before: follow-up on, no holding phrases, only `stop`, Zuruf's spoken feedback
and phrases. The `timeout` feedback also covers "nobody spoke after the activation"
(`no_speech`) until Zuruf has a class of its own (vschroeter/Zuruf#631); a new class is
one entry in `catalog.FEEDBACK_CLASSES` and the frontend's table.

Holding phrases and spoken feedback reach both devices although the session runs
with `services.tts = fake`: the robot's `Nao.speak` gets a holding phrase as segment 0
of the turn's answer and feedback as a `say` line; the browser test's Realtime device
gets both as `response.output_text.delta` (a holding phrase with `zuruf.kind =
holding_phrase`), which its page speaks (`test_spoken_announcements.py`). HTML comments
are stripped; empty texts are left out. Both devices get identical content and
differ only in the assistant's name. Volume, speech speed, TTS language, posture,
microphone and the pronunciation rules (`compose.pronunciation`) stay with Fair and
the robot's own speech. Operator secrets win over environment values and reach the
session only as `Credentials`, never in the overlay.

### Advanced Zuruf settings

**System → Erweitert** sets Zuruf settings that have no form of their own
(vschroeter/Zuruf#624): answer limits, holding phrases and other phrases, session
timings, another STT or LLM provider or model. They are a free-form overlay in the
shape of Zuruf's `ProjectOverlay`, stored as `zuruf_settings` in the applied state and
applied as the screen `advanced` through the same draft, revision and Apply as the other
screens (an Apply like `robot` or `llm`: the session switches and forgets the
conversation). Scenarios do not carry them.

- **Composition** (`compose.py`). The overlay `NAO Fair advanced settings` is applied
  after the curated one and wins. When it chooses another `services.stt.provider` than
  `gladia`, the curated Gladia options are left out and the STT vocabulary is kept; when
  it chooses another `services.llm.provider` than `openai`, the curated model,
  temperature and token limit are left out. With the robot screen's **Modell im
  Gespräch** off, its `services.llm` is ignored, so that switch still turns answers off.
  The curated screens name each field the overlay overrides, the fields of
  vschroeter/Zuruf#632 included (reasoning effort, answer limits, follow-up, holding
  phrases, feedback switches and texts, command phrases); voice commands never
  overlap, as `session.commands` stays excluded.
- **Allowed** (`advanced.py`, enforced by the server): `answer`, `phrases`, `session`
  except `activation`, `commands`, `recordings_directory` and `trace_directory`,
  `services.stt`, `services.llm`. Everything else (`services.tts`, `audio`, `plugins`,
  `providers`, `assistant`, `prompt`, `knowledge`, `language`, `name`) is a finding.
  Recordings and traces are excluded because they would write visitor audio and text to
  disk.
- **Form.** `GET /api/config/advanced` serves the allowed part of
  `ZurufProject.schema()` with its `$ref`s resolved, the stored settings, and the
  allowed part of the project without them (`base`, the form's placeholders, with every
  phrase of the conversation language) and with them (`effective`). A new Zuruf setting
  in that part appears without work in Fair. The frontend renders tables, strings,
  numbers, booleans, enums, string lists and option maps; anything else is set in the
  TOML editor, which edits the same overlay.
- **Checks.** `POST /api/config/advanced/check` returns findings: the allowlist, keys
  (a key name such as `api_key` or a value that looks like a key; no value is ever
  echoed), the `ProjectOverlay` parse, the composition, and `project.check(credentials)`.
  A missing key is a warning, as the other screens apply without keys; an error the
  project already has without the overlay is a warning there, too. Apply runs the same
  check and refuses any error with HTTP 422, before the revision check and before
  anything changes.
- **Limits.** Keys never go into the overlay. A provider without a Fair key slot (for
  example Anthropic or Deepgram) reads its key from the server's environment, and only
  if its Zuruf extra is installed; the check reports a missing extra as an error and a
  missing key as a warning. The robot and the browser speak themselves, so no TTS
  setting has an effect.

Scenarios (`/api/scenarios`) are the only stored combinations. Presets, setups,
`active_setup_id` and the stored prompt snapshot are gone without a migration: a
database that still has their tables or keys starts and keeps them untouched, and
nothing reads them (vschroeter/Zuruf#500).

A scenario stored before a language setting existed loads with its default
(`scenarios.public_scenario`).

Sources: `runtime.py`, `compose.py`, `advanced.py`, `scenarios.py`; tests in
`test_mvp_validation.py`, `test_applied_content.py`, `test_operator_ux.py`,
`test_advanced_settings.py`, `test_latency_announcements.py`,
`test_spoken_announcements.py`.

## Connection, conversation, and transcript

- A successful NAOqi connection is enough for speech, motion, and gesture tests.
  The microphone bridge is needed for a robot conversation, not for attaching
  the robot. Bridge redial or conversation failure keeps the NAOqi connection;
  a failed NAOqi health check disconnects it.
- The robot's conversation is one embedded Zuruf session (`conversation.py`), opened
  by `runtime.py` after the NAOqi link is up with a `robot/device.py` `Nao` device bound
  to the link, and closed before the link closes (disconnect, NAOqi loss, robot switch,
  server shutdown). Connect does not wait for it. A session that fails to open (no
  cloud keys, for example) reports `action.failed` with action `conversation`; the
  robot stays connected for phrases, gestures, dialogs and Armed, and the next
  activation or typed message tries to open it again. A teardown while the session
  still opens waits for it and closes it; events of a closed or replaced session are
  dropped. Closing an operator window never touches the session.
- Conversation state, visible conversation lines, idle reset and conversation errors
  come from the session's events: the four states from each event's display state,
  user and assistant lines as they enter Zuruf's history, `history_cleared` (idle
  reset via `[session] history_reset_seconds`, stop phrase, stop-and-clear) clears the
  lines once, and an `error` event reports `action.failed` (`conversation`). Fair has
  no history timer of its own. Activation, interrupt, clear and typed text use the
  session's public operations.
- The bridge is a Zuruf audio source (`robot/bridge_audio.py`), read by the robot's
  Zuruf session through the attached device. It checks the
  format announcement before audio (16 kHz mono PCM16, whole samples) and reads
  the bridge version and dropped chunks from status messages. A broken contract,
  a released robot microphone or a lost socket is a loss: the Zuruf session ends
  a listening turn and redials; the operator sees the bridge as not ready.
  Switching the microphone or speech recognition off pauses the device's input
  (`Nao.pause_input`): Zuruf stops reading, the socket closes, and it is no loss
  (bridge readiness unknown, no warning). A new connection never continues the
  previous one.
- The eyes follow the session's display state (`Nao.show_display_state`): idle
  white, listening blue (also while a follow-up window is open), the user speaking
  cyan, thinking yellow, speaking green. Idle with the input paused is dim grey, idle
  with the bridge lost is red, an unavailable device is off. The link subscribes each
  of the seven sensors once and again, replacing the old callbacks, whenever the
  attached device changes; a press scheduled before that is dropped.
- Disconnect stops speech and conversation, cancels a running gesture, clears
  model context and transcript, closes the laptop's bridge socket, and releases
  Standby. It preserves applied configuration and the current posture. The robot
  bridge process stays up. Switching robot addresses first disconnects.
- An unfinished connect can be aborted. A late success must not attach that
  robot. A connection failure retains the attempted address and failure but no
  robot name; a clean disconnect has no failure.
- Known robots are server data: up to 15 successful addresses with reported
  names, newest first. Choosing an address does not connect; removing a known
  robot does not disconnect. A connection shows a robot name only while attached.
- The four conversation states and the visible lines come from the robot's Zuruf
  session over the operator channel (vschroeter/Zuruf#494). A disconnected app shows
  Idle. Opening/reconnecting a browser receives a `picture` with connection, applied
  configuration, known robots and the running robot session (`zuruf_session`); the
  window then joins that session and gets its state, running turn and retained history
  in `ready.snapshot`. Press flashes, drafts, and secret values are not replayed. The two
  channels are in [Operator channels](#operator-channels).
- The transcript is Zuruf's history; Fair keeps no copy. Disconnect, a different robot
  (both end the session), a cleared conversation (including Zuruf's idle reset), a robot
  or LLM Apply, or restarting the server clears it; a browser reload receives what Zuruf
  still retains. Stopping a conversation without clearing keeps it. Fixed phrases, test
  speech, dialog lines and reset announcements enter Zuruf's history as NAO lines with
  their `source` once their words started (owner decision on #492, see
  [One speaker](#one-speaker)), so the windows show them and the model knows what the
  robot said; they are forgotten with the other lines.
- Browser microphone tests run the applied project (assistant name NAO) in their own
  Zuruf session with its own history; the operator transcript stays untouched. They
  start only on operator action, permit one test at a time, and require no robot
  connection: a robot cannot connect while a test starts or runs. The deterministic
  test driver is a separate mechanism used only by the test server, whose robot runs a
  real Zuruf session with fake services (`nao_fair/test_server.py`).
- The browser test's owner is the window's WebSocket `/api/browser-test` (messages
  `starting`, `ready`, `secret`, `closed`, `error`; the page sends `secret` and
  `stop`). `ready` carries `calls_url` (`/api/browser-test/calls`, the Agents SDK's
  `baseUrl`) and a client secret (`ek_…`, 60 s, bound to this test's device name).
  The page asks for a new secret before every reconnect; a secret of an earlier test
  gets 401. The socket and the calls accept only requests to `localhost` or an IP
  address, from the app's own page or a page on this machine. Provider keys and the
  gateway's token never leave the server.
- A test ends, closing its session and its WebRTC calls before releasing the
  ownership, on `stop`, when the socket closes (navigation, lost window), on a setup
  failure or after 60 s, when no browser call is there for 60 s, on a robot or language
  Apply and on shutdown.
- The page (System → Tests) asks for the microphone only on **Mikrofontest starten**
  (echo cancellation on), then opens the owner socket and calls the session with the
  OpenAI Agents SDK over WebRTC, text output and the extensions `input.activate`,
  `state` and `output_text.played`; a refused negotiation ends the test with a
  message. It activates the first turn and each **Weiter zuhören**; follow-up stays
  Zuruf's. While it speaks an answer it mutes the track, never stops it (a call
  without media for 3 s ends), and reports a sentence as played only after it
  sounded, `done` only after that and the item's `response.done`. After a dropped call
  it asks for a new secret and calls again (three tries, at most five a minute). Stop,
  leaving the tests, a denied microphone, a closed socket or `closed` end the tracks,
  the call, the timers and the socket.

Sources: `runtime.py`, `conversation.py`, `robot/device.py`, `robot/live.py`, `robot/bridge_audio.py`, `browser_test.py`; tests in
`test_pending_connection.py`, `test_disconnect.py`, `test_audio_and_probe.py`, `test_bridge_microphone.py`,
`test_pipeline_lifecycle.py`, `test_event_stream.py`, `test_browser_test.py`.

## Conversation transitions

What each operator or robot action does to the robot's conversation (vschroeter/Zuruf#487).
"State" is the session's `display_state` (`idle`, `listening`, `thinking`, `speaking`);
"lines" are Zuruf's history (its user and assistant messages). A frontend renders both from
the operator channel only (`zuruf-client`: `ready.snapshot` and session events, #494); it
never clears lines on `config.applied` by itself. Events marked "operator" are Zuruf
session events; the others are on Fair's channel.

| Action (API) | From | Result | Events to the windows |
|---|---|---|---|
| Apply `robot` or `llm` (`POST /api/config/apply`) | any state | The open session switches at once, a running turn is interrupted (the robot stops talking), no follow-up window opens, history forgotten, then `idle`. Same session, no reconnect | `config.applied`; operator: `interrupted` (if a turn ran), `configuration_applied`, `history_cleared` |
| same, the session refuses the project | any state | HTTP 502, nothing changes: state, lines, stored and applied configuration stay | `action.failed` `apply` |
| same, no open session (still opening, failed) | `idle` | Stored and published; the next session opens with it | as above |
| any Apply with a stale `expected_revision` | any state | HTTP 409 before any change | none |
| Apply `interactions` | any state | Mappings and dialog position only; state and lines stay | `config.applied` |
| Volume/speed slider (`PATCH /api/robot/audio`) | any state | Hardware retuned and stored; state and lines stay | `config.applied` |
| Load or save a scenario, save library text | any state | Drafts and library only | none for the conversation |
| Start (`POST /api/conversation/start`, button) | `idle` | One voice turn: `listening` | operator: display state `listening` |
| same | `listening` | HTTP 409 "Das Gespräch läuft bereits." | none |
| same, microphone or speech recognition off | `idle` | HTTP 409 "Das Mikrofon ist ausgeschaltet." / "Die Spracherkennung ist ausgeschaltet." | `action.failed` `conversation`, "Gespräch: Mikrofon aus" / "Gespräch: Spracherkennung aus" |
| Typed message (`POST /api/conversation/message`) | `idle`, `listening` | A text turn (`submit_text`): `thinking`, `speaking`, then `idle` or the follow-up window | operator: `transcript`, `committed`, `response…`, `delivery_completed` (visitor and NAO line) |
| same | `thinking`, `speaking` | HTTP 409 "Bitte die laufende Antwort abwarten." | none |
| same, model off (`llm_enabled = false`) | `idle` | Transcription only: the visitor line, no answer, nothing spoken; it never enters the history | operator: `transcribed` (a window shows it until the next snapshot) |
| Stop (`POST /api/conversation/stop`, button) | any state | Interrupt, close a pending or open follow-up window: `idle`; lines stay | operator: `interrupted` (if a turn ran), display state `idle` |
| Stop and clear (`POST /api/conversation/stop-and-clear`, spoken stop) | any state | As stop, then history forgotten | as stop, operator: `history_cleared` |
| Stop speech (`POST /api/speech/stop`, `stop_speech` binding) | `thinking`, `speaking` | The answer is interrupted through the session (the robot stops, no next sentence, no follow-up window): `idle`; then queued phrases and any other speech stop. Lines keep the spoken part | operator: `interrupted`, display state `idle` |
| same | `idle`, `listening` | The turn goes on; only phrases and dialog speech stop | none for the conversation |
| Fixed phrase, test speech (`POST /api/speech/speak`) | any state | Waits for a running answer, then speaks; its text enters the history as a NAO line (`source` `phrase`) once its words started | operator: `external_speech_started`, `external_speech_ended` with the text |
| Dialog reset | any state | A reply (thinking or speaking) is interrupted through the session, the announcement is spoken (a NAO line, `source` `announcement`), then the robot listens again; lines stay | dialog events; operator: `interrupted` (if a reply ran), `external_speech_…` |
| Dialog line (next, previous, repeat) | any state | A reply (thinking or speaking) is interrupted through the session (`interrupted`, not `device_error`), then the line speaks and enters the history (`source` `dialog`); lines keep the spoken part | dialog events; operator: `interrupted` (if a reply ran), `external_speech_…` |
| Idle reset (`history_reset_seconds` without a turn) | `idle` | History forgotten | operator: `history_cleared` (`idle`) |
| A turn fails (no speech, lost STT connection, model error) | `listening`, `thinking` | `idle`; Zuruf's default failure phrase is spoken once per `cooldown_seconds` (10 s) through the robot; a lost STT connection never becomes a line or an answer | `action.failed` `conversation` |

Service modes:

| Applied | Voice turns | Typed turns | Robot speech, gestures | Bridge |
|---|---|---|---|---|
| microphone off | refused (`input_paused`, reason "Mikrofon aus") | answered | work | not read, socket closed, readiness unknown |
| speech recognition off | refused (reason "Spracherkennung aus") | answered | work | as microphone off |
| model off | transcribed, never answered | transcribed only | work | read |
| no cloud keys | session fails to open (`action.failed` `conversation`) | HTTP 409 | work | not read |

Live context and scopes: Fair sets none yet. Zuruf keeps both across `apply` and
`clear_history`, so a later ticket that adds them (dialog step, robot state) must remove
them itself where a robot or language Apply should forget them.

Sources: `runtime.py`, `conversation.py`, `robot/device.py`; tests in
`test_apply_stop_modes.py`, `test_manual_message.py`, `test_mvp_validation.py`,
`test_migration_baseline.py`.

## Operator channels

An operator window uses two sockets on the app's own origin (vschroeter/Zuruf#493).
Decisions vschroeter/Zuruf#478 and #480: the conversation comes from Zuruf's gateway, the
rest stays on Fair's channel.

| | Fair channel `/api/events` | Operator channel `/api/zuruf` (`/api/zuruf/watch`) |
|---|---|---|
| Protocol | Fair's JSON events with `sequence`, a `picture` first | [Zuruf's WebSocket protocol](https://github.com/vschroeter/Zuruf/blob/5eb870273281bb2599dc52a211768adfefc9bbca/docs/reference/websocket-protocol.md) version 1, `zuruf-client` |
| Exists | always | only while the robot's session is open |
| Carries | connection, known robots, applied configuration and revision, robot readiness (bridge, autostart), touch presses, dialog and action results (`action.completed`, `action.failed`), program install, which robot session runs (`zuruf.session`) | the session's state, display state, turns with revisions, the robot's scripted lines (`external_speech_started`/`_ended`, history lines with `source` `phrase`, `dialog`, `announcement`), follow-up, errors, presence, and on join a `ready.snapshot` with the running turn and the retained history |
| Roles | none | `control` or `watch` on `/api/zuruf`; `watch` only on `/api/zuruf/watch`; never `device` |
| Mutations | Fair's HTTP routes, the one place for app actions | none from the app (see below) |

Fair's channel carries no conversation (vschroeter/Zuruf#494): the former relay
`conversation.state_changed`, `transcript.message`, `transcript.replaced` and the picture's
`conversation_state` and `transcript` are gone, and `GET /api/robot/status` no longer has
`conversation_state`. Fair keeps the state it needs for dispatch (refusing a message
mid-answer, toggle, Standby, dialog reset) internal. A session error still reaches Fair's
channel as `action.failed` `conversation` (German text).

Fair channel only, never on the operator channel: connections, configuration and drafts,
dialog position, touch, Standby and Armed, the browser microphone test.

**Session availability.** `zuruf.session` (`session`: `{"id"}` or `null`) and the
picture's `zuruf_session` name the robot's open session by an opaque id, new for every
session; they carry no key, address or project. The operator channel follows it:

| Situation | Operator channel |
|---|---|
| No robot, robot connecting, session still opening or failed to open | upgrade refused with HTTP 503; `zuruf-client` retries with backoff |
| Session open | `hello` with `role` `control` or `watch` gets `ready` with the snapshot |
| Session closes or is replaced (disconnect, NAOqi loss, robot switch, reopen after a failed Apply) | open sockets close with 1012; `zuruf-client` rejoins at once and gets 503 until the next session, whose snapshot starts empty. Nothing of the old session reaches a window afterwards |
| Robot or language Apply | the same session runs on (`session.apply`); windows stay joined and see `history_cleared` |
| Server shutdown | sockets close with 1001 before the session closes |
| An operator window closes | nothing: the robot, the session and its history stay (`on_leave = "keep"`) |

**Roles and policy.** A `watch` client gets every event but no message that changes the
session (`not_allowed`); a `control` hello on `/api/zuruf/watch` and any `device` hello get
`forbidden_role` (4403). The robot's `Nao` device brings the microphone, so the session has
no device slot, and no Realtime endpoint is mounted for it. The upgrade is refused with
403 for a foreign `Origin` (only the app's own origin and pages from this machine, such as
the Vite dev server, are admitted; also `null`) and, while Fair listens on loopback, for a
Host header that names another machine. There is no token: the app has no login and binds
to localhost.

**One place for app actions.** Start, stop, stop-and-clear, typed messages, Apply and
dialog actions go through Fair's HTTP routes (`runtime.py` dispatch, the tables above), so
one operator action is one session command and one turn. The operator app
joins as `control` but sends no `start`, `finish`, `text`, `say`, `interrupt`,
`clear_history` or `command`: they would bypass Fair's checks (service modes, 409 rules,
follow-up closing). A control client's `start`/`finish` works the robot's own microphone,
never a Realtime device; the browser test uses its own isolated session and device
activation (E1, vschroeter/Zuruf#496).

Sources: `operator_gateway.py`, `runtime.py` (`session_listeners`, `zuruf.session`),
`app.py`, `test_server.py` (the browser tests' robot session); tests in
`test_event_stream.py`, `test_operator_ux.py`, `test_test_server.py`.

## Answer speech

How the robot speaks Zuruf's answers, `say` lines and spoken feedback with its own
ALTextToSpeech (vschroeter/Zuruf#490, decision #479).

- **By sentence.** `Nao.speak` takes `answer.sentences()` and `LiveLink.say_answer`
  posts one sentence and returns only when NAOqi's `say` future has finished, not when
  the post returns. Fetching the next sentence tells Zuruf that the previous one has
  sounded; the session's delivery (`delivery_completed`, then the follow-up window of a
  voice turn) comes only after the last sentence ended. Not `chunks()`: a chunk can hold
  5 sentences or 400 characters, and a cut would count it as heard as a whole.
- **Pronunciation.** `nao_fair/speech_text.py` (`NaoSpeechText`) turns typographic dashes, quotes and the ellipsis plain and applies the
  enabled pronunciation rules (`compose.pronunciation`) in one pass: whole words,
  case-sensitive, longest source first, literal replacement, never applied to its own
  output. The link applies it once, to the copy it posts: answer sentences
  (`sentence.text`, not Zuruf's `spoken_text`), feedback, fixed phrases and dialog
  lines. Transcripts, Zuruf's history and the visible lines keep the generated or typed
  text. The rules are per link, set on connect and on every Apply; the Zuruf project has
  no `[services.tts] replacements` (owner decision on #490). The browser test speaks
  with the browser's own speech synthesis (E3, vschroeter/Zuruf#498).
- **Voice settings.** Volume, speed and TTS language are the robot's applied settings
  (`_prepare_audio` on connect and Apply, the slider for volume and speed).
- **Cut.** An interrupt (stop, stop speech, Apply, a dialog reset), a
  `delivery_timeout` or the session closing cancels `speak()`. The sentence waits up to
  1 s for a post still on the qi worker, so no sentence starts after the stop, then
  calls `stopAll` (up to 1.5 s) if the answer still owns the speaker, and re-raises:
  inside Zuruf's 3 s for `speak()` to return. The answer owns the speaker from its post
  until the sentence ends; see [One speaker](#one-speaker) for what other speech does
  meanwhile. The cut sentence's late completion is ignored.
- **Failure.** A sentence that cannot start (no future), ends with an error future,
  exceeds its own limit (NAOqi's length estimate, stretched by 100 / speech speed), or
  finds itself stopped by the link's `stop_speech` or a closing link raises
  `SpeechFailed`: the session ends the turn with `device_error`, speaks no feedback and
  drops the turn from the history (Zuruf's rule for errors without a tool call).
- **Budget.** `[session] delivery_timeout_seconds` stays Zuruf's 30 s;
  `delivery_seconds_per_character` is 0.1 s × 100 / speech speed (0.125 s at the
  default 80 %), so a long answer at a slow speed is not cut. A slider change takes
  effect at the next robot or language Apply.
- **Spoken feedback** is Zuruf's default, once per failed turn and cooldown, through the
  same `speak()`; it never enters the history. `device_error` and `delivery_timeout`
  stay silent.
- **Follow-up tail.** `follow_up_delay_seconds` keeps the applied 0.3 s, measured from
  the end of the last `say` future.
- **`answer.spoken` is not used.** ALTextToSpeech raises word and bookmark events
  (`ALTextToSpeech/CurrentWord`, `\mrk=N\` bookmarks), but they follow the synthesizer,
  not the loudspeaker, and their lead over the audio is unmeasured; they are no echo
  reference either. So the history counts whole sentences.

Accuracy of the history after a cut: it keeps the finished sentences and the sentence
in progress, marked by Zuruf as cut off and only partly heard, however early the cut
came. A sentence posted but cut before it sounded (post on the qi worker) still counts
as in progress. A turn that ends with `device_error` keeps nothing. Fixed phrases,
dialog lines and announcements enter the history as lines of their own (see
[One speaker](#one-speaker)).

Hardware measurements still due: the voice tail after `say` returns versus the 0.3 s
follow-up delay (#292); characters per second at 50, 80, 100 and 400 % for the delivery
budget; the time from `stopAll` to silence and from a cut to the next sentence; whether a
`say` stopped by `stopAll` ends with an error future; the lead of word and bookmark
events over the loudspeaker (before any `answer.spoken`); qi post latency under load.

Sources: `robot/device.py`, `robot/live.py`, `speech_text.py`, `compose.py`,
`runtime.py`; tests in `test_native_speech.py`.

## One speaker

The robot's loudspeaker plays one source at a time (vschroeter/Zuruf#492). Sources are
the session's answer (answers, `say` lines, spoken feedback, through `Nao.speak`) and
Fair's scripted lines: fixed phrases and test speech (`/api/speech/speak`), dialog lines,
and reset announcements, all through the speech queue in `robot/live.py`.

| Sounding now | Arrives | Result |
|---|---|---|
| answer (thinking or speaking) | fixed phrase, test speech | waits in the queue until `Nao.speak` returned, then speaks |
| answer (thinking or speaking) | dialog line | the session interrupts the reply (`interrupted`; the cut sentence stays in the history), then the line speaks |
| answer (thinking or speaking) | dialog reset | as a dialog line; after the announcement the robot listens again (`activate`) |
| fixed phrase | answer sentence | the sentence waits until the phrase's words ended |
| fixed phrase | same action | dropped while playing or waiting |
| fixed phrase | other fixed phrase | queued behind it |
| fixed phrase, announcement | dialog line | queued phrases are dropped, the sounding one is stopped, the line speaks |
| dialog line | next line with yield | dropped while the words sound |
| dialog line | next without yield, previous, repeat | stops it and speaks the new line |
| announcement | reset | stops it, speaks it again |
| anything | stop speech | the session interrupts its reply, then queued and sounding speech stops |

- **Scripted lines are external speech.** With the session open, each scripted line
  speaks inside `session.external_speech(source=..., text=...)` from just before its
  post until its words ended (`source` is `phrase` for fixed phrases and test speech,
  `dialog` or `announcement`): no audio turn starts meanwhile (activation, follow-up
  window), and the display state and the eyes show `speaking`.
- **Scripted lines are history** (owner decision on vschroeter/Zuruf#492, one history
  #478). When the block ends, the line enters Zuruf's history as an assistant message
  with its `source`, so every operator window shows it as a NAO line (`ready.snapshot`
  and `external_speech_ended` with the text) and the model sees what the robot said.
  The text is the line as written, not the robot's pronunciation copy. It is set when
  the post succeeded: a line replaced, discarded or failing before its post leaves
  nothing. NAOqi reports no word progress (see [Answer speech](#answer-speech)), so a
  line cut after its post (stop speech, a dialog line, a reset, a timeout) counts whole,
  as an answer's sentence in progress does. While a turn is unsettled Zuruf holds the
  line and adds it after the turn. Stop-and-clear, the idle reset and a robot or
  language Apply forget these lines like all others; stop and dialog reset keep them.
  Without a session (still opening, failed) Fair shows `speaking` itself while it was
  idle and no history takes the line. A turn that already listens is left alone by
  Zuruf.
- **Position.** A dialog line asks, under the speech lock right before its post,
  whether a newer press or a reset replaced it; a replaced line says nothing and never
  moves the position. The position is written when the words start, so a late end of a
  cut line changes nothing.
- **Reset** ends a reply (also one still thinking: nothing of it is spoken), stops
  dialog and phrase speech, clears the position, speaks the announcement and only then
  listens again; the newest reset that is still current does that. History stays.

Sources: `robot/live.py`, `robot/device.py`, `runtime.py`, `conversation.py`; tests in
`test_one_speaker.py`, `test_speak_queue.py`, `test_dialog.py`.

## Gestures and actions

- Each of the seven triggers has independent tap, double-tap, and long-press
  bindings, each with its own action and enabled flag. Disabling retains its
  action. Empty bindings do nothing. The chest button is not assignable.
- Classify before dispatch. Long press fires at 600 ms (or on release if a tick
  has not yet observed it). When double tap has an enabled action, tap waits
  400 ms after release and double tap fires on the second press. With no enabled
  double-tap action, tap fires on release. Bounce below 50 ms is ignored.
- The same classification is used by the app and Standby. The arm chord consumes
  both bumpers so that it does not also dispatch their assigned gestures.
- A fixed phrase queues behind other fixed phrases; the same action does not
  stack. A dialog line cuts it off. Stopping speech drops queued phrases.

Sources: `touch.py`, `runtime.py`, `robot/live.py`; robot counterparts in
`nao-fair-autostart/nao_fair_autostart/`; tests in `test_dialog.py`,
`test_speak_queue.py`, `test_armed_sync.py` and autostart `test_touch.py`.

## Dialog playback

- At most one dialog is active. Next, previous, repeat, and reset use it; with
  none active they do nothing. Planning lines (`human`, labeled Mensch) are
  skipped, have no spoken delivery, and never become the last spoken line.
- Only the applied active dialog has a position. Position changes when speech
  starts, not merely when requested. Apply preserves it by line id when the
  active dialog stays the same; deleting that line falls back to a surviving
  preceding robot line, or clears the position if none remains. Switching the
  active dialog or selecting none clears it.
- App and Standby share the position. A server restart preserves the robot's
  position; an autostart-process restart clears it.
- With Wrap off, advancing past an end says nothing and stays. New dialogs
  created in the UI have Wrap on and idle reset off. Enabling idle reset in the
  UI starts at five minutes; the API model's omitted-field defaults are separate
  (`wrap=False`, `idle_reset_secs=300`).
- Only an action that speaks a dialog line postpones idle reset. A silent move
  beyond an end, an empty repeat, reset, and its announcement do not postpone it.
- Delivery is plain speech, speech with one accompanying motion (wave left,
  wave right, nod, shake), or animated speech. Sit/stand are standalone actions.
- After a successful sit action, the robot releases body stiffness once it has
  reached a seated posture. A failed or interrupted sit does not release it.
- Next-line yield is on by default, including older bindings without the field.
  While an active-dialog line is speaking, that gesture is dropped, not queued.
  Yield ends with the words, even if an accompanying motion continues. It also
  applies to gesture tests. Previous/repeat still interrupt.
- Dialog reset clears position and interrupts dialog speech, playing/queued fixed
  phrases, and a conversation reply, including one not yet spoken; the robot listens
  again after the announcement ([One speaker](#one-speaker)). Conversation
  and context stay. An accompanying speech motion returns to its starting pose
  and releases stiffness; a standalone motion keeps running.
- A reset announcement is optional plain text; whitespace means silence. Reset
  during the announcement stops and repeats it. Next line interrupts it and
  starts the first robot line; previous/repeat leave it playing; fixed phrases
  wait until it finishes.

Sources: `dialog.py`, `runtime.py`, `robot/live.py`, frontend `DialogsPanel.vue`;
tests in `test_dialog.py`, autostart `test_dialog_playback.py`,
`test_dialog_speakers.py`, `test_motion_playback.py`.

## Standby and Armed

- The separate Python 2.7 autostart process stores one assignment on the robot.
  It contains applied interactions, Armed, volume, speech speed, TTS language,
  and TTS replacements. NAOqi/ALMemory transfers it with acknowledgement. A failed
  push keeps the previous assignment and does not invalidate the connection.
- The app renews its trigger lease about once per second. An explicit release
  or 20 seconds without renewal lets Standby respond when Armed. Bridge redial
  retains the lease. Older applied app configurations without the Armed field
  default to on; the robot assignment contract itself requires an `armed` boolean.
- Both foot bumpers must join before either long press and stay held together
  for at least two seconds. The chord toggles Armed; release both before another
  toggle. It works while the app holds the lease too, provided autostart runs.
- The robot persists Armed and announces Autostart ein/aus. On connect the app
  adopts the robot's switch before pushing its assignment, and follows later
  changes. Apply can change it silently. A change id guards against stale writes;
  a rejected write is retried after reading robot state.
- Standby cannot start a cloud conversation. `start_conversation`,
  `toggle_conversation`, and `stop_and_clear` do nothing there;
  `stop_conversation` stops speech.
- Installing bridge/autostart is separate from assignment sync: the app downloads
  a release and installs it over SSH. The password is used for that install only;
  accepted host keys are remembered. See [ADR 0005](adr/0005-program-install-uses-ssh.md).

Sources: `robot/autostart.py`, `robot/live.py`, autostart `contract.py`, `engine.py`,
`service.py`; tests in `test_autostart.py`, `test_armed_sync.py`,
`test_standby_integration.py`, autostart `test_service_handoff.py`.

## Persistence, prompts, and secrets

- A fresh database gets built-in settings, a generic German system prompt, and
  a short, friendly personality. Knowledge, local context, TTS rules, STT vocabulary,
  dialogs, scenarios, and gesture actions start empty. A local context selection
  can be `null`; composition skips it and reference validation checks it only
  when selected. System prompt and personality remain required.
- `seed.py` initializes once, using the prompt and settings constants of
  `defaults.py`. Existing databases retain their content and applied state, and
  starting the server writes nothing to them (no migration; tables and keys of earlier
  versions stay unread); changing defaults only affects new databases. A database whose
  applied state uses older field names or ranges does not load and is recreated. There
  is no server `config.toml`, prompt-file loading, `.env` loading, or
  `NAO_FAIR_CONFIG`/`NAO_FAIR_PROMPTS` override. Use the operator UI/API for persisted
  configuration; process settings remain in `settings.py`.
- Operator cloud keys live in a separate server file. Operator values override
  environment values; deleting one restores environment fallback. Blank writes
  retain stored values. APIs return status only (`missing`, `environment`,
  `console`); a new value is used when the next client is constructed.
- The local app has no login. Default binding is localhost; Docker uses host
  networking with that same binding. Deployment reasons are in the wrapper's
  [Docker ADR](https://github.com/icampus-wildau/nao-fair/blob/main/docs/adr/0002-production-docker-host-network.md).

Sources: `seed.py`, `defaults.py`, `settings.py`, `secrets.py`;
tests in `test_defaults.py`, `test_config_secrets_seed.py`, `test_applied_content.py`.

## Diagnostics

- `GET /api/system` (System page) reports NAOqi, the microphone bridge, autostart and
  the two keys. The bridge row reads the session's bridge source: `ready` while its
  socket is up, `waiting` otherwise, with the bridge version and the count of dropped
  audio chunks once the bridge reported them. `probe=true` also checks the ports.
  `api_version` is 3; the app asks for a restart of an older server.
- Every turn of the robot's session logs one line on `nao_fair.conversation`:
  `Turn <id> timings in ms: llm=… playback=… stt=…`, summed per component from the spans
  of Zuruf's `turn_finished` event. It carries no transcript or answer text.
- `nao-fair` logs Fair at info and everything else at warning through Zuruf's
  `LogFilter`, which masks the loaded keys. Zuruf's own info and debug records can carry
  visitor content and stay off.

Sources: `operator_state.py`, `conversation.py` (`turn_timings`), `main.py`; tests in
`test_pipeline_lifecycle.py`, `test_operator_ux.py`.
