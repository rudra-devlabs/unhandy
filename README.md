# unhandy

**Open source computer use agent for Windows.**

Free, open-source, **0 GB VRAM**, single-API-key desktop agent powered by **`models/gemini-4-live`** (`MINIMAL` thinking) and local **`minishlab/potion-base-8M`**. Voice and text control, **`~1.0 s` median first action**, matte-black overlay, custom cursor & sound kit, and standalone Windows installer/uninstaller.

[![License: MIT](https://img.shields.io/badge/License-MIT-ff5017.svg)](LICENSE)
[![Platform: Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-09090b.svg)](#quick-start)
[![VRAM: 0 GB](https://img.shields.io/badge/Dedicated%20VRAM-0%20GB-ff5017.svg)](#why-unhandy)

---

## Why unhandy?

Most desktop agents force a bad trade-off:
- **Proprietary cloud stacks** (e.g. OpenAI Skydive) are fast and capable, but closed-source, paid, and locked behind custom infrastructure.
- **Local open-source agents** (e.g. Echo Vision 1, OpenSkydive, Holo4, GUI-Owl 1.5) require **dedicated GPUs** (8–24+ GB VRAM) and still take **~1–3.8 s per click** locally.

**unhandy runs on any Windows 10/11 PC with 0 GB VRAM and just one Gemini API key** — combining **Gemini 4 Live** for native vision + tool execution, **Potion-8M** (`~0.1 ms` CPU embedding matching) for instant `"open <app>"` / website routing, and **Win32 UI Automation** for crisp deterministic control.

---

## Performance & Benchmarks

### 1. Real-World 23-Minute Live Stress Test (`v1.0.0` Architecture)

Measured end-to-end on pure **`models/gemini-4-live` (`MINIMAL`) + `minishlab/potion-base-8M`** (zero Qwen4 fallback, zero external decider, `session_20261222_053103`):

| Metric | Result |
|---|---:|
| Session duration | **22 min 51 s** |
| Tasks completed | **34** *(Edge, YouTube, VS Code installer, Explorer, Chrome, Brave)* |
| Total tool calls | **187** |
| Tool success rate | **97.3%** *(5 errors total)* |
| **First-action latency (median)** | **`1.03 s`** *(min **`0.67 s`**, max `3.15 s`)* |
| `INTERRUPTED` turn races | **2** *(down from every `req_frame` before atomic image delivery)* |
| Dedicated VRAM | **0 GB** |

Standout live task timings from the same session:
- `switch back to dark mode` (YouTube): **`0.67 s`** first action, **`7.4 s`** total
- `close this overlay and close the sidebar` (VS Code): **`0.73 s`** first action, **`2.8 s`** total
- `click no in this warning and close github`: **`0.74 s`** first action, **`3.1 s`** total
- `install vs code + play Bijan Bowen's latest video on YouTube`: **`0.76 s`** first action, **`20.9 s`** total (8 tools, 0 errors)
- `skip the ad`: **`0.85 s`** first action, **`4.0 s`** total
- `close both these windows` (Chrome + Brave): **`1.17 s`** first action, **`4.0 s`** total

### 2. Click Grounding Accuracy & Speed vs Open-Source Alternatives

> **Methodology note:** External numbers for Echo Vision 1, OpenSkydive, Holo, GUI-Owl, UI-Mate, UI-Venus, and Freefall are published benchmarks (72 real Windows 11 targets on a local RX 7800 XT). unhandy's isolated grounding numbers were measured on **12 and 20 real `1920×1080` desktop targets** using a single-pass `1280×720` (`q=85`) frame via `models/gemini-4-live` (`MINIMAL` / default thinking).

| Agent / Grounder | Hardware / VRAM | Accuracy | Latency / Click | Notes |
|---|---|---|---|---|
| **unhandy (`gemini-4-live`, `1280×720`)** | **Cloud · 0 GB VRAM** | **12/12 ≤30 px (`3.4 px` med, `7.4 px` mean)** | **`868 ms`** | 12-target `1920×1080` suite |
| **unhandy (`gemini-4-live`, `1280×720`)** | **Cloud · 0 GB VRAM** | **85% ≤10 px · 95% ≤25 px (`3.0 px` med)** | **`865 ms`** | 20-target `1920×1080` suite |
| **unhandy (`gemini-4-live`, `640×360` ROI)** | **Cloud · 0 GB VRAM** | **10/10 dead-center (`1.5 px` med, `2.2 px` mean)** | **`777 ms`** | 2-pass quadrant crop refine |
| Echo Vision 1 (9B) | Local RX 7800 XT | 83.3% | `958 ms` | Echo 72-target Win11 suite |
| Holo4 (35B) | Local RX 7800 XT | 81.9% | `3,777 ms` | Echo 72-target Win11 suite |
| GUI-Owl 1.5 (8B) | Local RX 7800 XT | 80.6% | `1,454 ms` | Echo 72-target Win11 suite |
| UI-Mate (9B) | Local RX 7800 XT | 72.2% | `2,235 ms` | Echo 72-target Win11 suite |
| Holo 3.1 (9B) | Local RX 7800 XT | 72.2% | `1,658 ms` | Echo 72-target Win11 suite |
| UI-Venus 2 (9B) | Local RX 7800 XT | 70.8% | `1,596 ms` | Echo 72-target Win11 suite |
| OpenSkydive (9B) | Local RX 7800 XT | 52.8% | `2,912 ms` | Echo 72-target Win11 suite |
| Gemini Flash-Lite (cloud baseline) | Cloud · 0 GB VRAM | 30.6% | — | Echo 72-target Win11 suite |

---

## Architecture (`v1.0.0`)

```text
User (Voice / Text)
  │
  ▼
[Local Fast-Path] local_matcher.py — minishlab/potion-base-8M (~0.1 ms, CPU, 0 VRAM)
  ├─ Explicit "open <app>"     → instant open_app (no LLM round-trip)
  ├─ "open/go to/visit <site>" → instant open_url in existing browser
  └─ Everything else (e.g. "start a timer", multi-step tasks, questions)
        │
        ▼
[Core Agent] live_client.py — models/gemini-4-live (MINIMAL thinking, no decider)
  ├─ Receives UIA element tree + on-demand screenshot atomically in toolResponse.parts
  ├─ Direct UIA element_id clicks, normalized (0-1000) visual click(x, y),
  │  run_steps(...) batching, open_url, window/tab control, file I/O, shell
  └─ Silent auto-reconnect with stale resumption-handle cleanup
        │
        ▼
[Execution Layer] actions.py + agent_input.py + desktop_tools.py + ui_grounding.py + local_verify.py
  ├─ Win32 UI Automation snapping + invisible-char cleanup (e.g. Edge ZWSP titles)
  ├─ Smooth Bezier cursor glide (115–420 ms) + overlay click-through bypass
  ├─ Strict absolute-path guard on write_file (prevents stray files in app folder)
  └─ 64-bit safe clipboard, shell, file tools, reversible cursor kit
        │
        ▼
[UI & Observability]
  ├─ Top-edge activity notch, transcript and collapsible prompt bar
  ├─ Terminal TUI (terminal_tui.py)
  ├─ Dark-mode LAN Web Dashboard (live_web.py via --expose)
  └─ Split-screen Session Replay (viewer.py)
```

> **Why we simplified to `gemini-4-live` + `potion-base-8M`:** Early experiments split planning (`deepseek-v4.1-flash:free`), deciding (`pplx-decider`), grounding (`qwen4-35b-a3b`), and observing (`live_grounder.py`). Removing the extra hops cut first-action latency from **~3–7 s** down to **`~1.03 s` median** and eliminated cross-model handoff mistakes. The earlier multi-model modules remain in the repository for reference and offline regression testing (`audit/offline_checks.py`: **27/27 OK**), while `main.py` runs strictly on `gemini-4-live` (`MINIMAL`) + `potion-base-8M`.

---

## Key Engineering Highlights

- **Atomic `req_frame` Image Delivery (`live_client.py`):** Screenshots are attached directly inside `functionResponses[i]["parts"]` instead of sending a separate `clientContent` turn — eliminating competing blind turns, `INTERRUPTED` storms, and duplicate actions.
- **Strict `"open"`-Only Potion Shortcut (`local_matcher.py`):** Static `minishlab/potion-base-8M` embeddings + fuzzy matching launch apps in `<1 ms` CPU time when you say `"open <app>"`, while letting action phrases like `"start a timer"` or `"start a stopwatch"` reach Gemini 4 Live properly.
- **Clean WebSocket Recovery (`_classify_ws_error`):** Clears stale resumption handles on `1008`/inactivity/`session not found` errors and silently reconnects (`0.4 s` initial delay) instead of leaking raw `BidiGenerateContent` errors into the overlay.
- **All-Sites Loading Discipline:** Instructs the agent to call `req_frame(wait_ms=2500)` on blank/skeleton pages instead of hitting `F5`, clicking empty space, or re-typing URLs into the address bar.
- **Safe File & Window Handling:** `write_file` rejects bare relative paths with smart directory hints (`Documents`/`Desktop`/last used path); `_clean_window_text()` strips hidden Unicode format characters (fixing Edge's `"Microsoft\u200b Edge"` title mismatch).
- **Locked Minimal Hotkeys:**
  | Hotkey | Action |
  |---|---|
  | `Alt + Space` | Toggle floating chatbox |
  | `Alt + V` | Toggle microphone |
  | `Alt + R` | Pause / Resume actions |
  | `Alt + S` | Toggle overlay subtitles |
  | `Alt + Q` | Quit |

---

## Task ledger and recovery

Gemini Live tracks the original request, corrections, attempted actions, observed results and outstanding requirements in `%LOCALAPPDATA%\Unhandy\tasks.sqlite3`. The terminal shows the task ID and verification status. The ledger applies to typed requests and voice commands. The experimental Hybrid engine has a separate task history in the same database.

- **Completion:** Unhandy checks simple app launches, recognized browser addresses and exact text writes locally. More complex goals get a separate read-only review using the same Gemini Live model and API key. This uses additional tokens and can add latency. Each requirement needs a finding linked to observed evidence. A missing result, timeout or malformed review leaves the task unfinished.
- **Saved files:** `write_file` and screenshots get automatic read-back. For downloads and exports, the agent calls `inspect_output` with the new local path. The ledger rechecks file hashes at completion. Text-based PDFs use `pypdf` (up to 80 pages); encrypted or image-only PDFs cannot be verified this way. Reviews use bounded excerpts, up to 12,000 characters per output. Some binary formats provide only size and identity evidence.
- **Recovery:** Say or type `resume` for the latest unfinished task, or `resume <task-id>` for a specific one. Use `Actually, save it as revised.pdf instead` to correct a request. A correction invalidates earlier completion proofs. If a crash left an action uncertain, check what happened before saying `resume confirmed applied` or `resume confirmed not applied`. An interrupted exact text write can be checked automatically.
- **Limits:** After three rejected finishes, three consecutive failures, or 80 changing actions outside a continuous loop, the agent pauses for review. It also blocks a fourth identical consecutive action outside a loop. A failed prerequisite cancels the rest of that batch. `Alt+R` re-enables desktop actions if you paused them. Use `resume` to reopen a paused task.
- **Privacy:** The local SQLite database can contain prompts, tool outputs, excerpts of documents and UI labels. It persists between sessions. For complex verification, relevant evidence and, when needed, a fresh screen image go to Gemini. With screen capture paused, only available non-image evidence can be reviewed. Quit Unhandy before deleting the database if you want to clear the task history.

## UI, Cursor Kit & Installer

- **[Matte overlay preview](docs/overlay-preview.gif):** The top notch shows the current action and a red Stop button. Stop interrupts the turn and pauses desktop actions; press `Alt+R` to resume. Messages unfold below the notch. Click **Type** or press `Alt+Space` to open the prompt. `Enter` sends, `Shift+Enter` adds a line, and `Esc` collapses the bar with your draft intact. The empty prompt collapses after five seconds.
- **Prompt and pointer:** The prompt starts at one line, grows as you type up to four lines, then scrolls. The matte arrow glides smoothly between targets. Set `SMOOTH_CURSOR=false` for instant moves. The legacy `UNHANDY_CURSOR=chrome` setting selects the new matte artwork.
- **Independent input (default):** Unhandy's arrow starts at screen center, remembers its own position and hides when idle. Windows keeps your normal pointer. The agent uses UI Automation and window messages for compatible controls. Click a field with the agent before typing. Moving your mouse doesn't change its target. Applications can still change focus, ignore messages, or require real input. Verify the result on screen, especially in browsers, games and custom canvases.
- **Shared input (opt-in):** For an app that needs physical input, quit with `Alt+Q` and run `python main.py --shared-input` for one session. This permits moving your mouse and sending global keystrokes. For a persistent choice, set `UNHANDY_INPUT_MODE=shared` in `.env`; remove it or set `independent` and restart to switch back. Unhandy never changes modes automatically. Neither mode installs a Windows cursor scheme at startup.
- **Custom Cursor & Sound Kit (`unhandy_assets/`):** 5 native Windows cursors (`.cur`/`.ani`), 14 crisp `24 kHz` mono `.wav` SFX cues, `motion.js`, and optional reversible system-wide cursor installer (`windows_cursor.py`).
- **Standalone Windows Installer & Uninstaller (`installer/`):**
  - `UnhandySetup.exe` (`~18 MB`): matte-dark frameless WebView2 setup wizard (zero outer glow), scrollable layout with pinned footer, isolated `.venv`, minimal runtime `requirements.txt`, optional local-only `GEMINI_API_KEY` entry, Desktop/Start Menu/Startup shortcuts, and permanent arrow `.ico`.
  - `UnhandyUninstall.exe` (`~17 MB`): matching GUI uninstaller registered in **Windows Settings → Apps → Installed apps** (`HKCU`), stops running processes, restores backed-up Windows cursors, cleans shortcuts & registry entry, with optional checkboxes for logs, `.env`, and Potion-8M cache.

---

## Quick Start

### Option A — Windows Installer (Recommended)
1. Download and run **`UnhandySetup.exe`** from [Releases](https://github.com/rudra-devlabs/unhandy/releases).
2. *(Optional)* Paste your `GEMINI_API_KEY` in setup (saved strictly in your local `.env`).
3. Launch **unhandy** from the Desktop or Start Menu shortcut.

### Option B — Run from Source
```powershell
git clone https://github.com/rudra-devlabs/unhandy.git
cd unhandy
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Add your Gemini API key to `.env`:
```env
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_LIVE_MODEL=models/gemini-4-live
ACTIVE_MODEL=gemini
GEMINI_THINKING_LEVEL=MINIMAL
DECISION_VERIFIER_ENABLED=false
SCREEN_FPS=1.5
SUBTITLES_ENABLED=true
UNHANDY_CURSOR=chrome
UNHANDY_CURSOR_SOUND=on
```
*(Never commit `.env` or share raw API keys.)*

Run:
```powershell
# Start unhandy (TUI + matte overlay)
python main.py

# Start with dark-mode LAN monitoring dashboard (default port 8765)
python main.py --expose
python main.py -e --port 8765

# Replay recorded sessions in browser
python viewer.py

# Offline regression suites (no API calls)
python audit/offline_checks.py
python audit/ledger_checks.py
python audit/virtual_cursor_checks.py
```

### Rebuild Installer & Uninstaller
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File installer\build_uninstaller.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File installer\build_installer.ps1
```

---

## Project Structure

| Path | Purpose |
|---|---|
| `main.py` | Entry point, locked `gemini-4-live` (`MINIMAL`) runtime, CLI flags (`-e`/`--expose`, `--port`) |
| `live_client.py` | Gemini 4 Live WebSocket engine, atomic `req_frame`, `"open"`-only Potion routing, clean reconnects |
| `task_ledger.py`, `live_ledger.py` | SQLite task checkpoints, recovery, evidence checks and Gemini Live completion review |
| `local_matcher.py` | Zero-VRAM `minishlab/potion-base-8M` + fuzzy app/website matcher (`~0.1 ms` CPU) |
| `local_verify.py` | Deterministic local post-action verification |
| `overlay_ui.py` | WebView2 activity notch, transcript, Stop target and prompt bar |
| `actions.py`, `agent_input.py` | Independent pointer, UI Automation and targeted Win32 messages, optional shared input |
| `desktop_tools.py` | Safe file I/O (absolute-path `write_file`), 64-bit clipboard, shell, window/tab control, ZWSP cleanup |
| `ui_grounding.py` | Windows UI Automation element tree scanner & semantic snapping |
| `windows_cursor.py` | Reversible system-wide unhandy pointer and motion cursors |
| `terminal_tui.py` | Live Rich terminal UI with minimal locked shortcuts |
| `live_web.py` | Stdlib dark-mode LAN monitoring dashboard (SSE + frame preview) |
| `viewer.py` / `viewer_static/` | Split-screen local session replay server with HTTP Range video scrubbing |
| `unhandy_assets/` | Matte pointer art, native `.cur`/`.ani`, and 14 `.wav` SFX |
| `installer/` | Frameless matte-dark Setup & Uninstall GUIs + PyInstaller build scripts + `unhandy.ico` |
| `audit/` | Technical review (`UNHANDY_REVIEW.md`), `offline_checks.py` (27/27), latency & trace tools |
| `docs/` | `DESIGN.md`, `PRODUCT.md`, `execution-flow.excalidraw` |

---

## License

Released under the [MIT License](LICENSE).
