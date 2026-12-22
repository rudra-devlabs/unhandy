# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Static HTML/CSS/JS served by a local Python HTTP server (`viewer.py`) with HTTP `206 Partial Content` Range support for MP4 seeking and zero external Node dependencies.

## Users

The developer/operator of the `free-drive` Gemini 4 Live desktop agent, reviewing recorded sessions locally after runs to verify what the agent saw, heard, said, and clicked.

## Product Purpose

Deliver a split-screen local session replay and debugging workbench for `logs/session_*` recordings: desktop video playback with a speed controller (`0.25x`, `0.5x`, `1x`, `1.5x`, `2x`, `4x`) and scrubber on one side, paired with two stacked/split live-synced inspection panes on the other side—one for live user/agent messages and one for agent tool calls (`TOOL_CALL` + `TOOL_RESULT`, latency ms, UIA semantic snap offset).

## Positioning

Purpose-built around `free-drive`'s exact `session.log` + `stream.mp4` + `ffconcat.txt` timing structure, aligning video `currentTime` to `FRAME #0001` offset so spoken/typed turns and desktop grounding telemetry stay frame-accurate without generic log viewers or manual timestamp math.

## Operating Context

Runs locally on Windows over `localhost` against `c:\Users\JEE\Documents\free-drive\logs\session_*`. Opened in a desktop browser immediately after running or testing `main.py` without modifying any desktop-agent runtime files.

## Capabilities and Constraints

- Left pane: HTML5 `<video>` replay of `stream.mp4`, scrubber, elapsed/total readout, speed presets (`0.25x`, `0.5x`, `1x`, `1.5x`, `2x`, `4x`), and switcher across recorded `logs/session_*` folders.
- Right pane split in half:
  - Messages half: chronological `USER_TEXT`, `USER_TRANSCRIPT`, stitched `AI_TRANSCRIPT` turns, and turn/status/interruption cues (`TURN_COMPLETE`, `INTERRUPTED`, `STATUS`).
  - Tool calls half: FIFO-paired `TOOL_CALL` and `TOOL_RESULT` cards showing arguments, execution duration (`ms`), UIA snap target/offset (`snapped_to`, `snap_dx`, `snap_dy`, `raw_px`/`raw_py` -> `px`/`py`), and error states.
- Bidirectional sync: active message and active tool call highlight and follow playback time; clicking any message, tool call, or timestamp seeks `stream.mp4` directly to that aligned moment.
- Technical constraint: Python server must handle HTTP `Range` (`206 Partial Content`) so Chromium video scrubbing and seeking work reliably.
- Existing agent files (`main.py`, `live_client.py`, `overlay_ui.py`, `actions.py`, `ui_grounding.py`, `session_logger.py`) remain untouched.

## Evidence on Hand

- Real session recordings already present in `logs/`: e.g. `logs/session_20261216_162419` (559 log lines, 108 frames, `stream.mp4`), `logs/session_20261216_160749`, and `logs/session_20261216_143636`.

## Product Principles

1. Keep the recorded desktop screen large, crisp, and primary so small UI targets and coordinates remain legible during playback.
2. Synchronize video time, conversation turns, and tool execution telemetry accurately using frame-zero offset alignment.
3. Highlight execution latency, UIA click-snap deltas, and errors so grounding accuracy can be audited at a glance.
4. Keep setup and launch zero-friction: pure Python standard library server plus static HTML/CSS/JS.
