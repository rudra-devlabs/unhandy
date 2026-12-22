# Unhandy

**A fast, zero-VRAM, $0-to-run Windows desktop computer-use agent.**

> Formerly developed under `free-drive`. **Unhandy** pairs real-time **Gemini 4 Live** visual grounding with **DeepSeek v4.1 Flash** multi-step planning, **Perplexity Decider** fast routing, native Win32 UI Automation, and a dark-mode LAN monitoring dashboard — built to rival local 8B–35B open-source agents and proprietary cloud stacks without a dedicated GPU or paid subscription.

---

## Why Unhandy?

Most desktop agents force a bad trade-off:
- **Proprietary cloud stacks** (e.g. OpenAI Skydive on dedicated `gpt-6.1-terra` endpoints) are smart, but closed-source, paid, and locked behind custom infrastructure.
- **Local open-source agents** (e.g. Echo Vision 1, OpenSkydive, Holo4, GUI-Owl 1.5) require **dedicated GPUs** (e.g. RX 7800 XT / 8–24+ GB VRAM) and still spend **~1–3.8 s per click** locally.

**Unhandy runs on any Windows PC with 0 GB VRAM and $0 API cost** by splitting the job into specialized, ultra-low-latency roles instead of asking one heavy model to do everything.

---

## Performance & Benchmarks

> **Methodology note (for fair launch-video comparisons):** External numbers for Echo Vision 1, OpenSkydive, Holo, GUI-Owl, UI-Mate, UI-Venus, and Freefall are published benchmarks (72 real Windows 11 targets on a local RX 7800 XT; Freefall speed harness). Unhandy's click grounding numbers were measured on **12 and 20 real `1920×1080` desktop targets** using a single-pass `1280×720` (`q=85`) frame via `models/gemini-4-live` (`DEFAULT` / unset thinking level).

### 1. Click Grounding Accuracy & Speed vs Open-Source Alternatives

| Agent / Grounder | Hardware / VRAM | Accuracy | Latency / Click | Notes |
|---|---|---|---|---|
| **Unhandy (`gemini-4-live`, `1280×720`)** | **Cloud · 0 GB VRAM** | **12/12 ≤30 px (`3.4 px` med, `7.4 px` mean)** | **`868 ms`** | 12-target `1920×1080` suite |
| **Unhandy (`gemini-4-live`, `1280×720`)** | **Cloud · 0 GB VRAM** | **85% ≤10 px · 95% ≤25 px (`3.0 px` med)** | **`865 ms`** | 20-target `1920×1080` suite |
| **Unhandy (`gemini-4-live`, `640×360` ROI)** | **Cloud · 0 GB VRAM** | **10/10 dead-center (`1.5 px` med, `2.2 px` mean)** | **`777 ms`** | 2-pass quadrant crop refine |
| Echo Vision 1 (9B) | Local RX 7800 XT | 83.3% | `958 ms` | Echo 72-target Win11 suite |
| Holo4 (35B) | Local RX 7800 XT | 81.9% | `3,777 ms` | Echo 72-target Win11 suite |
| GUI-Owl 1.5 (8B) | Local RX 7800 XT | 80.6% | `1,454 ms` | Echo 72-target Win11 suite |
| UI-Mate (9B) | Local RX 7800 XT | 72.2% | `2,235 ms` | Echo 72-target Win11 suite |
| Holo 3.1 (9B) | Local RX 7800 XT | 72.2% | `1,658 ms` | Echo 72-target Win11 suite |
| UI-Venus 2 (9B) | Local RX 7800 XT | 70.8% | `1,596 ms` | Echo 72-target Win11 suite |
| OpenSkydive (9B) | Local RX 7800 XT | 52.8% | `2,912 ms` | Echo 72-target Win11 suite |
| Gemini Flash-Lite (cloud baseline) | Cloud · 0 GB VRAM | 30.6% | — | Echo 72-target Win11 suite |

