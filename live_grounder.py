"""Single-pass UI coordinate executioner & silent step observer using `models/gemini-4-live`.

Locked-in optimal settings from live 1920x1080 benchmarks:
- Resolution: capped at 1280x720 (JPEG q=85) for full-screen (~3.4px med, 100% <=30px, ~868ms);
  native aspect-preserved crop for quadrants (~1.5px med, 10/10 dead-center, ~777ms).
- Thinking config: UNSET (DEFAULT) — LOW/MEDIUM stall on Live API, MINIMAL is slightly noisier.
- Session rotation: reconnects cleanly after `max_turns` calls so old frames never crowd 65K TPM.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image
import websockets
from websockets.protocol import State
from screen_space import Screen
from request_control import current, check

from decision_verifier import DecisionVerifier


LIVE_MODEL = "models/gemini-4-live"
LIVE_WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

LOCATE_SYSTEM_PROMPT = (
    "You are a precise UI coordinate locator. NEVER speak aloud. "
    "For each image and element description, immediately call ONE tool:\n"
    "- `report_coords(x, y)` with normalized integers x, y in 0..1000 (0=left/top edge, 1000=right/bottom edge) "
    "when the exact target is clearly visible and unambiguous.\n"
    "- `element_not_found(reason)` if the requested element is missing, occluded, off-screen, or ambiguous."
)

OBSERVE_SYSTEM_PROMPT = (
    "You are a SILENT desktop execution monitor. NEVER speak aloud. "
    "Look at the screenshot, the overall user goal, completed steps, and the previous step's expectation. "
    "Immediately respond ONLY by calling one tool:\n"
    "- `goal_done(summary)`: ALL parts explicitly requested in the Goal are confirmed complete — either visibly "
    "on screen OR proven by a successful tool output (e.g. clipboard(get) returning the requested copied text, "
    "or write_file returning ok). Do NOT call goal_done if ANY requested file write, report, or later step is still missing.\n"
    "- `page_loaded(note)`: The previous step's own stated expectation is satisfied and the screen is ready to continue, "
    "but the overall goal is not finished yet.\n"
    "- `step_issue(reason)`: The screen or last tool result shows an error, wrong app/page, popup blocker, "
    "loading failure, or unmet expectation."
)

ROUTE_SELF_TOOLS = frozenset({
    "open_app",
    "open_url",
    "focus_window",
    "window_control",
    "hotkey",
    "scroll",
    "media_control",
    "click_coords",
    "double_click_coords",
    "right_click_coords",
})

# Strictly reversible head steps allowed to run speculatively BEFORE the planner finishes.
ROUTE_SPECULATIVE_TOOLS = frozenset({
    "open_app",
    "open_url",
    "focus_window",
    "scroll",
})

ROUTE_SYSTEM_PROMPT = (
    "NEVER speak aloud. Immediately call `route_and_start`.\n"
    "You are the ultra-fast front door for a Windows desktop agent. Do NOT guess pixel coordinates.\n"
    "Choose ONE `route`:\n"
    "1. `ignore_noise`: Background noise, mic artifacts, TV/music lyrics, coughs/mumbles/fillers ('uh','hmm','mm'), "
    "gibberish STT, or side-talk NOT addressed to the assistant. When in doubt about a real command/question, do NOT pick this.\n"
    "2. `conversation`: Pure Q&A, general knowledge, greetings, acknowledgments ('what's up','thanks'), or describing what's on screen "
    "with NO desktop action.\n"
    "3. `self_handled`: You can reliably finish the ENTIRE request right now in 1-2 steps with NO planner needed. "
    "Examples: open an app (`open_app`), open a website/search URL (`open_url`), focus/minimize/maximize/close a window (`focus_window`/`window_control`), "
    "scroll (`scroll`), press a hotkey (`hotkey`), play/pause/mute (`media_control`), or click a clearly visible element "
    "(`click_coords` / `double_click_coords` / `right_click_coords` with a sharp visual description in `target` — e.g. 'the Settings gear icon at bottom left'). "
    "For ANY click task, emit `click_coords` with the visual description in `target` — NEVER output x,y numbers.\n"
    "4. `planner_needed`: Multi-step, reasoning, form filling, typing freeform text, reading/saving files, extracting info, "
    "or playing/clicking AFTER a page loads (e.g. 'Play Darkside on YouTube', 'go to X and like the first post', 'read leaderboard and save to file').\n"
    "   - If you can SAFELY start the first 1-2 reversible steps right now (ONLY `open_app`, `open_url`, `focus_window`, or `scroll`), "
    "include them in `steps`! E.g. for 'Play Darkside on YouTube', emit `open_url` with `target='https://www.youtube.com/results?search_query=Darkside'`. "
    "For 'Start a stopwatch', emit `open_app` with `target='clock'`.\n"
    "   - If there is NO obvious safe starting step (depends on reading current screen/files first), return `steps=[]`.\n"
    "Rules for `steps` items: `{tool, target, extra}`:\n"
    "- `open_app`: `target`=app name (e.g. 'clock','edge','chrome','notepad','calc','microsoft store','vscode').\n"
    "- `open_url`: `target`=full https:// URL, `extra`=optional browser name ('edge','brave','chrome','firefox') ONLY if user requested one.\n"
    "- `focus_window`: `target`=window title/app query.\n"
    "- `window_control`: `target`=action ('minimize'|'maximize'|'restore'|'close'), `extra`=optional window title.\n"
    "- `hotkey`: `target`=keys joined by '+' (e.g. 'ctrl+t','ctrl+w','alt+tab','ctrl+-').\n"
    "- `scroll`: `target`='down'|'up', `extra`='tiny'|'small'|'medium'|'page'|'large'.\n"
    "- `media_control`: `target`='play_pause'|'next'|'prev'|'mute'.\n"
    "- `click_coords` / `double_click_coords` / `right_click_coords`: `target`=clear visual description of the element to click."
)

ROUTE_TOOLS = [{
    "functionDeclarations": [{
        "name": "route_and_start",
        "description": "Route the user request and optionally emit 1-2 immediate safe steps (no raw pixel coordinates).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "route": {
                    "type": "STRING",
                    "enum": ["ignore_noise", "conversation", "self_handled", "planner_needed"],
                },
                "steps": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "tool": {
                                "type": "STRING",
                                "enum": sorted(ROUTE_SELF_TOOLS),
                            },
                            "target": {"type": "STRING", "description": "App name, URL, hotkey, direction, action, or visual element description."},
                            "extra": {"type": "STRING", "description": "Optional browser name, window title, or scroll amount."},
                        },
                        "required": ["tool", "target"],
                    },
                },
                "reason": {"type": "STRING", "description": "Short 5-10 word rationale."},
            },
            "required": ["route"],
        },
    }]
}]

CLASSIFY_SYSTEM_PROMPT = (
    "NEVER speak aloud. Immediately call `classify_task`.\n"
    "CRITERIA FOR TASK CLASSIFICATION:\n"
    "- one_click_task: The user asks for ONE immediate desktop action (open an app, click a single button/post/like, "
    "scroll once, press a hotkey, play/pause). EVEN if the target app/post isn't clearly visible in the screenshot yet, "
    "classify by the user's INTENT — a single click/like/open/scroll is still one_click_task.\n"
    "- multistep_task: The user asks for 2 or more distinct steps, navigation + extraction, or creating/saving a file "
    "(e.g. 'open X, copy Y, and save to a file').\n"
    "- conversation: Pure Q&A, general knowledge, greetings, acknowledgments directed at the assistant (e.g. 'what's up', "
    "'thanks', 'okay that's enough'), or summarizing/explaining what is on screen with NO desktop action.\n"
    "- ignore_noise: Background noise, mic artifacts, TV/music lyrics, coughs/mumbles/fillers ('uh', 'hmm', 'mm', 'la la'), "
    "gibberish STT, cut-off incomplete fragments with no clear request, or side-talk clearly NOT addressed to the assistant. "
    "When in doubt about a genuine short command or question, do NOT choose ignore_noise."
)

CLASSIFY_TOOLS = [{
    "functionDeclarations": [{
        "name": "classify_task",
        "description": "Classify the user request into one_click_task, multistep_task, conversation, or ignore_noise.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "task_kind": {"type": "STRING", "enum": ["one_click_task", "multistep_task", "conversation", "ignore_noise"]},
            },
            "required": ["task_kind"],
        },
    }]
}]

LOCATE_TOOLS = [{
    "functionDeclarations": [
        {
            "name": "report_coords",
            "description": "Report the exact center (x, y) in normalized 0..1000 coordinates.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "x": {"type": "INTEGER", "description": "Horizontal center 0..1000"},
                    "y": {"type": "INTEGER", "description": "Vertical center 0..1000"},
                },
                "required": ["x", "y"],
            },
        },
        {
            "name": "element_not_found",
            "description": "Call instead of guessing when the target element is missing, occluded, off-screen, or ambiguous.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "reason": {"type": "STRING", "description": "Short reason the element cannot be safely located"},
                },
                "required": ["reason"],
            },
        },
    ]
}]

OBSERVE_TOOLS = [{
    "functionDeclarations": [
        {
            "name": "page_loaded",
            "description": "Call when the expected page/window/state for the previous step is visibly met and ready to continue.",
            "parameters": {"type": "OBJECT", "properties": {"note": {"type": "STRING"}}, "required": ["note"]},
        },
        {
            "name": "step_issue",
            "description": "Call when the screen shows an error, wrong app/page, popup blocker, or expectation NOT met.",
            "parameters": {"type": "OBJECT", "properties": {"reason": {"type": "STRING"}}, "required": ["reason"]},
        },
        {
            "name": "goal_done",
            "description": "Call ONLY when the ENTIRE overall user goal is visibly completed on screen.",
            "parameters": {"type": "OBJECT", "properties": {"summary": {"type": "STRING"}}, "required": ["summary"]},
        },
    ]
}]


def _load_pil(image_or_bytes: Any) -> Image.Image:
    if isinstance(image_or_bytes, (str, Path)):
        return Image.open(image_or_bytes).convert("RGB")
    if isinstance(image_or_bytes, (bytes, bytearray)):
        return Image.open(io.BytesIO(image_or_bytes)).convert("RGB")
    return image_or_bytes.convert("RGB")


def _encode_jpeg_b64(img: Image.Image, max_w: int = 1280, max_h: int = 720, quality: int = 85) -> str:
    work = img
    if work.width > max_w or work.height > max_h:
        scale = min(max_w / float(work.width), max_h / float(work.height))
        nw = max(1, int(round(work.width * scale)))
        nh = max(1, int(round(work.height * scale)))
        work = work.resize((nw, nh), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class LiveGrounder:
    """Thread-safe persistent WebSocket client for `models/gemini-4-live` locate & observe calls."""

    def __init__(
        self,
        api_key: str,
        model: str = LIVE_MODEL,
        *,
        max_turns_per_ws: int = 8,
        max_width: int = 1280,
        max_height: int = 720,
        jpeg_quality: int = 85,
        logger: Any = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = (model or LIVE_MODEL).strip()
        self._max_turns = max(2, int(max_turns_per_ws))
        self._max_w = int(max_width)
        self._max_h = int(max_height)
        self._quality = int(jpeg_quality)
        self._logger = logger
        self._lock = threading.Lock()
        self._closed = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws_map: dict[str, Any] = {}
        self._born = {}
        self._warming = {}
        self._closing = set()
        self._idle_seconds = 50.0

    @property
    def enabled(self) -> bool:
        return bool(self._api_key) and not self._closed

    @property
    def active_model(self) -> str:
        return self._model

    def set_logger(self, logger: Any) -> None:
        self._logger = logger

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._closed:
                raise RuntimeError('Grounder closed')
            if self._loop is None:
                ready = threading.Event()

                def _runner() -> None:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    self._loop = loop
                    loop.call_soon(ready.set)
                    try:
                        loop.run_forever()
                    finally:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                        loop.close()

                self._thread = threading.Thread(target=_runner, name="live-grounder-ws", daemon=True)
                self._thread.start()
                ready.wait(timeout=3.0)
            assert self._loop is not None
            return self._loop

    def _ws_url(self) -> str:
        return f"{LIVE_WS_BASE}?key={self._api_key}"

    async def _close_ws(self, mode: str) -> None:
        ws = self._ws_map.pop(mode, None)
        self._born.pop(mode, None)
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _create_ws(self, mode: str) -> Any:
        if mode == "locate":
            sys_prompt = LOCATE_SYSTEM_PROMPT
            tools = LOCATE_TOOLS
            thinking_cfg: Optional[dict[str, Any]] = None  # UNSET (DEFAULT) for pixel-accurate 1280x720 clicks
        elif mode == "route":
            sys_prompt = ROUTE_SYSTEM_PROMPT
            tools = ROUTE_TOOLS
            thinking_cfg = {"thinkingLevel": "MINIMAL"}  # Fast pre-fed Front-Door router + speculative Step 1
        elif mode == "classify":
            sys_prompt = CLASSIFY_SYSTEM_PROMPT
            tools = CLASSIFY_TOOLS
            thinking_cfg = {"thinkingLevel": "MINIMAL"}  # 307-404ms, 6/6 with realtimeInput prefeed
        else:
            sys_prompt = OBSERVE_SYSTEM_PROMPT
            tools = OBSERVE_TOOLS
            thinking_cfg = {"thinkingLevel": "MINIMAL"}  # 305-331ms, 4/4 with realtimeInput prefeed
        gen_cfg: dict[str, Any] = {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Koda"}}},
        }
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = thinking_cfg
        setup = {
            "setup": {
                "model": self._model,
                "generationConfig": gen_cfg,
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "tools": tools,
            }
        }
        ws = await websockets.connect(self._ws_url(), max_size=8 * 1024 * 1024, open_timeout=8.0, close_timeout=1.0)
        try:
            await ws.send(json.dumps(setup))
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=8.0))
            if 'setupComplete' not in ack:
                raise RuntimeError('Live handshake rejected')
        except BaseException:
            self._retire(ws)
            raise
        return ws

    def _retire(self, ws):
        async def close_one():
            try:
                await ws.close()
            except Exception:
                pass
        task = asyncio.create_task(close_one())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _schedule(self, mode):
        if self._closed or mode in self._ws_map or mode in self._warming:
            return
        self._warming[mode] = asyncio.create_task(self._prewarm_ws(mode))

    def warmup(self):
        if self.enabled:
            loop = self._ensure_loop()
            for mode in ('route', 'classify', 'locate', 'observe'):
                loop.call_soon_threadsafe(self._schedule, mode)

    def _expire(self, mode, ws):
        if self._ws_map.get(mode) is ws:
            self._ws_map.pop(mode)
            self._born.pop(mode, None)
            self._retire(ws)

    async def _prewarm_ws(self, mode: str) -> None:
        try:
            if self._closed or mode in self._ws_map:
                return
            ws = await self._create_ws(mode)
            if self._closed or self._ws_map.get(mode) is not None:
                self._retire(ws)
            else:
                self._ws_map[mode] = ws
                self._born[mode] = time.monotonic()
                asyncio.get_running_loop().call_later(self._idle_seconds, self._expire, mode, ws)
        except Exception:
            pass
        finally:
            self._warming.pop(mode, None)

    async def _take_fresh_ws(self, mode: str) -> Any:
        """Pop a pre-warmed stateless WebSocket (1 turn per socket prevents context bleed & TPM bloat)."""
        if mode in self._warming:
            await asyncio.shield(self._warming[mode])
        if self._closed:
            raise RuntimeError('Grounder closed')
        ws = self._ws_map.pop(mode, None)
        age = time.monotonic() - self._born.pop(mode, 0)
        if ws is not None and (ws.state != State.OPEN or ws.close_code is not None or age >= self._idle_seconds):
            self._retire(ws)
            ws = None
        if ws is None:
            ws = await self._create_ws(mode)
        self._schedule(mode)
        return ws

    async def _call_tool_async(
        self,
        mode: str,
        b64_img: str,
        text: str,
        timeout: float,
    ) -> tuple[str, dict[str, Any], float]:
        t0 = time.perf_counter()
        ws = await self._take_fresh_ws(mode)
        msg = {
            "clientContent": {
                "turns": [{
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64_img}},
                        {"text": text},
                    ],
                }],
                "turnComplete": True,
            }
        }
        try:
            await ws.send(json.dumps(msg))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                data = json.loads(raw)
                if data.get("toolCall"):
                    ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    fcs = data["toolCall"].get("functionCalls") or []
                    if not fcs:
                        raise RuntimeError("Empty toolCall from gemini-4-live")
                    fc = fcs[0]
                    name = str(fc.get("name") or "")
                    args = dict(fc.get("args") or {})
                    return name, args, ms
                if (data.get("serverContent") or {}).get("turnComplete"):
                    raise RuntimeError("gemini-4-live ended turn without calling a tool (audio-only)")
        finally:
            self._retire(ws)

    async def _call_prefeed_tool_async(
        self,
        mode: str,
        b64_img: str,
        text: str,
        timeout: float,
        prefeed_wait_s: float = 0.0,
    ) -> tuple[str, dict[str, Any], float]:
        """Reliable real-vision call via inline `clientContent` (0ms sleep; avoids blind `mediaChunks`)."""
        return await self._call_tool_async(mode, b64_img, text, timeout=timeout)

    def _run_coro(self, coro: Any, timeout: float) -> Any:
        try:
            check()
            loop = self._ensure_loop()
            with self._lock:
                if self._closed:
                    raise RuntimeError('Grounder closed')
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            raise
        deadline = time.monotonic() + timeout
        try:
            while not fut.done():
                check()
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError('Live request timed out')
                try:
                    fut.result(timeout=min(.025, left))
                except TimeoutError:
                    pass
            check()
            return fut.result()
        finally:
            if not fut.done():
                fut.cancel()

    def _trace(self, *, role: str, b64_img: str, prompt: str, response: Any, latency_ms: float, error: str = "") -> None:
        lg = self._logger
        if lg is None or not hasattr(lg, "log_trace"):
            return
        try:
            saved = [lg.save_sent_image(b64_img, tag=role)] if b64_img else []
            lg.log_trace(
                "MODEL_CALL",
                role=role,
                request_id=getattr(current.get(), 'request_id', None),
                provider="gemini_live",
                endpoint=LIVE_WS_BASE,
                model=self._model,
                http_status=(200 if not error else None),
                ttft_ms=round(latency_ms, 1),
                total_ms=round(latency_ms, 1),
                request={"model": self._model, "images": saved, "prompt": prompt},
                response=response,
                error=error,
            )
        except Exception:
            pass

    def locate_element(
        self,
        image_pil_or_bytes: Any,
        description: str,
        *,
        quadrants: Any = None,
        pad_frac: float = 0.05,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Single-pass UI grounding via `models/gemini-4-live` `report_coords(x, y)`."""
        if not self.enabled:
            raise RuntimeError("LiveGrounder disabled or missing GEMINI_API_KEY")
        full_img = _load_pil(image_pil_or_bytes)
        full_w, full_h = full_img.size
        desc = (description or "").strip()
        if not desc:
            raise ValueError("description must be non-empty")

        qx1, qy1, qx2, qy2, norm_quads = DecisionVerifier.compute_quadrant_box(
            full_w, full_h, quadrants=quadrants, pad_frac=pad_frac
        )
        roi = full_img if (qx1 == 0 and qy1 == 0 and qx2 == full_w and qy2 == full_h) else full_img.crop((qx1, qy1, qx2, qy2))
        rw, rh = roi.size
        b64_img = _encode_jpeg_b64(roi, max_w=self._max_w, max_h=self._max_h, quality=self._quality)
        prompt = f"Locate the exact center of: {desc}"

        t0 = time.perf_counter()
        try:
            name, args, call_ms = self._run_coro(
                self._call_tool_async("locate", b64_img, prompt, timeout=timeout),
                timeout=timeout + 8.0,
            )
        except Exception as exc:
            ms_err = round((time.perf_counter() - t0) * 1000.0, 1)
            self._trace(role="live_locate", b64_img=b64_img, prompt=prompt, response=None, latency_ms=ms_err, error=str(exc))
            raise

        if name == "element_not_found":
            reason = str(args.get("reason") or "element not found or occluded")
            err = f"gemini-4-live abstained: {reason}"
            self._trace(role="live_locate", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args}, latency_ms=call_ms, error=err)
            raise RuntimeError(err)
        if name != "report_coords" or "x" not in args or "y" not in args:
            err = f"Unexpected tool call from gemini-4-live: {name}({args})"
            self._trace(role="live_locate", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args}, latency_ms=call_ms, error=err)
            raise RuntimeError(err)

        raw_x = float(args["x"])
        raw_y = float(args["y"])
        if not (0.0 <= raw_x <= 1000.0 and 0.0 <= raw_y <= 1000.0):
            err = f"Out-of-bounds coordinates from gemini-4-live: ({raw_x}, {raw_y})"
            self._trace(role="live_locate", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args}, latency_ms=call_ms, error=err)
            raise ValueError(err)
        frame = Screen(0, 0, full_w, full_h)
        px, py = frame.pixel(raw_x, raw_y, (qx1,qy1,qx2,qy2))
        nx, ny = frame.normalized(px, py)
        tot_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        out = {
            "status": "ok",
            "x": nx,
            "y": ny,
            "px": int(round(px)),
            "py": int(round(py)),
            "arg_px": [int(round(px)), int(round(py))],
            "quadrants": norm_quads,
            "quadrant_box": [qx1, qy1, qx2, qy2],
            "image_size": [full_w, full_h],
            "model": self._model,
            "used_fallback": False,
            "confidence": None,
            "call_ms": call_ms,
            "latency_ms": tot_ms,
        }
        self._trace(role="live_locate", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args, "mapped": out}, latency_ms=tot_ms)
        return out

    def route_and_start(
        self,
        image_pil_or_bytes: Any,
        user_prompt: str,
        *,
        active_window: str = "",
        recent_tasks: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Front-Door router via pre-fed `realtimeInput` (~320-450ms).

        Returns `{status, route, steps, reason, model, call_ms, latency_ms}` where:
        - `route` in {'ignore_noise', 'conversation', 'self_handled', 'planner_needed'}
        - `steps` is validated & allowlisted:
            * `self_handled`: up to 3 steps from `ROUTE_SELF_TOOLS` (click tasks carry visual description, NEVER raw coords)
            * `planner_needed`: up to 2 strictly reversible head steps from `ROUTE_SPECULATIVE_TOOLS`
        """
        if not self.enabled:
            raise RuntimeError("LiveGrounder disabled or missing GEMINI_API_KEY")
        img = _load_pil(image_pil_or_bytes)
        b64_img = _encode_jpeg_b64(img, max_w=640, max_h=360, quality=75)
        parts = [f"User request: {user_prompt.strip()}"]
        if active_window:
            parts.append(f"Active window: {active_window.strip()[:80]}")
        if recent_tasks:
            parts.append(f"Recent tasks: {recent_tasks.strip()[:180]}")
        prompt = "\n".join(parts)

        t0 = time.perf_counter()
        try:
            name, args, call_ms = self._run_coro(
                self._call_prefeed_tool_async("route", b64_img, prompt, timeout=timeout),
                timeout=timeout + 8.0,
            )
        except Exception as exc:
            ms_err = round((time.perf_counter() - t0) * 1000.0, 1)
            self._trace(role="live_route", b64_img=b64_img, prompt=prompt, response=None, latency_ms=ms_err, error=str(exc))
            raise

        route = str(args.get("route") or "").strip()
        if name != "route_and_start" or route not in ("ignore_noise", "conversation", "self_handled", "planner_needed"):
            err = f"Unexpected route_and_start result from gemini-4-live: {name}({args})"
            self._trace(role="live_route", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args}, latency_ms=call_ms, error=err)
            raise RuntimeError(err)

        raw_steps = args.get("steps") or []
        allowed = ROUTE_SELF_TOOLS if route == "self_handled" else (ROUTE_SPECULATIVE_TOOLS if route == "planner_needed" else frozenset())
        max_steps = 3 if route == "self_handled" else (2 if route == "planner_needed" else 0)
        clean_steps: list[dict[str, str]] = []
        if isinstance(raw_steps, list) and max_steps > 0:
            for item in raw_steps:
                if not isinstance(item, dict):
                    continue
                tool = str(item.get("tool") or "").strip()
                target = str(item.get("target") or "").strip()
                extra = str(item.get("extra") or "").strip()
                if tool not in allowed or not target:
                    continue
                clean_steps.append({"tool": tool, "target": target, "extra": extra})
                if len(clean_steps) >= max_steps:
                    break

        # If self_handled came back with zero valid steps, promote safely to planner_needed
        if route == "self_handled" and not clean_steps:
            route = "planner_needed"

        reason = str(args.get("reason") or "").strip()
        tot_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        out = {
            "status": "ok",
            "route": route,
            "steps": clean_steps,
            "reason": reason,
            "model": self._model,
            "call_ms": call_ms,
            "latency_ms": tot_ms,
        }
        self._trace(role="live_route", b64_img=b64_img, prompt=prompt, response=out, latency_ms=tot_ms)
        return out

    def classify_task(
        self,
        image_pil_or_bytes: Any,
        user_prompt: str,
        *,
        active_window: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Fast pre-fed task classifier (`one_click_task` | `multistep_task` | `conversation`, ~307-404ms)."""
        if not self.enabled:
            raise RuntimeError("LiveGrounder disabled or missing GEMINI_API_KEY")
        img = _load_pil(image_pil_or_bytes)
        b64_img = _encode_jpeg_b64(img, max_w=640, max_h=360, quality=75)
        parts = [f"User request: {user_prompt.strip()}"]
        if active_window:
            parts.append(f"Active window: {active_window.strip()[:80]}")
        prompt = "\n".join(parts)

        t0 = time.perf_counter()
        try:
            name, args, call_ms = self._run_coro(
                self._call_prefeed_tool_async("classify", b64_img, prompt, timeout=timeout),
                timeout=timeout + 8.0,
            )
        except Exception as exc:
            ms_err = round((time.perf_counter() - t0) * 1000.0, 1)
            self._trace(role="live_classify", b64_img=b64_img, prompt=prompt, response=None, latency_ms=ms_err, error=str(exc))
            raise

        kind = str(args.get("task_kind") or "")
        if name != "classify_task" or kind not in ("one_click_task", "multistep_task", "conversation", "ignore_noise"):
            err = f"Unexpected classify result from gemini-4-live: {name}({args})"
            self._trace(role="live_classify", b64_img=b64_img, prompt=prompt, response={"name": name, "args": args}, latency_ms=call_ms, error=err)
            raise RuntimeError(err)

        out = {
            "status": "ok",
            "task_kind": kind,
            "model": self._model,
            "call_ms": call_ms,
            "latency_ms": call_ms,
        }
        self._trace(role="live_classify", b64_img=b64_img, prompt=prompt, response=out, latency_ms=call_ms)
        return out

    def observe_step(
        self,
        image_pil_or_bytes: Any,
        goal: str,
        prev_expectation: str = "",
        done_steps: Optional[list[str]] = None,
        next_step_label: str = "",
        *,
        timeout: float = 9.0,
    ) -> dict[str, Any]:
        """Silent observer call via pre-fed `realtimeInput` (~305-331ms): emits `page_loaded`, `step_issue`, or `goal_done`."""
        if not self.enabled:
            raise RuntimeError("LiveGrounder disabled or missing GEMINI_API_KEY")
        img = _load_pil(image_pil_or_bytes)
        # 640x360 pre-fed frame keeps semantic observation accurate (4/4) at ~327ms
        b64_img = _encode_jpeg_b64(img, max_w=640, max_h=360, quality=75)
        lines = [f"Overall user goal: {goal.strip()}"]
        if done_steps:
            lines.append("Completed steps: " + "; ".join(done_steps[-4:]))
        if prev_expectation:
            lines.append(f"Previous step expectation to verify: {prev_expectation.strip()}")
        if next_step_label:
            lines.append(f"Next queued step: {next_step_label}")
        lines.append("Call `goal_done`, `page_loaded`, or `step_issue`.")
        prompt = "\n".join(lines)

        t0 = time.perf_counter()
        try:
            name, args, call_ms = self._run_coro(
                self._call_prefeed_tool_async("observe", b64_img, prompt, timeout=timeout),
                timeout=timeout + 8.0,
            )
        except Exception as exc:
            ms_err = round((time.perf_counter() - t0) * 1000.0, 1)
            self._trace(role="live_observe", b64_img=b64_img, prompt=prompt, response=None, latency_ms=ms_err, error=str(exc))
            raise

        note = str(args.get("summary") or args.get("note") or args.get("reason") or "")
        is_done = name == "goal_done"
        exp_met = name in ("page_loaded", "goal_done")
        tot_ms = round((time.perf_counter() - t0)*1000, 1)
        out = {
            "status": "ok",
            "event": name,
            "note": note,
            "is_task_done": is_done,
            "expectations_met": exp_met,
            "done_prob": 0.95 if is_done else 0.05,
            "exp_prob": 0.95 if exp_met else 0.05,
            "model": self._model,
            "call_ms": call_ms,
            "latency_ms": tot_ms,
        }
        self._trace(role="live_observe", b64_img=b64_img, prompt=prompt, response=out, latency_ms=tot_ms)
        return out

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
        if loop is not None and loop.is_running():
            async def _shutdown() -> None:
                pending = asyncio.all_tasks() - {asyncio.current_task()} - self._closing
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.gather(*(self._close_ws(m) for m in list(self._ws_map)))
                await asyncio.gather(*self._closing, return_exceptions=True)
            try:
                asyncio.run_coroutine_threadsafe(_shutdown(), loop).result(timeout=4.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
            self._thread.join(timeout=2)
        self._loop = None
