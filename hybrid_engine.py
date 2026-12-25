"""Decision-Gated Plan-Execute architecture prototype (`gemini-decision-2` + fast planner LLM).

Pipeline:
1. Stage 1 (Triage, 1 forward pass on `gemini-decision-2`, 0 output tokens):
   Classifies user prompt into:
     - `one_click_task`: immediately executes click / dblclick / rightclick on selected UIA
       element (or 1-shot OS/scroll command), falling back to LLM if target is not in UIA.
     - `multistep_task`: wakes Planner LLM once to emit a complete tool-call chain, then
       executes step-by-step gated by `gemini-decision-2` (`is_task_done`,
       `can_execute_next`, `which_step`), re-calling Planner LLM whenever `can_execute_next`
       is False regardless of `which_step`.
     - `conversation`: hands directly to fast LLM for Q&A / chat without GUI overhead.

Keep this module standalone for benchmarking/tuning before wiring into `main.py`.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable, Optional

import httpx
import mss
from PIL import Image

from actions import DesktopActionExecutor, normalize_thinking_level
from decision_verifier import DecisionVerifier, load_decision_keys_from_opencode
from desktop_tools import DesktopToolbox
from live_client import (
    _describe_window_transition,
    _ensure_non_overlay_focus,
    _get_foreground_window_info,
)
from live_grounder import LiveGrounder
from local_matcher import get_local_matcher
from local_verify import verify_step_local
from request_control import Cancelled, Request, current as _current_req
from session_logger import SessionLogger
from task_ledger import Ledger, default_path as _ledger_default_path, recovery_command as _recovery_command
from ui_grounding import UIAScanner, UIElement, control_type_name


DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_SSE_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
ORCA_CHAT_URL = "https://api.orcarouter.ai/v1/chat/completions"
ORCA_PLANNER_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash-1214-free",
    "z-ai/glm-5.3-flash-free",
)
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_PLANNER_MODELS: tuple[str, ...] = (
    "prime-intellect/intellect-4:free",
)
TOKENHARBOR_CHAT_URL = "https://tokenharbor.ai/v1/chat/completions"
TOKENHARBOR_PLANNER_MODELS: tuple[str, ...] = (
    "deepseek-v4.1-flash:free",
)
_OPENROUTER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def load_orcarouter_key_from_opencode() -> str:
    """Read OrcaRouter API key from OpenCode credential DB if not set in env."""
    import sqlite3

    db_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    if not db_path.exists():
        return ""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM credential WHERE integration_id='orcarouter'").fetchone()
            if not row or not row[0]:
                return ""
            data = json.loads(row[0])
            return str(data.get("key") or "").strip()
        finally:
            con.close()
    except Exception:
        return ""

PLAN_SYSTEM_PROMPT = (
    "You are a fast Windows desktop planner. Given the user's goal, progress so far, current screenshot, "
    "active window, and UIA controls, emit ONLY the NEXT CERTAIN ordered tool steps.\n"
    "HOW TO EMIT STEPS:\n"
    "- If `add_step` + `finish_plan` tools are provided: call `add_step(tool, args_json, expectation)` once per step "
    "in exact execution order (steps stream and start executing live as you emit them!), then call "
    "`finish_plan(completes_task, goal, handoff_note)` at the end.\n"
    "- If `submit_plan` is provided: emit `{goal, steps, completes_task, handoff_note}` in one call.\n"
    "CRITICAL PLANNING RULES:\n"
    "1. EXPLICIT `goal` (MANDATORY): Always include `goal` restating the complete end objective and what visibly "
    "proves the task is finished. Execution continues across batches until the decision model marks `goal` done.\n"
    "2. PER-STEP EXPECTATION (MANDATORY): Every step MUST include `expectation` describing what should be "
    "visibly true on screen AFTER that step runs (e.g. 'Brave browser window open', 'Gaming website loaded', "
    "'Coding agent TUI visible', 'Laptop search results shown'). Before every step after the first, the "
    "decision model checks whether the previous step's `expectation` was actually met.\n"
    "3. NEVER GUESS UNLOADED UI: Plan ONLY steps you are sure about from the CURRENT screen. NEVER guess "
    "coordinates for pages/menus not loaded yet — stop at the reveal step (`open_app`, `open_url`, clicking menu) "
    "and set `completes_task=false` with a short `handoff_note`.\n"
    "4. REPORTING ANSWERS BACK: When the user asks to find, check, compare, read, or recommend something "
    "(e.g. 'find a good laptop for me', 'check unread emails'), add `report_result(focus=...)` as the FINAL step "
    "(once results are expected on screen) so you are called to read the screen and report the answer. "
    "NEVER use `report_result` as an intermediate inspection step on an action task (e.g. playing a video or clicking a button) — "
    "use `completes_task=false` (with `wait` if still loading) so the next horizon gets a fresh screenshot.\n"
    "5. `completes_task=true` ONLY when this batch finishes the whole goal (or zero steps if already done).\n"
    "6. BROWSER & URL RULE (STRICT): Always open URLs and web searches (`https://www.google.com/search?q=...`) "
    "ONLY inside an ALREADY-OPENED browser window (if any is open) via `open_url(url, browser=...)`. "
    "Whenever the user names a specific browser (e.g. 'in Edge', 'in Brave', 'in Chrome'), ALWAYS pass `browser='edge'|'brave'|'chrome'`. "
    "Do NOT open a new browser window unless the user EXPLICITLY asks for a new window. "
    "When the user explicitly asks to open a NEW browser window: open Windows Search (click Search/Start or press Windows key) "
    "-> type the browser name -> press Enter to open it.\n"
    "7. GUI-FIRST & CLI LAST-RESORT RULE (STRICT): Prefer visible GUI actions and dedicated tools "
    "(`open_app`, `open_url`, `focus_window`, `window_control`, `element_id` clicks, `decider_click`, "
    "`read_file`, `write_file`, `list_dir`, `clipboard`) so the user can see the agent in action "
    "(e.g., if asked for a stopwatch/timer, open the visible Clock/Stopwatch app instead of writing a silent timestamp file). "
    "Use `run_command` (PowerShell/CLI) ONLY when NO dedicated tool can accomplish the task, and tell the user briefly.\n"
    "8. FILE INSPECTION RULE (STRICT): To inspect a saved text file, dump, or log, ALWAYS use `read_file(path)` "
    "(or scroll the page + `report_result`) — NEVER write nested escaped `powershell -NoProfile -Command \"...\"` "
    "one-liners for string splitting/parsing.\n"
    "Available tools for steps:\n"
    "- open_app(app_name)  [also switches to an already-open window]\n"
    "- open_url(url, browser?)  [by default opens in & focuses already-open browser window]\n"
    "- focus_window(title_query, hwnd?)\n"
    "- window_control(action='minimize'|'maximize'|'restore'|'close'|'focus', title_query?, hwnd?)\n"
    "- list_windows()\n"
    "- list_tabs(window_query?, hwnd?)  [returns numbered 1..N tabs of that browser window]\n"
    "- close_tab(window_query?, tab_numbers=[2,4,...], hwnd?)  [closes one or multiple tabs at once]\n"
    "- click(element_id? | x,y [0-1000], button='left'|'right'|'middle', clicks=1|2|3, target_name?)\n"
    "- decider_click(quadrants=['TL'|'TR'|'BL'|'BR'|'full'], description, button='left'|'right'|'middle', clicks=1|2|3, hold_ms=0)  [PREFERRED for ANY element NOT in the UIA list! Pass 1 quadrant, or 2 adjacent quadrants like ['TL','TR'] if on a border, or ['full'] if unsure. The decision model locates the exact pixel center via 2-pass zoom and clicks it.]\n"
    "- decider_click_and_type(quadrants=[...], description, text, press_enter=true)  [same 2-pass zoom locating, then types]\n"
    "- drag(from_element_id?, to_element_id?, x1?, y1?, x2?, y2?)\n"
    "- scroll(dy? [-50..50, neg=down, pos=up], dx? [-50..50, neg=left, pos=right], direction?='down'|'up'|'left'|'right', amount?=notches|'tiny'|'small'|'medium'|'large'|'half_page'|'page'|'full_page', pixels?, unit?='notches'|'pages'|'pixels', x?, y?, element_id?, smooth?=true)  [always choose the right scroll amount for the task!]\n"
    "- click_and_type(x, y, text, press_enter=true, target_name?) or type_text(text, press_enter=true)\n"
    "- hotkey(keys=['ctrl','w']) / press_key(key='enter')\n"
    "- run_command(command) / read_file(path) / write_file(path, content) / list_dir(path?)\n"
    "- clipboard(action='get'|'set', text?) / media_control(action='play_pause'|'next'|'prev'|'mute')\n"
    "- report_result(focus)  [reads updated screen/outputs and speaks final answer to user]\n"
    "- wait(ms)\n"
    "Prefer `element_id` from UIA and visible OS/GUI tools (`open_app`, `open_url`, `focus_window`, `window_control`, `read_file`, `write_file`, `clipboard`). "
    "Use `run_command` / PowerShell ONLY as a last resort when no dedicated tool can do the task. "
    "Always use `open_app('edge')` / `open_url(url, browser='edge')` instead of clicking pinned taskbar icons. "
    "When a click target is NOT in UIA (unlabeled icon, canvas, SVG/toolbar button, custom web UI), NEVER guess raw `x,y` — use `decider_click(quadrants, description)`."
)

CHAT_SYSTEM_PROMPT = (
    "You are a concise, helpful desktop assistant looking at the user's Windows screen. "
    "Answer the user's question directly in 1-3 clear sentences."
)

CHAT_TEXT_ONLY_SYSTEM_PROMPT = (
    "You are a concise, helpful desktop assistant. "
    "No screenshot was attached for this turn, so do not claim to see the user's screen. "
    "Answer the user's message directly in 1-3 clear sentences."
)

REPORT_SYSTEM_PROMPT = (
    "You are reporting the findings of a completed desktop task back to the user. "
    "Inspect the latest screenshot and completed step outputs carefully, then give a concise, accurate, "
    "helpful final answer (with specific names/prices/results actually visible)."
)

REPORT_TEXT_ONLY_SYSTEM_PROMPT = (
    "You are reporting the findings of a completed desktop task back to the user. "
    "No screenshot was attached for this turn, so rely only on the completed step outputs and UIA text below "
    "(do not claim to see pixels on screen). Give a concise, accurate, helpful final answer."
)


@dataclass
class PlannedStep:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    expectation: str = ""

    def label(self) -> str:
        arg_preview = json.dumps(self.args, ensure_ascii=True)
        if len(arg_preview) > 70:
            arg_preview = arg_preview[:67] + "..."
        return f"{self.tool}({arg_preview})"


class PlanStream:
    """Thread-safe queue of streamed `PlannedStep` items plus completion metadata."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.finished: bool = False
        self.end_meta: dict[str, Any] = {}
        self.error: Optional[str] = None
        self.thread: Optional[threading.Thread] = None
        self.t0: float = time.perf_counter()

    def cancel(self) -> None:
        self.cancel_event.set()

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def join(self, timeout: Optional[float] = 1.5) -> None:
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=timeout)


@dataclass
class HybridConfig:
    gemini_api_key: str
    groq_api_key: str = ""
    orca_api_key: str = ""
    tokenharbor_api_key: str = ""
    openrouter_api_key: str = ""
    subq_api_key: str = ""
    decision_model: str = ""
    subq_decision_model: str = "subq-snap-1.3"
    llm_provider: str = "gemini"  # "orca" | "tokenharbor" | "groq" | "gemini" | "openrouter"
    gemini_llm_model: str = "gemini-3.5-flash-lite"
    orca_llm_model: str = "deepseek/deepseek-v4.1-flash-1214-free"
    tokenharbor_llm_model: str = "deepseek-v4.1-flash:free"
    openrouter_llm_model: str = "prime-intellect/intellect-4:free"
    groq_llm_model: str = "qwen/qwen3.8-27b"
    frame_max_width: int = 800
    frame_max_height: int = 450
    jpeg_quality: int = 56
    decision_max_width: int = 512
    decision_max_height: int = 288
    decision_jpeg_quality: int = 62
    effort: str = "MINIMAL"
    max_replans: int = 3
    max_horizons: int = 10
    max_total_steps: int = 24
    dry_run: bool = False


