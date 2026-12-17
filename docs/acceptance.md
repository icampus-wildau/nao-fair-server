# Acceptance run (credential-free)

The repeatable, simulated acceptance run of the integrated branch (epic
[vschroeter/Zuruf#62](https://github.com/vschroeter/Zuruf/issues/62), ticket F3 #502). It uses
temporary stores, fake services and a fake NAOqi and bridge. It reads no key and
never touches a cloud service or a robot. Live browser validation (#499) and the real
NAO (#503) are separate.

```bash
# server (this checkout)
uv sync --locked --all-extras --all-groups
uv run pytest
# frontend (sibling checkout, uses ../nao-fair-server/.venv)
pnpm install --frozen-lockfile
pnpm typecheck && pnpm test && pnpm build
pnpm test:e2e            # ports 8001, 8002 and 4183 must be free; one backend for all specs
```

`tests/test_standby_integration.py` skips without a `nao-fair-autostart` checkout next
to the worktrees' parent; that is the only skip.

## Scenario to test

`S` = server test (`tests/`), `F` = frontend Vitest (`src/`), `E` = Playwright (`e2e/`).
Tests written for F3 are in `tests/test_regression_acceptance.py` (`S*`) and
`src/api/browser-test.test.ts` (`F*`).

| Scenario | Tests |
|---|---|
| Clean and dirty windows | F `migration-baseline.test.ts` "D3 RETAINED" (four); F `console.test.ts` rebase tests; E `operator-workflow.spec.ts` "a stale Apply answers in German and keeps the dirty edits; another window's Apply rebases them" |
| Revision conflicts | S `test_a_stale_revision_is_refused_before_any_side_effect`, `test_baseline_stale_revision_is_rejected_and_changes_nothing`; F `console.test.ts` (409 rebases, 422 is not stale); E as above |
| Apply during playback | S `test_robot_or_language_apply_switches_the_open_session_and_forgets` (states idle, listening, thinking, speaking; robot and llm); S `test_apply_ends_the_test_and_the_socket_says_why` (browser test); F `browser-test.test.ts` "closed from the server (Apply) ..." |
| Interrupted turns | S `test_an_interrupt_mid_sentence_stops_the_robot_and_keeps_the_cut_sentence`, `test_stop_during_the_answer_interrupts_and_no_follow_up_opens`; F `conversation.test.ts` "cut answer"; E `realtime-webrtc.spec.ts` "interrupts halfway ..." |
| Transcription only | S `test_model_off_is_transcription_only_and_keeps_the_microphone`; F `conversation.test.ts` "transcription only (LLM off) ..." |
| Failed services | S `test_a_failed_session_leaves_the_robot_connected_for_local_actions`, `test_a_failed_turn_speaks_the_default_failure_phrase_once`, `test_a_lost_stt_connection_never_becomes_a_line_or_a_turn`, `test_a_failed_sentence_ends_the_turn_and_speaks_no_feedback`; E `realtime-webrtc.spec.ts` "reports errors ..." |
| Reconnect | S `test_loss_while_listening_ends_the_turn_and_the_session_redials`; F `stores/conversation.test.ts` ("no session yet (503) or a dropped socket ..."), `conversation.test.ts` "repeated reconnects ..."; E `browser-test.spec.ts` "a dropped call reconnects with a fresh secret ..." |
| Teardown | S `test_server_shutdown_while_the_robot_speaks_closes_session_then_link`, `test_shutdown_closes_a_running_test`, `test_shutdown_closes_the_operator_windows`, `test_disconnect_while_the_session_opens_closes_the_late_session` |
| Lease handoff | S `test_while_the_bridge_is_down_speech_gestures_armed_and_lease_keep_working` (hold, then release), `test_lease_renewal_retries_after_a_transient_error`, `test_push_waits_for_the_robot_acknowledgement`; `test_standby_integration.py` (skipped without the autostart checkout) |
| Delayed events after a new session | S `test_events_of_a_replaced_session_are_dropped`, `test_session_replacement_closes_old_windows_and_drops_stale_events`; F `stores/conversation.test.ts` "a new session or none drops the client ..."; F `conversation.test.ts` "late old events ..." |
| Lost bridge, working NAOqi | S `test_while_the_bridge_is_down_speech_gestures_armed_and_lease_keep_working`, `test_a_broken_contract_drops_the_connection` |
| Rapid cancel and restart | S `test_an_immediate_restart_never_overlaps_the_cut_answer`; **S* `test_rapid_cancel_and_restart_ends_each_turn_once_and_keeps_one_line_each`** (the timing of Zuruf#471: a cancel, then a press at once, four times; every cut turn ends once and as `interrupted`, none also as delivered); **F* "a cancelled and a completed response.done for one item (Zuruf#471)"** (both orders; the page never reports `done` for the cut item and never cuts the next item's speech) |
| Repeated WebRTC start and stop | S `test_a_start_right_after_a_stop_waits_for_the_closing_test`; E `browser-test.spec.ts` "repeated starts and stops leave one test and a fresh transcript"; **S* `test_repeated_webrtc_start_and_stop_leave_no_call_session_or_old_secret`** (three real aiortc calls) |
| No duplicate gesture | S `test_repeated_events_are_one_call_each_and_the_controller_drops_a_moving_chain`, `test_each_committed_call_plays_exactly_one_motion` |
| No stale line | S `test_events_of_a_replaced_session_are_dropped`; F `conversation.test.ts` "late old events ...", "clear during generation ..." |
| No leaked track | E `browser-test.spec.ts` (`allEnded` after stop, drop, navigation, repeated starts); F `browser-test.test.ts` "stop tells the server and ends tracks ..." |
| No resurrected test | S `test_stop_twice_and_a_stale_close_leave_the_next_test_alone`; **S* `test_repeated_webrtc_...` (an old secret opens nothing)** |
| Latency and announcement settings | S `test_latency_announcements.py` (each field in the composed project, defaults for an old database and scenario, advanced precedence), `test_spoken_announcements.py` (holding phrase and feedback reach the robot's and the browser test's own speech); F `announcements.test.ts`; E `latency-announcements.spec.ts` |
| Advanced Zuruf settings | S `test_advanced_settings.py` (allowlist, keys, composition and provider switch, check and Apply refusal, schema view, the open session); F `advanced.test.ts`; E `advanced-settings.spec.ts` |
| The test driver cannot stand in for live services | **S* `test_only_a_test_entry_point_can_bring_the_driver_and_fake_services`**, **S* `test_the_production_app_runs_the_real_services_and_refuses_without_keys`** |

## Why the test driver cannot replace live providers

- `main()` calls `create_app()` with no argument. The driver (`driver=`), the session
  opener (`open_session=`) and the project hook (`prepare_project=`) are Python keyword
  arguments of `create_app`; no environment variable, flag or setting reaches them.
- Only `nao_fair/test_server.py` (`create_test_app`) passes them. Nothing in the
  package imports it, and the Playwright backend (`e2e/start-server.py`) is the one
  caller. The `/api/test/*` routes exist only on that app.
- Without them the app opens `open_zuruf_session` on the composed project (Gladia,
  OpenAI Responses). Without keys the browser test refuses to start (tested); a robot
  session reads its keys through `Runtime.credentials()` the same way.

## Not testable without hardware or cloud

Voice tail and `stopAll` timing, characters per second, real `hasError` futures, eye
LED and touch hardware, the real Standby handoff, the bridge's audio stream, audible
browser speech with a German voice: #503 and #499.
