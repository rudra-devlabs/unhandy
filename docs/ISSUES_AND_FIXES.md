# Unhandy (formerly Free-Drive) — Issues & Fixes Master List

Consolidated list of every real issue caught by:
1. OpenCode agent review (Mensa IQ test + window tiling in Brave)
2. Flight-recorder session logs (`session_20261218_*`, `session_20261219_130249`, `session_20261219_150441`, `session_20261221_122648`)
3. Ecosystem comparison (`DeskDive`, `clif`, `Windows-Use`, `Freefall`, `Echo`)
4. User UX/behavior feedback (logged here first, applied when requested)

---

## A. OpenCode Agent Review (Mensa IQ Test + Window Tiling) — Open / To Ship

| # | Issue (Plain English) | Exact Root Cause | Planned Fix | Priority |
| :- | :--- | :--- | :--- | :--- |
| 1 | **No window move/resize/tile command; wrong screen size (`1536×864` vs `1920×1080`)** | `free_drive_cli.py` lacks DPI-aware `SetWindowPos` helpers, so the agent had to fall back to PowerShell. | Add `window tile left|right` and `window move --hwnd N --x/--y/--w/--h` using DPI-aware Win32 work area (respects taskbar) and return the final window rect. | P0 |
| 2 | **`observe` dumps too much junk (60–80 items incl. taskbar/tray)** | `ui_grounding.py` lines 351–352 always append `Shell_TrayWnd` on every scan. | Scope `observe` to the active/target app window by default, add `--include-shell` opt-in, dedupe elements, default `--limit 35`, and add `--compact` output mode. | P0 |
| 3 | **Crash on special characters (`°`, `·`) in Google results** | Windows PowerShell defaults Python stdout to `cp1252`, raising `UnicodeEncodeError` and losing tool output. | Force UTF-8 at startup (`sys.stdout.reconfigure(encoding="utf-8", errors="replace")`) in `free_drive_cli.py` and sanitize element labels. | P0 |
| 4 | **`observe` grabs wrong overlay (`Snipping Tool Overlay`) & IDs shift** | `_get_target_hwnd()` doesn't skip system/overlay windows; UIA IDs are renumbered 1..N every scan. | Add `observe --hwnd N`, ignore overlay/system windows (`Snipping Tool`, `TextInputHost`, `Windows Input Experience`), and attach a content fingerprint (`type + name + rounded_rect`) — re-verifying fresh rect before clicking when a page reflows. | P0 |
| 5 | **Canvas / image questions (Mensa IQ) invisible in `observe`** | `ui_grounding.py` lines 288–301 omit `ImageControl` / `CustomControl` from the UIA filter. | Include clickable/large `ImageControl` and `CustomControl` bounding boxes in `observe` (with a sensible size/count cap so tiny decorative icons don't flood output). | P1 |
| 6 | **Page overflows & reflows in half-screen Brave (missed click)** | No zoom control, and screenshot coordinates go stale when cards shift from 2 rows → 1 row. | Add `zoom in|out|reset` (and level steps) + verify element rects from the latest `observe` before clicking. | P1 |
| 7 | **`ctrl,-` zoom-out hotkey silently did nothing** | `VK_MAP` already has `"-": 0xBD` and `"minus": 0xBD`; failure likely came from focus not being inside page content (or shell arg parsing). | Validate/normalize hotkey names, focus the target browser window before sending zoom keys, and report the active window + result clearly. | P1 |
| 8 | **Too many round-trips (3 calls per question) + missed scroll** | Agent had to run `screenshot → read → click → screenshot`, re-set `PYTHONIOENCODING`, and default scroll hit screen center instead of the half-width window. | Add `--screenshot-after`, `batch-file <path>`, UTF-8 inside CLI, and default `scroll` to the **focused window's center** returning the actual delta. | P1 |

*Also update `C:\Users\JEE\.config\opencode\skills\free-drive\SKILL.md` so subagents automatically use the new flags (`tile`, `zoom`, `--hwnd`, `--compact`, `--screenshot-after`, `batch-file`).*

---

## B. Voice / Hybrid Engine Issues (From Session Logs) — Open / To Ship

| # | Issue (Plain English) | Evidence in Logs | Planned Fix | Priority |
| :- | :--- | :--- | :--- | :--- |
| 9 | **42.5-second dead freeze on stalled network** | `session_20261219_150441` REQ #40: `pplx` `ReadTimeout` (`12.4s`) → `gemini-decision-2` `ReadTimeout` (`12.0s`) → `subq-snap-1.3` (`17.8s`). User typed `"hey!!!"` 11.6s before it stopped, and `decide()` couldn't abort. | Shorten timeouts (`2.0s` connect / `3.5s` read), reset the HTTP/2 client pool after a `ReadTimeout`, and make `decide()` abortable when a new request arrives. | P0 |
| 10 | **10-horizon blind loop** | `session_20261219_150441` REQ #11 (`"drop down and change it to GIF."`): ran 10 horizons (`29.1s`) until aborted, ending in stale `element_id=78`, `focus_window` miss, and `list_tabs` error. | Add a stuck/repeat-action loop breaker, force a fresh screenshot after 2 unchanged states, and cancel remaining queued steps immediately on tool failure. | P0 |
| 11 | **Malformed tool args & unknown kwargs** | 93 tool errors across earlier logs: `click` got `'162,770'`, `'296, 881'`, missing `element_id`/`x,y`; `press_key` missing `'key'`; `open_url` got unexpected `text=...`; `clipboard` missing `'action'`. | Add a pre-dispatch arg sanitizer (split `"x,y"` strings, alias `text`/`keys` → `key`, strip unknown kwargs via `inspect.signature`). | P1 |
| 12 | **Stale `element_id` & blind `focus_window` misses** | `element_id=821` failed 4× in a row; `focus_window('Antigravity')` failed 5× in a row. | Auto-refresh UIA once on missing `element_id` and return live matching window titles inside `focus_window` error responses. | P1 |
| 13 | **No persistent Task Ledger for long-horizon tasks** | `hybrid_engine.py` replans drop `step_outputs` and `handoff_note`, and `max_replans = 3` globally aborts long workflows on normal UI hiccups. | Carry a compact Task Ledger (`goal`, `checklist`, `facts`, `failed_attempts`) into every horizon/replan, and switch `max_replans` to a **consecutive-failure** counter. | P1 |
| 14 | **Wasted blind `wait(2000)` calls** | 31 `wait` calls (`med=2038.6 ms`, `max=4107.8 ms`). | Add a change-gated `wait_for_change(max_ms)` poller that returns as soon as window title/UIA/frame changes (~200–400 ms). | P2 |
| 15 | **CLI cold-boot overhead** | Each `free_drive_cli.py` call cold-starts Python + COM + `UIAScanner` (~200–500 ms). | Build a warm local daemon (`free_drive_daemon.py` on `127.0.0.1`) and/or pure-stdlib stdio MCP server (`free_drive_mcp.py`) keeping `UIAScanner` + `mss` hot in RAM (~15–40 ms/action). | P2 |

---

## B2. Session `20261221_122648` + User Feedback — Open / To Ship

| # | Issue / Requirement (Plain English) | Exact Root Cause / Evidence | Planned Fix | Priority |
| :- | :--- | :--- | :--- | :--- |
| 16 | **✅ RESOLVED — Prefer GUI over CLI; only use PowerShell as last resort + inform user** *(User #1)* | Agent silently ran PowerShell commands in the background (e.g., logging a timestamp to `Documents\sw_start.txt` instead of opening the visible Clock/Stopwatch app). | Added Rule 7 (`GUI-FIRST & CLI LAST-RESORT`) to `PLAN_SYSTEM_PROMPT`, removed `run_command` from the preferred-tools list, and added a live `Using CLI (no dedicated tool): ...` notification (`timeline` + `on_text_delta`) whenever `run_command` runs in `hybrid_engine.py`. | P0 |
| 17 | **✅ RESOLVED — False `HORIZON (2)` replan before step 1** | `session_20261221_122648` `[04]`–`[06]`: `live_observe` ran when `total_executed == 0` (`~11 s` lost). | Skipped gate / `live_observe` when `total_executed == 0` in `hybrid_engine.py`. | P0 |
| 18 | **✅ RESOLVED — 3× nested PowerShell quoting crashes** | `session_20261221_122648` `[55]`, `[63]`, `[71]`: escaped `powershell -NoProfile -Command "..."` one-liners burned `3/3` replans. | Added Rule 8 (`FILE INSPECTION RULE`) to `PLAN_SYSTEM_PROMPT`: always use `read_file(path)` (or scroll + `report_result`) instead of nested PowerShell parsing. | P0 |
| 19 | **✅ RESOLVED — Truncated `run_command` / `clipboard` output in step summary** | `session_20261221_122648` `[43]`, `[51]`, `[59]`, `[75]`: multi-line output was clipped to just `"Models"`. | Flattened newlines (`|`) in `done_steps` (`80 → 140` chars), raised `step_outputs` cap (`600 → 1800` chars), and captured `clipboard` `res["text"]`. | P0 |
| 20 | **✅ RESOLVED — Premature `goal_done` / exit on continuation & file-write goals** | `session_20261221_122648` `[87]`–`[89]`: exited without writing the requested file or reporting results. | Added `guard_blocks_done` check in `hybrid_engine.py` blocking early `goal_done` on file-write goals without a completed `write_file` or `"continue"` prompts with `total_executed == 0`. | P1 |
| 21 | **✅ RESOLVED — `realtimeInput` prefeed (`301–359 ms`, 10/10) for classify & observe** | `clientContent` images forced `800–2,000 ms` per `live_observe` / `triage_task` call. | Added `classify_task()` and upgraded `observe_step()` in `live_grounder.py` to use `640×360` `realtimeInput` pre-feeding + `MINIMAL` + explicit criteria (`301–359 ms` live smoke test, `ALL_PREFEED_LIVE_GROUNDER_TESTS_PASSED`), while keeping `1280×720` `clientContent` (`DEFAULT`) for pixel-accurate `locate_element()` and `pplx-decider` strictly as 1-click UIA target picker & fallback. | P0 |

---

## B3. GPT 6.3 Astra Deep Audit (`audit/UNHANDY_REVIEW.md`, 2026-12-21) — Open / To Ship

*Baseline: 19 sessions, 402 requests, 568 hybrid tool executions, 43 recorded errors, 27 offline regression checks (`audit/offline_checks.py`: 25 reproducing defects, 2 passing controls).*

### P0 — Critical Correctness & Safety

| # | Bug / Finding | Consequence | Fix Direction |
| :- | :--- | :--- | :--- |
| 22 | **✅ RESOLVED — Empty model response becomes `"Done."`** (`hybrid_engine.py`) | `_exec_report_step()` used `max_tokens=320` and fell back to `or "Done."`. | Raised `max_tokens=1024`, returns `status="error"` on empty response, and execution loop exits with `status="report_failed"` instead of fabricating `"Done."`. |
| 23 | **✅ RESOLVED — New instruction doesn't always stop an old action** | Obsolete clicks/keystrokes could still fire after interruption. | Added `_aborted()` checks before 1-click dispatch and immediately after `gate_next_step()`. |
| 24 | **✅ RESOLVED — Failed tools can leave dependent steps runnable** | Agent could type/click into the wrong app after a failed step. | `remaining.clear()` immediately cancels dependent steps on tool failure. |
| 25 | **✅ RESOLVED — Planner fallback can enqueue an already-executed action again** | Duplicate submissions, pastes, or writes during failover. | `_start_plan_stream()` refuses fallback once `stream.events` already emitted a step. |
| 26 | **✅ RESOLVED — Stale UIA IDs can map to completely different controls** | Clicking wrong button after page reflow/update. | `_resolve_element_or_coords()` verifies `target_name` against `el.name`/`el.auto_id` before clicking. |
| 27 | **✅ RESOLVED — Missing window handle can resolve to the first available window** | Operating on an unrelated app instead of failing safely. | `_find_window()` returns `None` on unmatched explicit `hwnd`; `_resolve_browser_window()` returns `None` on unmatched explicit query/`hwnd`. |
| 28 | **✅ RESOLVED — Recursive provider fallback during outages** | Ping-pong recursion between Gemini and OpenAI providers. | Added `_allow_fallback` / `_allow_gemini_fallback` guards capping attempts to 1 per provider. |
| 29 | **✅ RESOLVED — Physical mouse input blocked throughout planning** (`main.py`, `overlay_ui.py`) | `_on_working_changed()` locked the `WH_MOUSE_LL` mouse hook for the entire planning/network loop. | `_on_working_changed()` keeps `pointer_locked=False` so you always keep control of your physical mouse while models are thinking. |
| 30 | **✅ RESOLVED — Invalid plan JSON becomes an empty completed plan** | Malformed JSON / `"false"` became `completes_task=True`. | `parse_plan_bundle()` returns `([], False, "")` on missing plan, parses string booleans properly, and `_step_from_dict()` rejects malformed JSON arg strings. |
| 31 | **✅ RESOLVED (by user) — Fake `notepad.exe` (46 bytes) in repo root** | Created by `write_file` in `session_20261221_121041` (event 66). | Phase 0 implemented by user. |

### P1 — High-Value Reliability & Accuracy

| # | Bug / Finding | Consequence | Fix Direction |
| :- | :--- | :--- | :--- |
| 32 | **✅ RESOLVED — Error details & clipboard text disappear from planner context** | Repeated work and hallucinations. | `replan_ctx` now carries `handoff_note` + `step_outputs` (incl. `read_file`/`clipboard`/`stdout`). |
| 33 | **✅ RESOLVED — `live_grounder.py` hardcodes `"confidence": 0.90`** | Out-of-bounds coords `(-55, 1300)` got clamped and reported at 90% confidence. | Rejects out-of-bounds coords (`ValueError`), handles `element_not_found` abstention, sets `confidence=None`. |
| 34 | **✅ RESOLVED — Original task requirements disappear during continuation** (`task_ledger.py`, `hybrid_engine.py`) | Long workflows lost objectives on `"continue"`. | Wired Astra's transactional SQLite `Ledger` (`%LOCALAPPDATA%\Unhandy\tasks.sqlite3`), `recovery_command()`, `read_artifact`, `begin`/`verify`/`fail`, plus `request_control.Request`, `screen_space.Screen`, `live_grounder.warmup()`, zero-API local fast-path, and local `needs_screenshot` rules. |
| 35 | **✅ RESOLVED — Windows input failures can return success** | Agent believed rejected input succeeded. | `_send_inputs()` checks Win32 `SendInput` return count and raises `RuntimeError` on mismatch; `_send_unicode_chars()` encodes UTF-16-LE surrogate pairs for non-BMP chars. |
| 36 | **✅ RESOLVED — URL parsing lowercases case-sensitive paths** | Broken navigation on case-sensitive URLs. | `_parse_direct_url()` matches against original-case string preserving path/query/fragment case. |
| 37 | **✅ RESOLVED — `Ctrl+-` and `Ctrl++` parse as just `Ctrl`** | Broken zoom/font keyboard shortcuts. | `_parse_direct_hotkey()` preserves `-`, `+`, `=` tokens; `close_window` maps `"tab"` prompts to `ctrl+w` instead of closing the whole window. |

### Speed & Architecture Opportunities (From Audit Telemetry)

- **DeepSeek planning is 71.0% of total multistep time** (`116.37 s` of `164 s` stress test; `26.76 s` before first desktop tool). Keeping collected evidence stops wasted `87 s` retry loops.
- **Move unambiguous commands (`Ctrl+T`, `scroll down`, `go to youtube.com`, `maximize Chrome`, `pause music`) to true local zero-API routing** ahead of remote triage (saved `7.29 s` out of `8.51 s` on 8 window-control requests).
- **Kill redundant `needs_screenshot` API calls:** 28 calls burned `27.12 s` across 3 recent sessions (103 calls = `91.30 s` total). Replace with local rules or piggyback on already-needed calls.
- **Deterministic local verification** for `write_file`, `clipboard`, `focus_window`, `open_app`, `type_text`, and `scroll` — only call `gemini-4-live` observer when the result is visually ambiguous.
- **WebSocket lifecycle polish (`live_grounder.py`):** prewarm first locate/observe sockets at startup, start replacement prewarm before/in parallel with close, fix stale-socket check for installed `websockets` version, cancel timed-out coroutine futures, handle idle-session expiration.
- **Faster `type_text`:** batch UTF-16 input events instead of per-character sleep (`2.28 s` median for 1,000 ASCII chars even with Win32 mocked).
- **Recommended replan policy:** replace global 3-replan cap with a **consecutive-failure counter** that resets on verified progress (keeping hard overall time/step caps).

---

## C. Already Resolved & Verified

- **✅ `TreeScope` crash in `desktop_tools.py`:** replaced `auto.TreeScope.Descendants` / `Children` with literals `4` / `2` (`list_tabs` & `close_tab` fixed).
- **✅ Koda Live TTS (`live_tts.py`) across all models:** persistent `models/gemini-4-live` WebSocket verbatim TTS (`voice=Koda`, ~459–697 ms TTFA, unlimited daily allowance), with `Alt+T` / `s` / `/tts` toggle.
- **✅ TTS → mic self-echo loop:** added `echo_guard` in `transcribe_client.py` + `is_speaking()` in `live_tts.py` (`STT_SKIPPED_ECHO`).
- **✅ Filler STT noise (`"मम"`, `"हम्म"`, hums):** added `is_filler_utterance()` filter in `transcribe_client.py` (`STT_SKIPPED_FILLER`).
- **✅ Low-confidence 1-click hijack (`"Close Edge and open Brave."`):** added `task_kind_conf >= 0.65` + multi-clause guard in `hybrid_engine.py`.
- **✅ Wrong browser reuse on `open_url`:** tracked `_last_browser` in `desktop_tools.py`, prevented explicit browser requests from stealing another open browser, and tightened `PLAN_SYSTEM_PROMPT`.
- **✅ Gemini 429/503 crash on planner:** added automatic fallback cascade (`Groq → TokenHarbor → Orca`) with `httpx.HTTPError` failover and `12 s` timeout in `hybrid_engine.py`.
- **✅ Replaced OpenRouter `prime-intellect/intellect-4:free` with TokenHarbor `deepseek-v4.1-flash:free`:** upgraded planner default `gemini-3.1-flash-lite` → `gemini-3.5-flash-lite` and raised planner `max_tokens` floor `512` → `2048` (fixed truncated JSON plans).
- **✅ 64-bit Windows `ctypes` `OverflowError` on `clipboard` (`desktop_tools.py`):** added explicit `argtypes`/`restype` — verified reading `18,134 chars` live in `15.8 ms`.
- **✅ `wait` ran *after* expectation gate (`hybrid_engine.py`):** queued `wait` steps now execute before checking the previous step's expectation, preserving `last_expectation`.
- **✅ Own-overlay click obstruction (`actions.py`, `hybrid_engine.py`):** added `set_overlay_hwnd()` + `_bypass_overlay_if_hit()` (`SW_HIDE` → dispatch → `SW_SHOWNOACTIVATE` only when hitting overlay bounds `+8 px`).
- **✅ `needs_x_y_coords` visual fast-path, `360×360` crop refine, & rescue gate (`hybrid_engine.py`, `decision_verifier.py`):** rescues single-clause `multistep_task` actions and refines clicks on a zoomed crop.
- **✅ Direct 1-step routes (`hybrid_engine.py`):** zero-LLM parsing for `open_url`, targeted `maximize`/`minimize`/`close`, and `hotkey`.
- **✅ Smooth human-like cursor glide & model-configurable smooth scroll (`actions.py`):** quadratic Bezier easing (`115–420 ms`, `Esc` abort) and scroll presets/pixel/wheel deltas.
- **✅ `models/gemini-4-live` executioner & silent observer (`live_grounder.py`):** 1-turn pre-warmed standby WebSockets (`1280×720` `q=85` / native quad crop, `DEFAULT` thinking level) — eliminated Turn-2 coordinate bleed and `65K` TPM creep.
- **✅ Dark-mode LAN monitoring dashboard & provider labels (`live_web.py`, `terminal_tui.py`, `main.py`):** `-e`/`--expose` (`--port 8765`) with SSE live events, frame preview, and shortform provider tags `(TH)`, `(Orca)`, `(OR)`, `(Groq)`, `(Gem)`, `(SubQ)`, `(NIM)`.
- **✅ Full black-box flight recorder (`session_report.py` + `session_logger.py`):** auto-writes `logs/session_*/report.md`, `events.jsonl`, and unmodified `sent_frames/*.jpg` with secret redaction.
- **✅ Headless agent CLI & OpenCode skill (`free_drive_cli.py` + `SKILL.md`):** zero STT/TTS/overlay, UIA caching, `find`/`click-desc`, quadrant ROI, `batch`.

---

## D. Recommended Build Order

1. **Quick CLI Polish (fixes all 8 OpenCode Mensa review items):** UTF-8 stdout → `observe --hwnd` (no taskbar/overlay, `--compact`, image/canvas boxes, fingerprints) → `window tile/move` (DPI-aware) → `zoom` → `scroll` window-center + `--screenshot-after` + `batch-file` → update `SKILL.md`.
2. **Voice/Hybrid Reliability:** short `DecisionVerifier` timeouts + HTTP/2 reset + abortable `decide()` → stuck-loop breaker + fail-fast replan → arg sanitizer.
3. **Speed Leap:** warm `free_drive_daemon.py` + stdio `free_drive_mcp.py` + UIA diff output.
