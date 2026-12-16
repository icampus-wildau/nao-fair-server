# Migration baseline

A small, runnable record of staff and visitor workflows on the stack before the
migration to embedded Zuruf (epic [vschroeter/Zuruf#62](https://github.com/vschroeter/Zuruf/issues/62),
ticket A1 #481). Later tickets use it to see what changed on purpose. It is
deliberately thin: it pins what an operator or visitor can observe, not how the
old `nao_fair/booth/` pipeline works. There is no database conversion suite and
no second runtime.

Run it:

```bash
uv sync --locked --extra dev --extra robot
uv run pytest tests/test_migration_baseline.py   # server, 22 tests
pnpm test                                         # frontend, src/model/migration-baseline.test.ts, 14 tests
```

## Evidence classes

| Class | What it is | Where |
|---|---|---|
| Simulation | Deterministic: temporary SQLite, `TestDriver` as fake NAOqi/bridge, synthetic content, no keys, no network | This baseline, the existing server suite, offline Playwright |
| Cloud | Real Gladia/OpenAI calls | `e2e/llm-real.spec.ts` and #499. Not part of the baseline; not run for A1 |
| Physical NAO | A robot at the booth | #503. Not part of the baseline |

A passing baseline says nothing about the last two. Do not report a hardware or
cloud result from it.

## Fixtures

`tests/baseline_support.py` and `tests/conftest.py` (fixture `baseline`):

- Temporary SQLite and secrets file per test; `OPENAI_API_KEY` and `GLADIA_API_KEY` removed from the environment.
- Three knowledge items in a fixed order, one optional local context, two TTS rules and two vocabulary terms (one disabled each), one dialog with a planning (`human`) line and a motion line, a disabled `speak` binding that keeps its action, an active dialog.
- A second draft stored as scenario "Messe Tag 2" (other personality, no local context, one knowledge item) next to the first scenario "Messe Tag 1".
- `TestDriver(session=True)` is the fake NAOqi; its robot runs a real Zuruf session with fake STT and scripted answers (D2, vschroeter/Zuruf#494). `ScriptedRobot` plays a fixed exchange as typed turns of that session, and presses. The visible lines are the session's history (`session_support.lines`). `record_events` collects hub events in order without sockets or timing.
- The frontend baseline feeds synthetic pictures and events to the pure `reduce` and draft functions; it opens no socket.

## Retained workflows and deliberate changes

Retained (assertions stay true after the migration):

- Content, scenarios and Apply: library edits leave the applied snapshot alone until the next Apply; scenarios load without applying; prompt order is personality, system prompt, knowledge in order, then local context; local context is optional; a disabled gesture keeps its action.
- Stale `expected_revision` returns 409 and changes nothing.
- Interaction edits, audio sliders, normal stop and dialog reset keep the conversation and visible lines. Stop-and-clear and disconnect clear them.
- Disconnect keeps the applied configuration and the last address, returns to idle, and refuses late robot reports.
- A failed attach keeps the failure and no robot name. Hardware commands need a robot.

Deliberate changes (decided in #478 and the epic's "One conversation history"):

- **Apply of robot or language clears the visible transcript.** Done in B3 (vschroeter/Zuruf#487): the server forgets the history; the two server tests and the frontend test assert that. Since D2 the windows learn it from Zuruf's `history_cleared`.
- **The visible transcript comes from the gateway history**, not from a Fair transcript store and relay. Done in D2 (vschroeter/Zuruf#494): `conversation.state_changed`, `transcript.*` and the picture's `conversation_state`/`transcript` are removed; the server tests assert their absence.
- Stale events are ignored in one place; today the frontend reducer takes any `config.applied`, including an older revision (D2).
- The application hub is narrowed (D1); the `config.applied` event shape and the multi-window flow are reworked (D1, D3).

## Test to ticket map

Tests live in `tests/test_migration_baseline.py` (server, `S`) and
`src/model/migration-baseline.test.ts` in the frontend repository (`F`).
Fate: **keep** stays as is; **replace** is changed by the named ticket.

| Test | Owner | Fate and what changes |
|---|---|---|
| S `applied_scenario_composes_in_order` | B1, A4 | keep order; B1 moves composition to an overlay, section count may change |
| S `local_context_is_optional` | B1, A4 | keep |
| S `library_edit_leaves_the_applied_scenario_alone` | B1 | keep; since F1 it reads the in-memory project (`instruction_sections`), not `runtime.sections_for` |
| S `second_draft_loads_without_applying` | B1, D3 | keep |
| S `disabled_binding_keeps_its_action` | A4, C2 | keep; schema may change shape |
| S `dialog_keeps_planning_lines_unspoken` | B3, C5 | keep the planning-line rule; the dialog-test call changes with C5 |
| S `no_real_keys_in_the_fixture` | A1 | keep |
| S `stale_revision_is_rejected_and_changes_nothing` | B3, D3 | keep |
| S `every_window_receives_the_new_applied_state` | D1, D3 | replace event name and payload; keep "all windows see the new state" |
| S `picture_after_reconnect_replaces_state` | D2 | **replaced by D2**: the picture has no `conversation_state`/`transcript`, it names `zuruf_session`; lines from the session history |
| S `interactions_apply_keeps_conversation_and_transcript` | B3 | keep (same session, two lines in its history) |
| S `llm_apply_returns_to_idle_and_clears_the_transcript` | B3, D2 | **inverted by B3**: history is cleared, idle; since D2 no relay event at all |
| S `robot_apply_returns_to_idle_and_clears_the_transcript` | B3 | **inverted by B3**: history is cleared |
| S `audio_sliders_keep_the_conversation` | B3 | keep (history) |
| S `normal_stop_keeps_the_transcript` | B3, C3 | keep (history); physical cancel is C3 |
| S `stop_and_clear_interrupts_and_clears` | B3, C3, D2 | keep (history); `transcript.replaced` removed in D2 |
| S `dialog_reset_keeps_the_conversation` | C5 | keep (history) |
| S `disconnect_clears_lines_and_keeps_configuration` | B2, F3, D2 | keep; the session ends (`zuruf.session` `null`), its lines with it |
| S `events_after_disconnect_are_refused` | B2, F3, D2 | keep idea: a late press raises, a late event of the closed session is dropped (the driver's state/line injection is gone) |
| S `hardware_commands_need_a_robot` | C1, C2 | keep |
| S `refused_connection_keeps_the_failure` | C1 | keep |
| S `fake_events_arrive_in_order` | A1, D2 | **replaced by D2**: turns land in the history in order; the hub carries only the press |
| F `transcript and Apply` (robot or language Apply) | B3, D2 | **inverted by B3**: `config.applied` plus the server's `transcript.replaced` empties the view; a slider's `config.applied` alone keeps the lines |
| F other `transcript and Apply` tests | D2 | keep duplicate-id and snapshot-replacement rules |
| F `interruption and disconnect` (four) | D2 | keep; disconnect also clears gateway lines |
| F `stale revision` (reducer takes any revision) | D2 | **replace**: ignore stale events |
| F `stale revision` (draft comparison) | D3 | keep |
| F `clean and dirty window` (four) | D3 | keep; multi-window Apply is reworked in D3 |

Existing tests that already cover retained workflows and are not duplicated:

| Existing test file | Owner |
|---|---|
| `test_applied_content.py` (was `test_prompt_snapshot.py` until F1), `test_operator_ux.py` | B1, A4 |
| `test_apply_stop_modes.py`, `test_manual_message.py`, `test_mvp_validation.py` | B3: Apply over the four states, failed and stale Apply, keep/forget table, stop and follow-up, typed turns, service modes |
| `test_pending_connection.py`, `test_disconnect.py`, `test_known_robots.py`, `test_naoqi_connect_retry.py` | B2, C1 |
| `test_pipeline_lifecycle.py` | B2 replaced it: the robot's Zuruf session lifecycle (fake services, fake bridge, fake NAOqi) |
| `test_browser_test.py` (replaced `test_browser_pipeline.py`, `test_browser_audio.py` in E1) | E1-E3 |
| `test_dialog.py`, `test_speak_queue.py`, `test_robot_sit_action.py` | C3-C5 |
| `test_autostart.py`, `test_armed_sync.py`, `test_standby_integration.py` | C2, C5 |
| `test_event_stream.py` | D1, D2 |
| frontend `e2e/live.spec.ts`, `offline.spec.ts`, `operator-workspace.spec.ts` | D2, D3 |
| frontend `e2e/browser-test.spec.ts` (replaced `e2e/browser-audio.spec.ts` in E2) | E2-E3 |
| frontend `e2e/llm-real.spec.ts` | E4 (cloud, not simulated) |

## Assertions the migration will replace

- Everything tagged **replace** above.
- Any use of `runtime.transcript`, `picture.transcript`, `transcript.replaced` and `transcript.message` as the source of visible lines (B2, D2).
- `runtime.sections_for` and `prompt_snapshot` as the way to read the applied scenario (B1): removed in F1; tests read the composed project.
- `TestDriver` as the robot seam: done in D2, the driver's `FakeLink` brings a text-only Zuruf device and the scripted exchange runs as session turns.
- Pipecat-specific tests (`test_browser_pipeline.py`) were deleted with the booth in F1; they are not part of this baseline. B2 rewrote `test_pipeline_lifecycle.py` for the robot's Zuruf session.

## Known gaps

- No physical NAO run and no live cloud run. Those belong to #503 and #499.
- `e2e/offline.spec.ts` "all six screens" writes screenshots to `../.taste-skill/after/screens`, outside the frontend checkout. Running it creates that directory next to the checkout.
- `uv run pytest` needs the `robot` extra; with `--extra dev` alone `tests/test_robot_sit_action.py` fails at collection.