**Speed benchmark context (published Freefall harness):**
- Search the web: Echo `2,785 ms` vs Freefall `3,057 ms`
- Click a button: Echo `2,735 ms` vs Freefall `2,988 ms` (Find on screen: Echo `100%` vs Freefall `0%`)
- 16 real desktop tasks: Echo `100 s` vs Human `351 s`

### 2. Why `Unhandy` Splits Planner vs Executioner (Head-to-Head Data)

We benchmarked `deepseek-v4.1-flash:free` (TokenHarbor, default reasoning) against `models/gemini-4-live` across 3 real multi-step Windows tasks (web extraction + save, X.com UI navigation with a mismatched JSON screenshot trap, and error recovery after a PowerShell quoting failure):

| Model | Tool-Call `submit_plan` | Verbal Plan (No Tools) | Planning Intelligence | Best Role |
|---|---|---|---|---|
| **`deepseek-v4.1-flash:free` (TH)** | **3/3 · `6.35 s` med** (`2.70 s` TTFT) | **3/3 · `8.35 s` med** (`7.09–8.92 s`) | Caught screenshot mismatch, recovered autonomously, switched to chunked `read_file` instead of fragile PowerShell | **Primary Planner** |
| **`gemini-3.5-flash-lite` (Gem)** | **5/5 · `1.25 s` (`MINIMAL`) / `2.08 s` (`LOW`)** | — | Strong fast schema-valid fallback | **Fast Planner** |
| **`qwen/qwen3.8-27b` (Groq)** | `1.41 s` (`fc=True`) | — | Ultra-fast LPU fallback | **Planner Fallback** |
| **`gemini-4-live` (`DEFAULT` / unset)** | **3/3 · `1.47 s` med** | — | Too shallow for multi-step (1-step plans, repeated shell quoting bug) | **Executioner / Grounder / Observer** |
| **`gemini-4-live` (`HIGH`)** | **0/3 on Free Tier** (`IN_PROGRESS` → system error) | `32.9–45.1 s` (audio paced; 1 bailed) | Missed JSON-vs-X mismatch, repeated nested `python -c` quotes | Not viable on Free Tier |

