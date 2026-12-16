# One embedded Zuruf conversation

## Status

Accepted (16 December 2026, decisions vschroeter/Zuruf#476 to #480; cutover
vschroeter/Zuruf#500). Replaces the booth pipeline, Fair's transcript store and the
browser PCM socket.

The server ran its own Pipecat pipeline for the robot (`nao_fair/booth`, Pipecat below
1.8), a second history with its own reset timer and a relay of conversation events, and
a custom PCM socket for the browser test. Every Pipecat update, every state rule and
every operator view had to be kept right twice.

The conversation is now Zuruf, embedded in this process and used only through its public
Python API. Fair composes a Zuruf project from the applied SQLite snapshot (a packaged
base plus a `ProjectOverlay`), opens one session per robot connection with the `Nao`
device (bridge microphone, NAOqi speech, gestures as actions), and serves it to the
operator windows through Zuruf's control/watch gateway. The visible conversation is
Zuruf's history; Fair keeps no copy. The browser test is an isolated session reached
over OpenAI Realtime and WebRTC. Fair keeps what is the fair's own: content, scenarios,
Apply and revisions, NAOqi, Standby, dialogs, fixed phrases, pronunciation rules and
buttons. Pipecat arrives only through Zuruf, pinned by commit.

Consequences: there is no old protocol fallback and no database migration; presets,
setups, `active_setup_id` and the stored prompt snapshot are gone, and their tables
stay unread in older databases. Retention follows Zuruf (an Apply, a stop phrase, the
idle reset or a disconnect forget the conversation). A gap in Zuruf is filed there
instead of being rebuilt here. Current rules are in
[behavior](../behavior.md#architecture).

## Considered options

- Keep the booth pipeline next to Zuruf until hardware tests pass: two engines to keep
  in step, and the operator view would need both.
- Keep Fair's transcript store for lines Zuruf forgets: two histories that disagree
  after an Apply or a reset (rejected in #478).
- Use Zuruf's own device protocol for the browser: that role is being retired
  (vschroeter/Zuruf#434); Realtime is the standard client.