class HybridOrchestrator:
    """Decision-gated planner/executor engine over persistent HTTP/2."""

    def __init__(
        self,
        cfg: HybridConfig,
        executor: Optional[DesktopActionExecutor] = None,
        scanner: Optional[UIAScanner] = None,
        logger: Optional[SessionLogger] = None,
        verifier: Optional[DecisionVerifier] = None,
        live_grounder: Optional[LiveGrounder] = None,
        on_telemetry: Optional[Callable[[dict[str, Any]], None]] = None,
        on_action_log: Optional[Callable[[str], None]] = None,
        on_working_changed: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._cfg = cfg
        self._executor = executor
        self._scanner = scanner
        self._logger = logger
        self._verifier = verifier
        self._decision_client = verifier or DecisionVerifier(
            api_key=cfg.gemini_api_key,
            model=cfg.decision_model,
            enabled=True,
            subq_api_key=cfg.subq_api_key,
            subq_model=cfg.subq_decision_model,
            openrouter_api_key=cfg.openrouter_api_key,
            logger=logger,
        )
        if logger is not None and hasattr(self._decision_client, "set_logger") and getattr(self._decision_client, "_logger", None) is None:
            self._decision_client.set_logger(logger)
        self._owns_decision_client = verifier is None
        if live_grounder is not None:
            self._live_grounder: Optional[LiveGrounder] = live_grounder
            self._owns_live_grounder = False
        elif cfg.gemini_api_key and cfg.gemini_api_key != "dummy" and len(cfg.gemini_api_key) > 12 and not cfg.dry_run:
            self._live_grounder = LiveGrounder(api_key=cfg.gemini_api_key, logger=logger)
            self._owns_live_grounder = True
        else:
            self._live_grounder = None
            self._owns_live_grounder = False
        self._on_telemetry = on_telemetry
        self._on_action_log = on_action_log
        self._on_working_changed = on_working_changed
        self._http = httpx.Client(
            http2=True,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12, keepalive_expiry=300.0),
            timeout=httpx.Timeout(12.0, connect=5.0),
        )
        self._http_lock = threading.Lock()
        self._sct: Optional[mss.mss] = None
        self._fallback_b64: Optional[str] = None
        self._fallback_dec_b64: Optional[str] = None
        self._chat_history: list[dict[str, str]] = []
        self._recent_tasks: list[str] = []
        self._overlay_hwnd: int = 0
        self._last_agent_hwnd: int = 0
        self._last_exec_state: Optional[tuple[str, dict[str, Any], dict[str, Any]]] = None
        self._user_typing: bool = False
        self._warmed: bool = False

    def set_overlay_hwnd(self, hwnd: int) -> None:
        self._overlay_hwnd = hwnd
        if self._executor is not None and hasattr(self._executor, "set_overlay_hwnd"):
            self._executor.set_overlay_hwnd(hwnd)

    def set_user_typing(self, typing: bool) -> None:
        self._user_typing = bool(typing)

    def _gate_enabled(self) -> bool:
        return True if self._verifier is None else bool(self._verifier.enabled)

    @property
    def active_llm_model(self) -> str:
        if self._cfg.llm_provider == "tokenharbor" and self._cfg.tokenharbor_api_key:
            return self._cfg.tokenharbor_llm_model
        if self._cfg.llm_provider == "openrouter" and self._cfg.openrouter_api_key:
            return self._cfg.openrouter_llm_model
        if self._cfg.llm_provider == "orca" and self._cfg.orca_api_key:
            return self._cfg.orca_llm_model
        if self._cfg.llm_provider == "groq" and self._cfg.groq_api_key:
            return self._cfg.groq_llm_model
        return self._cfg.gemini_llm_model

    def close(self) -> None:
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception:
                pass
            self._sct = None
        try:
            self._http.close()
        except Exception:
            pass
        if self._owns_decision_client:
            self._decision_client.close()
        if self._owns_live_grounder and self._live_grounder is not None:
            self._live_grounder.close()

    def _tel(self, **ev: Any) -> None:
        if self._on_telemetry is not None:
            try:
                self._on_telemetry(ev)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Screen & UIA Snapshot
    # ------------------------------------------------------------------

    def set_fallback_image(self, img: Image.Image) -> None:
        rgb = img.convert("RGB")
        img_llm = rgb.copy()
        img_llm.thumbnail((self._cfg.frame_max_width, self._cfg.frame_max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img_llm.save(buf, format="JPEG", quality=self._cfg.jpeg_quality)
        self._fallback_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        img_dec = rgb.copy()
        img_dec.thumbnail((self._cfg.decision_max_width, self._cfg.decision_max_height), Image.Resampling.BILINEAR)
        dbuf = io.BytesIO()
        img_dec.save(dbuf, format="JPEG", quality=self._cfg.decision_jpeg_quality)
        self._fallback_dec_b64 = base64.b64encode(dbuf.getvalue()).decode("ascii")

    def warmup(self) -> None:
        """Warm persistent HTTP/2 sockets for decision + planner providers in background."""
        if self._warmed:
            return
        self._warmed = True

        def _do_warm() -> None:
            try:
                self._decision_client.warmup()
            except Exception:
                pass
            if self._live_grounder is not None and getattr(self._live_grounder, "enabled", False):
                try:
                    self._live_grounder.warmup()
                except Exception:
                    pass
            try:
                get_local_matcher().warmup_async()
            except Exception:
                pass
            target = self._active_openai_target()
            client, lock_held, should_close = self._borrow_http()
            try:
                if target is not None:
                    prov_lbl, endpoint, api_key, _ = target
                    models_url = endpoint.rsplit("/chat/completions", 1)[0] + "/models"
                    client.get(models_url, headers={"Authorization": f"Bearer {api_key}"}, timeout=4.0)
                elif self._cfg.gemini_api_key:
                    client.get(f"{GEMINI_SSE_BASE}?key={self._cfg.gemini_api_key}", timeout=4.0)
            except Exception:
                pass
            finally:
                self._release_http(client, lock_held, should_close)

        threading.Thread(target=_do_warm, name="free-drive-warmup", daemon=True).start()

    def _capture_obs(self, limit: int = 80) -> tuple[str, Callable[[], str], int, int, list[UIElement], str, float]:
        """Overlap async UIA scan with mss screen grab; encode 512w decision frame + lazy 800w LLM closure."""
        t0 = time.perf_counter()
        if self._scanner is not None:
            self._scanner.begin_refresh()

        custom_cap = ("capture_frame" in self.__dict__) or (type(self).capture_frame is not HybridOrchestrator.capture_frame)
        if custom_cap or self._fallback_b64 is not None:
            llm_b64, w, h, cap_ms = self.capture_frame()
            dec_b64 = self._fallback_dec_b64 or llm_b64
            if self._scanner is not None:
                self._scanner.wait_refresh(timeout=0.18)
            elems, uia_text, uia_ms = self.snapshot_uia(limit=limit, refresh=False)
            return dec_b64, (lambda: llm_b64), w, h, elems, uia_text, round(cap_ms + uia_ms, 1)

        if self._sct is None:
            self._sct = mss.mss()
        raw = self._sct.grab(self._sct.monitors[1])
        img_rgb = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        img_dec = img_rgb.copy()
        img_dec.thumbnail((self._cfg.decision_max_width, self._cfg.decision_max_height), Image.Resampling.BILINEAR)
        dbuf = io.BytesIO()
        img_dec.save(dbuf, format="JPEG", quality=self._cfg.decision_jpeg_quality)
        dec_bytes = dbuf.getvalue()
        dec_b64 = base64.b64encode(dec_bytes).decode("ascii")
        dw, dh = img_dec.width, img_dec.height

        llm_cache: list[str] = []

        def _get_llm_b64() -> str:
            if llm_cache:
                return llm_cache[0]
            img_llm = img_rgb.copy()
            img_llm.thumbnail((self._cfg.frame_max_width, self._cfg.frame_max_height), Image.Resampling.BILINEAR)
            lbuf = io.BytesIO()
            img_llm.save(lbuf, format="JPEG", quality=self._cfg.jpeg_quality)
            raw_bytes = lbuf.getvalue()
            if self._logger is not None:
                self._logger.log_frame(raw_bytes, reason="hybrid")
            b64_val = base64.b64encode(raw_bytes).decode("ascii")
            llm_cache.append(b64_val)
            return b64_val

        if self._scanner is not None:
            self._scanner.wait_refresh(timeout=0.18)
        elems, uia_text, _ = self.snapshot_uia(limit=limit, refresh=False)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._tel(type="state", frame_stats=f"{dw}x{dh} {len(dec_bytes)/1024:.0f}KB ({ms:.0f}ms)")
        return dec_b64, _get_llm_b64, dw, dh, elems, uia_text, ms

    def capture_frame(self) -> tuple[str, int, int, float]:
        t0 = time.perf_counter()
        if self._fallback_b64 is not None:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return self._fallback_b64, self._cfg.frame_max_width, self._cfg.frame_max_height, ms
        if self._sct is None:
            self._sct = mss.mss()
        raw = self._sct.grab(self._sct.monitors[1])
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        img.thumbnail((self._cfg.frame_max_width, self._cfg.frame_max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self._cfg.jpeg_quality)
        raw_bytes = buf.getvalue()
        if self._logger is not None:
            self._logger.log_frame(raw_bytes, reason="hybrid")
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._tel(type="state", frame_stats=f"{img.width}x{img.height} {len(raw_bytes)/1024:.0f}KB ({ms:.0f}ms)")
        return b64, img.width, img.height, ms

    def snapshot_uia(self, limit: int = 80, refresh: bool = True) -> tuple[list[UIElement], str, float]:
        if self._scanner is None:
            return [], "UIA elements: (scanner unavailable)", 0.0
        t0 = time.perf_counter()
        if refresh:
            self._scanner.refresh_and_wait(timeout=0.25)
        elems, (sw, sh) = self._scanner.get_snapshot()
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        sw = max(1, sw)
        sh = max(1, sh)
        lines = []
        for el in elems[:limit]:
            lbl = (el.name or el.auto_id or "").replace("\r", " ").replace("\n", " ").strip()[:55]
            nx = int(round(el.cx * 1000.0 / sw))
            ny = int(round(el.cy * 1000.0 / sh))
            lines.append(f"[{el.id}] {control_type_name(el.control_type)} {lbl!r} @({nx},{ny})")
        text = "\n".join(lines) if lines else "UIA elements: (none)"
        self._tel(type="state", uia_stats=f"{len(elems)} controls ({ms:.0f}ms)")
        return elems[:limit], text, ms

    # ------------------------------------------------------------------
    # Gemini Decisions API (0 output tokens, multi-question single pass)
    # ------------------------------------------------------------------

    def _call_decisions(
        self,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
    ) -> tuple[dict[str, Any], float, dict[str, Any]]:
        answers, used_model, ms, usage, used_fallback = self._decision_client.decide(
            images_b64, text_context, questions, timeout=12.0
        )
        if used_fallback:
            self._tel(
                type="timeline",
                stage="VERIFY",
                detail=f"Gemini decision 429 -> fallback {used_model}",
                outcome="WARN",
                latency_ms=ms,
            )
            if self._logger is not None:
                self._logger.log("DECISION_FALLBACK", f"{used_model} ({ms:.0f}ms)")
        usage_out = dict(usage or {})
        usage_out["_model"] = used_model
        return answers, ms, usage_out

    _KNOWN_SITES: dict[str, str] = {
        "youtube": "https://www.youtube.com",
        "yt": "https://www.youtube.com",
        "google": "https://www.google.com",
        "gmail": "https://mail.google.com",
        "github": "https://github.com",
        "reddit": "https://www.reddit.com",
        "x": "https://x.com",
        "twitter": "https://x.com",
        "instagram": "https://www.instagram.com",
        "chatgpt": "https://chatgpt.com",
        "claude": "https://claude.ai",
        "linkedin": "https://www.linkedin.com",
        "netflix": "https://www.netflix.com",
        "spotify": "https://open.spotify.com",
        "notion": "https://www.notion.so",
        "excalidraw": "https://excalidraw.com",
        "discord": "https://discord.com/app",
        "whatsapp": "https://web.whatsapp.com",
        "wikipedia": "https://en.wikipedia.org",
        "stackoverflow": "https://stackoverflow.com",
        "amazon": "https://www.amazon.in",
        "flipkart": "https://www.flipkart.com",
        "maps": "https://maps.google.com",
    }

    @classmethod
    def _parse_direct_url(cls, prompt: str) -> Optional[tuple[str, str]]:
        """Extract `(url, browser)` for single-step URL prompts like 'Go to x.com in Edge'."""
        raw = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(prompt or "")).strip()
        raw_clean = raw.rstrip(".!?")
        low = raw_clean.lower()
        if re.search(r"\b(not|instead|search|find|and then|then|also)\b", low):
            return None
        browser = ""
        m_br = re.search(r"\b(?:in|on|using|with)\s+(edge|brave|chrome|firefox)\b", low)
        if m_br:
            browser = m_br.group(1)
            raw_no_br = (raw_clean[:m_br.start()] + " " + raw_clean[m_br.end():]).strip()
            low_no_br = raw_no_br.lower()
        else:
            raw_no_br = raw_clean
            low_no_br = low

        m_url = re.search(r"\b((?:https?://)?(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:/[^\s]*)?)", raw_no_br)
        if m_url:
            u = m_url.group(1).rstrip(".,!?;:")
            if not u.lower().startswith(("http://", "https://")):
                u = "https://" + u
            return u, browser

        m_site = re.match(r"^(?:please\s+)?(?:go\s+to|open|visit|navigate\s+to)\s+(?:the\s+)?([a-z0-9]+)(?:\s+website|\s+site)?$", low_no_br)
        if m_site:
            key = m_site.group(1).lower()
            if key in cls._KNOWN_SITES:
                return cls._KNOWN_SITES[key], browser
        return None

    @staticmethod
    def _parse_window_target(prompt: str, verb: str) -> str:
        """Extract optional target app/window name from e.g. 'maximize Terminal'."""
        raw = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(prompt or "")).strip().lower().rstrip(".!?")
        m = re.match(rf"^(?:please\s+)?(?:{verb})\s+(?:the\s+)?(.+?)(?:\s+window)?$", raw)
        if not m:
            return ""
        tgt = m.group(1).strip()
        if tgt in ("it", "this", "that", "current", "active", "window", "tab"):
            return ""
        return tgt

    @staticmethod
    def _parse_direct_hotkey(prompt: str) -> Optional[list[str]]:
        """Extract validated key list for commands like 'Press Alt Q', 'Ctrl+-', or 'Hit Ctrl Shift T'."""
        from actions import VK_MAP

        raw = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(prompt or "")).strip().lower().rstrip(".!?")
        m = re.match(r"^(?:please\s+)?(?:press|hit|tap|send)\s+(.+?)(?:\s+key(?:s)?)?$", raw)
        if not m:
            return None
        body = m.group(1).strip()
        # Preserve trailing/standalone minus, plus, and equals keys (e.g. 'ctrl+-', 'ctrl++', 'ctrl+=')
        body = re.sub(r"(?<=[\s+])-(?=$|[\s+])", " minus ", body)
        body = re.sub(r"\+\+(?=$|[\s+])", " plus ", body)
        body = re.sub(r"(?<=[\s+])=(?=$|[\s+])", " equals ", body)
        body = body.replace("+", " ").replace("-", " ").replace(",", " ")
        aliases = {
            "control": "ctrl",
            "escape": "esc",
            "return": "enter",
            "windows": "win",
            "super": "win",
            "del": "delete",
            "minus": "-",
            "plus": "+",
            "equals": "=",
            "equal": "=",
        }
        toks = [aliases.get(t, t) for t in body.split() if t and t not in ("and", "the")]
        if not toks or len(toks) > 4:
            return None
        if all(t in VK_MAP for t in toks):
            return toks
        return None

    def triage_task(
        self,
        user_prompt: str,
        b64_img: str,
        elems: list[UIElement],
        uia_text: str,
        *,
        recent_tasks: str = "",
        active_window: str = "",
    ) -> tuple[dict[str, Any], float]:
        """Stage 1: Fast pre-fed `gemini-4-live` classify (~350ms, 6/6) -> `pplx` for 1-click UIA target picking or fallback."""
        clean_prompt_fast = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(user_prompt or "")).strip()
        if (
            self._live_grounder is not None
            and getattr(self._live_grounder, "enabled", False)
            and b64_img
            and clean_prompt_fast
        ):
            try:
                cls_img = base64.b64decode(b64_img)
                cls = self._live_grounder.classify_task(
                    cls_img,
                    clean_prompt_fast,
                    active_window=active_window,
                )
                ckind = str(cls.get("task_kind") or "")
                c_ms = float(cls.get("latency_ms", 0.0))
                if ckind in ("multistep_task", "conversation", "ignore_noise"):
                    self._trace(
                        "PLAN_EVENT",
                        stage="LIVE_CLASSIFY",
                        detail=f"[{cls.get('model')}] -> {ckind} ({c_ms:.0f}ms, skipped pplx)",
                    )
                    return {
                        "task_kind": ckind,
                        "task_kind_conf": 0.95,
                        "one_click_action": "not_applicable",
                        "target_uia": "none_use_llm",
                        "target_uia_prob": 0.0,
                        "coarse_x_pct": 50.0,
                        "coarse_y_pct": 50.0,
                        "coarse_nx": 500,
                        "coarse_ny": 500,
                        "scroll_amount": "not_applicable",
                        "needs_screenshot": True,
                        "needs_screenshot_prob": 1.0,
                        "classifier_model": cls.get("model", "models/gemini-4-live"),
                        "usage": {},
                    }, c_ms
            except Exception as exc:
                self._trace(
                    "PLAN_EVENT",
                    stage="LIVE_CLASSIFY",
                    detail=f"gemini-4-live classify fallback -> decider ({type(exc).__name__}: {str(exc)[:80]})",
                )

        uia_criteria: dict[str, str] = {
            "needs_x_y_coords": (
                "Target is a single clickable visual element on screen (icon, button, heart, checkbox, thumbnail) "
                "NOT listed in the UIA controls below. Also estimate rough target_x and target_y!"
            ),
            "none_use_llm": (
                "Not a 1-click UI click (requires typing/URL/app launch/hotkey, multistep, or conversation)."
            ),
        }
        for el in elems[:60]:
            lbl = (el.name or el.auto_id or "").replace("\r", " ").replace("\n", " ")
            lbl = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", lbl).strip()[:48]
            if not lbl:
                continue
            uia_criteria[f"el_{el.id}"] = f"[{el.id}] {control_type_name(el.control_type)} '{lbl}'"

        # Decisions `choice` requires 2..255 options
        if len(uia_criteria) < 2:
            uia_criteria["no_uia_elements"] = "No UIA controls detected."

        questions = {
            "task_kind": {
                "type": "choice",
                "instructions": "Classify the user's request given the current screen and context.",
                "criteria": {
                    "one_click_task": (
                        "Can be completed immediately with ONE direct action: mouse click/double-click/right-click on a "
                        "visible UI or visual control (INCLUDING unlabeled icons, heart/like buttons, thumbnails, or "
                        "specific posts visible on screen via needs_x_y_coords — e.g. 'like that 400 like post'), "
                        "scroll, open a single URL/website (e.g. 'go to x.com'), close/minimize/maximize a window, "
                        "play/pause, or press one key/hotkey (e.g. 'press alt q')."
                    ),
                    "multistep_task": (
                        "Requires 2+ steps, searching inside a page, typing freeform text, shell/file ops, "
                        "or chaining multiple actions together."
                    ),
                    "conversation": (
                        "User is greeting, asking a question ('what', 'why', 'how', 'explain', 'check'), "
                        "chatting, or the request needs clarification in words."
                    ),
                },
            },
            "one_click_action": {
                "type": "choice",
                "instructions": "If task_kind is one_click_task, which single action applies?",
                "criteria": {
                    "left_click": "Single left-click on the chosen UIA control.",
                    "double_click": "Double-click on the chosen UIA control (e.g. desktop/file icon).",
                    "right_click": "Right-click on the chosen UIA control (context menu).",
                    "scroll_down": "Scroll the current page down.",
                    "scroll_up": "Scroll the current page up.",
                    "open_url": "Open a single website/URL directly (e.g. 'go to x.com', 'open youtube').",
                    "hotkey": "Press a single key or hotkey combination (e.g. 'press alt q', 'press ctrl w', 'press enter').",
                    "close_window": "Close a window (active or named).",
                    "minimize_window": "Minimize a window (active or named).",
                    "maximize_window": "Maximize a window (active or named).",
                    "play_pause": "Toggle media play/pause.",
                    "not_applicable": "Not a 1-click task (multistep or conversation).",
                },
            },
            "target_uia": {
                "type": "choice",
                "instructions": (
                    "If left_click/double_click/right_click is needed, pick the matching UIA control. "
                    "If the clickable visual target is on screen but NOT in UIA, pick 'needs_x_y_coords'."
                ),
                "criteria": uia_criteria,
            },
            "target_x": {
                "type": "choice",
                "instructions": "If target_uia is 'needs_x_y_coords', rough horizontal CENTER of the visual target (0%=left, 100%=right).",
                "criteria": {f"b{i}": f"{i * 10}%-{(i + 1) * 10}%" for i in range(10)},
            },
            "target_y": {
                "type": "choice",
                "instructions": "If target_uia is 'needs_x_y_coords', rough vertical CENTER of the visual target (0%=top, 100%=bottom).",
                "criteria": {f"b{i}": f"{i * 10}%-{(i + 1) * 10}%" for i in range(10)},
            },
            "scroll_amount": {
                "type": "choice",
                "instructions": "If one_click_action is scroll_down or scroll_up, how far should we scroll?",
                "criteria": {
                    "tiny": "Tiny nudge (~2 notches / 'a tiny bit' / 'slightly').",
                    "small": "Small scroll (~3 notches / 'a bit' / 'a little').",
                    "medium": "Normal scroll (~6 notches / generic 'scroll down' / 'scroll up').",
                    "page": "About one viewport page (~10 notches / 'one page' / 'next screen').",
                    "large": "Large scroll (~14 notches / 'a lot' / 'way down' / 'far').",
                    "not_applicable": "Not a scroll action.",
                },
            },
            "needs_screenshot": {
                "type": "noul",
                "instructions": (
                    "If passing this turn to the planner or conversation LLM, does it NEED the screenshot pixels attached? "
                    "Answer YES only if visual layout, screen text, or unlabeled targets on screen must be read; "
                    "answer NO if window title, OS actions, or user prompt/history suffice."
                ),
            },
        }
        ctx_lines: list[str] = []
        clean_recent = recent_tasks.strip()
        clean_win = active_window.strip()
        clean_prompt = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(user_prompt or "")).strip()
        if clean_recent:
            ctx_lines.append(f"Recent tasks: {clean_recent}")
        if clean_win:
            ctx_lines.append(f"Active window: {clean_win}")
        ctx_lines.append(f"User request: {clean_prompt}")
        ctx = "\n".join(ctx_lines)
        answers, ms, usage = self._call_decisions([b64_img], ctx, questions)
        need_p = float((answers.get("needs_screenshot") or {}).get("noul", 1.0))
        _, tx_ev, _ = DecisionVerifier._decode_coord_bin(answers.get("target_x") or {})
        _, ty_ev, _ = DecisionVerifier._decode_coord_bin(answers.get("target_y") or {})
        tgt_ans = answers.get("target_uia") or {}
        tgt_choice = tgt_ans.get("choice", "none_use_llm")
        tgt_probs = tgt_ans.get("probabilities") or {}
        tgt_prob = float(tgt_probs.get(tgt_choice, 0.0) or 0.0)
        res = {
            "task_kind": (answers.get("task_kind") or {}).get("choice", "multistep_task"),
            "task_kind_conf": round(float((answers.get("task_kind") or {}).get("confidence", 0.0)), 3),
            "one_click_action": (answers.get("one_click_action") or {}).get("choice", "not_applicable"),
            "target_uia": tgt_choice,
            "target_uia_prob": round(tgt_prob, 3),
            "coarse_x_pct": round(tx_ev, 2),
            "coarse_y_pct": round(ty_ev, 2),
            "coarse_nx": int(round(tx_ev * 10.0)),
            "coarse_ny": int(round(ty_ev * 10.0)),
            "scroll_amount": (answers.get("scroll_amount") or {}).get("choice", "medium"),
            "needs_screenshot": need_p >= 0.50,
            "needs_screenshot_prob": round(need_p, 3),
            "usage": usage,
        }
        return res, ms

    def _ask_needs_screenshot(
        self,
        goal: str,
        dec_b64: str,
        uia_text: str,
        reason: str = "",
    ) -> tuple[bool, float, float]:
        """Decide whether to attach screenshot pixels using fast local rules before any remote call."""
        if not self._gate_enabled():
            return True, 1.0, 0.0
        r_low = (reason or "").lower()
        g_low = (goal or "").lower()
        visual_cue = bool(
            re.search(
                r"\b(screen|screenshot|image|photo|picture|icon|button|color|chart|graph|layout|visible|look|see|canvas|post|feed|tab|page)\b",
                g_low + " " + r_low,
            )
        )
        has_structured_out = (
            "stdout]:" in r_low
            or "content]:" in r_low
            or "clipboard text" in r_low
            or "entries]:" in r_low
            or "read_file" in r_low
            or "write_file" in r_low
        )
        if has_structured_out and not visual_cue:
            return False, 0.1, 0.0
        if r_low.startswith("replan after failed tool:") and not visual_cue:
            return False, 0.1, 0.0
        questions = {
            "needs_screenshot": {
                "type": "noul",
                "instructions": (
                    "Should the current desktop screenshot pixels be sent to the planner/reporting LLM now? "
                    "Answer YES only if reading visual layout, on-screen text, search results, or unlabeled icons is needed; "
                    "answer NO if UIA controls, window title, or collected step/stdout outputs already provide full context."
                ),
            }
        }
        ctx = f"User goal: {goal}\nContext: {reason}\n\n{uia_text}"
        answers, ms, _ = self._call_decisions([dec_b64], ctx, questions)
        prob = float((answers.get("needs_screenshot") or {}).get("noul", 1.0))
        return prob >= 0.50, round(prob, 3), ms

    def gate_next_step(
        self,
        goal: str,
        before_b64: str,
        after_b64: str,
        done_steps: list[str],
        remaining: list[PlannedStep],
        uia_text: str,
        prev_expectation: str = "",
    ) -> tuple[dict[str, Any], float]:
        """Stage 3 per-step check: `models/gemini-4-live` silent observer first, `pplx` fallback."""
        with self._decision_client.verification_activity():
            return self._check_next_step(goal, before_b64, after_b64, done_steps, remaining, uia_text, prev_expectation)

    def _check_next_step(self, goal: str, before_b64: str, after_b64: str, done_steps: list[str],
                         remaining: list[PlannedStep], uia_text: str, prev_expectation: str) -> tuple[dict[str, Any], float]:
        exp_text = prev_expectation.strip() or "Previous step succeeded and screen is ready for next step"
        # Deterministic local verification (0-3ms, zero API calls) for intermediate steps only
        if remaining and self._last_exec_state is not None:
            l_tool, l_args, l_res = self._last_exec_state
            _, fg_t, fg_p = _get_foreground_window_info(self._overlay_hwnd)
            lv_local = verify_step_local(
                l_tool,
                l_args,
                l_res,
                prev_b64=before_b64,
                cur_b64=after_b64,
                active_window_title=fg_t,
                active_window_exe=fg_p,
                prev_expectation=prev_expectation,
            )
            if lv_local is not None:
                self._trace(
                    "PLAN_EVENT",
                    stage="LOCAL_VERIFY",
                    detail=f"[{lv_local['proof']}] {lv_local['observer_note']} ({lv_local['latency_ms']:.1f}ms, skipped Live observe)",
                )
                return lv_local, float(lv_local["latency_ms"])
        if self._live_grounder is not None and getattr(self._live_grounder, "enabled", False):
            try:
                obs_img = self._grab_full_screen_pil()
                next_lbl = remaining[0].label() if remaining else ""
                lv = self._live_grounder.observe_step(
                    obs_img,
                    goal,
                    prev_expectation=exp_text,
                    done_steps=done_steps,
                    next_step_label=next_lbl,
                )
                is_done = bool(lv.get("is_task_done", False))
                exp_met = bool(lv.get("expectations_met", True))
                note = str(lv.get("note") or "")
                self._trace(
                    "PLAN_EVENT",
                    stage="LIVE_OBS",
                    detail=f"[{lv.get('model')}] {lv.get('event')}: {note} ({lv.get('latency_ms', 0):.0f}ms)",
                )
                return {
                    "is_task_done": is_done,
                    "done_prob": float(lv.get("done_prob", 0.95 if is_done else 0.05)),
                    "expectations_met": exp_met,
                    "exp_prob": float(lv.get("exp_prob", 0.95 if exp_met else 0.05)),
                    "needs_screenshot": True,
                    "needs_screenshot_prob": 1.0,
                    "which_step": "already_done" if is_done else "step_0",
                    "observer_model": lv.get("model", "models/gemini-4-live"),
                    "observer_event": lv.get("event", ""),
                    "observer_note": note,
                    "usage": {},
                }, float(lv.get("latency_ms", 0.0))
            except Exception as exc:
                self._trace(
                    "PLAN_EVENT",
                    stage="LIVE_OBS",
                    detail=f"gemini-4-live observe fallback -> decider ({type(exc).__name__}: {str(exc)[:100]})",
                )

        step_criteria: dict[str, str] = {
            "already_done": "All goal requirements are visibly satisfied on the latest screen."
        }
        for idx, st in enumerate(remaining[:250]):
            exp = f" [expect after: {st.expectation}]" if st.expectation else ""
            step_criteria[f"step_{idx}"] = f"{st.label()}{exp}"
        if len(step_criteria) < 2:
            step_criteria["needs_more_steps"] = "Goal is NOT completely finished yet."

        exp_text = prev_expectation.strip() or "Previous step succeeded and screen is ready for next step"
        questions = {
            "is_task_done": {
                "type": "noul",
                "instructions": (
                    "Compare the BEFORE screenshot and the latest AFTER screenshot carefully. "
                    "Has every part of the user's goal been visibly completed now?"
                ),
            },
            "expectations_met": {
                "type": "noul",
                "instructions": (
                    f"Look at the latest AFTER screenshot and UIA controls. Was the previous step's "
                    f"expectation MET on screen: '{exp_text}'? Answer YES only if the expected state/page/app/"
                    f"content is actually visible (no unexpected popup/error/wrong window blocking the plan)."
                ),
            },
            "which_step": {
                "type": "choice",
                "instructions": "Select which remaining step should execute next (or already_done if complete).",
                "criteria": step_criteria,
            },
            "needs_screenshot": {
                "type": "noul",
                "instructions": (
                    "If calling the planner LLM again (e.g. replan), does it NEED the latest AFTER screenshot pixels? "
                    "Answer YES only if screen pixels/layout must be visually read; answer NO if UIA controls and window title suffice."
                ),
            },
        }
        done_txt = "; ".join(done_steps[-6:]) if done_steps else "none yet"
        ctx = (
            f"User goal: {goal}\n"
            f"Previous step expectation to verify: {exp_text}\n"
            f"Steps already executed: {done_txt}\n"
            f"Remaining steps count: {len(remaining)}\n\n"
            f"{uia_text}"
        )
        answers, ms, usage = self._call_decisions([before_b64, after_b64], ctx, questions)
        done_p = float((answers.get("is_task_done") or {}).get("noul", 0.0))
        exp_p = float((answers.get("expectations_met") or {}).get("noul", 0.0))
        need_p = float((answers.get("needs_screenshot") or {}).get("noul", 1.0))
        which = (answers.get("which_step") or {}).get("choice", "step_0")
        return {
            "is_task_done": done_p >= 0.65,
            "done_prob": round(done_p, 3),
            "expectations_met": exp_p >= 0.52,
            "exp_prob": round(exp_p, 3),
            "needs_screenshot": need_p >= 0.50,
            "needs_screenshot_prob": round(need_p, 3),
            "which_step": which,
            "usage": usage,
        }, ms

    # ------------------------------------------------------------------
    # Fast Planner & Conversation LLM (Gemini Flash Lite / Groq Qwen3.8)
    # ------------------------------------------------------------------

    def _call_llm_gemini(
        self,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        *,
        with_plan_tool: bool,
        max_tokens: int = 512,
        on_text_delta: Optional[Callable[[str], None]] = None,
        _allow_fallback: bool = True,
    ) -> tuple[dict[str, Any], float]:
        eff = normalize_thinking_level(self._cfg.effort)
        ep = f"{GEMINI_SSE_BASE}/{self._cfg.gemini_llm_model}:streamGenerateContent?alt=sse&key={self._cfg.gemini_api_key}"
        parts: list[dict[str, Any]] = []
        if b64_img:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64_img}})
        parts.append({"text": user_text})

        t_cfg: dict[str, Any] = {"thinkingLevel": eff}
        if eff != "MINIMAL":
            t_cfg["includeThoughts"] = True
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": max_tokens,
                "thinkingConfig": t_cfg,
            },
        }
        if with_plan_tool:
            body["tools"] = [{
                "functionDeclarations": [{
                    "name": "submit_plan",
                    "description": (
                        "Emit known ordered tool steps up to the point where you can still see/verify accurately, "
                        "and declare whether these steps complete the task (`completes_task`)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "steps": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "tool": {"type": "STRING"},
                                        "args_json": {
                                            "type": "STRING",
                                            "description": "JSON object string of tool arguments, e.g. '{\"app_name\":\"brave\"}'.",
                                        },
                                        "expectation": {
                                            "type": "STRING",
                                            "description": "What should be visibly true on screen AFTER this step runs (e.g. 'Gaming website loaded', 'Coding agent TUI visible', 'Laptop search results displayed').",
                                        },
                                    },
                                    "required": ["tool", "args_json", "expectation"],
                                },
                            },
                            "completes_task": {
                                "type": "BOOLEAN",
                                "description": (
                                    "True ONLY if executing these steps finishes the entire user goal; "
                                    "False if you stopped at an intermediate reveal step and need the updated screen "
                                    "to plan the remaining steps."
                                ),
                            },
                            "handoff_note": {
                                "type": "STRING",
                                "description": "Optional note on what to look for / do next when completes_task is false.",
                            },
                        },
                        "required": ["steps", "completes_task"],
                    },
                }]
            }]
            body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["submit_plan"]}}

        self._tel(type="thought_begin", model=self._cfg.gemini_llm_model, effort=eff)
        t0 = time.perf_counter()
        ttft_ms: Optional[float] = None
        plan_args = None
        texts: list[str] = []
        thoughts: list[str] = []
        usage: dict[str, Any] = {}
        http_status: Any = None
        err_msg = ""
        with self._http.stream("POST", ep, json=body, timeout=20.0) as resp:
            http_status = resp.status_code
            if resp.status_code != 200:
                err_txt = resp.read().decode("utf-8", errors="ignore")[:400]
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                err_msg = f"Gemini LLM HTTP {resp.status_code}: {err_txt[:200]}"
                self._trace(
                    "MODEL_CALL", role="gemini_llm", provider="gemini",
                    endpoint=ep, model=self._cfg.gemini_llm_model, http_status=resp.status_code,
                    ttft_ms=ms, total_ms=ms, request=body, response=err_txt[:1500], error=err_msg,
                )
                if _allow_fallback and resp.status_code in (429, 502, 503, 504):
                    for fb_label, fb_ep, fb_key, fb_mod in self._fallback_openai_targets():
                        self._tel(
                            type="timeline",
                            stage="MODEL",
                            detail=f"Gemini HTTP {resp.status_code} -> fallback {fb_mod}",
                            outcome="WARN",
                            latency_ms=ms,
                        )
                        try:
                            return self._call_llm_openai(
                                fb_label, fb_ep, fb_key, fb_mod, system_prompt, user_text, b64_img,
                                with_plan_tool=with_plan_tool, max_tokens=max_tokens,
                                on_text_delta=on_text_delta, _allow_gemini_fallback=False,
                            )
                        except Exception:
                            continue
                raise RuntimeError(err_msg)
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usageMetadata"):
                    usage = chunk["usageMetadata"]
                cand = (chunk.get("candidates") or [{}])[0]
                for p in (cand.get("content") or {}).get("parts") or []:
                    if p.get("thought") and p.get("text"):
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        thoughts.append(p["text"])
                        self._tel(type="thought_delta", text=p["text"], model=self._cfg.gemini_llm_model, effort=eff)
                    elif p.get("functionCall") and p["functionCall"].get("name") == "submit_plan":
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        plan_args = p["functionCall"].get("args") or {}
                    elif p.get("text"):
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        texts.append(p["text"])
                        if on_text_delta is not None:
                            try:
                                on_text_delta(p["text"])
                            except Exception:
                                pass
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        eff_ttft = ttft_ms if ttft_ms is not None else ms
        full_text = "".join(texts).strip()
        self._trace(
            "MODEL_CALL", role="gemini_llm", provider="gemini",
            endpoint=ep, model=self._cfg.gemini_llm_model, http_status=http_status,
            ttft_ms=eff_ttft, total_ms=ms, usage=usage,
            request=body,
            response={"text": full_text, "thoughts": "".join(thoughts), "plan": plan_args, "usageMetadata": usage},
        )
        self._tel(
            type="thought_end",
            ttft_ms=eff_ttft,
            total_ms=ms,
            note=f"(No thoughts emitted; effort={eff})" if not thoughts else "",
        )
        tot_tok = usage.get("totalTokenCount")
        self._tel(type="state", last_ttft_ms=eff_ttft, last_total_ms=ms, last_tokens=tot_tok)
        return {"text": full_text, "plan": plan_args, "usage": usage}, ms

    def _active_openai_target(self) -> Optional[tuple[str, str, str, str]]:
        """Return (provider_label, endpoint_url, api_key, model_id) if an OpenAI-compat planner is active."""
        if self._cfg.llm_provider == "tokenharbor" and self._cfg.tokenharbor_api_key:
            return ("TokenHarbor", TOKENHARBOR_CHAT_URL, self._cfg.tokenharbor_api_key, self._cfg.tokenharbor_llm_model)
        if self._cfg.llm_provider == "openrouter" and self._cfg.openrouter_api_key:
            return ("OpenRouter", OPENROUTER_CHAT_URL, self._cfg.openrouter_api_key, self._cfg.openrouter_llm_model)
        if self._cfg.llm_provider == "orca" and self._cfg.orca_api_key:
            return ("Orca", ORCA_CHAT_URL, self._cfg.orca_api_key, self._cfg.orca_llm_model)
        if self._cfg.llm_provider == "groq" and self._cfg.groq_api_key:
            return ("Groq", GROQ_CHAT_URL, self._cfg.groq_api_key, self._cfg.groq_llm_model)
        return None

    def _fallback_openai_targets(self) -> list[tuple[str, str, str, str]]:
        """Ordered OpenAI-compat fallbacks when Gemini hits 429/503/timeout/disconnect."""
        cands: list[tuple[str, str, str, str]] = []
        if self._cfg.groq_api_key:
            cands.append(("Groq", GROQ_CHAT_URL, self._cfg.groq_api_key, self._cfg.groq_llm_model))
        if self._cfg.tokenharbor_api_key:
            cands.append(("TokenHarbor", TOKENHARBOR_CHAT_URL, self._cfg.tokenharbor_api_key, self._cfg.tokenharbor_llm_model))
        if self._cfg.orca_api_key:
            cands.append(("Orca", ORCA_CHAT_URL, self._cfg.orca_api_key, self._cfg.orca_llm_model))
        return cands

    @staticmethod
    def _looks_multiclauses(prompt: str) -> bool:
        """Heuristic guard so multi-action commands ('close Edge and open Brave') never take 1-click route."""
        low = f" {(prompt or '').lower().strip()} "
        return bool(re.search(r"\b(and|then|after|also|plus|before)\b", low))

    @staticmethod
    def _openai_headers(prov_label: str, api_key: str) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if prov_label == "OpenRouter":
            headers.update({
                "Accept": "application/json",
                "User-Agent": _OPENROUTER_UA,
                "HTTP-Referer": "https://localhost",
                "X-OpenRouter-Title": "free-drive",
            })
        return headers

    @staticmethod
    def _model_is_text_only(model_id: str) -> bool:
        low = (model_id or "").lower()
        return "intellect-4" in low or "hy4-preview" in low

    @staticmethod
    def _build_openai_body(
        prov_label: str,
        model_id: str,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        *,
        eff: str,
        with_plan_tool: bool,
        max_tokens: int,
        stream: bool,
    ) -> dict[str, Any]:
        use_img = bool(b64_img) and not HybridOrchestrator._model_is_text_only(model_id)
        content: Any = (
            [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}, {"type": "text", "text": user_text}]
            if use_img
            else user_text
        )
        body: dict[str, Any] = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content},
            ],
            "temperature": 0.0,
            "max_tokens": max(max_tokens, 2048) if with_plan_tool else max_tokens,
        }
        if stream:
            body["stream"] = True
            if prov_label in ("Orca", "OpenRouter"):
                body["stream_options"] = {"include_usage": True}
        if prov_label == "OpenRouter" and "intellect-4" in (model_id or "").lower():
            # INTELLECT-4 requires reasoning enabled; 'minimal' is fastest (~1.1s TTFT vs ~3.6s default)
            body["reasoning"] = {"effort": "minimal" if eff == "MINIMAL" else eff.lower()}
        elif prov_label == "Orca":
            body["thinking"] = {"type": "enabled" if eff != "MINIMAL" else "disabled"}
        elif prov_label == "TokenHarbor":
            if eff != "MINIMAL":
                body["reasoning_effort"] = eff.lower()
        else:
            body["reasoning_effort"] = "default" if eff != "MINIMAL" else "none"
        if with_plan_tool:
            body["tools"] = [{
                "type": "function",
                "function": {
                    "name": "submit_plan",
                    "description": "Emit known ordered tool steps and set completes_task=false if updated screen is needed next.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "goal": {
                                "type": "string",
                                "description": "Restated complete task goal and what visibly proves the task is done.",
                            },
                            "steps": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "tool": {"type": "string"},
                                        "args_json": {
                                            "type": "string",
                                            "description": "JSON object string of arguments for this tool, e.g. '{\"app_name\":\"brave\"}', '{\"url\":\"https://www.youtube.com\"}', or '{\"element_id\":3}'.",
                                        },
                                        "expectation": {
                                            "type": "string",
                                            "description": "What should be visibly true on screen AFTER this step completes.",
                                        },
                                    },
                                    "required": ["tool", "args_json", "expectation"],
                                },
                            },
                            "completes_task": {
                                "type": "boolean",
                                "description": "True if these steps finish the whole task; False if updated screen is needed next.",
                            },
                            "handoff_note": {"type": "string"},
                        },
                        "required": ["goal", "steps", "completes_task"],
                    },
                },
            }]
            body["tool_choice"] = {"type": "function", "function": {"name": "submit_plan"}}
        return body

    def _call_llm_openai(
        self,
        prov_label: str,
        endpoint: str,
        api_key: str,
        model_id: str,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        *,
        with_plan_tool: bool,
        max_tokens: int = 512,
        on_text_delta: Optional[Callable[[str], None]] = None,
        _allow_gemini_fallback: bool = True,
    ) -> tuple[dict[str, Any], float]:
        eff = normalize_thinking_level(self._cfg.effort)
        headers = self._openai_headers(prov_label, api_key)
        if prov_label == "OpenRouter":
            eff_max = max(max_tokens, 1024)
        elif prov_label == "Orca":
            eff_max = max(max_tokens, 640)
        else:
            eff_max = min(max_tokens, 384)
        cand_models = [model_id]
        if prov_label == "Orca":
            cand_models.extend(m for m in ORCA_PLANNER_MODELS if m != model_id)

        last_err = ""
        for cand_m in cand_models:
            body = self._build_openai_body(
                prov_label, cand_m, system_prompt, user_text, b64_img,
                eff=eff, with_plan_tool=with_plan_tool, max_tokens=eff_max, stream=True,
            )
            self._tel(type="thought_begin", model=cand_m, effort=eff)
            t0 = time.perf_counter()
            ttft_ms: Optional[float] = None
            content_buf: list[str] = []
            thought_buf: list[str] = []
            tc_map: dict[int, dict[str, str]] = {}
            usage: dict[str, Any] = {}
            retry_next = False
            with self._http.stream("POST", endpoint, headers=headers, json=body, timeout=22.0) as resp:
                rem_tok = resp.headers.get("x-ratelimit-remaining-tokens")
                lim_tok = resp.headers.get("x-ratelimit-limit-tokens")
                rem_req = resp.headers.get("x-ratelimit-remaining-requests")
                if rem_tok and lim_tok:
                    req_s = f" | {rem_req} req" if rem_req else ""
                    self._tel(type="state", quota_info=f"{rem_tok}/{lim_tok} tok{req_s}")
                if resp.status_code in (402, 404, 429, 503):
                    err_txt = resp.read().decode("utf-8", errors="ignore")[:1200]
                    ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    last_err = f"{prov_label} {resp.status_code}"
                    self._trace(
                        "MODEL_CALL", role="openai_llm", provider=prov_label.lower(),
                        endpoint=endpoint, model=cand_m, http_status=resp.status_code,
                        ttft_ms=ms, total_ms=ms, request=body, response=err_txt,
                        error=f"HTTP {resp.status_code} -> fallback",
                    )
                    self._tel(
                        type="timeline",
                        stage="MODEL",
                        detail=f"{cand_m} HTTP {resp.status_code} -> trying next fallback",
                        outcome="WARN",
                        latency_ms=ms,
                    )
                    retry_next = True
                elif resp.status_code != 200:
                    err_txt = resp.read().decode("utf-8", errors="ignore")[:1500]
                    ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    err_msg = f"{prov_label} LLM HTTP {resp.status_code}: {err_txt[:200]}"
                    self._trace(
                        "MODEL_CALL", role="openai_llm", provider=prov_label.lower(),
                        endpoint=endpoint, model=cand_m, http_status=resp.status_code,
                        ttft_ms=ms, total_ms=ms, request=body, response=err_txt, error=err_msg,
                    )
                    raise RuntimeError(err_msg)
                else:
                    for line in resp.iter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw or raw == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        delta = ((chunk.get("choices") or [{}])[0]).get("delta") or {}
                        rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if rc:
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                            thought_buf.append(rc)
                            self._tel(type="thought_delta", text=rc, model=cand_m, effort=eff)
                        txt = delta.get("content") or ""
                        if txt:
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                            content_buf.append(txt)
                            if on_text_delta is not None:
                                try:
                                    on_text_delta(txt)
                                except Exception:
                                    pass
                        for tc in delta.get("tool_calls") or []:
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                            idx = int(tc.get("index", 0) or 0)
                            fn = tc.get("function") or {}
                            ent = tc_map.setdefault(idx, {"name": "", "arguments": ""})
                            if fn.get("name"):
                                ent["name"] += fn["name"]
                            if fn.get("arguments"):
                                ent["arguments"] += fn["arguments"]
            if retry_next:
                continue
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            eff_ttft = ttft_ms if ttft_ms is not None else ms
            full_text = "".join(content_buf).strip()
            rc_all = "".join(thought_buf)
            plan_args = None
            for _, ent in sorted(tc_map.items()):
                if ent["name"] == "submit_plan" and ent["arguments"]:
                    try:
                        plan_args = json.loads(ent["arguments"])
                    except json.JSONDecodeError:
                        plan_args = None
                    break
            self._trace(
                "MODEL_CALL", role="openai_llm", provider=prov_label.lower(),
                endpoint=endpoint, model=cand_m, http_status=200,
                ttft_ms=eff_ttft, total_ms=ms, usage=usage,
                request=body,
                response={"text": full_text, "reasoning": rc_all, "tool_calls": tc_map, "usage": usage},
            )
            self._tel(
                type="thought_end",
                ttft_ms=eff_ttft,
                total_ms=ms,
                note=f"(No thoughts emitted; effort={eff})" if not rc_all else "",
            )
            self._tel(type="state", last_ttft_ms=eff_ttft, last_total_ms=ms, last_tokens=usage.get("total_tokens"))
            return {"text": full_text, "plan": plan_args, "usage": usage}, ms

        if not _allow_gemini_fallback:
            raise RuntimeError(f"{prov_label} failed ({last_err})")
        self._tel(type="timeline", stage="MODEL", detail=f"{prov_label} ({last_err}) -> fallback {self._cfg.gemini_llm_model}", outcome="WARN")
        return self._call_llm_gemini(
            system_prompt, user_text, b64_img,
            with_plan_tool=with_plan_tool, max_tokens=max_tokens,
            on_text_delta=on_text_delta, _allow_fallback=False,
        )

    def _call_llm(
        self,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        *,
        with_plan_tool: bool,
        max_tokens: int = 512,
        on_text_delta: Optional[Callable[[str], None]] = None,
    ) -> tuple[dict[str, Any], float]:
        target = self._active_openai_target()
        if target is not None:
            prov_label, endpoint, api_key, model_id = target
            return self._call_llm_openai(
                prov_label, endpoint, api_key, model_id, system_prompt, user_text, b64_img,
                with_plan_tool=with_plan_tool, max_tokens=max_tokens, on_text_delta=on_text_delta,
            )
        return self._call_llm_gemini(
            system_prompt, user_text, b64_img,
            with_plan_tool=with_plan_tool, max_tokens=max_tokens, on_text_delta=on_text_delta,
        )

    def _borrow_http(self) -> tuple[httpx.Client, bool, bool]:
        """Borrow persistent HTTP/2 client if free, else open an isolated fallback client."""
        acquired = self._http_lock.acquire(blocking=False)
        if acquired:
            return self._http, True, False
        fallback = httpx.Client(http2=True, timeout=httpx.Timeout(25.0, connect=6.0))
        return fallback, False, True

    def _release_http(self, client: httpx.Client, lock_held: bool, should_close: bool) -> None:
        if should_close:
            try:
                client.close()
            except Exception:
                pass
        if lock_held:
            self._http_lock.release()

    @staticmethod
    def _step_from_dict(item: Any) -> Optional[PlannedStep]:
        if not isinstance(item, dict):
            return None
        tool = str(item.get("tool", "")).strip()
        if not tool:
            return None
        raw_args = item.get("args_json", {})
        if isinstance(raw_args, str):
            s_args = raw_args.strip()
            if not s_args:
                parsed_args = {}
            else:
                try:
                    loaded = json.loads(s_args)
                    parsed_args = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    if s_args.startswith("{") or s_args.startswith("["):
                        return None
                    scalar_key = {
                        "open_app": "app_name",
                        "open_url": "url",
                        "focus_window": "title_query",
                        "run_command": "command",
                        "read_file": "path",
                        "list_dir": "path",
                        "type_text": "text",
                        "press_key": "key",
                        "report_result": "focus",
                    }.get(tool)
                    if not scalar_key:
                        return None
                    parsed_args = {scalar_key: s_args}
        elif isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            parsed_args = {}
        exp_txt = str(item.get("expectation") or item.get("condition") or "").strip()
        return PlannedStep(tool=tool, args=parsed_args, expectation=exp_txt)

    @classmethod
    def parse_plan_bundle(cls, raw_plan: Optional[dict[str, Any]]) -> tuple[list[PlannedStep], bool, str]:
        if not raw_plan or not isinstance(raw_plan, dict):
            return [], False, ""
        out: list[PlannedStep] = []
        for item in raw_plan.get("steps") or []:
            step = cls._step_from_dict(item)
            if step is not None:
                out.append(step)
        completes_raw = raw_plan.get("completes_task")
        if completes_raw is None:
            completes_task = False
        elif isinstance(completes_raw, str):
            completes_task = completes_raw.strip().lower() in ("true", "1", "yes")
        else:
            completes_task = bool(completes_raw)
        handoff_note = str(raw_plan.get("handoff_note", "") or "").strip()
        return out, completes_task, handoff_note

    @classmethod
    def parse_plan(cls, raw_plan: Optional[dict[str, Any]]) -> list[PlannedStep]:
        steps, _, _ = cls.parse_plan_bundle(raw_plan)
        return steps

    @staticmethod
    def _gemini_stream_plan_tools() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        tools = [{
            "functionDeclarations": [
                {
                    "name": "add_step",
                    "description": (
                        "Stream one ordered tool step immediately as soon as you decide it. "
                        "Call repeatedly in exact execution order before calling `finish_plan`."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "tool": {"type": "STRING"},
                            "args_json": {
                                "type": "STRING",
                                "description": "JSON object string of tool arguments, e.g. '{\"app_name\":\"brave\"}'.",
                            },
                            "expectation": {
                                "type": "STRING",
                                "description": (
                                    "What should be visibly true on screen AFTER this step runs "
                                    "(e.g. 'Brave browser open', 'Gaming website loaded', 'Search results visible')."
                                ),
                            },
                        },
                        "required": ["tool", "args_json", "expectation"],
                    },
                },
                {
                    "name": "finish_plan",
                    "description": (
                        "Call ONCE after all known `add_step` calls to state the overall task `goal` and whether these steps complete the whole task."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "goal": {
                                "type": "STRING",
                                "description": "Concrete task goal and what visibly proves it is finished.",
                            },
                            "completes_task": {
                                "type": "BOOLEAN",
                                "description": (
                                    "True ONLY if the emitted steps finish the entire user goal; "
                                    "False if you stopped at a reveal step and need an updated screenshot to plan further."
                                ),
                            },
                            "handoff_note": {
                                "type": "STRING",
                                "description": "Short note on what to inspect or do next when completes_task is false.",
                            },
                        },
                        "required": ["completes_task", "goal"],
                    },
                },
            ]
        }]
        tool_cfg = {
            "functionCallingConfig": {
                "mode": "ANY",
                "allowedFunctionNames": ["add_step", "finish_plan"],
            }
        }
        return tools, tool_cfg

    def _stream_plan_gemini_into_queue(
        self,
        stream: PlanStream,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        max_tokens: int = 512,
    ) -> None:
        eff = normalize_thinking_level(self._cfg.effort)
        ep = f"{GEMINI_SSE_BASE}/{self._cfg.gemini_llm_model}:streamGenerateContent?alt=sse&key={self._cfg.gemini_api_key}"
        parts: list[dict[str, Any]] = []
        if b64_img:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64_img}})
        parts.append({"text": user_text})

        t_cfg: dict[str, Any] = {"thinkingLevel": eff}
        if eff != "MINIMAL":
            t_cfg["includeThoughts"] = True
        tools, tool_cfg = self._gemini_stream_plan_tools()
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": max_tokens,
                "thinkingConfig": t_cfg,
            },
            "tools": tools,
            "toolConfig": tool_cfg,
        }

        self._tel(type="thought_begin", model=self._cfg.gemini_llm_model, effort=eff)
        client, lock_held, should_close = self._borrow_http()
        t0 = time.perf_counter()
        first_step_ms: Optional[float] = None
        first_tok_ms: Optional[float] = None
        thoughts: list[str] = []
        usage: dict[str, Any] = {}
        completes_task: Optional[bool] = None
        handoff_note = ""
        plan_goal = ""
        step_count = 0
        last_tool = ""
        http_status: Any = None
        stream_err = ""
        streamed_calls: list[dict[str, Any]] = []
        try:
            with client.stream("POST", ep, json=body, timeout=25.0) as resp:
                http_status = resp.status_code
                if resp.status_code != 200:
                    err_txt = resp.read().decode("utf-8", errors="ignore")[:400]
                    stream_err = f"Gemini stream LLM HTTP {resp.status_code}: {err_txt}"
                    raise RuntimeError(stream_err)
                for line in resp.iter_lines():
                    if stream.cancelled():
                        break
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usageMetadata"):
                        usage = chunk["usageMetadata"]
                    cand = (chunk.get("candidates") or [{}])[0]
                    for p in (cand.get("content") or {}).get("parts") or []:
                        if p.get("thought") and p.get("text"):
                            if first_tok_ms is None:
                                first_tok_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                            thoughts.append(p["text"])
                            self._tel(type="thought_delta", text=p["text"], model=self._cfg.gemini_llm_model, effort=eff)
                        elif p.get("functionCall"):
                            fc = p["functionCall"]
                            streamed_calls.append(fc)
                            fname = str(fc.get("name") or "")
                            fargs = fc.get("args") or {}
                            if fname == "add_step":
                                step = self._step_from_dict(fargs)
                                if step is not None:
                                    step_count += 1
                                    last_tool = step.tool
                                    if first_step_ms is None:
                                        first_step_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                    stream.events.put(("step", step))
                            elif fname == "finish_plan":
                                raw_c = fargs.get("completes_task")
                                completes_task = True if raw_c is None else bool(raw_c)
                                handoff_note = str(fargs.get("handoff_note", "") or "").strip()
                                if fargs.get("goal"):
                                    plan_goal = str(fargs.get("goal") or "").strip()
                            elif fname == "submit_plan":
                                steps, c_task, h_note = self.parse_plan_bundle(fargs)
                                for step in steps:
                                    step_count += 1
                                    last_tool = step.tool
                                    if first_step_ms is None:
                                        first_step_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                    stream.events.put(("step", step))
                                completes_task = c_task
                                handoff_note = h_note
                                if fargs.get("goal"):
                                    plan_goal = str(fargs.get("goal") or "").strip()
        except Exception as exc:
            if not stream_err:
                stream_err = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self._release_http(client, lock_held, should_close)
            fin_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._trace(
                "MODEL_CALL", role="gemini_plan_stream", provider="gemini",
                endpoint=ep, model=self._cfg.gemini_llm_model, http_status=http_status,
                ttft_ms=first_step_ms or first_tok_ms or fin_ms, total_ms=fin_ms,
                usage=usage, request=body,
                response={
                    "goal": plan_goal,
                    "completes_task": completes_task,
                    "handoff_note": handoff_note,
                    "thoughts": "".join(thoughts),
                    "function_calls": streamed_calls,
                    "cancelled": stream.cancelled(),
                },
                error=stream_err,
            )

        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if completes_task is None:
            completes_task = False if (last_tool in ("open_app", "open_url") and last_tool != "report_result") else True
        ttft_ms = first_step_ms or first_tok_ms or total_ms
        self._tel(
            type="thought_end",
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            note=f"(Streamed {step_count} steps; effort={eff})" if not thoughts else "",
        )
        self._tel(type="state", last_ttft_ms=ttft_ms, last_total_ms=total_ms, last_tokens=usage.get("totalTokenCount"))
        stream.events.put(("end", {
            "completes_task": completes_task,
            "handoff_note": handoff_note,
            "goal": plan_goal,
            "ms": total_ms,
            "first_step_ms": first_step_ms or total_ms,
            "usage": usage,
            "step_count": step_count,
            "cancelled": stream.cancelled(),
        }))

    def _stream_plan_openai_into_queue(
        self,
        stream: PlanStream,
        prov_label: str,
        endpoint: str,
        api_key: str,
        model_id: str,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        max_tokens: int = 640,
    ) -> None:
        eff = normalize_thinking_level(self._cfg.effort)
        headers = self._openai_headers(prov_label, api_key)
        if prov_label == "OpenRouter":
            eff_max = max(max_tokens, 1024)
        elif prov_label == "Orca":
            eff_max = max(max_tokens, 640)
        else:
            eff_max = min(max_tokens, 384)
        cand_models = [model_id]
        if prov_label == "Orca":
            cand_models.extend(m for m in ORCA_PLANNER_MODELS if m != model_id)

        for cand_m in cand_models:
            if stream.cancelled():
                return
            body = self._build_openai_body(
                prov_label, cand_m, system_prompt, user_text, b64_img,
                eff=eff, with_plan_tool=True, max_tokens=eff_max, stream=True,
            )
            self._tel(type="thought_begin", model=cand_m, effort=eff)
            client, lock_held, should_close = self._borrow_http()
            t0 = time.perf_counter()
            first_tok_ms: Optional[float] = None
            tool_arg_bufs: dict[int, list[str]] = {}
            thoughts = False
            usage: dict[str, Any] = {}
            retry_next = False
            http_status_o: Any = None
            stream_err_o = ""
            thought_buf_o: list[str] = []
            try:
                with client.stream("POST", endpoint, headers=headers, json=body, timeout=22.0) as resp:
                    http_status_o = resp.status_code
                    rem_tok = resp.headers.get("x-ratelimit-remaining-tokens")
                    lim_tok = resp.headers.get("x-ratelimit-limit-tokens")
                    rem_req = resp.headers.get("x-ratelimit-remaining-requests")
                    if rem_tok and lim_tok:
                        req_s = f" | {rem_req} req" if rem_req else ""
                        self._tel(type="state", quota_info=f"{rem_tok}/{lim_tok} tok{req_s}")
                    if resp.status_code in (402, 404, 429, 503):
                        retry_next = True
                        stream_err_o = f"HTTP {resp.status_code} -> trying next fallback"
                        ms_err = round((time.perf_counter() - t0) * 1000.0, 1)
                        self._tel(
                            type="timeline",
                            stage="MODEL",
                            detail=f"{cand_m} HTTP {resp.status_code} -> trying next fallback",
                            outcome="WARN",
                            latency_ms=ms_err,
                        )
                    elif resp.status_code != 200:
                        err_txt = resp.read().decode("utf-8", errors="ignore")[:400]
                        stream_err_o = f"{prov_label} stream LLM HTTP {resp.status_code}: {err_txt}"
                        raise RuntimeError(stream_err_o)
                    else:
                        for line in resp.iter_lines():
                            if stream.cancelled():
                                break
                            if not line or not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw or raw == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if chunk.get("usage"):
                                usage = chunk["usage"]
                            delta = ((chunk.get("choices") or [{}])[0]).get("delta") or {}
                            rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
                            if rc:
                                thoughts = True
                                thought_buf_o.append(rc)
                                if first_tok_ms is None:
                                    first_tok_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                self._tel(type="thought_delta", text=rc, model=cand_m, effort=eff)
                            for tc in delta.get("tool_calls") or []:
                                idx = int(tc.get("index", 0) or 0)
                                fn = tc.get("function") or {}
                                if fn.get("arguments"):
                                    tool_arg_bufs.setdefault(idx, []).append(fn["arguments"])
            except Exception as exc:
                if not stream_err_o:
                    stream_err_o = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                self._release_http(client, lock_held, should_close)
                fin_ms_o = round((time.perf_counter() - t0) * 1000.0, 1)
                raw_tc_map = {str(k): "".join(v) for k, v in sorted(tool_arg_bufs.items())}
                self._trace(
                    "MODEL_CALL", role="openai_plan_stream", provider=prov_label.lower(),
                    endpoint=endpoint, model=cand_m, http_status=http_status_o,
                    ttft_ms=first_tok_ms or fin_ms_o, total_ms=fin_ms_o,
                    usage=usage, request=body,
                    response={
                        "reasoning": "".join(thought_buf_o),
                        "raw_tool_calls": raw_tc_map,
                        "cancelled": stream.cancelled(),
                    },
                    error=stream_err_o,
                )

            if retry_next:
                continue

            total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            plan_args: Optional[dict[str, Any]] = None
            if tool_arg_bufs and not stream.cancelled():
                first_idx = sorted(tool_arg_bufs.keys())[0]
                raw_json = "".join(tool_arg_bufs[first_idx]).strip()
                if raw_json:
                    try:
                        plan_args = json.loads(raw_json)
                    except json.JSONDecodeError:
                        plan_args = None
            steps, completes_task, handoff_note = self.parse_plan_bundle(plan_args)
            plan_goal = str((plan_args or {}).get("goal", "") or "").strip()
            for s in steps:
                stream.events.put(("step", s))
            ttft_ms = first_tok_ms or total_ms
            self._tel(
                type="thought_end",
                ttft_ms=ttft_ms,
                total_ms=total_ms,
                note=f"(No thoughts emitted; effort={eff})" if not thoughts else "",
            )
            self._tel(type="state", last_ttft_ms=ttft_ms, last_total_ms=total_ms, last_tokens=usage.get("total_tokens"))
            stream.events.put(("end", {
                "completes_task": completes_task,
                "handoff_note": handoff_note,
                "goal": plan_goal,
                "ms": total_ms,
                "first_step_ms": total_ms,
                "usage": usage,
                "step_count": len(steps),
                "cancelled": stream.cancelled(),
            }))
            return

        self._tel(type="timeline", stage="MODEL", detail=f"{prov_label} exhausted -> fallback {self._cfg.gemini_llm_model} stream", outcome="WARN")
        self._stream_plan_gemini_into_queue(stream, system_prompt, user_text, b64_img, max_tokens=max(max_tokens, 512))

    def _start_plan_stream(
        self,
        system_prompt: str,
        user_text: str,
        b64_img: str,
        *,
        max_tokens: int = 2048,
    ) -> PlanStream:
        """Start streaming plan generation on a background thread and return PlanStream."""
        max_tokens = max(int(max_tokens or 0), 2048)
        target = self._active_openai_target()
        stream = PlanStream(provider=target[0].lower() if target is not None else "gemini")

        def _worker() -> None:
            try:
                if target is not None:
                    prov_label, endpoint, api_key, model_id = target
                    self._stream_plan_openai_into_queue(
                        stream, prov_label, endpoint, api_key, model_id,
                        system_prompt, user_text, b64_img, max_tokens=max_tokens,
                    )
                else:
                    try:
                        self._stream_plan_gemini_into_queue(stream, system_prompt, user_text, b64_img, max_tokens=max_tokens)
                    except (RuntimeError, httpx.HTTPError) as g_exc:
                        err_msg = str(g_exc)
                        retryable = isinstance(g_exc, httpx.HTTPError) or any(
                            tok in err_msg for tok in ("HTTP 429", "HTTP 503", "HTTP 504", "HTTP 502", "ReadTimeout", "RemoteProtocolError", "ConnectTimeout", "ConnectError")
                        )
                        if not retryable:
                            raise
                        # Never replay steps on a fallback stream if the primary stream already emitted a step
                        if not stream.events.empty():
                            raise
                        fbs = self._fallback_openai_targets()
                        if not fbs:
                            raise
                        fb_label, fb_ep, fb_key, fb_mod = fbs[0]
                        self._tel(
                            type="timeline",
                            stage="MODEL",
                            detail=f"Gemini stream error ({type(g_exc).__name__}) -> fallback {fb_mod}",
                            outcome="WARN",
                        )
                        self._stream_plan_openai_into_queue(
                            stream, fb_label, fb_ep, fb_key, fb_mod,
                            system_prompt, user_text, b64_img, max_tokens=max_tokens,
                        )
            except Exception as exc:
                stream.events.put(("error", f"{type(exc).__name__}: {exc}"))

        stream.thread = threading.Thread(target=_worker, name="free-drive-plan-stream", daemon=True)
        stream.thread.start()
        return stream

    # ------------------------------------------------------------------
    # Tool Execution Helper
    # ------------------------------------------------------------------

    def _grab_full_screen_pil(self) -> Image.Image:
        if self._fallback_b64 is not None:
            return Image.open(io.BytesIO(base64.b64decode(self._fallback_b64))).convert("RGB")
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[1])
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def _resolve_decider_step(self, step: PlannedStep) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[str]]:
        """Resolve `decider_click` / `decider_click_and_type` via 2-pass zoom decision locating.

        Returns `(exec_tool, exec_args, found_meta, error_msg)`.
        """
        args = dict(step.args or {})
        desc = str(args.get("description") or args.get("desc") or args.get("target_name") or "").strip()
        if not desc:
            return None, None, None, f"{step.tool} requires a non-empty 'description'"
        quads = args.get("quadrants") if "quadrants" in args else args.get("quadrant")
        try:
            full_img = self._grab_full_screen_pil()
            found: Optional[dict[str, Any]] = None
            if self._live_grounder is not None and getattr(self._live_grounder, "enabled", False):
                try:
                    found = self._live_grounder.locate_element(full_img, desc, quadrants=quads)
                except Exception as lv_exc:
                    self._trace(
                        "PLAN_EVENT",
                        stage="LIVE_LOC",
                        detail=f"gemini-4-live locate fallback -> decider ({type(lv_exc).__name__}: {str(lv_exc)[:100]})",
                    )
            if found is None:
                found = self._decision_client.locate_element_zoom(full_img, desc, quadrants=quads)
        except Exception as exc:
            return None, None, None, f"{step.tool} locate failed ({type(exc).__name__}): {exc}"

        conf_raw = found.get("confidence")
        conf_lbl = f"{float(conf_raw):.2f}" if conf_raw is not None else "n/a"
        self._tel(
            type="timeline",
            stage="FIND",
            detail=(
                f"{'+'.join(found.get('quadrants') or ['FULL'])} -> "
                f"({found['x']},{found['y']}) conf={conf_lbl} "
                f"[{found.get('latency_ms', 0):.0f}ms]"
            ),
            outcome="OK",
        )
        if step.tool == "decider_click":
            exec_args: dict[str, Any] = {
                "x": found["x"],
                "y": found["y"],
                "button": args.get("button", "left"),
                "clicks": int(args.get("clicks", 1) or 1),
                "hold_ms": int(args.get("hold_ms", 0) or 0),
                "target_name": desc,
            }
            return "click", exec_args, found, None
        exec_args = {
            "x": found["x"],
            "y": found["y"],
            "text": str(args.get("text", "")),
            "press_enter": bool(args.get("press_enter", True)),
            "target_name": desc,
        }
        return "click_and_type", exec_args, found, None

    _GUI_START_NAMES: dict[str, str] = {
        "edge": "Microsoft Edge",
        "msedge": "Microsoft Edge",
        "microsoft edge": "Microsoft Edge",
        "chrome": "Google Chrome",
        "brave": "Brave",
        "firefox": "Firefox",
        "store": "Microsoft Store",
        "microsoft store": "Microsoft Store",
        "clock": "Clock",
        "stopwatch": "Clock",
        "timer": "Clock",
        "calc": "Calculator",
        "calculator": "Calculator",
        "notepad": "Notepad",
        "paint": "Paint",
        "mspaint": "Paint",
        "terminal": "Terminal",
        "wt": "Terminal",
        "powershell": "PowerShell",
        "cmd": "Command Prompt",
        "explorer": "File Explorer",
        "vscode": "Visual Studio Code",
        "code": "Visual Studio Code",
        "taskmgr": "Task Manager",
        "settings": "Settings",
        "snippingtool": "Snipping Tool",
        "camera": "Camera",
        "photos": "Photos",
        "calendar": "Calendar",
    }

    def _exec_gui_launch(self, tool: str, args: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Visibly launch apps via Start Menu and open URLs via the browser address bar.

        Returns None to fall back to the default toolbox execution when disabled or unsupported.
        """
        if os.environ.get("GUI_LAUNCH", "true").strip().lower() not in ("1", "true", "yes"):
            return None
        if not isinstance(self._executor, DesktopActionExecutor) or self._executor.independent:
            return None
        if not getattr(self._executor, "enabled", True):
            return None
        toolbox = getattr(self._executor, "_toolbox", None)
        if toolbox is None:
            return None

        from actions import is_escape_pressed

        def _sleep_cancel(secs: float) -> bool:
            end = time.monotonic() + secs
            while time.monotonic() < end:
                if is_escape_pressed() or not getattr(self._executor, "enabled", True):
                    return True
                req = _current_req.get()
                if req is not None and req.cancelled():
                    return True
                time.sleep(min(0.04, max(0.0, end - time.monotonic())))
            return False

        def _start_menu_launch(display_name: str) -> dict[str, Any]:
            r1 = self._executor.execute("press_key", {"key": "win"})
            if r1.get("status") != "ok":
                return r1
            if _sleep_cancel(0.35):
                return {"status": "aborted", "reason": "Cancelled while opening Start Menu"}
            r2 = self._executor.execute("type_text", {"text": display_name, "press_enter": False})
            if r2.get("status") != "ok":
                return r2
            if _sleep_cancel(0.28):
                return {"status": "aborted", "reason": "Cancelled before launching app"}
            return self._executor.execute("press_key", {"key": "enter"})

        if tool == "open_app":
            raw_app = str(args.get("app_name") or "").strip()
            if not raw_app:
                return None
            low_app = raw_app.lower()
            # Reuse an already-open browser window visibly instead of spawning duplicates
            if low_app in ("edge", "msedge", "microsoft edge", "chrome", "brave", "firefox", "opera", "vivaldi", "arc"):
                norm_b = "edge" if low_app in ("msedge", "microsoft edge") else low_app
                existing = toolbox._find_open_browser_window(norm_b)
                if existing is not None:
                    return self._executor.execute("open_app", args)
            display = self._GUI_START_NAMES.get(low_app, raw_app)
            res = _start_menu_launch(display)
            if res.get("status") == "ok":
                return {
                    "status": "ok",
                    "action": "open_app",
                    "app": raw_app,
                    "via": "start_menu",
                    "summary": f"Opened Start Menu -> typed '{display}' -> launched",
                }
            return res

        if tool == "open_url":
            raw_url = str(args.get("url") or "").strip()
            if not raw_url:
                return None
            if "://" not in raw_url:
                raw_url = f"https://{raw_url}"
            b_pref = str(args.get("browser") or "default").strip().lower()
            if b_pref in ("msedge", "microsoft edge"):
                b_pref = "edge"
            if b_pref in ("", "default", "any") and getattr(toolbox, "_last_browser", ""):
                b_pref = str(toolbox._last_browser)
            existing = toolbox._find_open_browser_window(b_pref)
            if existing is not None:
                from desktop_tools import _bring_hwnd_to_front
                _bring_hwnd_to_front(int(existing["hwnd"]))
                if _sleep_cancel(0.18):
                    return {"status": "aborted", "reason": "Cancelled focusing browser"}
                new_win = bool(args.get("new_window", False))
                r_tab = self._executor.execute("hotkey", {"keys": ["ctrl", "n" if new_win else "t"]})
                if r_tab.get("status") != "ok":
                    return r_tab
                if _sleep_cancel(0.22):
                    return {"status": "aborted", "reason": "Cancelled opening tab"}
            else:
                if b_pref and b_pref not in ("default", "any"):
                    from desktop_tools import APP_ALIASES, _resolve_executable
                    if _resolve_executable(APP_ALIASES.get(b_pref, [b_pref, f"{b_pref}.exe"])) is None:
                        return None  # Let toolbox.open_url return strict error
                launch_name = self._GUI_START_NAMES.get(b_pref, "Microsoft Edge")
                r_app = _start_menu_launch(launch_name)
                if r_app.get("status") != "ok":
                    return r_app
                # Wait up to 4.5s for the browser window to visibly appear
                deadline = time.monotonic() + 4.5
                appeared = None
                while time.monotonic() < deadline:
                    if _sleep_cancel(0.2):
                        return {"status": "aborted", "reason": "Cancelled waiting for browser"}
                    appeared = toolbox._find_open_browser_window(b_pref if b_pref not in ("", "default", "any") else "default")
                    if appeared is not None:
                        break
                if appeared is None:
                    return None  # Fallback silently if window didn't register in time
                if _sleep_cancel(0.35):
                    return {"status": "aborted", "reason": "Cancelled focusing URL bar"}
                r_bar = self._executor.execute("hotkey", {"keys": ["ctrl", "l"]})
                if r_bar.get("status") != "ok":
                    return r_bar
                if _sleep_cancel(0.12):
                    return {"status": "aborted", "reason": "Cancelled typing URL"}

            r_type = self._executor.execute("type_text", {"text": raw_url, "press_enter": True})
            if r_type.get("status") == "ok":
                return {
                    "status": "ok",
                    "action": "open_url",
                    "url": raw_url,
                    "via": "browser_url_bar",
                    "summary": f"Typed '{raw_url}' into browser URL bar -> Enter",
                }
            return r_type
        return None

    def _exec_step(self, step: PlannedStep) -> tuple[dict[str, Any], float]:
        while self._user_typing and not self._cfg.dry_run:
            time.sleep(0.05)
        t0 = time.perf_counter()
        if self._cfg.dry_run or self._executor is None:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "status": "ok",
                "dry_run": True,
                "summary": f"[DRY-RUN] {step.label()}",
            }, ms
        before_win = _get_foreground_window_info(self._overlay_hwnd)
        exec_tool = step.tool
        exec_args = step.args
        found_meta: Optional[dict[str, Any]] = None
        if step.tool in ("decider_click", "decider_click_and_type"):
            r_tool, r_args, found_meta, r_err = self._resolve_decider_step(step)
            if r_err or r_tool is None or r_args is None:
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                err_res = {"status": "error", "error": r_err or "decider locate failed", "summary": r_err or "decider locate failed"}
                self._trace(
                    "TOOL_CALL",
                    tool=step.tool,
                    args=step.args,
                    expectation=step.expectation,
                    status="error",
                    exec_ms=ms,
                    result=err_res,
                )
                return err_res, ms
            exec_tool = r_tool
            exec_args = r_args
        if exec_tool in ("type_text", "press_key", "hotkey") and not getattr(self._executor, 'independent', False):
            _ensure_non_overlay_focus(self._overlay_hwnd, prefer_hwnd=self._last_agent_hwnd)
        if self._on_action_log is not None:
            try:
                self._on_action_log(f"hybrid:{step.tool}")
            except Exception:
                pass
        if self._logger is not None:
            self._logger.log("TOOL_CALL", json.dumps({"name": step.tool, "args": step.args, "resolved_tool": exec_tool, "resolved_args": exec_args}))
        gui_res = None
        if exec_tool in ("open_app", "open_url"):
            gui_res = self._exec_gui_launch(exec_tool, exec_args)
        res = gui_res if gui_res is not None else self._executor.execute(exec_tool, exec_args)
        if found_meta is not None:
            res["found"] = found_meta
            if res.get("status") == "ok":
                q_lbl = "+".join(found_meta.get("quadrants") or ["FULL"])
                res["summary"] = (
                    f"{step.tool} [{q_lbl}] -> ({found_meta['x']},{found_meta['y']}) "
                    f"({found_meta.get('model','')}, {found_meta.get('latency_ms',0):.0f}ms)"
                )
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if self._logger is not None:
            self._logger.log("TOOL_RESULT", f"{step.tool} ({ms:.1f}ms): {json.dumps(res)}")
        self._trace(
            "TOOL_CALL",
            tool=step.tool,
            args=step.args,
            expectation=step.expectation,
            status=str(res.get("status", "ok")),
            exec_ms=ms,
            result=res,
        )
        self._tel(type="state", last_step_ms=ms)
        after_win = _get_foreground_window_info(self._overlay_hwnd)
        if after_win[0] and after_win[0] != self._overlay_hwnd:
            self._last_agent_hwnd = after_win[0]
        if after_win[1]:
            self._tel(type="state", active_window=f"{after_win[1]} ({after_win[2]})" if after_win[2] else after_win[1])
        win_info = _describe_window_transition(before_win, after_win)
        if win_info is not None:
            res["active_window"] = win_info["active_window"]
            prev_s = res.get("summary") or step.label()
            res["summary"] = f"{prev_s} -> {win_info['note']}"
            self._tel(type="timeline", stage="WIN", detail=win_info["note"], outcome="OK")
        return res, ms

    def _exec_report_step(
        self,
        user_prompt: str,
        step: PlannedStep,
        done_steps: list[str],
        step_outputs: list[str],
        *,
        cached_obs: Optional[tuple[Callable[[], str], str, bool]] = None,
        on_text_delta: Optional[Callable[[str], None]] = None,
    ) -> tuple[dict[str, Any], float]:
        """Invoke the LLM with collected outputs and (if decision model says YES) current screen to report findings."""
        if self._cfg.dry_run:
            return {
                "status": "ok",
                "dry_run": True,
                "reply": f"[DRY-RUN report_result: {step.args.get('focus', user_prompt)}]",
                "summary": "Dry-run report_result",
            }, 0.0
        focus = str(step.args.get("focus") or step.args.get("question") or user_prompt).strip()
        outputs_txt = "\n".join(step_outputs[-5:]) if step_outputs else "none"
        if cached_obs is not None:
            get_cur_llm_b64, cur_uia, need_img = cached_obs
        else:
            cur_dec_b64, get_cur_llm_b64, _, _, _, cur_uia, _ = self._capture_obs(limit=60)
            need_img, need_p, nms = self._ask_needs_screenshot(
                user_prompt,
                cur_dec_b64,
                cur_uia,
                reason=f"report_result ({focus}) | outputs: {outputs_txt[:220]}",
            )
            if self._gate_enabled():
                self._tel(
                    type="timeline",
                    stage="VERIFY",
                    detail=f"Report img={'YES' if need_img else 'SKIP'} (p={need_p:.2f})",
                    outcome="OK",
                    latency_ms=nms,
                )
        img_for_report = get_cur_llm_b64() if need_img else ""
        report_sys = REPORT_SYSTEM_PROMPT if img_for_report else REPORT_TEXT_ONLY_SYSTEM_PROMPT
        report_ctx = (
            f"User request: {user_prompt}\n"
            f"Report focus: {focus}\n"
            f"Steps completed: {'; '.join(done_steps) or 'none'}\n"
            f"Collected text/command outputs:\n{outputs_txt}\n\n"
            f"Current screen UIA:\n{cur_uia}"
        )
        ans, llm_ms = self._call_llm(
            report_sys, report_ctx, img_for_report,
            with_plan_tool=False, max_tokens=1024, on_text_delta=on_text_delta,
        )
        reply = (ans.get("text") or "").strip()
        if not reply:
            return {
                "status": "error",
                "action": "report_result",
                "error": "Empty report response from LLM",
                "reply": "",
                "summary": "Report failed: empty LLM response",
            }, llm_ms
        return {
            "status": "ok",
            "action": "report_result",
            "reply": reply,
            "summary": f"Reported: {reply[:80]}",
        }, llm_ms

    def _set_working(self, working: bool) -> None:
        if self._on_working_changed is not None:
            try:
                self._on_working_changed(bool(working))
            except Exception:
                pass

    def _record_recent(self, prompt: str, outcome: str) -> None:
        clean = " ".join(prompt.split())[:100]
        if not clean:
            return
        self._recent_tasks.append(f"{clean!r} -> {outcome}")
        if len(self._recent_tasks) > 5:
            self._recent_tasks = self._recent_tasks[-5:]

    def _record_stream_event(
        self,
        stream: PlanStream,
        remaining: list[PlannedStep],
        ev: str,
        payload: Any,
        *,
        horizon_round: int,
        label: str = "Plan",
    ) -> None:
        if ev == "step":
            if not getattr(stream, "_first_step_logged", False):
                setattr(stream, "_first_step_logged", True)
                first_ms = round((time.perf_counter() - stream.t0) * 1000.0, 1)
                self._tel(
                    type="timeline",
                    stage="MODEL",
                    detail=f"{label} #{horizon_round} first step -> {payload.label()}",
                    outcome="OK",
                    latency_ms=first_ms,
                )
            remaining.append(payload)
        elif ev == "end":
            stream.finished = True
            stream.end_meta = payload
            c_task = bool(payload.get("completes_task", True))
            goal_txt = str(payload.get("goal") or "").strip()
            if goal_txt:
                self._tel(type="state", active_goal=goal_txt[:120])
            h_flag = "final" if c_task else "partial -> will ask next steps"
            g_tag = f" goal={goal_txt[:45]!r}" if goal_txt else ""
            self._tel(
                type="timeline",
                stage="MODEL",
                detail=(
                    f"{label} #{horizon_round} [{h_flag}]: {payload.get('step_count', len(remaining))} steps "
                    f"(first@{payload.get('first_step_ms', 0):.0f}ms){g_tag}"
                ),
                outcome="OK" if (payload.get("step_count", 0) or c_task) else "WARN",
                latency_ms=float(payload.get("ms", 0.0)),
            )
        elif ev == "error":
            stream.finished = True
            stream.error = str(payload)
            raise RuntimeError(stream.error)

    def _consume_ready_plan_events(
        self,
        stream: PlanStream,
        remaining: list[PlannedStep],
        *,
        horizon_round: int,
        label: str = "Plan",
    ) -> None:
        while True:
            try:
                ev, payload = stream.events.get_nowait()
            except queue.Empty:
                break
            self._record_stream_event(stream, remaining, ev, payload, horizon_round=horizon_round, label=label)

    def _await_stream_steps(
        self,
        stream: PlanStream,
        remaining: list[PlannedStep],
        abort_fn: Callable[[], bool],
        *,
        horizon_round: int,
        label: str = "Plan",
        drain_until_end: bool = False,
    ) -> tuple[bool, str, float, float]:
        """Wait until at least one step arrives (or stream finishes if drain_until_end=True).
        Returns (completes_task, handoff_note, first_step_ms, total_ms).
        """
        while not abort_fn():
            self._consume_ready_plan_events(stream, remaining, horizon_round=horizon_round, label=label)
            if drain_until_end:
                if stream.finished:
                    break
            elif remaining or stream.finished:
                break
            try:
                ev, payload = stream.events.get(timeout=0.05)
            except queue.Empty:
                continue
            self._record_stream_event(stream, remaining, ev, payload, horizon_round=horizon_round, label=label)
            self._consume_ready_plan_events(stream, remaining, horizon_round=horizon_round, label=label)
            if not drain_until_end and (remaining or stream.finished):
                break
        meta = stream.end_meta or {}
        c_task = True if not stream.finished else bool(meta.get("completes_task", True))
        h_note = str(meta.get("handoff_note", "") or "")
        first_ms = float(meta.get("first_step_ms", round((time.perf_counter() - stream.t0) * 1000.0, 1)))
        total_ms = float(meta.get("ms", first_ms))
        return c_task, h_note, first_ms, total_ms

    # ------------------------------------------------------------------
    # Main Pipeline Entrypoint
    # ------------------------------------------------------------------

    def _trace(self, category: str, **fields: Any) -> None:
        lg = self._logger
        if lg is not None and hasattr(lg, "log_trace"):
            try:
                lg.log_trace(category, **fields)
            except Exception:
                pass

    def _build_front_door_step(self, item: dict[str, str]) -> Optional[PlannedStep]:
        """Convert a `route_and_start` step dict into a `PlannedStep` (clicks route through `locate_element`)."""
        tool = str(item.get("tool") or "").strip()
        target = str(item.get("target") or "").strip()
        extra = str(item.get("extra") or "").strip()
        if not tool or not target:
            return None
        if tool == "open_app":
            return PlannedStep("open_app", {"app_name": target}, f"Launch '{target}'")
        if tool == "open_url":
            url = target if "://" in target else f"https://{target}"
            args: dict[str, Any] = {"url": url}
            if extra and extra.lower() in ("edge", "brave", "chrome", "firefox"):
                args["browser"] = extra.lower()
            return PlannedStep("open_url", args, f"Open {url}")
        if tool == "focus_window":
            return PlannedStep("focus_window", {"title_query": target}, f"Focus '{target}'")
        if tool == "window_control":
            act = target.lower()
            if act not in ("minimize", "maximize", "restore", "close", "focus"):
                return None
            args = {"action": act}
            if extra:
                args["title_query"] = extra
            return PlannedStep("window_control", args, f"{act.title()} {extra or 'active window'}")
        if tool == "hotkey":
            keys = [k.strip().lower() for k in re.split(r"[\s+,]+", target) if k.strip()]
            if not keys or len(keys) > 4:
                return None
            return PlannedStep("hotkey", {"keys": keys}, f"Press {'+'.join(keys)}")
        if tool == "scroll":
            direction = target.lower() if target.lower() in ("up", "down", "left", "right") else "down"
            amt = extra.lower() if extra.lower() in ("tiny", "small", "medium", "page", "large", "half_page", "full_page") else "medium"
            return PlannedStep("scroll", {"direction": direction, "amount": amt}, f"Scroll {direction} ({amt})")
        if tool == "media_control":
            act = target.lower()
            if act not in ("play_pause", "next", "prev", "mute"):
                return None
            return PlannedStep("media_control", {"action": act}, f"Media {act}")
        if tool in ("click_coords", "double_click_coords", "right_click_coords"):
            btn = "right" if tool == "right_click_coords" else "left"
            clicks = 2 if tool == "double_click_coords" else 1
            return PlannedStep(
                "decider_click",
                {"quadrants": ["full"], "description": target, "button": btn, "clicks": clicks},
                f"{tool}: {target}",
            )
        return None

    @staticmethod
    def _steps_match_speculative(a: PlannedStep, b: PlannedStep) -> bool:
        """True if planner step `b` repeats an already-executed speculative head step `a`."""
        if a.tool != b.tool:
            return False
        if a.tool == "open_app":
            return str(a.args.get("app_name", "")).strip().lower() == str(b.args.get("app_name", "")).strip().lower()
        if a.tool == "open_url":
            ua = str(a.args.get("url", "")).strip().lower().rstrip("/")
            ub = str(b.args.get("url", "")).strip().lower().rstrip("/")
            return bool(ua) and (ua == ub or ua.startswith(ub) or ub.startswith(ua))
        if a.tool == "focus_window":
            qa = str(a.args.get("title_query", "")).strip().lower()
            qb = str(b.args.get("title_query", "")).strip().lower()
            return bool(qa and qb) and (qa in qb or qb in qa)
        return False

    def _try_local_fast_path(self, prompt: str) -> Optional[PlannedStep]:
        """Zero-API deterministic router for unambiguous full-match single commands."""
        raw = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(prompt or "")).strip()
        if not raw:
            return None
        low = raw.lower().rstrip(".!?")
        if re.search(r"\b(not|don't|dont|never|instead|then|also|and|but|or|if|after|before|until)\b", low) or "," in low:
            return None
        hk = self._parse_direct_hotkey(raw)
        if hk is not None:
            return PlannedStep("hotkey", {"keys": hk}, f"Press {'+'.join(hk)}")
        m_sc = re.match(r"^(?:please\s+)?scroll\s+(down|up)(?:\s+(tiny|a tiny bit|slightly|small|a bit|a little|medium|page|one page|large|a lot|far))?$", low)
        if m_sc:
            direction = m_sc.group(1)
            amt_raw = (m_sc.group(2) or "medium").strip()
            amt_map = {
                "tiny": "tiny", "a tiny bit": "tiny", "slightly": "tiny",
                "small": "small", "a bit": "small", "a little": "small",
                "medium": "medium", "page": "page", "one page": "page",
                "large": "large", "a lot": "large", "far": "large",
            }
            amt = amt_map.get(amt_raw, "medium")
            return PlannedStep("scroll", {"direction": direction, "amount": amt}, f"Scroll {direction} ({amt})")
        if re.fullmatch(r"(?:please\s+)?(?:pause|play|resume)\s+(?:the\s+)?(?:music|video|media|song|audio)", low):
            return PlannedStep("media_control", {"action": "play_pause"}, "Toggle media playback")
        if re.fullmatch(r"(?:please\s+)?mute(?:\s+(?:audio|sound|volume))?", low):
            return PlannedStep("media_control", {"action": "mute"}, "Mute audio")
        if re.search(r"^(?:please\s+)?(?:go\s+to|open|visit|navigate\s+to)\s+", low) and ("http://" in low or "https://" in low or re.search(r"\.[a-z]{2,}\b", low)):
            parsed_u = self._parse_direct_url(raw)
            if parsed_u is not None:
                u_url, u_br = parsed_u
                u_args: dict[str, Any] = {"url": u_url}
                if u_br:
                    u_args["browser"] = u_br
                return PlannedStep("open_url", u_args, f"Open {u_url}")
        # 5. Direct web search (e.g. 'search for gpt 6.1 terra', 'google weather in delhi')
        m_search = re.match(r"^(?:please\s+)?(?:search(?:\s+the\s+web)?\s+(?:for|about)|google|look\s+up)\s+(.+)$", raw, re.I)
        if m_search:
            q_str = m_search.group(1).strip().rstrip(".!?")
            browser_pref = ""
            m_br = re.search(r"\s+(?:in|on|using)\s+(edge|brave|chrome|firefox)$", q_str, re.I)
            if m_br:
                browser_pref = m_br.group(1).lower()
                q_str = q_str[: m_br.start()].strip()
            if q_str and len(q_str) <= 160:
                from urllib.parse import quote_plus
                s_url = f"https://www.google.com/search?q={quote_plus(q_str)}"
                s_args: dict[str, Any] = {"url": s_url}
                if browser_pref:
                    s_args["browser"] = browser_pref
                return PlannedStep("open_url", s_args, f"Search Google for '{q_str}'")
        # 6. Unambiguous maximize / minimize of a named window
        for verb in ("maximize", "minimize"):
            if re.match(rf"^(?:please\s+)?{verb}\s+\S+", low):
                tgt = self._parse_window_target(raw, verb)
                if tgt:
                    return PlannedStep("window_control", {"action": verb, "title_query": tgt}, f"{verb.title()} {tgt}")
        # 7. Semantic + fuzzy local app/site match via minishlab/potion-base-8M (<1ms, zero VRAM)
        #    Apps (`open_app`) ONLY match explicit "open <app name>" (never "start/run/launch ...",
        #    so "start a timer" / "start a stopwatch" always proceed to planning/execution).
        m_launch = re.match(
            r"^(?:please\s+)?(?P<verb>open|go\s+to|visit|navigate\s+to)(?:\s+(?:the|my))?\s+(?P<target>.+?)(?:\s+(?:app|application|website|site|browser))?$",
            raw,
            re.I,
        )
        if m_launch:
            verb_low = re.sub(r"\s+", " ", m_launch.group("verb").strip().lower())
            phrase = m_launch.group("target").strip().rstrip(".!?")
            browser_pref = ""
            m_br = re.search(r"\s+(?:in|on|using|with)\s+(edge|brave|chrome|firefox)$", phrase, re.I)
            if m_br:
                browser_pref = m_br.group(1).lower()
                phrase = phrase[: m_br.start()].strip()
            if (
                phrase
                and not re.match(r"^(?:a|an)\s+", phrase, re.I)
                and len(phrase) <= 48
                and len(phrase.split()) <= 4
            ):
                prefer_kind = "url" if verb_low != "open" else None
                try:
                    hit = get_local_matcher().match(phrase, prefer_kind=prefer_kind)
                except Exception:
                    hit = None
                if hit is not None:
                    if hit["kind"] == "url":
                        u_args = {"url": hit["target"]}
                        if browser_pref:
                            u_args["browser"] = browser_pref
                        return PlannedStep(
                            "open_url",
                            u_args,
                            f"Open {hit['label']} [{hit['method']} {hit['score']:.2f}, {hit['latency_ms']:.1f}ms]",
                        )
                    if verb_low == "open":
                        return PlannedStep(
                            "open_app",
                            {"app_name": hit["target"]},
                            f"Launch {hit['label']} [{hit['method']} {hit['score']:.2f}, {hit['latency_ms']:.1f}ms]",
                        )
        return None

    def run_task(
        self,
        user_prompt: str,
        should_abort: Optional[Callable[[], bool]] = None,
        on_text_delta: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """Run one user request through Request ContextVar -> Local Fast-Path / Triage -> Execution."""
        self._trace(
            "USER_REQUEST",
            prompt=user_prompt,
            backend="hybrid",
            provider=self._cfg.llm_provider,
            model=self.active_llm_model,
            effort=self._cfg.effort,
        )
        t_outer = time.perf_counter()
        req = Request(should_abort=should_abort)
        req_tok = _current_req.set(req)
        try:
            res = self._run_task_impl(user_prompt, should_abort=req.cancelled, on_text_delta=on_text_delta)
        except Cancelled:
            res = {"route": "aborted", "status": "aborted", "steps_executed": [], "total_ms": round((time.perf_counter() - t_outer) * 1000.0, 1)}
        except Exception as exc:
            self._trace(
                "REQUEST_END",
                status="error",
                route="exception",
                error=f"{type(exc).__name__}: {exc}",
                total_ms=round((time.perf_counter() - t_outer) * 1000.0, 1),
            )
            raise
        finally:
            _current_req.reset(req_tok)
        self._trace(
            "REQUEST_END",
            status=res.get("status", "done"),
            route=res.get("route", "—"),
            goal=res.get("goal", ""),
            reply=res.get("reply", ""),
            error=res.get("error", ""),
            plan_calls=res.get("plan_calls"),
            horizons=res.get("horizons"),
            replans=res.get("replans"),
            sent_screenshot=res.get("sent_screenshot"),
            total_ms=res.get("total_ms", round((time.perf_counter() - t_outer) * 1000.0, 1)),
        )
        return res

    def _run_task_impl(
        self,
        user_prompt: str,
        should_abort: Optional[Callable[[], bool]] = None,
        on_text_delta: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """Internal implementation of run_task."""
        def _aborted() -> bool:
            return bool(should_abort and should_abort())

        t_start = time.perf_counter()
        self._tel(type="state", active_goal=user_prompt[:120])

        # ---- Route 0: Zero-API Local Fast-Path (skips capture + remote triage!) ----
        if not self._cfg.dry_run and self._executor is not None and not _recovery_command(user_prompt):
            fast_step = self._try_local_fast_path(user_prompt)
            if fast_step is not None:
                if _aborted():
                    return {"route": "aborted", "status": "aborted", "steps_executed": []}
                self._set_working(True)
                try:
                    res, exec_ms = self._exec_step(fast_step)
                finally:
                    self._set_working(False)
                total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                self._tel(
                    type="timeline",
                    stage="FAST",
                    detail=f"Local {fast_step.label()} -> {res.get('summary') or res.get('error')}",
                    outcome="OK" if res.get("status") == "ok" else "FAIL",
                    latency_ms=exec_ms,
                )
                self._record_recent(user_prompt, res.get("summary") or res.get("status", "ok"))
                return {
                    "route": "local_fast",
                    "status": res.get("status", "ok"),
                    "exec_ms": exec_ms,
                    "total_ms": total_ms,
                    "steps_executed": [res],
                }

        # Check for durable Task Ledger resume / correction command
        resumed_ledger: Optional[Ledger] = None
        resume_cmd = _recovery_command(user_prompt)
        if resume_cmd is not None and not self._cfg.dry_run:
            try:
                resumed_ledger = Ledger(_ledger_default_path(), user_prompt, resume=resume_cmd)
                self._tel(type="timeline", stage="SYS", detail=f"Resumed task ledger {resumed_ledger.id[:8]}", outcome="INFO")
            except LookupError:
                resumed_ledger = None

        dec_b64, get_llm_b64, w, h, elems, uia_text, obs_ms = self._capture_obs(limit=60)
        self._tel(type="timeline", stage="FRAME", detail=f"Initial {w}x{h} + {len(elems)} UIA", outcome="OK", latency_ms=obs_ms)
        if _aborted():
            return {"route": "aborted", "status": "aborted", "steps_executed": []}

        recent_str = "; ".join(self._recent_tasks[-3:]) if self._recent_tasks else ""
        mem_ctx = f"[Recent tasks: {recent_str}]\n" if recent_str else ""
        _, init_fg_title, init_fg_proc = _get_foreground_window_info(self._overlay_hwnd)
        init_win_str = f"{init_fg_title} ({init_fg_proc})" if init_fg_title and init_fg_proc else init_fg_title

        # ---- Front-Door Router: `gemini-4-live` pre-fed route_and_start (~320-450ms) ----
        speculative_steps: list[PlannedStep] = []
        prior_done_steps: list[str] = []
        prior_executed_records: list[dict[str, Any]] = []
        prior_step_outputs: list[str] = []
        front_door_used = False
        if (
            not self._cfg.dry_run
            and resumed_ledger is None
            and isinstance(self._live_grounder, LiveGrounder)
            and self._live_grounder.enabled
            and dec_b64
        ):
            try:
                fd_img = base64.b64decode(dec_b64)
                fd = self._live_grounder.route_and_start(
                    fd_img,
                    user_prompt,
                    active_window=init_win_str,
                    recent_tasks=recent_str,
                )
                fd_route = fd["route"]
                fd_ms = float(fd["latency_ms"])
                fd_reason = str(fd.get("reason") or "")
                fd_steps = [
                    st for st in (self._build_front_door_step(item) for item in (fd.get("steps") or []))
                    if st is not None
                ]
                front_door_used = True
                self._trace(
                    "PLAN_EVENT",
                    stage="FRONT_DOOR",
                    detail=f"[{fd.get('model')}] -> {fd_route} steps={len(fd_steps)} ({fd_ms:.0f}ms) {fd_reason}",
                )
                self._tel(
                    type="timeline",
                    stage="VERIFY",
                    detail=f"Front-Door -> {fd_route} ({len(fd_steps)} step{'s' if len(fd_steps) != 1 else ''}, {fd_ms:.0f}ms)",
                    outcome="SKIP" if fd_route == "ignore_noise" else "OK",
                    latency_ms=fd_ms,
                )
                triage = {
                    "task_kind": (
                        "ignore_noise" if fd_route == "ignore_noise"
                        else ("conversation" if fd_route == "conversation" else "multistep_task")
                    ),
                    "task_kind_conf": 0.95,
                    "one_click_action": "not_applicable",
                    "target_uia": "none_use_llm",
                    "needs_screenshot": True,
                    "needs_screenshot_prob": 1.0,
                    "front_door_route": fd_route,
                    "usage": {"_model": fd.get("model", "models/gemini-4-live")},
                }
                tri_ms = fd_ms
                kind = triage["task_kind"]
                dec_mod = fd.get("model", "models/gemini-4-live")
                send_init_img = True

                if fd_route == "self_handled" and fd_steps:
                    self._set_working(True)
                    all_ok = True
                    try:
                        for st in fd_steps:
                            if _aborted():
                                return {"route": "aborted", "status": "aborted", "steps_executed": prior_executed_records}
                            res, exec_ms = self._exec_step(st)
                            st_str = str(res.get("status", "ok")).lower()
                            summary = str(res.get("summary") or res.get("error") or st.label())
                            prior_executed_records.append({"step": st.label(), "expectation": st.expectation, "result": res, "exec_ms": exec_ms})
                            prior_done_steps.append(f"{st.tool}: {summary[:140]}")
                            self._tel(
                                type="timeline",
                                stage="TOOL",
                                detail=f"Live {st.label()} -> {summary}",
                                outcome="OK" if st_str == "ok" else ("ABORT" if st_str in ("aborted", "blocked") else "FAIL"),
                                latency_ms=exec_ms,
                            )
                            if st_str in ("aborted", "blocked"):
                                self._record_recent(user_prompt, st_str)
                                return {"route": "live_self_handled", "status": st_str, "error": res.get("error") or res.get("reason") or "Actions paused", "steps_executed": prior_executed_records}
                            if st_str != "ok":
                                all_ok = False
                                prior_step_outputs.append(f"[front-door {st.tool} failed]: {summary[:600]}")
                                break
                    finally:
                        self._set_working(False)
                    if all_ok:
                        total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                        self._record_recent(user_prompt, "; ".join(prior_done_steps[-3:]) or "ok")
                        return {
                            "route": "live_self_handled",
                            "status": "ok",
                            "triage": triage,
                            "triage_ms": tri_ms,
                            "total_ms": total_ms,
                            "steps_executed": prior_executed_records,
                        }
                    # If any self-handled step failed (e.g. element_not_found), promote cleanly to planner!
                    self._trace("PLAN_EVENT", stage="FRONT_DOOR", detail="self_handled step failed -> promoting to planner")
                    kind = "multistep_fallback"
                elif fd_route == "planner_needed":
                    # Only strictly reversible openers/navigators may execute speculatively!
                    speculative_steps = [
                        st for st in fd_steps if st.tool in ("open_app", "open_url", "focus_window", "scroll")
                    ]
                    if not speculative_steps:
                        self._tel(type="state", status="thinking")
            except Exception as fd_exc:
                self._trace(
                    "PLAN_EVENT",
                    stage="FRONT_DOOR",
                    detail=f"gemini-4-live route_and_start fallback -> triage ({type(fd_exc).__name__}: {str(fd_exc)[:80]})",
                )
                front_door_used = False

        if not front_door_used:
            triage, tri_ms = self.triage_task(
                user_prompt,
                dec_b64,
                elems,
                uia_text,
                recent_tasks=recent_str,
                active_window=init_win_str,
            )
            kind = triage["task_kind"]
            dec_mod = (triage.get("usage") or {}).get("_model") or self._decision_client.active_model
            send_init_img = bool(triage.get("needs_screenshot", True))
            self._tel(type="state", last_verify=f"{dec_mod}:{kind} img={'Y' if send_init_img else 'N'} ({tri_ms:.0f}ms)")
            self._tel(
                type="timeline",
                stage="VERIFY",
                detail=(
                    f"Triage [{dec_mod}] -> {kind} (conf={triage['task_kind_conf']}, "
                    f"img={'YES' if send_init_img else 'SKIP'} p={triage.get('needs_screenshot_prob', 1.0):.2f}, "
                    f"1click={triage['one_click_action']}, tgt={triage['target_uia']})"
                ),
                outcome="OK",
                latency_ms=tri_ms,
            )
            self._trace(
                "PLAN_EVENT",
                stage="TRIAGE",
                detail=f"[{dec_mod}] -> {kind} (conf={triage['task_kind_conf']}, img={'YES' if send_init_img else 'SKIP'}, 1click={triage['one_click_action']}, tgt={triage['target_uia']})",
                triage=triage,
                triage_ms=tri_ms,
            )
        if _aborted():
            return {"route": "aborted", "status": "aborted", "steps_executed": []}

        # ---- Route I: Ignore / Noise (drop instantly with zero reply/TTS/action) ----
        if kind == "ignore_noise":
            self._trace(
                "PLAN_EVENT",
                stage="NOISE_DROP",
                detail=f"Ignored noise/irrelevant utterance ({tri_ms:.0f}ms): {user_prompt[:80]!r}",
            )
            self._tel(
                type="timeline",
                stage="VERIFY",
                detail=f"Ignored noise ({tri_ms:.0f}ms): {user_prompt[:48]}",
                outcome="SKIP",
                latency_ms=tri_ms,
            )
            return {
                "route": "ignored_noise",
                "status": "ignored",
                "triage": triage,
                "triage_ms": tri_ms,
                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                "reply": "",
                "steps_executed": [],
            }

        # ---- Route A: Conversation / Question ----
        if kind == "conversation":
            chat_ctx_lines = [f"{m['role']}: {m['text']}" for m in self._chat_history[-6:]]
            chat_prompt = (
                (mem_ctx + "Conversation:\n" + "\n".join(chat_ctx_lines) + f"\nuser: {user_prompt}")
                if chat_ctx_lines
                else f"{mem_ctx}{user_prompt}"
            )
            chat_img = get_llm_b64() if send_init_img else ""
            chat_sys = CHAT_SYSTEM_PROMPT if chat_img else CHAT_TEXT_ONLY_SYSTEM_PROMPT
            ans, llm_ms = self._call_llm(
                chat_sys, chat_prompt, chat_img,
                with_plan_tool=False, max_tokens=256, on_text_delta=on_text_delta,
            )
            reply = ans["text"] or "(No reply)"
            self._chat_history.append({"role": "user", "text": user_prompt[:300]})
            self._chat_history.append({"role": "assistant", "text": reply[:300]})
            if len(self._chat_history) > 10:
                self._chat_history = self._chat_history[-10:]
            self._record_recent(user_prompt, "replied")
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
            self._tel(type="timeline", stage="MODEL", detail=f"Reply: {reply[:80]!r}", outcome="OK", latency_ms=llm_ms)
            return {
                "route": "conversation",
                "triage": triage,
                "sent_screenshot": bool(chat_img),
                "triage_ms": tri_ms,
                "llm_ms": llm_ms,
                "total_ms": total_ms,
                "reply": reply,
                "steps_executed": [],
            }

        # ---- Route B: One-Click Task (guarded by confidence + single-clause check) ----
        # Rescue gate: even if task_kind hedged to multistep_task, a single-clause visual click
        # with strong needs_x_y_coords probability (e.g. "Like that 400 like post") goes straight
        # to the 360x360 refine pass (falling back to planner if refine confidence < 0.45).
        visual_rescue = (
            kind == "multistep_task"
            and not self._looks_multiclauses(user_prompt)
            and triage.get("one_click_action") in ("left_click", "double_click", "right_click")
            and triage.get("target_uia") == "needs_x_y_coords"
            and float(triage.get("target_uia_prob", 0.0) or 0.0) >= 0.50
        )
        if visual_rescue:
            self._trace(
                "PLAN_EVENT",
                stage="GATE",
                detail=(
                    f"visual rescue: multistep_task -> 360x360 refine "
                    f"(act={triage.get('one_click_action')}, tgt_p={float(triage.get('target_uia_prob', 0.0)):.2f})"
                ),
            )
        if kind == "one_click_task" or visual_rescue:
            tri_conf = float(triage.get("task_kind_conf", 0.0) or 0.0)
            multi_clause = self._looks_multiclauses(user_prompt)
            if not visual_rescue and (tri_conf < 0.65 or multi_clause):
                reason_g = (
                    f"multi-clause prompt" if multi_clause else f"low confidence ({tri_conf:.2f} < 0.65)"
                )
                self._trace("PLAN_EVENT", stage="GATE", detail=f"one_click rejected ({reason_g}) -> multistep_task")
                self._tel(type="timeline", stage="VERIFY", detail=f"1-Click skipped ({reason_g}) -> Planner", outcome="WARN")
                kind = "multistep_fallback"
            else:
                act = triage["one_click_action"]
                tgt = triage["target_uia"]
                direct_1click: Optional[PlannedStep] = None
                if visual_rescue:
                    # Only run the visual 360x360 refine branch below (never misfire OS actions on rescue)
                    act_ok = act in ("left_click", "double_click", "right_click") and tgt == "needs_x_y_coords"
                    if act_ok:
                        try:
                            full_img = self._grab_full_screen_pil()
                            fw, fh = full_img.size
                            cpx = int(round(float(triage.get("coarse_x_pct", 50.0)) * fw / 100.0))
                            cpy = int(round(float(triage.get("coarse_y_pct", 50.0)) * fh / 100.0))
                            v_desc = f"the UI element matching user request: '{user_prompt}'"
                            found = None
                            if self._live_grounder is not None and getattr(self._live_grounder, "enabled", False):
                                try:
                                    found = self._live_grounder.locate_element(full_img, v_desc)
                                except Exception as lv_exc:
                                    self._trace("PLAN_EVENT", stage="GATE", detail=f"visual rescue live locate fallback: {lv_exc}")
                            if found is None:
                                found = self._decision_client.refine_element_square(
                                    full_img, cpx, cpy, v_desc, half_px=180
                                )
                            v_conf = float(found.get("confidence", 0.0) or 0.0)
                            self._tel(
                                type="timeline",
                                stage="FIND",
                                detail=f"rescue 360x360 ({cpx},{cpy})->({found['px']},{found['py']}) conf={v_conf:.2f} [{found['latency_ms']:.0f}ms]",
                                outcome="OK" if v_conf >= 0.45 else "WARN",
                            )
                            if v_conf >= 0.45:
                                btn = "right" if act == "right_click" else "left"
                                clicks = 2 if act == "double_click" else 1
                                direct_1click = PlannedStep(
                                    "click",
                                    {"x": found["x"], "y": found["y"], "button": btn, "clicks": clicks, "target_name": user_prompt},
                                    f"rescue {act} visual ({found['x']},{found['y']})",
                                )
                            else:
                                self._trace("PLAN_EVENT", stage="GATE", detail=f"visual rescue low conf ({v_conf:.2f} < 0.45) -> planner")
                        except Exception as exc:
                            self._trace("PLAN_EVENT", stage="GATE", detail=f"visual rescue error: {exc} -> planner")
                elif act == "scroll_down":
                    s_amt = str(triage.get("scroll_amount") or "medium")
                    if s_amt not in ("tiny", "small", "medium", "page", "large"):
                        s_amt = "medium"
                    direct_1click = PlannedStep("scroll", {"direction": "down", "amount": s_amt}, f"Scroll page down ({s_amt})")
                elif act == "scroll_up":
                    s_amt = str(triage.get("scroll_amount") or "medium")
                    if s_amt not in ("tiny", "small", "medium", "page", "large"):
                        s_amt = "medium"
                    direct_1click = PlannedStep("scroll", {"direction": "up", "amount": s_amt}, f"Scroll page up ({s_amt})")
                elif act == "open_url":
                    parsed_u = self._parse_direct_url(user_prompt)
                    if parsed_u is not None:
                        u_url, u_br = parsed_u
                        u_args: dict[str, Any] = {"url": u_url}
                        if u_br:
                            u_args["browser"] = u_br
                        direct_1click = PlannedStep("open_url", u_args, f"Open {u_url}")
                elif act == "hotkey":
                    hk_keys = self._parse_direct_hotkey(user_prompt)
                    if hk_keys is not None:
                        direct_1click = PlannedStep("hotkey", {"keys": hk_keys}, f"Press {'+'.join(hk_keys)}")
                elif act == "close_window":
                    if "tab" in user_prompt.lower() and "window" not in user_prompt.lower():
                        direct_1click = PlannedStep("hotkey", {"keys": ["ctrl", "w"]}, "Close active tab")
                    else:
                        w_q = self._parse_window_target(user_prompt, "close")
                        w_args = {"action": "close", **({"title_query": w_q} if w_q else {})}
                        direct_1click = PlannedStep("window_control", w_args, f"Close {w_q or 'active window'}")
                elif act == "minimize_window":
                    w_q = self._parse_window_target(user_prompt, "minimize")
                    w_args = {"action": "minimize", **({"title_query": w_q} if w_q else {})}
                    direct_1click = PlannedStep("window_control", w_args, f"Minimize {w_q or 'active window'}")
                elif act == "maximize_window":
                    w_q = self._parse_window_target(user_prompt, "maximize")
                    w_args = {"action": "maximize", **({"title_query": w_q} if w_q else {})}
                    direct_1click = PlannedStep("window_control", w_args, f"Maximize {w_q or 'active window'}")
                elif act == "play_pause":
                    direct_1click = PlannedStep("media_control", {"action": "play_pause"}, "Toggle media playback")
                elif act in ("left_click", "double_click", "right_click") and tgt.startswith("el_"):
                    el_id = int(tgt.split("_", 1)[1])
                    btn = "right" if act == "right_click" else "left"
                    clicks = 2 if act == "double_click" else 1
                    direct_1click = PlannedStep("click", {"element_id": el_id, "button": btn, "clicks": clicks}, f"{act} UIA #{el_id}")
                elif act in ("left_click", "double_click", "right_click") and tgt == "needs_x_y_coords":
                    try:
                        full_img = self._grab_full_screen_pil()
                        fw, fh = full_img.size
                        cpx = int(round(float(triage.get("coarse_x_pct", 50.0)) * fw / 100.0))
                        cpy = int(round(float(triage.get("coarse_y_pct", 50.0)) * fh / 100.0))
                        v_desc = f"the UI element matching user request: '{user_prompt}'"
                        found = None
                        if self._live_grounder is not None and getattr(self._live_grounder, "enabled", False):
                            try:
                                found = self._live_grounder.locate_element(full_img, v_desc)
                            except Exception as lv_exc:
                                self._trace("PLAN_EVENT", stage="GATE", detail=f"needs_x_y_coords live locate fallback: {lv_exc}")
                        if found is None:
                            found = self._decision_client.refine_element_square(
                                full_img, cpx, cpy, v_desc, half_px=180
                            )
                        v_conf = float(found.get("confidence", 0.0) or 0.0)
                        self._tel(
                            type="timeline",
                            stage="FIND",
                            detail=f"360x360 refine ({cpx},{cpy})->({found['px']},{found['py']}) conf={v_conf:.2f} [{found['latency_ms']:.0f}ms]",
                            outcome="OK" if v_conf >= 0.40 else "WARN",
                        )
                        if v_conf >= 0.40:
                            btn = "right" if act == "right_click" else "left"
                            clicks = 2 if act == "double_click" else 1
                            direct_1click = PlannedStep(
                                "click",
                                {"x": found["x"], "y": found["y"], "button": btn, "clicks": clicks, "target_name": user_prompt},
                                f"{act} visual ({found['x']},{found['y']})",
                            )
                        else:
                            self._trace("PLAN_EVENT", stage="GATE", detail=f"needs_x_y_coords low conf ({v_conf:.2f} < 0.40) -> planner")
                    except Exception as exc:
                        self._trace("PLAN_EVENT", stage="GATE", detail=f"needs_x_y_coords refine error: {exc} -> planner")

                if direct_1click is not None:
                    if _aborted():
                        return {"route": "aborted", "status": "aborted", "steps_executed": []}
                    self._set_working(True)
                    try:
                        res, exec_ms = self._exec_step(direct_1click)
                    finally:
                        self._set_working(False)
                    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                    self._tel(
                        type="timeline",
                        stage="TOOL",
                        detail=f"1-Click {direct_1click.label()} -> {res.get('summary') or res.get('error')}",
                        outcome="OK" if res.get("status") == "ok" else ("ABORT" if res.get("status") in ("aborted", "blocked") else "FAIL"),
                        latency_ms=exec_ms,
                    )
                    self._record_recent(user_prompt, res.get("summary") or res.get("status", "ok"))
                    return {
                        "route": "one_click",
                        "status": res.get("status", "ok"),
                        "triage": triage,
                        "triage_ms": tri_ms,
                        "exec_ms": exec_ms,
                        "total_ms": total_ms,
                        "steps_executed": [res],
                    }
                # Fallback cleanly to multistep LLM planner if UIA target wasn't found!
                kind = "multistep_fallback"

        # ---- Route C: Chunked Horizon Planner + Expectation-Gated Decision Loop ----
        ledger: Optional[Ledger] = resumed_ledger
        if ledger is None and not self._cfg.dry_run:
            try:
                ledger = Ledger(_ledger_default_path(), user_prompt)
            except Exception:
                ledger = None

        done_steps: list[str] = list(prior_done_steps)
        step_outputs: list[str] = list(prior_step_outputs)
        executed_records: list[dict[str, Any]] = list(prior_executed_records)
        replans = 0
        plan_calls = 0
        horizon_rounds = 0
        total_executed = len(executed_records)
        final_reply = ""
        last_expectation = ""
        self._last_exec_state = None

        _, fg_title, fg_proc = _get_foreground_window_info(self._overlay_hwnd)
        fg_tag = f"Active window: '{fg_title}' ({fg_proc})\n" if fg_title else ""
        ledger_ctx = (ledger.context() + "\n\n") if (ledger is not None and resumed_ledger is not None) else ""
        spec_note = ""
        if speculative_steps:
            spec_note = (
                "Already started / executing speculatively by Gemini (DO NOT repeat these exact head steps — "
                "plan ONLY the remaining steps after them): "
                + "; ".join(st.label() for st in speculative_steps)
                + "\n"
            )
        elif prior_done_steps:
            spec_note = "Steps already attempted by Gemini before planning: " + "; ".join(prior_done_steps) + "\n"
        effective_init_goal = ledger.objective if (ledger is not None and resumed_ledger is not None) else user_prompt
        plan_ctx = f"{mem_ctx}{ledger_ctx}{spec_note}{fg_tag}User goal: {effective_init_goal}\n\n{uia_text}"
        plan_img = get_llm_b64() if send_init_img else ""
        plan_calls += 1
        horizon_rounds += 1
        remaining: list[PlannedStep] = []
        plan_stream: Optional[PlanStream] = self._start_plan_stream(PLAN_SYSTEM_PROMPT, plan_ctx, plan_img, max_tokens=512)

        # Execute speculative head steps RIGHT NOW while DeepSeek plans in parallel!
        spec_executed: list[PlannedStep] = []
        if speculative_steps and not self._cfg.dry_run:
            self._set_working(True)
            try:
                for st in speculative_steps:
                    if _aborted():
                        plan_stream.cancel()
                        return {"route": "aborted", "status": "aborted", "steps_executed": executed_records}
                    if ledger is not None:
                        try:
                            if not ledger.state.get("pending"):
                                ledger.begin(st)
                        except Exception:
                            pass
                    res, exec_ms = self._exec_step(st)
                    st_str = str(res.get("status", "ok")).lower()
                    summary = str(res.get("summary") or res.get("error") or st.label())
                    executed_records.append({"step": st.label(), "expectation": st.expectation, "result": res, "exec_ms": exec_ms})
                    done_steps.append(f"{st.tool}: {summary[:140]}")
                    last_expectation = st.expectation or last_expectation
                    total_executed += 1
                    if st_str == "ok":
                        spec_executed.append(st)
                        self._last_exec_state = (st.tool, dict(st.args or {}), dict(res or {}))
                        if ledger is not None:
                            try:
                                ledger.verify(st.tool, res, "speculative_ok")
                            except Exception:
                                pass
                    else:
                        step_outputs.append(f"[speculative {st.tool} failed]: {summary[:600]}")
                        if ledger is not None:
                            try:
                                ledger.fail(st.tool, summary, result=res)
                            except Exception:
                                pass
                    self._tel(
                        type="timeline",
                        stage="SPEC",
                        detail=f"Speculative {st.label()} -> {summary}",
                        outcome="OK" if st_str == "ok" else "WARN",
                        latency_ms=exec_ms,
                    )
            finally:
                if _aborted():
                    self._set_working(False)

        # In dry-run mode, wait for full stream and return triage + streamed steps + latencies
        if self._cfg.dry_run:
            try:
                plan_completes_task, handoff_note, first_step_ms, plan_ms = self._await_stream_steps(
                    plan_stream, remaining, _aborted, horizon_round=horizon_rounds, drain_until_end=True
                )
            finally:
                plan_stream.cancel()
                plan_stream.join(timeout=1.0)
            plan_goal = str((plan_stream.end_meta or {}).get("goal") or "").strip()
            return {
                "route": kind,
                "goal": plan_goal or user_prompt,
                "triage": triage,
                "sent_screenshot": bool(plan_img),
                "triage_ms": tri_ms,
                "first_step_ms": first_step_ms,
                "plan_ms": plan_ms,
                "completes_task": plan_completes_task,
                "handoff_note": handoff_note,
                "planned_steps": [{"tool": s.tool, "args": s.args, "expectation": s.expectation} for s in remaining],
                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
            }

        prev_dec_b64 = dec_b64
        plan_completes_task = True
        handoff_note = ""
        plan_goal = ""
        effective_goal = user_prompt
        last_gate: Optional[dict[str, Any]] = None
        consecutive_empty = 0
        current_label = "Plan"
        self._set_working(True)
        try:
            plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label
            )
            # Deduplicate any leading planner steps already executed speculatively by Gemini
            if spec_executed and remaining:
                for sp in spec_executed:
                    if remaining and self._steps_match_speculative(sp, remaining[0]):
                        dropped = remaining.pop(0)
                        self._trace("PLAN_EVENT", stage="SPEC_DEDUP", detail=f"Dropped duplicate planner step: {dropped.label()}")
                spec_executed.clear()
            if plan_stream.finished and plan_stream.end_meta.get("goal"):
                plan_goal = str(plan_stream.end_meta["goal"]).strip()
                effective_goal = (
                    f"{user_prompt} | Goal: {plan_goal}"
                    if plan_goal and plan_goal.lower() not in user_prompt.lower()
                    else (plan_goal or user_prompt)
                )

            while total_executed < self._cfg.max_total_steps:
                if _aborted():
                    self._record_recent(user_prompt, "aborted")
                    return {"route": kind, "status": "aborted", "steps_executed": executed_records}

                first_step_pending = True
                while (remaining or (plan_stream is not None and not plan_stream.finished)) and total_executed < self._cfg.max_total_steps:
                    if _aborted():
                        self._record_recent(user_prompt, "aborted")
                        return {"route": kind, "status": "aborted", "steps_executed": executed_records}

                    if plan_stream is not None:
                        self._consume_ready_plan_events(
                            plan_stream, remaining, horizon_round=horizon_rounds, label=current_label
                        )
                        if not remaining and not plan_stream.finished:
                            _, _, _, _ = self._await_stream_steps(
                                plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label
                            )
                        if plan_stream.finished:
                            plan_completes_task = bool(plan_stream.end_meta.get("completes_task", True))
                            handoff_note = str(plan_stream.end_meta.get("handoff_note", "") or "")
                            if plan_stream.end_meta.get("goal"):
                                plan_goal = str(plan_stream.end_meta["goal"]).strip()
                                effective_goal = (
                                    f"{user_prompt} | Goal: {plan_goal}"
                                    if plan_goal.lower() not in user_prompt.lower()
                                    else plan_goal
                                )
                    if not remaining:
                        break

                    # Execute Step 0 of each planned batch immediately; never run live_observe when total_executed == 0
                    report_cached_obs: Optional[tuple[Callable[[], str], str, bool]] = None
                    if total_executed == 0 or first_step_pending or not self._gate_enabled() or remaining[0].tool == "wait":
                        step_idx = 0
                        first_step_pending = False
                        if total_executed == 0:
                            self._tel(type="timeline", stage="VERIFY", detail="Skipping gate before first step runs", outcome="SKIP", latency_ms=0.0)
                        elif not self._gate_enabled() and total_executed > 0:
                            self._tel(type="timeline", stage="VERIFY", detail="Decision gate OFF — running next planned step", outcome="SKIP", latency_ms=0.0)
                        elif remaining[0].tool == "wait" and total_executed > 0:
                            self._tel(type="timeline", stage="VERIFY", detail="Running queued wait before expectation check", outcome="SKIP", latency_ms=0.0)
                    else:
                        cur_dec_b64, get_cur_llm_b64, _, _, _, cur_uia_text, _ = self._capture_obs(limit=80)
                        gate, gate_ms = self.gate_next_step(
                            effective_goal,
                            prev_dec_b64,
                            cur_dec_b64,
                            done_steps,
                            remaining,
                            cur_uia_text,
                            prev_expectation=last_expectation,
                        )
                        last_gate = gate
                        g_img_flag = "Y" if gate.get("needs_screenshot", True) else "N"
                        self._tel(type="state", last_verify=f"exp={gate['exp_prob']:.2f} done={gate['done_prob']:.2f} img={g_img_flag} ({gate_ms:.0f}ms)")
                        self._tel(
                            type="timeline",
                            stage="VERIFY",
                            detail=(
                                f"Gate exp_met={gate['exp_prob']:.2f} done={gate['done_prob']:.2f} "
                                f"img={'YES' if gate.get('needs_screenshot', True) else 'SKIP'} "
                                f"next={gate['which_step']} (expect: {last_expectation[:44] or 'ready'})"
                            ),
                            outcome="PASS" if gate["is_task_done"] else ("OK" if gate["expectations_met"] else "WARN"),
                            latency_ms=gate_ms,
                        )

                        # Check cancellation immediately after gate_next_step returns
                        if _aborted():
                            return {"route": kind, "status": "aborted", "steps_executed": executed_records}

                        # Do not skip an explicit pending report_result or required write_file step on already_done alone
                        has_pending_report = any(
                            s.tool in ("report_result", "answer_user", "tell_user", "write_file") for s in remaining
                        )
                        goal_low = (effective_goal or user_prompt or "").lower()
                        wants_file_write = bool(
                            re.search(r"\b(save\s+to|write_file|create\s+a?\s*(?:new\s+)?(?:notepad|text|csv|txt)\s*file|top-models\.txt|\.csv\b|\.txt\b)", goal_low)
                        )
                        has_file_write_done = any(
                            d.startswith("write_file:") for d in done_steps
                        )
                        is_continue_prompt = (user_prompt or "").strip().lower() in ("continue", "go on", "keep going", "proceed")
                        guard_blocks_done = (
                            (wants_file_write and not has_file_write_done)
                            or (is_continue_prompt and total_executed == 0)
                        )
                        if (
                            gate["is_task_done"]
                            and gate["expectations_met"]
                            and not has_pending_report
                            and not guard_blocks_done
                        ):
                            self._record_recent(user_prompt, "; ".join(done_steps[-3:]) or "done")
                            return {
                                "route": kind,
                                "goal": plan_goal or user_prompt,
                                "status": "done",
                                "triage": triage,
                                "triage_ms": tri_ms,
                                "plan_calls": plan_calls,
                                "horizons": horizon_rounds,
                                "replans": replans,
                                "reply": final_reply,
                                "steps_executed": executed_records,
                                "final_gate": gate,
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                            }

                        if not gate["expectations_met"]:
                            if replans >= self._cfg.max_replans:
                                self._record_recent(user_prompt, "max_replans_reached")
                                return {
                                    "route": kind,
                                    "status": "max_replans_reached",
                                    "triage": triage,
                                    "triage_ms": tri_ms,
                                    "plan_calls": plan_calls,
                                    "horizons": horizon_rounds,
                                    "replans": replans,
                                    "reply": final_reply,
                                    "steps_executed": executed_records,
                                    "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                                }
                            if plan_stream is not None:
                                plan_stream.cancel()
                                plan_stream.join(timeout=1.0)
                            replans += 1
                            self._trace(
                                "PLAN_EVENT",
                                stage=f"REPLAN ({replans})",
                                detail=f"Expectation NOT met (expected: {last_expectation or 'next step ready'}). Skipped: {remaining[0].label()}",
                                done_steps=list(done_steps),
                                step_outputs=list(step_outputs[-4:]),
                                handoff_note=handoff_note,
                            )
                            _, c_title, c_proc = _get_foreground_window_info(self._overlay_hwnd)
                            win_line = f"Active window: '{c_title}' ({c_proc})\n" if c_title else ""
                            note_line = f"Previous handoff note: {handoff_note}\n" if handoff_note else ""
                            outputs_tail = ("\nCollected tool outputs:\n" + "\n".join(step_outputs[-6:]) + "\n") if step_outputs else ""
                            replan_ctx = (
                                f"Task goal: {effective_goal}\n"
                                f"Steps already executed: {'; '.join(done_steps) or 'none'}\n"
                                f"{note_line}{outputs_tail}"
                                f"Expectation NOT met after previous step (expected: {last_expectation or 'next step ready'}).\n"
                                f"Pending step skipped: {remaining[0].label()}.\n"
                                f"{win_line}Inspect the CURRENT state and emit updated next steps with explicit `goal` "
                                f"(set completes_task=false if another observation is needed).\n\n{cur_uia_text}"
                            )
                            replan_img = get_cur_llm_b64() if gate.get("needs_screenshot", True) else ""
                            remaining = []
                            plan_calls += 1
                            current_label = f"Replan ({replans})"
                            plan_stream = self._start_plan_stream(PLAN_SYSTEM_PROMPT, replan_ctx, replan_img, max_tokens=512)
                            plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                                plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label
                            )
                            prev_dec_b64 = cur_dec_b64
                            first_step_pending = True
                            continue

                        which = gate["which_step"]
                        if which == "already_done" and has_pending_report:
                            rep_idx = next(
                                i for i, s in enumerate(remaining)
                                if s.tool in ("write_file", "report_result", "answer_user", "tell_user")
                            )
                            step_idx = rep_idx
                        else:
                            step_idx = int(which.split("_", 1)[1]) if which.startswith("step_") else 0
                            step_idx = max(0, min(len(remaining) - 1, step_idx))
                        prev_dec_b64 = cur_dec_b64
                        report_cached_obs = (get_cur_llm_b64, cur_uia_text, bool(gate.get("needs_screenshot", True)))

                    step = remaining[step_idx]
                    remaining = remaining[step_idx + 1:]

                    if step.tool == "read_artifact" and ledger is not None:
                        try:
                            aid = str((step.args or {}).get("artifact_id") or "")
                            off = int((step.args or {}).get("offset") or 0)
                            sz = int((step.args or {}).get("size") or 2400)
                            res = ledger.page(aid, offset=off, size=sz)
                            res["summary"] = f"Read artifact {aid} ({len(res.get('content',''))} chars)"
                        except Exception as exc:
                            res = {"status": "error", "action": "read_artifact", "error": str(exc), "summary": str(exc)}
                        exec_ms = 0.0
                    elif step.tool in ("report_result", "answer_user", "tell_user"):
                        if plan_stream is not None and not plan_stream.finished:
                            plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                                plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label, drain_until_end=True
                            )
                        res, exec_ms = self._exec_report_step(
                            effective_goal, step, done_steps, step_outputs,
                            cached_obs=report_cached_obs, on_text_delta=on_text_delta,
                        )
                        if res.get("reply"):
                            final_reply = str(res["reply"])
                    else:
                        if step.tool == "run_command":
                            cmd_preview = str((step.args or {}).get("command") or "").strip().replace("\n", " ")
                            if len(cmd_preview) > 90:
                                cmd_preview = cmd_preview[:87] + "..."
                            cli_note = f"Using CLI (no dedicated tool): {cmd_preview}\n"
                            self._tel(type="timeline", stage="CLI", detail=cli_note.strip(), outcome="INFO")
                            if on_text_delta is not None:
                                try:
                                    on_text_delta(cli_note)
                                except Exception:
                                    pass
                        if ledger is not None:
                            try:
                                if not ledger.state.get("pending"):
                                    ledger.begin(step)
                            except Exception:
                                pass
                        res, exec_ms = self._exec_step(step)
                    last_expectation = step.expectation or (last_expectation if step.tool == "wait" else "")
                    if step.tool != "wait":
                        self._last_exec_state = (step.tool, dict(step.args or {}), dict(res or {}))
                    total_executed += 1
                    st_str = str(res.get("status", "ok")).lower()
                    summary = str(res.get("summary") or res.get("error") or step.label())
                    ok = st_str == "ok"
                    if ledger is not None:
                        try:
                            if ok:
                                ledger.verify(step.tool, res, "tool_ok")
                            else:
                                ledger.fail(step.tool, summary, result=res)
                        except Exception:
                            pass
                    summary_flat = summary.replace("\r\n", " | ").replace("\n", " | ").replace("\r", " | ")
                    done_steps.append(f"{step.tool}: {summary_flat[:140]}")
                    if res.get("stdout"):
                        out_chunk = f"[{step.tool} stdout]: {str(res['stdout'])[:1800]}"
                        if res.get("stderr"):
                            out_chunk += f"\n[{step.tool} stderr]: {str(res['stderr'])[:600]}"
                        step_outputs.append(out_chunk)
                    elif res.get("stderr"):
                        step_outputs.append(f"[{step.tool} stderr]: {str(res['stderr'])[:1000]}")
                    elif res.get("text") and step.tool == "clipboard":
                        step_outputs.append(f"[clipboard text ({len(str(res['text']))} chars)]: {str(res['text'])[:1800]}")
                    elif res.get("content"):
                        step_outputs.append(f"[{step.tool} content]: {str(res['content'])[:1800]}")
                    elif res.get("entries") is not None:
                        step_outputs.append(f"[{step.tool} entries]: {str(res['entries'])[:1200]}")
                    elif res.get("tabs") is not None or res.get("windows") is not None:
                        step_outputs.append(f"[{step.tool}]: {summary[:1200]}")
                    executed_records.append({"step": step.label(), "expectation": step.expectation, "result": res, "exec_ms": exec_ms})
                    self._tel(
                        type="timeline",
                        stage="TOOL",
                        detail=f"Step -> {summary}",
                        outcome="OK" if ok else ("ABORT" if st_str in ("aborted", "blocked") else "FAIL"),
                        latency_ms=exec_ms,
                    )
                    if st_str in ("aborted", "blocked"):
                        self._record_recent(user_prompt, st_str)
                        return {"route": kind, "status": st_str, "error": res.get("error") or res.get("reason") or "Actions paused", "steps_executed": executed_records}

                    if not ok:
                        first_step_pending = False
                        # Cancel remaining dependent steps immediately on tool failure
                        remaining.clear()
                        if step.tool in ("report_result", "answer_user", "tell_user"):
                            self._record_recent(user_prompt, f"report_failed: {summary[:80]}")
                            return {
                                "route": kind,
                                "goal": plan_goal or user_prompt,
                                "status": "report_failed",
                                "error": res.get("error") or summary,
                                "reply": "",
                                "steps_executed": executed_records,
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                            }
                        if plan_stream is not None:
                            plan_stream.cancel()
                            plan_stream.join(timeout=1.0)
                        if replans >= self._cfg.max_replans:
                            break
                        replans += 1
                        self._trace(
                            "PLAN_EVENT",
                            stage=f"REPLAN ({replans})",
                            detail=f"Tool failed: {summary}",
                            done_steps=list(done_steps),
                            step_outputs=list(step_outputs[-4:]),
                            handoff_note=handoff_note,
                        )
                        cur_dec_b64, get_cur_llm_b64, _, _, _, cur_uia_text, _ = self._capture_obs(limit=80)
                        need_img, need_p, nms = self._ask_needs_screenshot(
                            effective_goal, cur_dec_b64, cur_uia_text, reason=f"replan after failed tool: {summary}"
                        )
                        if self._gate_enabled():
                            self._tel(type="timeline", stage="VERIFY", detail=f"Replan img={'YES' if need_img else 'SKIP'} (p={need_p:.2f})", outcome="OK", latency_ms=nms)
                        replan_img = get_cur_llm_b64() if need_img else ""
                        _, c_title, c_proc = _get_foreground_window_info(self._overlay_hwnd)
                        win_line = f"Active window: '{c_title}' ({c_proc})\n" if c_title else ""
                        note_line = f"Previous handoff note: {handoff_note}\n" if handoff_note else ""
                        outputs_tail = ("\nCollected tool outputs:\n" + "\n".join(step_outputs[-6:]) + "\n") if step_outputs else ""
                        replan_ctx = (
                            f"Task goal: {effective_goal}\n"
                            f"Steps attempted: {'; '.join(done_steps)}\n"
                            f"{note_line}{outputs_tail}"
                            f"Last step failed ({summary}). {win_line}"
                            f"Emit corrective next steps with explicit `goal` (set completes_task=false if more observation needed).\n\n{cur_uia_text}"
                        )
                        plan_calls += 1
                        current_label = f"Replan ({replans})"
                        plan_stream = self._start_plan_stream(PLAN_SYSTEM_PROMPT, replan_ctx, replan_img, max_tokens=512)
                        plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                            plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label
                        )
                        prev_dec_b64 = cur_dec_b64
                        first_step_pending = True

                    if step.tool not in ("report_result", "answer_user", "tell_user"):
                        if step.tool in ("open_app", "open_url"):
                            time.sleep(0.14)
                        elif step.tool in ("click", "decider_click", "decider_click_and_type", "hotkey") and remaining:
                            time.sleep(0.06)
                        else:
                            time.sleep(0.03)

                if plan_stream is not None and not plan_stream.finished and not _aborted():
                    plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                        plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label, drain_until_end=True
                    )
                    if remaining:
                        continue
                elif plan_stream is not None and plan_stream.finished:
                    plan_completes_task = bool(plan_stream.end_meta.get("completes_task", True))
                    handoff_note = str(plan_stream.end_meta.get("handoff_note", "") or "")
                    if plan_stream.end_meta.get("goal"):
                        plan_goal = str(plan_stream.end_meta["goal"]).strip()
                        effective_goal = (
                            f"{user_prompt} | Goal: {plan_goal}"
                            if plan_goal.lower() not in user_prompt.lower()
                            else plan_goal
                        )

                if final_reply and plan_completes_task:
                    self._record_recent(user_prompt, f"reported (done): {final_reply[:80]}")
                    return {
                        "route": kind,
                        "goal": plan_goal or user_prompt,
                        "status": "done",
                        "triage": triage,
                        "plan_calls": plan_calls,
                        "horizons": horizon_rounds,
                        "replans": replans,
                        "reply": final_reply,
                        "steps_executed": executed_records,
                        "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                    }
                if final_reply and not plan_completes_task and horizon_rounds >= self._cfg.max_horizons:
                    self._record_recent(user_prompt, f"reported (partial): {final_reply[:80]}")
                    return {
                        "route": kind,
                        "goal": plan_goal or user_prompt,
                        "status": "partial",
                        "triage": triage,
                        "plan_calls": plan_calls,
                        "horizons": horizon_rounds,
                        "replans": replans,
                        "reply": final_reply,
                        "steps_executed": executed_records,
                        "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                    }

                if final_reply and not plan_completes_task:
                    step_outputs.append(f"[intermediate note]: {final_reply[:1200]}")
                    final_reply = ""

                if not self._gate_enabled():
                    if plan_completes_task or horizon_rounds >= self._cfg.max_horizons or total_executed >= self._cfg.max_total_steps:
                        g_status = "done" if plan_completes_task else "finished_unverified"
                        self._record_recent(user_prompt, "; ".join(done_steps[-3:]) or g_status)
                        return {
                            "route": kind,
                            "goal": plan_goal or user_prompt,
                            "status": g_status,
                            "triage": triage,
                            "plan_calls": plan_calls,
                            "horizons": horizon_rounds,
                            "replans": replans,
                            "steps_executed": executed_records,
                            "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                        }
                    # Decision gate OFF + completes_task=False -> still advance next horizon cleanly
                    cur_dec_b64, get_cur_llm_b64, _, _, _, cur_uia_text, _ = self._capture_obs(limit=80)
                    need_img = True
                    gate_reason = f"Previous steps had completes_task=false ({handoff_note or last_expectation})."
                else:
                    cur_dec_b64, get_cur_llm_b64, _, _, _, cur_uia_text, _ = self._capture_obs(limit=80)
                    if plan_completes_task:
                        check_gate, fms = self.gate_next_step(
                            effective_goal,
                            prev_dec_b64,
                            cur_dec_b64,
                            done_steps,
                            [],
                            cur_uia_text,
                            prev_expectation=last_expectation,
                        )
                        last_gate = check_gate
                        self._tel(type="state", last_verify=f"Done={check_gate['done_prob']:.2f} exp={check_gate['exp_prob']:.2f} ({fms:.0f}ms)")
                        self._tel(
                            type="timeline",
                            stage="VERIFY",
                            detail=f"Check done={check_gate['done_prob']:.2f} exp_met={check_gate['exp_prob']:.2f}",
                            outcome="PASS" if check_gate["is_task_done"] else "NOT_DONE",
                            latency_ms=fms,
                        )
                        if check_gate["is_task_done"]:
                            self._record_recent(user_prompt, "; ".join(done_steps[-3:]) or "done")
                            return {
                                "route": kind,
                                "goal": plan_goal or user_prompt,
                                "status": "done",
                                "triage": triage,
                                "plan_calls": plan_calls,
                                "horizons": horizon_rounds,
                                "replans": replans,
                                "steps_executed": executed_records,
                                "final_gate": check_gate,
                                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                            }
                        need_img = bool(check_gate.get("needs_screenshot", True))
                        gate_reason = (
                            f"Decision verifier did NOT mark goal done yet "
                            f"(done={check_gate['done_prob']:.2f}, exp_met={check_gate['exp_prob']:.2f}). "
                            f"Keep working until the goal is visibly completed."
                        )
                    else:
                        need_img, need_p, nms = self._ask_needs_screenshot(
                            effective_goal,
                            cur_dec_b64,
                            cur_uia_text,
                            reason=f"next horizon after: {last_expectation or handoff_note}",
                        )
                        self._tel(type="timeline", stage="VERIFY", detail=f"Horizon img={'YES' if need_img else 'SKIP'} (p={need_p:.2f})", outcome="OK", latency_ms=nms)
                        gate_reason = "Previous steps had completes_task=false."

                if horizon_rounds >= self._cfg.max_horizons or total_executed >= self._cfg.max_total_steps:
                    self._tel(
                        type="timeline",
                        stage="SYS",
                        detail=f"Reached horizon/step limit ({horizon_rounds}/{self._cfg.max_horizons}, steps={total_executed})",
                        outcome="WARN",
                    )
                    break

                horizon_rounds += 1
                self._trace(
                    "PLAN_EVENT",
                    stage=f"HORIZON ({horizon_rounds})",
                    detail=gate_reason,
                    done_steps=list(done_steps),
                    step_outputs=list(step_outputs[-4:]),
                    handoff_note=handoff_note,
                    sent_screenshot=bool(need_img),
                )
                horizon_img = get_cur_llm_b64() if need_img else ""
                _, c_title, c_proc = _get_foreground_window_info(self._overlay_hwnd)
                win_line = f"Active window: '{c_title}' ({c_proc})\n" if c_title else ""
                note_line = f"Previous horizon note: {handoff_note}\n" if handoff_note else ""
                exp_line = f"Last step expectation: {last_expectation}\n" if last_expectation else ""
                notes_tail = ("\nRecent tool outputs:\n" + "\n".join(step_outputs[-4:])) if step_outputs else ""
                next_ctx = (
                    f"Task goal: {effective_goal}\n"
                    f"Steps completed so far: {'; '.join(done_steps) or 'none'}\n"
                    f"{exp_line}{note_line}{win_line}{notes_tail}\n"
                    f"{gate_reason} Inspect this updated state & UIA controls, "
                    f"emit the NEXT steps with explicit `goal` (use report_result if user asked for info/recommendations, "
                    f"and set completes_task=true once finished).\n\n{cur_uia_text}"
                )
                if plan_stream is not None:
                    plan_stream.cancel()
                    plan_stream.join(timeout=1.0)
                plan_calls += 1
                current_label = "Plan"
                plan_stream = self._start_plan_stream(PLAN_SYSTEM_PROMPT, next_ctx, horizon_img, max_tokens=512)
                plan_completes_task, handoff_note, _, _ = self._await_stream_steps(
                    plan_stream, remaining, _aborted, horizon_round=horizon_rounds, label=current_label
                )
                if plan_stream.finished and plan_stream.end_meta.get("goal"):
                    plan_goal = str(plan_stream.end_meta["goal"]).strip()
                    effective_goal = (
                        f"{user_prompt} | Goal: {plan_goal}"
                        if plan_goal.lower() not in user_prompt.lower()
                        else plan_goal
                    )
                prev_dec_b64 = cur_dec_b64
                if not remaining and plan_stream.finished:
                    consecutive_empty += 1
                    if consecutive_empty >= 2:
                        break
                else:
                    consecutive_empty = 0
                continue

            self._record_recent(user_prompt, "; ".join(done_steps[-3:]) or "unverified")
            return {
                "route": kind,
                "goal": plan_goal or user_prompt,
                "status": "done" if (last_gate and last_gate.get("is_task_done")) else "finished_unverified",
                "triage": triage,
                "plan_calls": plan_calls,
                "horizons": horizon_rounds,
                "replans": replans,
                "steps_executed": executed_records,
                "final_gate": last_gate,
                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
            }
        finally:
            if plan_stream is not None:
                plan_stream.cancel()
                plan_stream.join(timeout=1.0)
            if ledger is not None:
                try:
                    ledger.db.close()
                except Exception:
                    pass
            self._set_working(False)


class HybridEngine:
    """Async worker wrapper plugging HybridOrchestrator into main.py HUD/voice/TUI."""

    def __init__(
        self,
        cfg: HybridConfig,
        on_event: Callable[[str, str], None],
        executor: Optional[DesktopActionExecutor] = None,
        scanner: Optional[UIAScanner] = None,
        logger: Optional[SessionLogger] = None,
        verifier: Optional[DecisionVerifier] = None,
        on_working_changed: Optional[Callable[[bool], None]] = None,
        on_telemetry: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._cfg = cfg
        self._on_event = on_event
        self._logger = logger
        self._on_telemetry = on_telemetry
        self._orch = HybridOrchestrator(
            cfg,
            executor=executor,
            scanner=scanner,
            logger=logger,
            verifier=verifier,
            on_telemetry=on_telemetry,
            on_action_log=lambda a: self._emit("action_log", a),
            on_working_changed=on_working_changed,
        )
        self._active = False
        self._req_epoch = 0
        self._stop_event = threading.Event()
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._thread: Optional[threading.Thread] = None

    @property
    def active_provider(self) -> str:
        return self._cfg.llm_provider

    @property
    def active_provider_short(self) -> str:
        if self._cfg.llm_provider == "tokenharbor" and self._cfg.tokenharbor_api_key:
            return "TH"
        if self._cfg.llm_provider == "openrouter" and self._cfg.openrouter_api_key:
            return "OR"
        if self._cfg.llm_provider == "orca" and self._cfg.orca_api_key:
            return "Orca"
        if self._cfg.llm_provider == "groq" and self._cfg.groq_api_key:
            return "Groq"
        return "Gem"

    @property
    def active_label(self) -> str:
        return f"hybrid:{self._orch.active_llm_model} ({self.active_provider_short})"

    @property
    def effort_level(self) -> str:
        return normalize_thinking_level(self._cfg.effort)

    def _emit(self, kind: str, payload: str = "") -> None:
        if self._logger is not None and kind not in ("qwen_metric",):
            self._logger.log(f"HYBRID_{kind.upper()}", payload)
        try:
            self._on_event(kind, payload)
        except Exception:
            pass

    def _tel(self, **ev: Any) -> None:
        if self._on_telemetry is not None:
            try:
                self._on_telemetry(ev)
            except Exception:
                pass

    def _emit_metric(self, latency_ms: Optional[float] = None) -> None:
        if self._cfg.llm_provider == "tokenharbor" and self._cfg.tokenharbor_api_key:
            prov = "TH"
        elif self._cfg.llm_provider == "openrouter" and self._cfg.openrouter_api_key:
            prov = "OR"
        elif self._cfg.llm_provider == "orca" and self._cfg.orca_api_key:
            prov = "Orca"
        elif self._cfg.llm_provider == "groq" and self._cfg.groq_api_key:
            prov = "Groq"
        else:
            prov = "Gemini"
        eff = self.effort_level
        lat = f" · {latency_ms / 1000.0:.2f}s" if latency_ms is not None else ""
        self._emit("qwen_metric", f"· Hybrid ({prov}) · {eff}{lat}")

    def activate(self) -> None:
        self._active = True
        self._stop_event.clear()
        self._orch.warmup()
        if self._orch._scanner is not None:
            self._orch._scanner.start()
        if not self._thread or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker_loop, daemon=True, name="hybrid-engine")
            self._thread.start()
        self._emit("status", "ready")
        self._emit_metric()

    def deactivate(self) -> None:
        self._active = False
        self._req_epoch += 1
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def stop(self) -> None:
        self.deactivate()
        self._stop_event.set()
        self._queue.put((self._req_epoch, ""))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._orch.close()

    def set_provider(self, provider: str, model_id: Optional[str] = None) -> str:
        low = str(provider or "").strip().lower()
        if low in ("tokenharbor", "th", "token_harbor", "th_ds", "ds_th", "deepseek-v4.1-flash:free"):
            if self._cfg.tokenharbor_api_key:
                norm = "tokenharbor"
                self._cfg.tokenharbor_llm_model = model_id or TOKENHARBOR_PLANNER_MODELS[0]
            else:
                norm = "gemini"
        elif low in ("openrouter", "or", "intellect", "intellect4", "intellect-4", "prime"):
            if self._cfg.openrouter_api_key:
                norm = "openrouter"
                self._cfg.openrouter_llm_model = model_id or OPENROUTER_PLANNER_MODELS[0]
            else:
                norm = "gemini"
        elif low in ("orca", "orcarouter", "orca_ds", "orca_glm", "ds", "glm"):
            if self._cfg.orca_api_key:
                norm = "orca"
                if model_id:
                    self._cfg.orca_llm_model = model_id
                elif low in ("orca_glm", "glm"):
                    self._cfg.orca_llm_model = ORCA_PLANNER_MODELS[1]
                elif low in ("orca_ds", "ds"):
                    self._cfg.orca_llm_model = ORCA_PLANNER_MODELS[0]
            else:
                norm = "gemini"
        elif low == "groq" and self._cfg.groq_api_key:
            norm = "groq"
        else:
            norm = "gemini"
        self._cfg.llm_provider = norm
        if self._logger is not None:
            self._logger.log("HYBRID_PROVIDER", f"{norm}:{self._orch.active_llm_model}")
        self._tel(type="state", model=self.active_label)
        self._tel(type="timeline", stage="CFG", detail=f"Hybrid planner -> {self.active_label}", outcome="INFO")
        if self._active:
            self._emit_metric()
        return self.active_label

    def set_effort(self, level: str) -> str:
        norm = normalize_thinking_level(level)
        self._cfg.effort = norm
        if self._logger is not None:
            self._logger.log("HYBRID_EFFORT", norm)
        self._tel(type="state", effort=norm)
        self._tel(type="timeline", stage="CFG", detail=f"Hybrid effort -> {norm}", outcome="INFO")
        if self._active:
            self._emit_metric()
        return norm

    def set_user_typing(self, typing: bool) -> None:
        self._orch.set_user_typing(typing)

    def set_overlay_hwnd(self, hwnd: int) -> None:
        self._orch.set_overlay_hwnd(hwnd)

    def send_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or not self._active:
            return
        self._req_epoch += 1
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._emit("user_text", cleaned)
        self._emit("status", "thinking")
        self._queue.put((self._req_epoch, cleaned))

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                epoch, text = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if self._stop_event.is_set() or not text or epoch != self._req_epoch or not self._active:
                continue
            streamed_any = [False]

            def _on_delta(chunk: str) -> None:
                if chunk and epoch == self._req_epoch and self._active:
                    streamed_any[0] = True
                    self._emit("ai_transcript", chunk)

            try:
                res = self._orch.run_task(
                    text,
                    should_abort=lambda: (
                        self._stop_event.is_set() or not self._active or epoch != self._req_epoch
                    ),
                    on_text_delta=_on_delta,
                )
                if epoch != self._req_epoch or not self._active:
                    continue
                route = res.get("route")
                if route == "conversation" or res.get("reply"):
                    if not streamed_any[0]:
                        self._emit("ai_transcript", res.get("reply") or "")
                    self._emit("turn_complete", "")
                elif res.get("status") in ("aborted", "blocked"):
                    self._emit("error", res.get("error") or "Actions paused")
                elif res.get("status") == "max_replans_reached":
                    self._emit("ai_transcript", "Stopped after max replan attempts.")
                    self._emit("turn_complete", "")
                self._emit_metric(latency_ms=res.get("total_ms"))
                self._emit("status", "ready")
            except Exception as exc:
                if epoch == self._req_epoch and self._active:
                    self._emit("error", str(exc))
                    self._emit("status", "ready")


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Hybrid Decision + Planner benchmark/runner")
    parser.add_argument("--provider", choices=("orca", "openrouter", "gemini", "groq"), default="orca")
    parser.add_argument("--orca-model", type=str, default=ORCA_PLANNER_MODELS[0], help="OrcaRouter planner model ID")
    parser.add_argument("--openrouter-model", type=str, default=OPENROUTER_PLANNER_MODELS[0], help="OpenRouter planner model ID")
    parser.add_argument("--decision-model", type=str, default="", help="Decision model (pplx, gemini, subq, or full ID)")
    parser.add_argument("--dry-run", action="store_true", help="Triage and plan without executing desktop actions")
    parser.add_argument("--bench", action="store_true", help="Run 3-route dry-run latency benchmark")
    parser.add_argument("--image", type=str, default="", help="Optional screenshot path for offline/headless test")
    parser.add_argument("--prompt", type=str, default="", help="Single prompt to test")
    args = parser.parse_args()

    _load_env_file(Path(__file__).resolve().parent / ".env")
    gkey = os.environ.get("GEMINI_API_KEY", "").strip()
    qkey = os.environ.get("GROQ_API_KEY", "").strip()
    okey = os.environ.get("ORCAROUTER_API_KEY", "").strip() or load_orcarouter_key_from_opencode()
    oc_or_key, oc_subq_key = load_decision_keys_from_opencode()
    or_dec_key = os.environ.get("OPENROUTER_API_KEY", "").strip() or oc_or_key
    skey = (os.environ.get("SUBQ_API_KEY") or os.environ.get("SUBQUADRATIC_API_KEY") or "").strip() or oc_subq_key
    if not gkey and not or_dec_key and not skey:
        raise SystemExit("Missing API keys in .env or opencode configs")

    eff_prov = args.provider
    if eff_prov == "orca" and not okey:
        eff_prov = "gemini"

    scanner = UIAScanner()
    scanner.start()
    toolbox = DesktopToolbox(workspace_dir=Path(__file__).resolve().parent)
    executor = DesktopActionExecutor(
        snap_lookup=scanner.find_nearest_match,
        point_lookup=scanner.find_element_at,
        name_lookup=scanner.find_by_name,
        id_lookup=scanner.get_by_id,
        toolbox=toolbox,
    )
    cfg = HybridConfig(
        gemini_api_key=gkey,
        groq_api_key=qkey,
        orca_api_key=okey,
        openrouter_api_key=or_dec_key,
        subq_api_key=skey,
        decision_model=args.decision_model,
        llm_provider=eff_prov,
        orca_llm_model=args.orca_model,
        openrouter_llm_model=args.openrouter_model,
        dry_run=bool(args.dry_run or args.bench),
    )
    orch = HybridOrchestrator(cfg, executor=executor, scanner=scanner)
    if args.image:
        orch.set_fallback_image(Image.open(args.image).convert("RGB"))
    elif args.bench or args.dry_run:
        try:
            orch.capture_frame()
        except Exception:
            # Headless/locked GDI session fallback for benchmarking API pipeline cleanly
            orch.set_fallback_image(Image.new("RGB", (800, 450), (24, 28, 38)))
    try:
        prompts = (
            [
                "Scroll down the page",
                "Open Brave, search youtube.com, and open the first video",
                "What app is currently open on my screen?",
            ]
            if args.bench
            else [args.prompt or "Scroll down the page"]
        )
        for p in prompts:
            res = orch.run_task(p)
            print(f"\n=== PROMPT: {p!r} ===")
            print(json.dumps(res, indent=2, ensure_ascii=True))
    finally:
        orch.close()
        scanner.stop()


if __name__ == "__main__":
    main()