**Key takeaway:** `gemini-4-live` is based on **Gemini 3 Pro + Gemini 4 Hydrogen** capabilities (per DeepMind's Gemini 4 Audio model card), which is why its single-shot **visual grounding** is Pro-class and beats Flash-Lite and 9B local models — while **DeepSeek v4.1 Flash** handles **multi-step reasoning, tool discipline, and error recovery** 4–5× faster than `gemini-4-live` on `HIGH`.

---

## Architecture

```
User (Voice / Text)
  │
  ▼
[STT] gemini-3.5-transcribe-live
  │
  ▼
[Fast Router / Triage]
  ├─ Direct 1-step routes (open_url, targeted maximize/minimize/close, hotkey) → ~0 LLM calls
  ├─ Visual fast-path (needs_x_y_coords → LiveGrounder 1280×720 or 360×360 refine) → ~0.8–0.9 s
  └─ Multistep task → Planner Cascade
        │
        ▼
[Planner] gemini-3.5-flash-lite (Gem) / Groq qwen3.8-27b / TokenHarbor deepseek-v4.1-flash:free / Orca
        │  (streams structured multi-step submit_plan)
        ▼
[Executioner & Silent Observer] live_grounder.py — Pre-warmed 1-turn Gemini 4 Live WebSockets
        │  • Grounding: 1280×720 (full) or native crop (quadrant) → coordinates
        │  • Observing: emits page_loaded / step_issue / goal_done between steps
        │  • Fallback: DecisionVerifier (~perplexity/pplx-decider-latest:free on OpenRouter)
        ▼
[Desktop Execution] actions.py + desktop_tools.py + ui_grounding.py
        │  • Win32 UIA snapping + human-like Bezier cursor glide (115–420 ms)
        │  • Configurable smooth scrolling (presets + pixel/wheel deltas)
        │  • Overlay click-through bypass (auto-hides own chatbox only on hit)
        │  • 64-bit safe Win32 clipboard, shell, file read/write, app/URL launchers
        ▼
[Observability] Terminal TUI + Dark-Mode LAN Web Dashboard (--expose) + Session Replay (viewer.py)
```

---

## How We Minimized Latency (Engineering Highlights)

1. **1-Turn Pre-Warmed Standby WebSockets (`live_grounder.py`):** Eliminates both cold TLS/WS handshakes *and* context bleed / `65K` TPM creep from multi-turn Live API sessions — every grounding or observer call hits a fresh, already-connected socket.
2. **Resolution Sweet Spot (`1280×720`, JPEG `q=85`):** Benchmarked against `768×432`, `1024×576`, and native `1920×1080`. `1280×720` gave the best accuracy (`3.0–3.4 px` median) with only `+25–67 ms` over lower resolutions.
3. **`DEFAULT` (Unset) Thinking Mode on Live API:** Avoids `gemini-4-live`'s async `IN_PROGRESS` background reasoning loop (which stalls/errors on Free Tier keys at `LOW+`), guaranteeing synchronous `toolCall` emission in **`~777–955 ms`**.
4. **Zero-LLM Direct Routes:** Parses obvious `open_url`, window controls (`maximize`/`minimize`/`close`), and `hotkey` commands directly in `hybrid_engine.py` before calling any planner.
5. **`needs_x_y_coords` Rescue Gate + `360×360` Crop Refine:** Rescues single-clause actions misclassified as `multistep_task` and refines clicks on a zoomed crop upscaled to `512×512`.
6. **Persistent HTTP Connections + Fast Failover:** Keeps warm connections alive across providers and fails over automatically on timeouts/protocol errors (`12 s` HTTP timeout on planner calls).
7. **Wait-Before-Expectation-Gate:** Runs queued `wait` steps *before* checking the previous step's expectation so slow page loads don't trigger wasted replans.

---

## Key Experiments We Ran

- **NVIDIA NIM decision models:** `perplexity-ai/pplx-decider-v1.3` hit `307.4 ms` median on text, but **all NIM vision models returned `HTTP 503`** (safety screening outage) — so vision routing moved to **OpenRouter `~perplexity/pplx-decider-latest:free`** + **Gemini 4 Live**.
- **`gemini-4-live` resolution & thinking sweeps:** Locked in **`1280×720` (`q=85`) + `DEFAULT` (unset)** after measuring `12` and `20` real UI targets. Verified `thinkingBudget` is rejected (`WS 1007`) and `LOW`/`MEDIUM`/`HIGH` enter `interactionStatus: "IN_PROGRESS"` (returning *"A system error occurred"* on Free Tier even with `behavior: "NON_BLOCKING"`).
- **SVG path vector drawing benchmark:** Tested custom stroke generation for complex shapes — **`deepseek-v4.1-flash:free` (TH)** generated a crisp, shaded vector sedan (`12.3 s`, 42 strokes, 757 points), far ahead of direct coordinate sketching.
- **Planner shootout (image + `submit_plan`):** Compared `gemini-3.1-flash-lite`, `gemini-3.5-flash-lite`, `qwen/qwen3.8-27b` (Groq), `deepseek-v4.1-flash:free` (TokenHarbor), and `gemini-4-live` (`DEFAULT` & `HIGH`). Upgraded default Gemini planner from `3.1` → `3.5-flash-lite`, raised planner `max_tokens` floor from `512` → `2048` (preventing mid-JSON truncation), and added TokenHarbor DeepSeek as a free high-intelligence tier.
- **Real-world 164 s multistep stress test:** Verified 64-bit Win32 clipboard (`18,134 chars` read live in one shot) and pinpointed next-up prompt/guardrail improvements (shell quoting avoidance, skipping `live_observe` before step 1, fuller `run_command` summary output, `goal_done` guard).

---

## Features

- **Voice + Text Control:** Realtime microphone STT (`gemini-3.5-transcribe-live`), optional live TTS (`live_tts.py`), and floating on-screen overlay (`overlay_ui.py`).
- **Human-Like Input (`actions.py`):** Fitts-law-inspired smooth cursor glide with subtle quadratic Bezier arcs (`115–420 ms`, `Esc` to abort, `SMOOTH_CURSOR=false` to disable), configurable smooth scrolling, and automatic click-through bypass for Unhandy's own overlay.
- **Rich Desktop Toolbox (`desktop_tools.py`):** File read/write, clipboard, app/URL launching, shell commands, UIA tree scanning (`ui_grounding.py`), and batch CLI (`free_drive_cli.py` with `find` / `click-desc` / quadrant ROI support).
- **Live Dark-Mode LAN Dashboard (`live_web.py`):** Start with `-e` / `--expose` (`--port 8765`) to monitor agent reasoning, steps, latencies, active model `(provider)` tags, and latest frames from any phone or second PC on your LAN.
- **Split-Screen Session Replay (`viewer.py`):** Frame-accurate MP4 playback synced to transcripts, tool calls, latencies, and UIA snap offsets (`HTTP 206` range scrubbing).

---

## Quick Start

### 1. Install
```powershell
git clone https://github.com/rudra-devlabs/unhandy.git
cd unhandy
pip install -r requirements.txt
```

### 2. Configure `.env`
Copy `.env.example` to `.env` and add the API keys you want to use:
```env
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_LIVE_MODEL=models/gemini-4-live
GEMINI_THINKING_LEVEL=MINIMAL

# Optional / recommended planner & decision providers
TOKENHARBOR_API_KEY=your_tokenharbor_key_here
OPENROUTER_API_KEY=your_openrouter_key_here
GROQ_API_KEY=your_groq_key_here
ORCAROUTER_API_KEY=your_orcarouter_key_here
NVIDIA_API_KEY=your_nvidia_nim_key_here

SCREEN_FPS=1.5
SUBTITLES_ENABLED=true
```
*(Never commit `.env` or share raw API keys.)*

### 3. Run
```powershell
# Standard desktop agent (TUI + floating overlay)
python main.py

# With dark-mode live monitoring dashboard exposed on LAN (default port 8765)
python main.py --expose
python main.py -e --port 8765

# Replay recorded sessions in browser
python viewer.py
```

---

## Key Files

| File | Purpose |
|---|---|
| `main.py` | Entry point, CLI flags (`-e`/`--expose`, `--port`), provider wiring, TUI |
| `hybrid_engine.py` | Planner cascade, fast 1-step direct routes, `needs_x_y_coords` rescue, step execution loop |
| `live_grounder.py` | Pre-warmed 1-turn `models/gemini-4-live` WebSocket grounder & silent observer |
| `decision_verifier.py` | OpenRouter `pplx-decider` fallback, quadrant ROI math, `360×360` zoom refine |
| `actions.py` | Smooth cursor glide, configurable smooth scroll, overlay click-through bypass |
| `desktop_tools.py` | 64-bit safe clipboard, shell, file I/O, app/URL launching |
| `ui_grounding.py` | Windows UI Automation element tree scanner & semantic snapping |
| `free_drive_cli.py` | Scriptable CLI (`find`, `click-desc`, `--quadrant`, `batch`) |
| `live_web.py` | Stdlib dark-mode LAN monitoring dashboard (SSE + live frame preview) |
| `viewer.py` | Split-screen local session replay server with HTTP Range video scrubbing |
| `terminal_tui.py` | Terminal UI with live listener broadcast & state snapshots |
| `overlay_ui.py` | Always-on-top compact status/chat overlay |

---

## Roadmap (Next Up)

- Skip `live_observe` when `total_executed == 0` to eliminate false early replans.
- Stronger planner rules to prefer `read_file(path, start_line, end_line)` over nested PowerShell one-liners.
- Preserve fuller multi-line `run_command` output in step summaries.
- Guard `goal_done` on continuation and file-write goals so outputs are always saved and verified before reporting done.
- Re-benchmark `gemini-4-live` at `LOW`/`MEDIUM`/`HIGH` once tested on a billing-enabled Tier 1 key.
