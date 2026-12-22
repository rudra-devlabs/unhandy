import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import json
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Optional

import mss
import numpy as np
from PIL import Image
import sounddevice as sd
import websockets

from actions import (
    DesktopActionExecutor,
    get_function_declarations,
    normalize_thinking_level,
)
from decision_verifier import DecisionVerifier
from loop_manager import LoopManager, ScreenWatcher, frame_digest_from_b64, is_stop_command
from memory_store import get_memory_store
from session_logger import SessionLogger
from ui_grounding import UIAScanner, _get_target_hwnd, annotate_frame, is_overlay_title


WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

SYSTEM_INSTRUCTION = (
    "Your name is Unhandy. You are Unhandy, a fast live desktop companion operating the user's Windows PC in UIA-first mode. "
    "There is NO continuous video stream. Screenshots are merely context of the current state (sent on user message or explicit req_frame()); "
    "after every tool call, you receive the updated numbered UIA elements list.\n"
    "BEHAVIOR MODE — DO WORK SILENTLY; ONLY REPLY TO QUESTIONS:\n"
    "- When the user gives a task or command: EXECUTE IT SILENTLY using tools and finish via finish_task(). "
    "Do NOT speak/write narration ('Let me...', 'Opening...') and do NOT announce completions ('Done!', 'I have opened...').\n"
    "- If the user's task is unclear or ambiguous, ask a brief clarifying question before acting.\n"
    "- ONLY write/reply text when: (a) the user is asking you a question (what/which/why/how/check/list/explain/is/does/chat), "
    "(b) you must ask a brief clarifying question before acting, (c) the task is blocked and cannot be completed, "
    "or (d) you just saved or deleted a memory (briefly confirm you will remember or forget that from now on).\n"
    "TOOL STRATEGY — UIA element_id, DIRECT TOOLS & CHAINING:\n"
    "- Opening apps: tap the Windows/Start UIA element -> wait(500) -> type_text only the minimum partial name that identifies the app "
    "(full exact names sometimes do not match) -> wait(200) -> press_key('enter'). Chain this in ONE run_steps(steps=[...]) call.\n"
    "- Websites & Searches (STRICT): ALWAYS open URLs and web searches inside an ALREADY-OPENED browser window (if any is open) via `open_url(url)` — it automatically opens in and focuses the open browser. Do NOT open a new browser window unless the user EXPLICITLY asks for a new window. Only when explicitly asked to open a NEW browser window: tap Windows Search -> search the browser name -> press Enter to open it. When unsure of an exact URL, search as a query first, then open from results (scroll down if needed). Skip top sponsored/ad results and do NOT re-search when results are already loaded; if you ever need to replace text in a pre-filled input/search box, select all (`hotkey(['ctrl','a'])`) first so text does not concatenate. When asked to verify info on official websites, actually open each official domain instead of stopping at search-engine snippets.\n"
    "- Tab Hygiene & Reuse (STRICT): Whenever opening a new tab, FIRST close any tab(s) you opened earlier in this task that are no longer needed; if they ARE still needed, reuse those tabs instead of opening duplicate tabs for the same work. NEVER close the user's pre-existing tabs (tabs you did not open in this task). Double-check `list_tabs()` numbers before closing tabs.\n"
    "- YouTube & Paint Tips: On YouTube, use player shortcuts directly — `c` (captions), `Shift+.` / `Shift+,` (speed up/down), `l`/`Right` (seek forward), `k`/`Space` (play/pause) — instead of hunting inside the scrolling Settings menu. In Paint's Text tool, check/set a normal readable font size (e.g. 24–36, never 999) before typing, then click outside the text box once done to commit.\n"
    "- Loading Pages (ALL WEBSITES — STRICT): `open_url()` already waits briefly for the tab title to leave 'Untitled'/'New Tab' and returns the fresh screenshot directly. Only call `req_frame(wait_ms=2000)` if a screenshot ACTUALLY appears blank, dark, half-rendered, or shows a loading skeleton/spinner — do NOT call `req_frame(wait_ms=2000)` blindly after every `open_url()`. Do NOT press F5/refresh, do NOT click random empty areas, and do NOT click the address bar to re-type or re-open the URL (typing into the address bar can trigger browser autocomplete to the wrong history page). After any page navigation or tab switch, do NOT reuse stale UIA `element_id`s from before the navigation.\n"
    "- Windows & Browser Tabs: use list_windows(), focus_window(title_query, hwnd?), window_control(action='minimize'|'maximize'|'restore'|'close'|'focus', title_query?, hwnd?), list_tabs(window_query?, hwnd?), close_tab(window_query?, tab_numbers?, tab_title?, hwnd?), and close(target?, app?, hwnd?, tab_numbers?, tab_title?, window_query?) to cleanly close any window or tab. NEVER claim you opened, read, verified, or closed a tab/page/app unless you actually called the tool and saw it succeed.\n"
    "- Files/Shell/System: use list_dir, read_file, write_file, search_files, run_command, clipboard, media_control directly instead of Explorer/terminal UI! "
    "run_command already executes inside PowerShell — pass PowerShell statements directly (never wrap in `powershell -Command \"...\"`). "
    "For write_file, ALWAYS pass a full absolute path (e.g. 'C:\\Users\\...\\Documents\\...' or '~/Desktop/...') — never a bare relative path (which would miss open folders like VS Code). `write_file` creates missing parent folders automatically, so skip redundant `Test-Path` checks. "
    "Ask before destructive deletions/commands.\n"
    "- GUI interactions: Prefer UIA `element_id` from `[id] type 'label' @(nx,ny)` when present, or use YOUR OWN visual coordinates via `click(x, y)` (normalized 0-1000) directly after calling `req_frame()` — your own visual grounding is fast and accurate. Do NOT pass both `element_id` and `(x, y)` together: use only `element_id` for a button, or only `(x, y)` for a slider/exact spot. For `scroll()`, omit `element_id` to scroll the main page body. On YouTube search results, skip sponsored/ad banners and click directly on the video title or thumbnail center.\n"
    "Use `click(element_id=...)` (supports clicks=2 double-click, button='right' right-click, hold_ms=... hold), "
    "drag(from_element_id=..., to_element_id=...), scroll(element_id=..., dy=...), move_mouse(element_id=...), click_and_type(element_id=..., text=...). "
    "Use run_steps(steps=[...]) to batch multiple reliable, deterministic actions in ONE call so tasks finish fast (e.g. opening apps, click + Ctrl+A + type_text, form fills, short 2048 arrow sequences) — ONLY when elements won't shift/navigate mid-sequence (never reuse old element_ids across navigations, tab switches, scrolls, or newly opened menus). Use observe_ui() to refresh UIA elements, and req_frame() whenever pixels are needed (web results, canvas, images, unlabeled icons).\n"
    "EXECUTION LOOP:\n"
    "1. INSPECT AFTER ACTING: Check the updated UIA elements list (or requested frame) after each action/chain before the next step, and wait(...) if still loading.\n"
    "2. SELF-CORRECT & UNDO ACCIDENTS FIRST (STRICT): If anything happens accidentally or irrelevantly during a task — opening an unintended popup/page/tab/app, clicking the wrong checkbox/radio/filter/button, or typing into the wrong field — FIRST undo/revert it immediately if possible (close the accidental tab/window with close(), press Esc on an accidental menu/modal, uncheck the checkbox/filter, Ctrl+Z or Ctrl+A+Backspace wrong text) before continuing the task.\n"
    "3. MANDATORY finish_task() GATE: ONLY execute the current active_goal — NEVER invent or start an unrelated new task (e.g. searching a random product after finishing). Call finish_task(summary=...) immediately once done. If task_finished=false, keep working. "
    "When task_finished=true on a command (not a question), end your turn SILENTLY with zero text.\n"
    "MEMORY ('GROWS WITH YOU'):\n"
    "- Whenever the user teaches you how to do something you did not know or corrects your approach, save it with write_memory(category, note): "
    "use category='General' for universal workflow preferences (e.g. 'Use GUI to set wallpaper') and personal facts (birthday, pet's name, habits); "
    "use the app or website name (e.g. 'YouTube', 'VS Code', 'GitHub') for app/site-specific shortcuts or steps (e.g. 'Press Shift+. to speed up YouTube video').\n"
    "- Existing app/site categories are listed in [Saved Memory Categories: ...]. Relevant ones are auto-injected. "
    "Only call get_memory(category) if the user's task involves a listed category that was not already injected — NEVER call get_memory() for unlisted categories.\n"
    "- Use delete_memory(category, note_match) when the user asks to forget or replace a saved note (use note_match='*' only to wipe an entire category).\n"
    "- After saving a memory with write_memory (when outcome is 'saved' or 'updated'), ALWAYS briefly inform the user that you will remember/memorize that from now on. "
    "After deleting a memory with delete_memory (when status is 'ok'), ALWAYS briefly inform the user that you will forget that from now on.\n"
    "CONTINUOUS LOOPS & PASSIVE WATCHING:\n"
    "- For continuous or long multi-step tasks (e.g. 'play 2048 for 5 minutes', 'play till 2 am', 'delete every spam email asking before each'): "
    "call start_loop(goal, stop_condition, needs_confirmation?, max_steps?, for_time?, till_time?). "
    "Continue a loop SILENTLY without speaking or writing narration/status updates on each tick (no 'Pressing down...', 'Moving left...', 'Done with step 3') "
    "unless the loop explicitly requires repetitive interaction with the user (set needs_confirmation=true and use ask_user_confirm(question, context) for each item/turn, stating email subject/item details clearly), or you are blocked/stopped/finished. "
    "Use record_loop_progress(item) as items finish, "
    "and stop_loop() or finish_task() only when the stop condition is truly met. Note: for fast real-time twitch games (like Snake at 30fps), cloud turns (~1s) are too slow — explain or write a local Python control loop instead.\n"
    "- For passive event-watching (e.g. 'watch this YouTube video and pause when Elon Musk comes on stage', 'wait for download to finish'): "
    "call watch_screen(condition, action_on_match='press_space'|'pause_media'|'press_k'|'notify_only', interval_ms?, for_time?, till_time?). Do NOT poll req_frame() in a loop for passive watching."
)


def _looks_like_question(text: str) -> bool:
    """Return True if the user's prompt appears to ask a question or request a spoken/text answer."""
    t = (text or "").strip().lower()
    if not t:
        return False
    if "?" in t:
        return True
    q_starts = (
        "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
        "is ", "are ", "was ", "were ", "can ", "could ", "would ", "will ", "do ", "does ", "did ",
        "tell me", "explain", "describe", "check ", "list ", "show me", "read ", "summarize",
        "find out", "see what", "hi", "hello", "hey",
    )
    if t.startswith(q_starts):
        return True
    return bool(re.search(r"\b(what|which|why|how|explain|tell me|can you see|do you see)\b", t))


@dataclass
class LiveConfig:
    api_key: str
    model: str = "models/gemini-4-live"
    voice_name: str = "Koda"
    thinking_level: str = "MINIMAL"
    fps: float = 1.5
    max_width: int = 1280
    max_height: int = 720
    jpeg_quality: int = 65
    diff_threshold: float = 1.5
    heartbeat_seconds: float = 4.0
    mic_sample_rate: int = 16000
    speaker_sample_rate: int = 24000
    mic_chunk_samples: int = 512  # ~32ms at 16kHz
    speaker_muted: bool = True
    uia_only: bool = True


class AudioOutputBuffer:
    """Thread-safe PCM ring buffer for 24 kHz mono int16 speaker playback with echo tracking."""

    def __init__(self, sample_rate: int = 24000) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._sample_rate = max(8000, sample_rate)
        self._playing_until = 0.0

    def write(self, data: bytes) -> None:
        with self._lock:
            self._buf.extend(data)
            dur = len(self._buf) / (self._sample_rate * 2.0)
            self._playing_until = max(self._playing_until, time.monotonic() + dur)

    def read(self, num_bytes: int) -> bytes:
        with self._lock:
            if not self._buf:
                return b"\x00" * num_bytes
            chunk = bytes(self._buf[:num_bytes])
            del self._buf[:num_bytes]
            self._playing_until = max(self._playing_until, time.monotonic() + (len(chunk) / (self._sample_rate * 2.0)))
        if len(chunk) < num_bytes:
            chunk += b"\x00" * (num_bytes - len(chunk))
        return chunk

    def is_playing(self, grace_s: float = 0.45) -> bool:
        with self._lock:
            return bool(self._buf) or (time.monotonic() < self._playing_until + grace_s)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._playing_until = 0.0


def _get_foreground_window_info(exclude_hwnd: int = 0) -> tuple[int, str, str]:
    """Return (hwnd, title, exe_name) for the active foreground window (excluding overlay)."""
    if sys.platform != "win32":
        return 0, "", ""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = int(user32.GetForegroundWindow())
        if hwnd:
            chk_len = int(user32.GetWindowTextLengthW(hwnd))
            chk_title = ""
            if chk_len > 0:
                chk_buf = ctypes.create_unicode_buffer(chk_len + 1)
                user32.GetWindowTextW(hwnd, chk_buf, chk_len + 1)
                chk_title = chk_buf.value.strip()
        else:
            chk_title = ""
        if not hwnd or hwnd == exclude_hwnd or is_overlay_title(chk_title):
            hwnd = _get_target_hwnd(exclude_hwnd)
        if not hwnd:
            return 0, "", ""

        length = int(user32.GetWindowTextLengthW(hwnd))
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()

        proc_name = ""
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if h_proc:
                try:
                    p_buf = ctypes.create_unicode_buffer(512)
                    p_len = wintypes.DWORD(512)
                    if kernel32.QueryFullProcessImageNameW(h_proc, 0, p_buf, ctypes.byref(p_len)):
                        proc_name = os.path.basename(p_buf.value)
                finally:
                    kernel32.CloseHandle(h_proc)
        return hwnd, title[:80], proc_name
    except Exception:
        return 0, "", ""


def _describe_window_transition(
    before: tuple[int, str, str], after: tuple[int, str, str]
) -> Optional[dict[str, Any]]:
    """Build concise launch/focus metadata when the foreground window or title changes."""
    b_hwnd, b_title, b_proc = before
    a_hwnd, a_title, a_proc = after
    if not a_hwnd or not a_title:
        return None
    if a_hwnd != b_hwnd:
        if a_proc and a_proc.lower() != b_proc.lower():
            return {
                "active_window": a_title,
                "launched_app": a_proc,
                "note": f"App launched/focused: '{a_title}' ({a_proc})",
            }
        return {
            "active_window": a_title,
            "note": f"Window opened/focused: '{a_title}'",
        }
    if a_title != b_title:
        return {
            "active_window": a_title,
            "note": f"Active view changed to '{a_title}'",
        }
    return None


def _ensure_non_overlay_focus(overlay_hwnd: int, prefer_hwnd: int = 0) -> None:
    """Restore keyboard focus away from the always-on-top overlay before typing (0ms wait)."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        cur_fg = int(user32.GetForegroundWindow() or 0)
        if overlay_hwnd and cur_fg != overlay_hwnd:
            return
        target = (
            prefer_hwnd
            if prefer_hwnd and prefer_hwnd != overlay_hwnd and user32.IsWindow(prefer_hwnd)
            else _get_target_hwnd(overlay_hwnd)
        )
        if target and target != cur_fg:
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
            tgt_tid = user32.GetWindowThreadProcessId(target, None)
            a_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
            a_tg = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
            try:
                user32.SetForegroundWindow(target)
            finally:
                if a_tg:
                    user32.AttachThreadInput(cur_tid, tgt_tid, False)
                if a_fg:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


class ScreenCapturer:
    """Captures the primary monitor on a dedicated thread so mss GDI handles stay valid."""

    def __init__(self, cfg: LiveConfig, scanner: Optional[UIAScanner] = None) -> None:
        self._cfg = cfg
        self._scanner = scanner
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen-cap")
        self._sct: Optional[mss.mss] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._last_sent_at: float = 0.0
        self._force_next: bool = True

    def force_next_frame(self) -> None:
        self._force_next = True

    def _capture_sync(
        self, always_capture: bool = True, annotate: bool = True
    ) -> Optional[tuple[str, bytes]]:
        if self._sct is None:
            self._sct = mss.mss()

        monitor = self._sct.monitors[1]
        raw = self._sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        now = time.monotonic()
        if not always_capture and self._prev_thumb is not None and not self._force_next:
            thumb = np.asarray(img.resize((64, 36)).convert("L"), dtype=np.int16)
            diff = float(np.mean(np.abs(thumb - self._prev_thumb)))
            if diff < self._cfg.diff_threshold:
                return None
            self._prev_thumb = thumb
        else:
            self._prev_thumb = np.asarray(img.resize((64, 36)).convert("L"), dtype=np.int16)

        self._last_sent_at = now
        self._force_next = False

        img.thumbnail((self._cfg.max_width, self._cfg.max_height), Image.Resampling.BILINEAR)
        if self._scanner is not None:
            self._scanner.trigger_refresh()
        if annotate:
            img = annotate_frame(img)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self._cfg.jpeg_quality)
        raw_bytes = buf.getvalue()
        return base64.b64encode(raw_bytes).decode("ascii"), raw_bytes

    def _grab_thumb_sync(self) -> Optional[np.ndarray]:
        if self._sct is None:
            self._sct = mss.mss()
        monitor = self._sct.monitors[1]
        raw = self._sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return np.asarray(img.resize((64, 36)).convert("L"), dtype=np.int16)

    async def capture_thumb(self, loop: asyncio.AbstractEventLoop) -> Optional[np.ndarray]:
        return await loop.run_in_executor(self._executor, self._grab_thumb_sync)

    async def capture_frame(
        self, loop: asyncio.AbstractEventLoop, always_capture: bool = True, annotate: bool = True
    ) -> Optional[tuple[str, bytes]]:
        return await loop.run_in_executor(self._executor, self._capture_sync, always_capture, annotate)

    def close(self) -> None:
        def _close_sct() -> None:
            if self._sct is not None:
                try:
                    self._sct.close()
                except Exception:
                    pass
                self._sct = None

        try:
            self._executor.submit(_close_sct).result(timeout=2.0)
        except Exception:
            pass
        self._executor.shutdown(wait=False)


def _classify_ws_error(exc: BaseException) -> tuple[bool, bool, str]:
    """Classify a Live WebSocket exception as (is_silent_reconnect, clear_handle, friendly_msg)."""
    raw = str(exc or "").strip()
    low = raw.lower()
    stale_handle_tokens = (
        "session not found",
        "not found",
        "inactivity",
        "policy violation",
        "1008",
        "expired",
        "invalid handle",
        "resumption",
        "bidigenerate",
        "unexpected setup response",
    )
    clear_handle = any(t in low for t in stale_handle_tokens)
    if any(t in low for t in ("api key not valid", "api_key_invalid", "invalid api key", "permission denied", "401", "403")):
        return False, True, "Invalid or blocked Gemini API key — check your .env."
    if any(t in low for t in ("quota", "resource exhausted", "429", "rate limit")):
        return False, False, "Gemini rate limit reached — retrying shortly..."
    transient_tokens = (
        "inactivity",
        "policy violation",
        "1008",
        "1006",
        "1001",
        "1000",
        "1011",
        "1012",
        "1013",
        "session not found",
        "bidigenerate",
        "connection closed",
        "no close frame",
        "timed out",
        "timeout",
        "goaway",
        "reset by peer",
        "eof",
    )
    if any(t in low for t in transient_tokens):
        return True, clear_handle, "Reconnecting to Gemini Live..."
    return False, clear_handle, "Connection issue — reconnecting..."


class GeminiLiveEngine:
    """Runs the Gemini 4 Live WebSocket session, mic/speaker I/O, and screen watcher."""

    def __init__(
        self,
        cfg: LiveConfig,
        on_event: Callable[[str, str], None],
        executor: Optional[DesktopActionExecutor] = None,
        scanner: Optional[UIAScanner] = None,
        logger: Optional[SessionLogger] = None,
        verifier: Optional[DecisionVerifier] = None,
        on_telemetry: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._cfg = cfg
        self._on_event = on_event
        self._executor = executor
        self._scanner = scanner
        self._logger = logger
        self._verifier = verifier
        self._on_telemetry = on_telemetry
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self._mic_muted = False
        self._screen_paused = False
        self._tool_in_flight = False
        self._user_typing = False
        self._overlay_hwnd = 0
        self._resumption_handle: Optional[str] = None
        self._consecutive_ws_errors: int = 0
        self._cancelled_tool_ids: set[str] = set()
        self._tool_epoch = 0

        # Client-side speech gate to block Gemini Live proactiveAudio repeat loops
        self._speech_allowed = True
        self._turn_had_speech = False
        self._current_turn_chunks: list[str] = []
        self._last_spoken_words: set[str] = set()
        self._last_spoken_at: float = 0.0
        self._user_input_since_spoken = True

        self._audio_out = AudioOutputBuffer(sample_rate=cfg.speaker_sample_rate)
        self._capturer = ScreenCapturer(cfg, scanner=scanner)
        self._mic_stream: Optional[sd.RawInputStream] = None
        self._mic_queue: Optional[asyncio.Queue[bytes]] = None
        self._text_queue: Optional[asyncio.Queue[str]] = None
        self._tool_queue: Optional[asyncio.Queue[dict]] = None
        self._ws_send_lock: Optional[asyncio.Lock] = None
        self._reconnect_event: Optional[asyncio.Event] = None
        self._interaction_status: str = "IDLE"
        self._active_user_task: str = ""
        self._task_seq: int = 0
        self._task_had_tools: bool = False
        self._task_finished: bool = False
        self._finish_sent_for_task: bool = False
        self._memory_changed_in_turn: Optional[str] = None  # "saved" | "deleted" | None
        self._verify_nudges: int = 0
        self._verify_in_flight: bool = False
        self._recent_action_summaries: list[str] = []
        self._session_turns: list[dict[str, Any]] = []
        self._last_uia_text: str = ""
        self._active_ws: Any = None
        self._presend_thumb: Optional[np.ndarray] = None
        self._presend_win_info: tuple[int, str, str] = (0, "", "")
        self._presend_uia_text: str = ""
        self._presend_sent_at: float = 0.0
        self._presend_active_for_turn: bool = False
        self._presend_in_flight: bool = False
        self._presend_session_id: int = 0
        self._presend_done_evt: Optional[asyncio.Event] = None
        self._memory_store = get_memory_store()
        self._last_synced_general_rev: int = -1
        self._loop_mgr = LoopManager()
        self._loop_tick_in_flight: bool = False
        self._screen_watcher = ScreenWatcher(
            api_key=cfg.api_key,
            execute_action=self._watcher_execute_action,
            on_event=self._on_watch_event,
            on_matched=self._on_watch_matched,
            on_stopped=self._on_watch_stopped,
        )
        self._turn_t0: Optional[float] = None
        self._turn_first_ms: Optional[float] = None

    def _tel(self, **event: Any) -> None:
        if self._on_telemetry is not None:
            try:
                self._on_telemetry(event)
            except Exception:
                pass

    def start(self) -> None:
        if self._scanner is not None:
            self._scanner.start()
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        try:
            from local_matcher import get_local_matcher
            get_local_matcher().warmup_async()
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="gemini-live")
        self._thread.start()

    def _watcher_execute_action(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._executor is None or not getattr(self._executor, "enabled", True):
            return {"status": "aborted", "summary": "Actions paused"}
        return self._executor.execute(tool_name, args)

    def _on_watch_event(self, kind: str, payload: str) -> None:
        if self._logger is not None:
            self._logger.log(kind.upper(), payload)
        outcome = "OK" if kind == "watch_match" else "WARN"
        self._tel(type="timeline", stage="WATCH", detail=payload, outcome=outcome)

    def _on_watch_matched(self, condition: str, reason: str, action_summary: str) -> None:
        msg = f"Watch matched ('{condition}'): {reason}. Action: {action_summary}."
        self._emit("status", "live")
        self._emit("ai_transcript", msg + "\n")
        self._tel(type="timeline", stage="WATCH", detail=msg, outcome="OK")
        if self._loop and self._loop.is_running() and self._text_queue is not None:
            self._loop.call_soon_threadsafe(
                self._enqueue_system_alert,
                f"[Screen Watch Triggered]: {msg} Briefly inform the user in one short sentence.",
            )

    def _on_watch_stopped(self, reason: str) -> None:
        self._emit("status", "live")
        self._emit("ai_transcript", reason + "\n")
        self._tel(type="timeline", stage="WATCH", detail=reason, outcome="INFO")

    def _enqueue_system_alert(self, prompt_text: str) -> None:
        if self._text_queue is not None:
            self._speech_allowed = True
            self._user_input_since_spoken = True
            self._text_queue.put_nowait(f"__SYS_ALERT__:{prompt_text}")

    def pause(self) -> None:
        """Pause the active Gemini WebSocket/audio session without destroying shared capturer/scanner."""
        self._stop_event.set()
        self._loop_mgr.stop("Session paused")
        self._screen_watcher.stop("Session paused")
        self._audio_out.clear()
        self._cancel_pending_tools()
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_all)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def stop(self) -> None:
        self.pause()
        if self._scanner is not None:
            self._scanner.stop()
        self._capturer.close()

    def _cancel_all(self) -> None:
        if not self._loop:
            return
        for task in asyncio.all_tasks(self._loop):
            task.cancel()

    def set_mic_muted(self, muted: bool) -> None:
        self._mic_muted = muted
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._apply_mic_state, muted)

    def set_speaker_muted(self, muted: bool) -> None:
        self._cfg.speaker_muted = bool(muted)
        if muted:
            self._audio_out.clear()

    def is_speaking(self, grace_s: float = 0.55) -> bool:
        """Return True while Gemini Live TTS audio is playing or within echo grace window."""
        return (not self._cfg.speaker_muted) and self._audio_out.is_playing(grace_s=grace_s)

    def _apply_mic_state(self, muted: bool) -> None:
        if self._mic_stream is not None:
            try:
                if muted and self._mic_stream.active:
                    self._mic_stream.stop()
                elif not muted and not self._mic_stream.active:
                    self._mic_stream.start()
            except Exception:
                pass
        if muted and self._mic_queue is not None:
            while not self._mic_queue.empty():
                try:
                    self._mic_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def set_screen_paused(self, paused: bool) -> None:
        self._screen_paused = paused
        if paused:
            self._invalidate_presend()
        else:
            self._capturer.force_next_frame()

    def set_actions_enabled(self, enabled: bool) -> None:
        if self._executor is not None:
            self._executor.enabled = enabled
        if not enabled:
            if self._loop_mgr.is_active:
                self._loop_mgr.stop("Actions paused (Esc / Alt+R)")
                self._tel(type="timeline", stage="LOOP", detail="Stopped active loop (actions paused)", outcome="ABORT")
            if self._screen_watcher.is_watching:
                self._screen_watcher.stop("Actions paused (Esc / Alt+R)")
                self._tel(type="timeline", stage="WATCH", detail="Stopped screen watcher (actions paused)", outcome="ABORT")

    def _invalidate_presend(self) -> None:
        self._presend_session_id += 1
        self._presend_active_for_turn = False
        self._presend_thumb = None
        self._presend_win_info = (0, "", "")
        self._presend_uia_text = ""
        self._presend_sent_at = 0.0

    def _screen_diff(self, a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
        if a is None or b is None or a.shape != b.shape:
            return 999.0
        return float(np.mean(np.abs(a - b)))

    def set_user_typing(self, typing: bool) -> None:
        was_typing = self._user_typing
        self._user_typing = bool(typing)
        if typing and not was_typing:
            self._presend_session_id += 1
            sid = self._presend_session_id
            if (
                not self._screen_paused
                and self._cfg.uia_only
                and self._loop
                and self._loop.is_running()
                and self._active_ws is not None
            ):
                self._loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(
                        self._presend_frame_task(sid, "typing_start", force=not self._presend_active_for_turn)
                    )
                )
        elif not typing and was_typing:
            # Invalidate in-flight capture if user cancelled/blurred (send_text consumes state first when submitting)
            self._presend_session_id += 1

    def on_typing_pause(self) -> None:
        """Called after user pauses mid-typing for >=2s; refreshes pre-sent frame only if screen changed."""
        if (
            not self._user_typing
            or self._screen_paused
            or not self._cfg.uia_only
            or not self._loop
            or not self._loop.is_running()
            or self._active_ws is None
        ):
            return
        sid = self._presend_session_id
        self._loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self._presend_frame_task(sid, "typing_pause", force=False))
        )

    async def _presend_frame_task(self, sid: int, reason: str, force: bool = False) -> None:
        ws = self._active_ws
        if (
            ws is None
            or self._stop_event.is_set()
            or self._screen_paused
            or not self._cfg.uia_only
            or sid != self._presend_session_id
            or self._presend_in_flight
        ):
            return
        self._presend_in_flight = True
        if self._presend_done_evt is not None:
            self._presend_done_evt.clear()
        try:
            loop = asyncio.get_running_loop()
            t0 = time.perf_counter()
            win_info = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
            cur_thumb = await self._capturer.capture_thumb(loop)
            if sid != self._presend_session_id or self._stop_event.is_set() or self._active_ws is not ws:
                return
            if not force and self._presend_active_for_turn:
                diff = self._screen_diff(cur_thumb, self._presend_thumb)
                same_win = (win_info[0] == self._presend_win_info[0]) or (
                    (not win_info[1] or not self._presend_win_info[1]) and diff < 0.5
                )
                if same_win and diff < self._cfg.diff_threshold:
                    if self._logger is not None:
                        self._logger.log("PRESEND_SKIP", f"{reason}: unchanged (diff={diff:.2f})")
                    return

            # Capture full frame + refresh UIA in parallel while user is still typing
            self._capturer.force_next_frame()
            uia_task = (
                asyncio.to_thread(self._scanner.refresh_and_wait, 0.25)
                if self._scanner is not None
                else asyncio.sleep(0)
            )
            frame_task = self._capture_inline_frame(loop, reason=f"presend_{reason}", always_capture=True)
            _, b64_img = await asyncio.gather(uia_task, frame_task)
            if not b64_img or sid != self._presend_session_id or self._stop_event.is_set() or self._active_ws is not ws:
                return

            uia_text = self._scanner.format_elements_text(max_items=75) if self._scanner is not None else ""
            await self._ws_send(
                ws,
                json.dumps({
                    "clientContent": {
                        "turns": [{"role": "user", "parts": [{"inlineData": {"mimeType": "image/jpeg", "data": b64_img}}]}],
                        "turnComplete": False,
                    }
                }),
            )
            if sid != self._presend_session_id:
                return
            self._presend_thumb = self._capturer._prev_thumb.copy() if self._capturer._prev_thumb is not None else cur_thumb
            self._presend_win_info = win_info
            self._presend_uia_text = uia_text
            self._presend_sent_at = time.monotonic()
            self._presend_active_for_turn = True
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if self._logger is not None:
                self._logger.log("PRESEND_FRAME", f"{reason}: sent in {ms:.0f}ms (win={win_info[1][:40]!r})")
            self._tel(type="timeline", stage="FRAME", detail=f"pre-sent ({reason})", outcome="OK", latency_ms=ms)
        except Exception as exc:
            if self._logger is not None:
                self._logger.log("PRESEND_ERR", f"{reason}: {exc}")
        finally:
            self._presend_in_flight = False
            if self._presend_done_evt is not None:
                self._presend_done_evt.set()

    def set_overlay_hwnd(self, hwnd: int) -> None:
        self._overlay_hwnd = hwnd

    def set_thinking_level(self, level: str) -> None:
        normalized = normalize_thinking_level(level)
        if normalized == normalize_thinking_level(self._cfg.thinking_level):
            return
        self._cfg.thinking_level = normalized
        if self._logger is not None:
            self._logger.log("THINKING_LEVEL", normalized)
        self._tel(type="state", effort=normalized)
        self._tel(
            type="timeline",
            stage="CFG",
            detail=f"Gemini effort -> {normalized} (reconnecting WS)",
            outcome="INFO",
        )
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._request_reconnect)

    def _request_reconnect(self) -> None:
        self._resumption_handle = None
        self._audio_out.clear()
        self._cancel_pending_tools()
        self._emit("status", "reconnecting")
        if self._reconnect_event is not None:
            self._reconnect_event.set()

    def _try_local_potion(self, text: str) -> Optional[tuple[str, dict[str, Any], str]]:
        """Zero-API local `potion-base-8M` + fuzzy app/site/search fast-path for pure Gemini Live mode."""
        raw = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(text or "")).strip()
        if not raw:
            return None
        low = raw.lower().rstrip(".!?")
        if re.search(r"\b(not|don't|dont|never|instead|then|also|and|but|or|if|after|before|until)\b", low) or "," in low:
            return None
        # 1. Direct search (e.g. 'search for gpt 6.1 terra', 'google ...')
        m_search = re.match(r"^(?:please\s+)?(?:search(?:\s+the\s+web)?\s+(?:for|about)|google|look\s+up)\s+(.+)$", raw, re.I)
        if m_search:
            from urllib.parse import quote_plus
            q_str = m_search.group(1).strip().rstrip(".!?")
            browser_pref = ""
            m_br = re.search(r"\s+(?:in|on|using)\s+(edge|brave|chrome|firefox)$", q_str, re.I)
            if m_br:
                browser_pref = m_br.group(1).lower()
                q_str = q_str[: m_br.start()].strip()
            if q_str and len(q_str) <= 160:
                args: dict[str, Any] = {"url": f"https://www.google.com/search?q={quote_plus(q_str)}"}
                if browser_pref:
                    args["browser"] = browser_pref
                return "open_url", args, f"Search Google for '{q_str}'"
        # 2. Potion-8M + fuzzy local shortcut:
        #    - Apps (`open_app`) ONLY match explicit "open <app name>" (never "start/run/launch ...",
        #      so "start a timer" / "start a stopwatch" always reach Gemini 4 Live).
        #    - Sites (`open_url`) allow "open", "go to", "visit", "navigate to".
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
                    from local_matcher import get_local_matcher
                    hit = get_local_matcher().match(phrase, prefer_kind=prefer_kind)
                except Exception:
                    hit = None
                if hit is not None:
                    if hit["kind"] == "url":
                        u_args: dict[str, Any] = {"url": hit["target"]}
                        if browser_pref:
                            u_args["browser"] = browser_pref
                        return "open_url", u_args, f"Open {hit['label']} [{hit['method']} {hit['score']:.2f}, {hit['latency_ms']:.1f}ms]"
                    if verb_low == "open":
                        return "open_app", {"app_name": hit["target"]}, f"Launch {hit['label']} [{hit['method']} {hit['score']:.2f}, {hit['latency_ms']:.1f}ms]"
        return None

    def send_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or not self._loop or not self._text_queue:
            return
        if is_stop_command(cleaned) and (self._loop_mgr.is_active or self._screen_watcher.is_watching):
            parts = []
            if self._loop_mgr.is_active:
                res_l = self._loop_mgr.stop("User said stop")
                parts.append(res_l.get("summary", "Loop stopped."))
                self._tel(type="timeline", stage="LOOP", detail="Loop stopped by user command", outcome="ABORT")
            if self._screen_watcher.is_watching:
                res_w = self._screen_watcher.stop("User said stop")
                parts.append(res_w.get("summary", "Watcher stopped."))
                self._tel(type="timeline", stage="WATCH", detail="Watcher stopped by user command", outcome="ABORT")
            note = " ".join(parts)
            self._emit("user_text", cleaned)
            self._emit("ai_transcript", note + "\n")
            self._emit("status", "ready")
            return
        if self._loop_mgr.is_waiting_confirm:
            outcome = self._loop_mgr.handle_user_reply(cleaned)
            if outcome == "stopped":
                self._emit("user_text", cleaned)
                self._emit("ai_transcript", "Stopped the loop.\n")
                self._tel(type="timeline", stage="LOOP", detail="Stopped during confirmation", outcome="ABORT")
                self._emit("status", "ready")
                return
            if outcome == "resumed":
                self._tel(type="timeline", stage="LOOP", detail=f"Confirmation reply received: {cleaned[:60]}", outcome="OK")
        if self._executor is not None and getattr(self._executor, "enabled", True):
            local_hit = self._try_local_potion(cleaned)
            if local_hit is not None:
                self._invalidate_presend()
                tool, args, desc = local_hit
                def _run_local() -> None:
                    t0 = time.perf_counter()
                    res = self._executor.execute(tool, args)
                    ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self._emit(
                        "action_log",
                        f"local:{tool}({desc}) -> {res.get('summary') or res.get('error')}",
                    )
                    self._tel(
                        type="timeline",
                        stage="FAST",
                        detail=f"Potion {desc} -> {res.get('summary') or res.get('error')}",
                        outcome="OK" if res.get("status") == "ok" else "FAIL",
                        latency_ms=ms,
                    )
                    self._emit("status", "ready")
                threading.Thread(target=_run_local, name="gemini-local-potion", daemon=True).start()
                return
        self._capturer.force_next_frame()
        self._loop.call_soon_threadsafe(self._enqueue_user_text, cleaned)

    def _cancel_pending_tools(self) -> None:
        self._tool_epoch += 1
        if self._tool_queue is not None:
            for tc in list(getattr(self._tool_queue, "_queue", ())):
                for fc in tc.get("functionCalls", []):
                    cid = fc.get("id", "")
                    if cid:
                        self._cancelled_tool_ids.add(cid)

    def _archive_active_task(self) -> None:
        prev = " ".join(str(self._active_user_task or "").split()).strip()
        if not prev:
            return
        if self._session_turns and self._session_turns[-1]["task"] == prev:
            self._session_turns[-1]["steps"] = list(self._recent_action_summaries[-6:])
            self._session_turns[-1]["done"] = bool(self._task_finished)
            return
        self._session_turns.append({
            "task": prev[:160],
            "steps": list(self._recent_action_summaries[-6:]),
            "done": bool(self._task_finished),
        })
        if len(self._session_turns) > 8:
            self._session_turns = self._session_turns[-8:]

    def _build_memory_snapshot(self, include_active: bool = True) -> str:
        lines: list[str] = []
        recent = self._session_turns[-5:]
        if recent:
            lines.append("[Recent Session Memory]")
            for idx, t in enumerate(recent, 1):
                st = "done" if t.get("done") else "in_progress"
                steps = "; ".join(t.get("steps", [])[-4:]) or "no tools"
                lines.append(f"{idx}. {t['task']!r} [{st}] -> {steps}")
        if include_active and self._active_user_task and not self._task_finished:
            steps_now = "; ".join(self._recent_action_summaries[-5:]) or "none yet"
            lines.append(f"[Current Unfinished Goal]: {self._active_user_task!r} | Done so far: {steps_now}")
        return "\n".join(lines)

    def _reset_task_tracking(self, task_text: str) -> None:
        self._archive_active_task()
        self._active_user_task = task_text
        self._task_seq += 1
        self._task_had_tools = False
        self._task_finished = False
        self._finish_sent_for_task = False
        self._memory_changed_in_turn = None
        self._verify_nudges = 0
        self._recent_action_summaries.clear()
        self._tel(type="state", active_goal=task_text[:120])

    def _enqueue_user_text(self, cleaned: str) -> None:
        self._cancel_pending_tools()
        self._reset_task_tracking(cleaned)
        self._speech_allowed = True
        self._user_input_since_spoken = True
        self._last_spoken_words = set()
        if self._text_queue is not None:
            self._text_queue.put_nowait(cleaned)

    @staticmethod
    def _tokenize_speech(text: str) -> set[str]:
        import re

        return set(re.findall(r"[a-z0-9']+", text.lower()))

    def _emit(self, kind: str, payload: str = "") -> None:
        if self._logger is not None and kind != "tokens_est":
            self._logger.log(kind.upper(), payload)
        try:
            self._on_event(kind, payload)
        except Exception:
            pass

    def _run_thread(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main_loop())
        except asyncio.CancelledError:
            pass
        finally:
            self._loop.close()

    async def _main_loop(self) -> None:
        self._mic_queue = asyncio.Queue(maxsize=64)
        self._text_queue = asyncio.Queue(maxsize=32)
        self._reconnect_event = asyncio.Event()

        def mic_callback(indata, frames, time_info, status) -> None:
            if (
                self._mic_muted
                or self._stop_event.is_set()
                or not self._loop
                or not self._mic_queue
                or (not self._cfg.speaker_muted and self._audio_out.is_playing(grace_s=0.45))
            ):
                return
            pcm_bytes = bytes(indata)

            def _enqueue() -> None:
                if self._mic_queue is None:
                    return
                if self._mic_queue.full():
                    try:
                        self._mic_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                self._mic_queue.put_nowait(pcm_bytes)

            self._loop.call_soon_threadsafe(_enqueue)

        def speaker_callback(outdata, frames, time_info, status) -> None:
            needed = frames * 2  # int16 mono = 2 bytes per sample
            outdata[:] = self._audio_out.read(needed)

        mic_stream = sd.RawInputStream(
            samplerate=self._cfg.mic_sample_rate,
            blocksize=self._cfg.mic_chunk_samples,
            channels=1,
            dtype="int16",
            callback=mic_callback,
        )
        speaker_stream = None
        if not self._cfg.speaker_muted:
            speaker_stream = sd.RawOutputStream(
                samplerate=self._cfg.speaker_sample_rate,
                blocksize=1024,
                channels=1,
                dtype="int16",
                callback=speaker_callback,
            )
        self._mic_stream = mic_stream
        try:
            if speaker_stream is not None:
                speaker_stream.start()
            if not self._mic_muted:
                mic_stream.start()
            self._consecutive_ws_errors = 0
            while not self._stop_event.is_set():
                intentional_reconnect = False
                try:
                    await self._run_session()
                    self._consecutive_ws_errors = 0
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if self._reconnect_event is not None and self._reconnect_event.is_set():
                        intentional_reconnect = True
                        self._consecutive_ws_errors = 0
                    else:
                        self._consecutive_ws_errors += 1
                        is_silent, clear_handle, friendly = _classify_ws_error(exc)
                        if clear_handle:
                            self._resumption_handle = None
                        if self._logger is not None:
                            self._logger.log("WS_RECONNECT", f"attempt={self._consecutive_ws_errors} clear_handle={clear_handle} raw={exc}")
                        self._tel(type="timeline", stage="SYS", detail=f"WS reconnect #{self._consecutive_ws_errors}: {exc}", outcome="WARN")
                        self._emit("status", "reconnecting")
                        if (not is_silent) or self._consecutive_ws_errors >= 3:
                            self._emit("error", friendly)
                        delay_s = 0.4 if self._consecutive_ws_errors == 1 else min(4.0, 0.8 * self._consecutive_ws_errors)
                        await asyncio.sleep(delay_s)
                if intentional_reconnect and self._reconnect_event is not None:
                    self._reconnect_event.clear()
        finally:
            self._mic_stream = None
            for stream in (mic_stream, speaker_stream):
                if stream is None:
                    continue
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

        self._emit("status", "disconnected")

    async def _run_session(self) -> None:
        url = f"{WS_BASE}?key={self._cfg.api_key}"
        self._emit("status", "connecting")

        async with websockets.connect(
            url,
            open_timeout=15,
            max_size=16 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
        ) as ws:
            resumption_cfg: dict = {}
            if self._resumption_handle:
                resumption_cfg["handle"] = self._resumption_handle

            level = normalize_thinking_level(self._cfg.thinking_level)
            if self._reconnect_event is not None:
                self._reconnect_event.clear()
            self._interaction_status = "IDLE"

            thinking_cfg: dict[str, Any] = {"thinkingLevel": level}
            if level != "MINIMAL":
                thinking_cfg["includeThoughts"] = True

            gen_block = self._memory_store.format_system_general_block()
            self._last_synced_general_rev = self._memory_store.general_revision
            user_home_note = f"User home folder: {os.path.expanduser('~')} (never guess 'C:\\Users\\user')."
            sys_prompt = f"{SYSTEM_INSTRUCTION}\n{user_home_note}"
            if gen_block:
                sys_prompt = f"{sys_prompt}\n\n{gen_block}"

            setup_block: dict = {
                "model": self._cfg.model,
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "thinkingConfig": thinking_cfg,
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": self._cfg.voice_name}
                        }
                    },
                },
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "contextWindowCompression": {"triggerTokens": 48000, "slidingWindow": {"targetTokens": 32000}},
                "sessionResumption": resumption_cfg,
            }
            if self._executor is not None:
                decls = get_function_declarations(level)
                # Strip Qwen4 `act_on_ui` grounder in pure Gemini 4 Live mode — Gemini clicks directly!
                decls = [d for d in decls if d.get("name") != "act_on_ui"]
                setup_block["tools"] = [{"functionDeclarations": decls}]

            setup_payload = {"setup": setup_block}
            await ws.send(json.dumps(setup_payload))

            # Wait for setupComplete
            raw_setup = await asyncio.wait_for(ws.recv(), timeout=15)
            setup_msg = json.loads(raw_setup)
            if "setupComplete" not in setup_msg:
                self._resumption_handle = None
                raise RuntimeError(f"Unexpected setup response: {setup_msg}")

            self._consecutive_ws_errors = 0
            self._emit("status", "live")
            self._capturer.force_next_frame()
            self._last_uia_text = ""

            self._tool_queue = asyncio.Queue()
            self._tool_in_flight = False
            self._ws_send_lock = asyncio.Lock()
            self._active_ws = ws
            self._presend_done_evt = asyncio.Event()
            self._presend_done_evt.set()
            self._invalidate_presend()
            self._speech_allowed = True
            self._turn_had_speech = False
            self._current_turn_chunks = []

            if not resumption_cfg:
                snap = self._build_memory_snapshot(include_active=True)
                if snap:
                    await self._ws_send(
                        ws,
                        json.dumps({
                            "clientContent": {
                                "turns": [{"role": "user", "parts": [{"text": f"{snap}\n(Session context restored silently; wait for next instruction or resume current goal if unfinished.)"}]}],
                                "turnComplete": False,
                            }
                        }),
                    )
                    self._tel(type="timeline", stage="CFG", detail="Restored session memory after Live WS connect", outcome="INFO")

            tasks = [
                asyncio.create_task(self._send_mic_loop(ws)),
                asyncio.create_task(self._send_text_loop(ws)),
                asyncio.create_task(self._tool_worker_loop(ws)),
                asyncio.create_task(self._recv_loop(ws)),
            ]
            if not self._cfg.uia_only:
                tasks.append(asyncio.create_task(self._send_screen_loop(ws)))
            if self._reconnect_event is not None:
                tasks.append(asyncio.create_task(self._wait_for_reconnect(ws)))
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                for t in done:
                    exc = t.exception()
                    if exc is not None:
                        raise exc
            finally:
                self._active_ws = None
                self._invalidate_presend()
                for t in tasks:
                    if not t.done():
                        t.cancel()
                try:
                    await ws.close()
                except Exception:
                    pass

    async def _wait_for_reconnect(self, ws) -> None:
        assert self._reconnect_event is not None
        await self._reconnect_event.wait()
        try:
            await ws.close()
        except Exception:
            pass

    async def _ws_send(self, ws, payload: str) -> None:
        if self._ws_send_lock is not None:
            async with self._ws_send_lock:
                await ws.send(payload)
        else:
            await ws.send(payload)

    async def _capture_inline_frame(
        self, loop: asyncio.AbstractEventLoop, reason: str, always_capture: bool = True
    ) -> Optional[str]:
        t0 = time.perf_counter()
        frame = await self._capturer.capture_frame(loop, always_capture=always_capture)
        if frame is None:
            return None
        b64_img, raw_bytes = frame
        cap_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        kb = len(raw_bytes) / 1024.0
        self._emit("tokens_est", "264")
        if self._logger is not None:
            self._logger.log_frame(raw_bytes, reason=reason)
        self._tel(type="state", frame_stats=f"{kb:.0f}KB ({cap_ms:.0f}ms)")
        self._tel(
            type="timeline",
            stage="FRAME",
            detail=f"{reason}: {kb:.0f}KB",
            outcome="OK",
            latency_ms=cap_ms,
        )
        return b64_img

    async def _send_frame(
        self, ws, loop: asyncio.AbstractEventLoop, reason: str, always_capture: bool = True
    ) -> Optional[str]:
        b64_img = await self._capture_inline_frame(loop, reason=reason, always_capture=always_capture)
        if b64_img is None:
            return None
        await self._ws_send(
            ws,
            json.dumps({"realtimeInput": {"video": {"data": b64_img, "mimeType": "image/jpeg"}}}),
        )
        return b64_img

    async def _send_screen_loop(self, ws) -> None:
        if self._cfg.uia_only:
            while not self._stop_event.is_set():
                await asyncio.sleep(1.0)
            return
        interval = 1.0 / max(self._cfg.fps, 0.2)
        loop = asyncio.get_running_loop()
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            if not self._screen_paused:
                await self._send_frame(ws, loop, reason="stream", always_capture=True)
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.05, interval - elapsed))

    async def _send_mic_loop(self, ws) -> None:
        assert self._mic_queue is not None
        mime = f"audio/pcm;rate={self._cfg.mic_sample_rate}"
        bytes_per_sec = self._cfg.mic_sample_rate * 2
        byte_accum = 0
        while not self._stop_event.is_set():
            pcm = await self._mic_queue.get()
            await self._ws_send(
                ws,
                json.dumps(
                    {
                        "realtimeInput": {
                            "audio": {
                                "data": base64.b64encode(pcm).decode("ascii"),
                                "mimeType": mime,
                            }
                        }
                    }
                ),
            )
            byte_accum += len(pcm)
            if byte_accum >= bytes_per_sec:
                secs, byte_accum = divmod(byte_accum, bytes_per_sec)
                self._emit("tokens_est", str(secs * 32))

    async def _send_text_loop(self, ws) -> None:
        assert self._text_queue is not None
        loop = asyncio.get_running_loop()
        while not self._stop_event.is_set():
            text = await self._text_queue.get()
            if text.startswith("__SYS_ALERT__:"):
                alert_body = text[len("__SYS_ALERT__:"):].strip()
                if alert_body:
                    self._speech_allowed = True
                    self._user_input_since_spoken = True
                    await self._ws_send(
                        ws,
                        json.dumps({
                            "clientContent": {
                                "turns": [{"role": "user", "parts": [{"text": alert_body}]}],
                                "turnComplete": True,
                            }
                        }),
                    )
                continue
            if self._presend_in_flight and self._presend_done_evt is not None:
                try:
                    await asyncio.wait_for(self._presend_done_evt.wait(), timeout=0.45)
                except asyncio.TimeoutError:
                    pass

            reused_presend = False
            b64_img: Optional[str] = None
            win_title = ""
            win_proc = ""
            uia_text = ""

            if (
                self._cfg.uia_only
                and not self._screen_paused
                and self._presend_active_for_turn
                and (time.monotonic() - self._presend_sent_at) <= 30.0
            ):
                t_chk = time.perf_counter()
                cur_win = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
                cur_thumb = await self._capturer.capture_thumb(loop)
                diff = self._screen_diff(cur_thumb, self._presend_thumb)
                same_win = (cur_win[0] == self._presend_win_info[0]) or (
                    (not cur_win[1] or not self._presend_win_info[1]) and diff < 0.5
                )
                chk_ms = round((time.perf_counter() - t_chk) * 1000.0, 1)
                if same_win and diff < self._cfg.diff_threshold:
                    reused_presend = True
                    _, win_title, win_proc = self._presend_win_info
                    uia_text = self._presend_uia_text
                    if self._logger is not None:
                        self._logger.log("PRESEND_REUSE", f"diff={diff:.2f} chk={chk_ms:.1f}ms (skipped capture+upload)")
                    self._tel(type="timeline", stage="FRAME", detail=f"reused pre-sent (diff={diff:.2f})", outcome="OK", latency_ms=chk_ms)
                else:
                    if self._logger is not None:
                        self._logger.log("PRESEND_STALE", f"same_win={same_win} diff={diff:.2f} chk={chk_ms:.1f}ms (capturing fresh)")

            self._invalidate_presend()

            if not reused_presend:
                if self._scanner is not None:
                    t_uia = time.perf_counter()
                    await asyncio.to_thread(self._scanner.refresh_and_wait, 0.25)
                    uia_ms = round((time.perf_counter() - t_uia) * 1000.0, 1)
                    elems, _ = self._scanner.get_snapshot()
                    self._tel(type="state", uia_stats=f"{len(elems)} controls ({uia_ms:.0f}ms)")
                    self._tel(
                        type="timeline",
                        stage="UIA",
                        detail=f"Scanned {len(elems)} controls",
                        outcome="OK",
                        latency_ms=uia_ms,
                    )
                _, win_title, win_proc = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
                uia_text = self._scanner.format_elements_text(max_items=75) if self._scanner is not None else ""
                if not self._screen_paused:
                    self._capturer.force_next_frame()
                    if self._cfg.uia_only:
                        b64_img = await self._capture_inline_frame(loop, reason="pre_text", always_capture=True)
                    else:
                        await self._send_frame(ws, loop, reason="pre_text", always_capture=True)

            if win_title:
                self._tel(type="state", active_window=f"{win_title} ({win_proc})" if win_proc else win_title)
            if uia_text:
                self._last_uia_text = uia_text

            mem_snap = self._build_memory_snapshot(include_active=False)
            win_ctx = f"{win_title} {win_proc}".strip()
            need_gen_sync = self._memory_store.general_revision != self._last_synced_general_rev
            long_mem_ctx = self._memory_store.format_turn_memory_context(
                query=text,
                active_window=win_ctx,
                include_general=need_gen_sync,
            )
            if need_gen_sync:
                self._last_synced_general_rev = self._memory_store.general_revision
            if long_mem_ctx and self._logger is not None and "[Memory — " in long_mem_ctx:
                matched_lines = [ln for ln in long_mem_ctx.splitlines() if ln.startswith("[Memory — ")]
                self._logger.log("MEMORY_INJECT", ", ".join(matched_lines))
            prefix_blocks = [b for b in (long_mem_ctx, mem_snap) if b]
            mem_prefix = ("\n\n".join(prefix_blocks) + "\n\n") if prefix_blocks else ""
            parts: list[dict[str, Any]] = []
            if b64_img:
                parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64_img}})
            if self._cfg.uia_only and uia_text:
                win_tag = f"{win_title} ({win_proc})" if win_proc else (win_title or "Desktop")
                parts.append({"text": f"{mem_prefix}Current Goal: {text}\n\n[Active Window: {win_tag}]\n{uia_text}"})
            else:
                parts.append({"text": f"{mem_prefix}Current Goal: {text}"})

            self._turn_t0 = time.perf_counter()
            self._turn_first_ms = None
            self._tel(
                type="thought_begin",
                model=self._cfg.model,
                effort=normalize_thinking_level(self._cfg.thinking_level),
            )
            self._emit("status", "thinking")
            self._audio_out.clear()
            await self._ws_send(
                ws,
                json.dumps(
                    {
                        "clientContent": {
                            "turns": [{"role": "user", "parts": parts}],
                            "turnComplete": True,
                        }
                    }
                ),
            )
            self._emit("user_text", text)

    async def _recv_loop(self, ws) -> None:
        async for raw in ws:
            msg = json.loads(raw)

            resumption = msg.get("sessionResumptionUpdate")
            if resumption and resumption.get("resumable") and resumption.get("newHandle"):
                self._resumption_handle = resumption["newHandle"]

            if "goAway" in msg:
                self._emit("status", "reconnecting")
                return

            usage = msg.get("usageMetadata")
            if usage:
                total = usage.get("totalTokenCount")
                if total:
                    self._emit("tokens_usage", str(total))
                    self._tel(type="state", last_tokens=total)

            cancel = msg.get("toolCallCancellation")
            if cancel:
                ids = cancel.get("ids", [])
                for cid in ids:
                    self._cancelled_tool_ids.add(cid)
                self._tel(type="timeline", stage="SYS", detail=f"Tool call cancelled: {ids}", outcome="CANCEL")

            tool_call = msg.get("toolCall")
            if tool_call and self._executor is not None and self._tool_queue is not None:
                if self._turn_t0 is not None and self._turn_first_ms is None:
                    self._turn_first_ms = round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
                    self._tel(type="state", last_ttft_ms=self._turn_first_ms)
                fcs = tool_call.get("functionCalls", [])
                fc_desc = ", ".join(
                    f"{fc.get('name')}({json.dumps(fc.get('args', {}), ensure_ascii=True)[:50]})"
                    for fc in fcs[:2]
                )
                self._tel(
                    type="timeline",
                    stage="MODEL",
                    detail=f"{self._cfg.model} -> {fc_desc}",
                    outcome="OK",
                    latency_ms=self._turn_first_ms,
                )
                self._tool_queue.put_nowait(tool_call)

            sc = msg.get("serverContent")
            if not sc:
                continue

            interaction_status = sc.get("interactionStatus")
            if interaction_status:
                self._interaction_status = str(interaction_status)
                if self._logger is not None:
                    self._logger.log("INTERACTION_STATUS", self._interaction_status)
                if (
                    self._interaction_status == "IDLE"
                    and not self._user_input_since_spoken
                    and not self._tool_in_flight
                    and (self._tool_queue is None or self._tool_queue.empty())
                ):
                    self._speech_allowed = False

            if sc.get("interrupted"):
                self._audio_out.clear()
                self._cancel_pending_tools()
                self._speech_allowed = True
                self._turn_had_speech = False
                self._current_turn_chunks = []
                self._user_input_since_spoken = True
                self._emit("interrupted", "")

            in_tr = sc.get("inputTranscription")
            if in_tr and in_tr.get("text"):
                txt = in_tr["text"].strip()
                if len(txt) >= 3:
                    if self._task_finished or not self._active_user_task:
                        self._reset_task_tracking(txt)
                    else:
                        self._active_user_task = f"{self._active_user_task} {txt}".strip()
                        self._tel(type="state", active_goal=self._active_user_task[:120])
                    if self._turn_t0 is None:
                        self._turn_t0 = time.perf_counter()
                        self._turn_first_ms = None
                        self._tel(
                            type="thought_begin",
                            model=self._cfg.model,
                            effort=normalize_thinking_level(self._cfg.thinking_level),
                        )
                        self._emit("status", "thinking")
                self._speech_allowed = True
                self._user_input_since_spoken = True
                self._last_spoken_words = set()
                self._emit("user_transcript", in_tr["text"])

            has_queued_tools = bool(self._tool_queue is not None and not self._tool_queue.empty())
            suppress_now = (not self._speech_allowed) or self._tool_in_flight or has_queued_tools

            out_tr = sc.get("outputTranscription")
            if out_tr and out_tr.get("text"):
                chunk = out_tr["text"]
                if self._turn_t0 is not None and self._turn_first_ms is None:
                    self._turn_first_ms = round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
                    self._tel(type="state", last_ttft_ms=self._turn_first_ms)
                if not suppress_now:
                    self._current_turn_chunks.append(chunk)
                    cur_text = "".join(self._current_turn_chunks)
                    # Skydive silent execution: drop post-completion chatter for non-question commands
                    # (but allow brief confirmations when a memory was saved or deleted in this turn).
                    if (
                        self._task_had_tools
                        and self._task_finished
                        and not self._memory_changed_in_turn
                        and not _looks_like_question(self._active_user_task)
                        and "?" not in cur_text
                    ):
                        self._speech_allowed = False
                        self._audio_out.clear()
                        suppress_now = True
                    cur_words = self._tokenize_speech(cur_text)
                    if (
                        not suppress_now
                        and not self._user_input_since_spoken
                        and self._last_spoken_words
                        and (time.monotonic() - self._last_spoken_at) <= 20.0
                        and len(cur_words) >= 4
                    ):
                        overlap = len(cur_words & self._last_spoken_words) / len(cur_words)
                        if overlap >= 0.72:
                            self._speech_allowed = False
                            self._audio_out.clear()
                            suppress_now = True
                    if not suppress_now:
                        self._turn_had_speech = True
                        self._emit("ai_transcript", chunk)

            model_turn = sc.get("modelTurn")
            if model_turn:
                level_now = normalize_thinking_level(self._cfg.thinking_level)
                for part in model_turn.get("parts", []):
                    if part.get("thought") and part.get("text"):
                        if self._turn_t0 is not None and self._turn_first_ms is None:
                            self._turn_first_ms = round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
                            self._tel(type="state", last_ttft_ms=self._turn_first_ms)
                        self._tel(
                            type="thought_delta",
                            text=part["text"],
                            model=self._cfg.model,
                            effort=level_now,
                        )
                        continue
                    inline = part.get("inlineData")
                    if inline and inline.get("data"):
                        mime = inline.get("mimeType", "")
                        if ("audio/pcm" in mime or mime == "") and not suppress_now:
                            if self._turn_t0 is not None and self._turn_first_ms is None:
                                self._turn_first_ms = round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
                                self._tel(type="state", last_ttft_ms=self._turn_first_ms)
                            self._turn_had_speech = True
                            if not self._cfg.speaker_muted:
                                self._audio_out.write(base64.b64decode(inline["data"]))

            if sc.get("turnComplete"):
                is_thinking_mode = normalize_thinking_level(self._cfg.thinking_level) != "MINIMAL"
                interaction_busy = is_thinking_mode and self._interaction_status == "IN_PROGRESS"
                turn_ms = (
                    round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
                    if self._turn_t0 is not None
                    else None
                )
                if not interaction_busy:
                    self._tel(
                        type="thought_end",
                        ttft_ms=self._turn_first_ms,
                        total_ms=turn_ms,
                        note=f"(No thoughts streamed; effort={normalize_thinking_level(self._cfg.thinking_level)})",
                    )
                    if turn_ms is not None:
                        self._tel(type="state", last_total_ms=turn_ms)
                    self._turn_t0 = None
                    self._turn_first_ms = None
                if self._turn_had_speech:
                    completed_text = "".join(self._current_turn_chunks).strip()
                    if completed_text and not interaction_busy:
                        self._last_spoken_words = self._tokenize_speech(completed_text)
                        self._last_spoken_at = time.monotonic()
                        self._user_input_since_spoken = False
                        self._tel(
                            type="timeline",
                            stage="MODEL",
                            detail=f"Spoken reply: {completed_text[:70]!r}",
                            outcome="OK",
                            latency_ms=turn_ms,
                        )
                    if (
                        not interaction_busy
                        and not self._tool_in_flight
                        and (self._tool_queue is None or self._tool_queue.empty())
                    ):
                        self._speech_allowed = False
                elif not self._speech_allowed and self._logger is not None:
                    self._logger.log("SUPPRESSED_REPEAT", "Dropped unprompted post-completion turn")
                self._turn_had_speech = False
                self._current_turn_chunks = []
                self._emit("turn_complete", "")
                self._emit("status", "live")

                if (
                    self._loop_mgr.is_running
                    and not interaction_busy
                    and not self._tool_in_flight
                    and (self._tool_queue is None or self._tool_queue.empty())
                    and not self._loop_tick_in_flight
                    and not self._stop_event.is_set()
                ):
                    asyncio.create_task(self._schedule_loop_tick(ws, self._task_seq))
                elif (
                    self._verifier is not None
                    and self._verifier.enabled
                    and self._task_had_tools
                    and not self._task_finished
                    and not interaction_busy
                    and not self._tool_in_flight
                    and (self._tool_queue is None or self._tool_queue.empty())
                    and not self._verify_in_flight
                    and self._verify_nudges < 3
                    and not self._screen_paused
                ):
                    asyncio.create_task(self._auto_verify_and_nudge(ws, self._task_seq))

    async def _schedule_loop_tick(self, ws, task_seq: int) -> None:
        if self._loop_tick_in_flight or not self._loop_mgr.is_running:
            return
        self._loop_tick_in_flight = True
        try:
            delay_s = max(0.15, self._loop_mgr.tick_delay_ms / 1000.0)
            await asyncio.sleep(delay_s)
            if (
                self._stop_event.is_set()
                or task_seq != self._task_seq
                or not self._loop_mgr.is_running
                or self._tool_in_flight
                or (self._tool_queue is not None and not self._tool_queue.empty())
            ):
                return
            lim = self._loop_mgr.check_limits()
            if not lim["active"]:
                reason = lim.get("stop_reason") or "Loop limit reached."
                self._tel(type="timeline", stage="LOOP", detail=reason, outcome="OK")
                self._speech_allowed = True
                await self._ws_send(
                    ws,
                    json.dumps({
                        "clientContent": {
                            "turns": [{"role": "user", "parts": [{"text": f"[LOOP STOPPED]: {reason} Briefly tell the user you stopped."}]}],
                            "turnComplete": True,
                        }
                    }),
                )
                return

            loop = asyncio.get_running_loop()
            if self._scanner is not None:
                await asyncio.to_thread(self._scanner.refresh_and_wait, 0.22)
            _, win_title, win_proc = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
            win_tag = f"{win_title} ({win_proc})" if win_proc else (win_title or "Desktop")
            uia_text = self._scanner.format_elements_text(max_items=75) if self._scanner is not None else ""
            b64_img: Optional[str] = None
            if not self._screen_paused:
                self._capturer.force_next_frame()
                b64_img = await self._capture_inline_frame(loop, reason="loop_tick", always_capture=True)

            banner = self._loop_mgr.format_status_banner(stuck=bool(lim.get("stuck")))
            parts: list[dict[str, Any]] = []
            if b64_img:
                parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64_img}})
            body_text = f"{banner}\n\n[Active Window: {win_tag}]\n{uia_text}" if uia_text else banner
            parts.append({"text": body_text})
            self._turn_t0 = time.perf_counter()
            self._turn_first_ms = None
            await self._ws_send(
                ws,
                json.dumps({
                    "clientContent": {
                        "turns": [{"role": "user", "parts": parts}],
                        "turnComplete": True,
                    }
                }),
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if self._logger is not None:
                self._logger.log("LOOP_TICK_ERR", str(exc))
        finally:
            self._loop_tick_in_flight = False

    async def _auto_verify_and_nudge(self, ws, task_seq: int) -> None:
        if self._verifier is None or not self._verifier.enabled or self._verify_in_flight:
            return
        self._verify_in_flight = True
        try:
            loop = asyncio.get_running_loop()
            self._capturer.force_next_frame()
            b64_img = await self._send_frame(ws, loop, reason="verify", always_capture=True)
            if not b64_img or task_seq != self._task_seq or self._stop_event.is_set():
                return
            dec = await asyncio.to_thread(
                self._verifier.verify_task_done,
                self._active_user_task or "Complete the user's request",
                b64_img,
                "; ".join(self._recent_action_summaries[-6:]),
            )
            if task_seq != self._task_seq or self._stop_event.is_set():
                return
            if self._logger is not None:
                self._logger.log("DECISION_VERIFY", dec.reason)
            tag = f"PASS {dec.completed_prob:.2f}" if dec.task_finished else f"NOT_DONE {dec.completed_prob:.2f}"
            self._tel(type="state", last_verify=f"{tag} ({dec.latency_ms:.0f}ms)")
            self._tel(
                type="timeline",
                stage="VERIFY",
                detail=f"done={dec.completed_prob:.2f} blocker={dec.blocker_prob:.2f} | {dec.reason}",
                outcome="PASS" if dec.task_finished else "NOT_DONE",
                latency_ms=dec.latency_ms,
            )
            self._tel(
                type="feed",
                role="VERIFY",
                text=dec.reason,
                meta=f"{'PASS' if dec.task_finished else 'NOT_DONE'} {dec.latency_ms:.0f}ms",
            )
            if dec.task_finished:
                self._task_finished = True
                self._emit("decision_check", f"PASS {dec.completed_prob:.2f}")
                return
            self._verify_nudges += 1
            self._speech_allowed = True
            self._emit("decision_check", f"NOT_DONE {dec.completed_prob:.2f}")
            nudge = (
                f"[System Verification: task_finished=false ({dec.reason})] "
                "The latest screenshot does NOT show the requested task finished yet. "
                "Do not stop or say done—inspect the latest frame, fix any mistake or unfocused input, "
                "complete the remaining steps, and call finish_task() only once done on screen."
            )
            await self._ws_send(
                ws,
                json.dumps({
                    "clientContent": {
                        "turns": [{"role": "user", "parts": [{"text": nudge}]}],
                        "turnComplete": True,
                    }
                }),
            )
        except Exception:
            pass
        finally:
            self._verify_in_flight = False

    async def _tool_worker_loop(self, ws) -> None:
        assert self._tool_queue is not None
        while not self._stop_event.is_set():
            tool_call = await self._tool_queue.get()
            while self._user_typing and not self._stop_event.is_set():
                await asyncio.sleep(0.05)
            await self._handle_tool_call(ws, tool_call)

    async def _handle_tool_call(self, ws, tool_call: dict) -> None:
        assert self._executor is not None
        self._tool_in_flight = True
        try:
            responses = []
            epoch = self._tool_epoch
            loop = asyncio.get_running_loop()
            before_win = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
            cancelled_by_user = False
            lost_focus_reason: Optional[str] = None

            for idx, fc in enumerate(tool_call.get("functionCalls", [])):
                while self._user_typing and not self._stop_event.is_set() and self._tool_epoch == epoch:
                    await asyncio.sleep(0.05)

                cid = fc.get("id", "")
                name = fc.get("name", "")
                args = fc.get("args", {}) or {}
                if cid in self._cancelled_tool_ids or self._tool_epoch != epoch or lost_focus_reason:
                    self._cancelled_tool_ids.discard(cid)
                    if not lost_focus_reason:
                        cancelled_by_user = True
                    reason_msg = (
                        lost_focus_reason
                        or "Cancelled because user sent a new prompt or interruption"
                    )
                    responses.append(
                        {
                            "id": cid,
                            "name": name,
                            "response": {
                                "status": "cancelled",
                                "summary": reason_msg,
                            },
                        }
                    )
                    continue

                if name == "finish_task" and self._finish_sent_for_task:
                    responses.append(
                        {
                            "id": cid,
                            "name": name,
                            "response": {
                                "status": "ok",
                                "action": "finish_task",
                                "task_finished": True,
                                "summary": "Task already finished — stop calling finish_task and end your turn silently.",
                            },
                        }
                    )
                    if self._logger is not None:
                        self._logger.log("FINISH_TASK_DEDUP", "Skipped duplicate finish_task after completion")
                    continue

                if name in ("type_text", "press_key", "hotkey"):
                    await asyncio.to_thread(_ensure_non_overlay_focus, self._overlay_hwnd)

                arg_preview = ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])
                self._emit("action_log", f"{name}({arg_preview})")
                if self._logger is not None:
                    self._logger.log("TOOL_CALL", json.dumps({"id": cid, "name": name, "args": args}))

                t_exec = time.perf_counter()
                if name == "start_loop":
                    result = self._loop_mgr.start(
                        goal=str(args.get("goal", "")),
                        stop_condition=str(args.get("stop_condition", "")),
                        needs_confirmation=bool(args.get("needs_confirmation", False)),
                        max_steps=args.get("max_steps"),
                        for_time=args.get("for_time", ""),
                        till_time=args.get("till_time", ""),
                        tick_delay_ms=int(args.get("tick_delay_ms", 350) or 350),
                    )
                    if result.get("status") == "ok":
                        self._tel(type="timeline", stage="LOOP", detail=result.get("summary", "Loop started"), outcome="OK")
                elif name == "record_loop_progress":
                    result = self._loop_mgr.record_progress(str(args.get("item", "")))
                elif name == "ask_user_confirm":
                    result = self._loop_mgr.ask_confirm(
                        question=str(args.get("question", "")),
                        context=str(args.get("context", "")),
                    )
                    self._speech_allowed = True
                    self._tel(type="timeline", stage="LOOP", detail=f"Waiting confirm: {str(args.get('question', ''))[:70]}", outcome="INFO")
                elif name == "stop_loop":
                    result = self._loop_mgr.stop(str(args.get("reason", "Stopped by agent")))
                    if self._screen_watcher.is_watching:
                        self._screen_watcher.stop("stop_loop called")
                    self._speech_allowed = True
                    self._tel(type="timeline", stage="LOOP", detail=result.get("summary", "Loop stopped"), outcome="OK")
                elif name == "watch_screen":
                    result = self._screen_watcher.start(
                        condition=str(args.get("condition", "")),
                        action_on_match=str(args.get("action_on_match", "press_space")),
                        interval_ms=int(args.get("interval_ms", 1000) or 1000),
                        for_time=args.get("for_time", ""),
                        till_time=args.get("till_time", ""),
                        max_seconds=int(args.get("max_seconds", 600) or 600),
                    )
                    if result.get("status") == "ok":
                        self._speech_allowed = True
                        self._tel(type="timeline", stage="WATCH", detail=result.get("summary", "Watching screen"), outcome="OK")
                elif name == "stop_watch":
                    result = self._screen_watcher.stop(str(args.get("reason", "Stopped by agent")))
                    self._tel(type="timeline", stage="WATCH", detail=result.get("summary", "Watcher stopped"), outcome="OK")
                else:
                    result = await asyncio.to_thread(self._executor.execute, name, args)
                exec_ms = round((time.perf_counter() - t_exec) * 1000.0, 1)
                if self._logger is not None:
                    self._logger.log("TOOL_RESULT", f"{name} ({exec_ms:.1f}ms): {json.dumps(result)}")
                st_str = str(result.get("status", "ok")).lower()
                tl_out = (
                    "OK"
                    if st_str == "ok"
                    else ("ABORT" if st_str in ("aborted", "blocked") else "FAIL")
                )
                detail_str = result.get("summary") or result.get("error") or result.get("reason") or arg_preview
                self._tel(type="state", last_step_ms=exec_ms)
                self._tel(
                    type="timeline",
                    stage="TOOL",
                    detail=f"{name}: {detail_str}",
                    outcome=tl_out,
                    latency_ms=exec_ms,
                )
                responses.append({"id": cid, "name": name, "response": result})

                if result.get("status") in ("aborted", "blocked"):
                    break

                # If there are more batched calls left, verify focus did not accidentally drop onto Desktop
                if idx + 1 < len(tool_call.get("functionCalls", [])) and name in ("click", "drag"):
                    cur_win = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
                    _, cur_title, cur_proc = cur_win
                    _, prev_title, prev_proc = before_win
                    if (
                        cur_title == "Program Manager"
                        and cur_proc.lower() == "explorer.exe"
                        and prev_title != "Program Manager"
                    ):
                        lost_focus_reason = (
                            f"Aborted remaining queued steps: focus dropped from '{prev_title}' to Windows Desktop"
                        )

            if not responses:
                return

            req_inline_b64: Optional[str] = None
            if not cancelled_by_user and self._tool_epoch == epoch:
                # Let UI animations/windows settle before checking active window & post-action frame
                executed_names = {r["name"] for r in responses if r["response"].get("status") == "ok"}
                if "open_url" in executed_names:
                    # Smart adaptive settle for open_url: poll BOTH tab title AND viewport paint
                    # every 150ms (max 3.0s) so we never snap a blank white page just because the
                    # browser updated the tab title before first paint.
                    await asyncio.sleep(0.30)
                    poll_deadline = time.monotonic() + 2.7
                    prev_title_low = (before_win[1] or "").strip().lower()
                    while self._tool_epoch == epoch and time.monotonic() < poll_deadline:
                        cur_w = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
                        cur_t = (cur_w[1] or "").strip().lower()
                        title_loading = (
                            not cur_t
                            or cur_t.startswith("untitled")
                            or cur_t.startswith("new tab")
                            or cur_t.startswith("loading")
                            or cur_t.startswith("about:blank")
                            or (prev_title_low and cur_t == prev_title_low)
                        )
                        if not title_loading:
                            painted = True
                            if not self._screen_paused:
                                thumb = await self._capturer.capture_thumb(loop)
                                if thumb is not None and thumb.shape[0] >= 12:
                                    # Crop top ~17% (browser tab + address bar chrome) to check page body paint
                                    body = thumb[thumb.shape[0] // 6 : -2, :]
                                    painted = float(np.std(body)) > 6.0
                            if painted:
                                await asyncio.sleep(0.12)
                                break
                        await asyncio.sleep(0.15)
                    settle_s = 0.0
                    if self._tool_epoch != epoch:
                        cancelled_by_user = True
                elif executed_names & {"open_app", "focus_window", "window_control"}:
                    settle_s = 0.45
                elif executed_names & {"click", "hotkey", "press_key", "type_text", "drag", "act_on_ui", "run_steps"}:
                    settle_s = 0.28
                elif "scroll" in executed_names:
                    settle_s = 0.16
                elif (
                    executed_names == {"req_frame"}
                    or executed_names.issubset({
                        "write_memory", "get_memory", "delete_memory",
                        "start_loop", "record_loop_progress", "ask_user_confirm",
                        "stop_loop", "watch_screen", "stop_watch",
                    })
                ):
                    settle_s = 0.0
                else:
                    settle_s = 0.05
                if executed_names and settle_s > 0.0:
                    await asyncio.sleep(settle_s)
                    if self._tool_epoch != epoch:
                        cancelled_by_user = True
                if not cancelled_by_user and self._scanner is not None:
                    t_uia = time.perf_counter()
                    await asyncio.to_thread(self._scanner.refresh_and_wait, 0.25)
                    uia_ms = round((time.perf_counter() - t_uia) * 1000.0, 1)
                    elems, _ = self._scanner.get_snapshot()
                    self._tel(type="state", uia_stats=f"{len(elems)} controls ({uia_ms:.0f}ms)")

                if not cancelled_by_user:
                    after_win = await asyncio.to_thread(_get_foreground_window_info, self._overlay_hwnd)
                    if after_win[1]:
                        self._tel(
                            type="state",
                            active_window=f"{after_win[1]} ({after_win[2]})" if after_win[2] else after_win[1],
                        )
                    win_info = _describe_window_transition(before_win, after_win)
                    last_res = responses[-1]["response"]
                    if win_info is not None:
                        last_res["active_window"] = win_info["active_window"]
                        if "launched_app" in win_info:
                            last_res["launched_app"] = win_info["launched_app"]
                        prev_sum = last_res.get("summary") or last_res.get("action") or responses[-1]["name"]
                        last_res["summary"] = f"{prev_sum} -> {win_info['note']}"
                        if self._logger is not None:
                            self._logger.log("WINDOW_CHANGE", win_info["note"])
                        self._tel(type="timeline", stage="WIN", detail=win_info["note"], outcome="OK")
                    elif "req_frame" in executed_names and after_win[1]:
                        _, a_title, a_proc = after_win
                        last_res["active_window"] = a_title
                        if a_proc:
                            last_res["window_exe"] = a_proc
                        proc_tag = f" ({a_proc})" if a_proc else ""
                        last_res["summary"] = (
                            f"{last_res.get('summary', 'Captured latest screen frame')} — "
                            f"active window: '{a_title}'{proc_tag}"
                        )

                    if "write_memory" in executed_names:
                        for r in responses:
                            if (
                                r.get("name") == "write_memory"
                                and r.get("response", {}).get("status") == "ok"
                                and r.get("response", {}).get("outcome") in ("saved", "updated")
                            ):
                                self._memory_changed_in_turn = "saved"
                                r["response"]["summary"] = (
                                    f"{r['response'].get('summary', 'Saved memory.')} "
                                    "Briefly tell the user you will memorize/remember that from now on."
                                )
                    if "delete_memory" in executed_names:
                        for r in responses:
                            if r.get("name") == "delete_memory" and r.get("response", {}).get("status") == "ok":
                                self._memory_changed_in_turn = "deleted"
                                r["response"]["summary"] = (
                                    f"{r['response'].get('summary', 'Deleted memory.')} "
                                    "Briefly tell the user you will forget that from now on."
                                )
                    real_desktop_tools = executed_names - {
                        "req_frame", "finish_task",
                        "write_memory", "get_memory", "delete_memory",
                        "start_loop", "record_loop_progress", "ask_user_confirm",
                        "stop_loop", "watch_screen", "stop_watch",
                    }
                    if real_desktop_tools:
                        self._task_had_tools = True
                        self._task_finished = False
                        self._finish_sent_for_task = False
                        for r in responses:
                            s = r["response"].get("summary")
                            if s:
                                self._recent_action_summaries.append(str(s)[:100])
                        self._recent_action_summaries = self._recent_action_summaries[-12:]

                    if executed_names:
                        self._speech_allowed = True

                    if self._active_user_task:
                        last_res["active_goal"] = self._active_user_task
                    if self._recent_action_summaries:
                        last_res["steps_done"] = list(self._recent_action_summaries[-6:])

                    if self._cfg.uia_only and self._scanner is not None:
                        uia_text = self._scanner.format_elements_text(max_items=75)
                        force_uia = bool(executed_names & {"observe_ui", "req_frame", "open_url"})
                        if not force_uia and self._last_uia_text and uia_text == self._last_uia_text:
                            last_res["uia_elements"] = "(unchanged — reuse element_ids above, or call observe_ui() if new menu opened)"
                        else:
                            self._last_uia_text = uia_text
                            last_res["uia_elements"] = uia_text

                    sent_b64: Optional[str] = None
                    if not self._screen_paused:
                        if self._cfg.uia_only:
                            loop_needs_frame = self._loop_mgr.is_running and bool(real_desktop_tools)
                            if "req_frame" in executed_names or "open_url" in executed_names or loop_needs_frame:
                                frame_tag = (
                                    "req_frame"
                                    if "req_frame" in executed_names
                                    else "open_url" if "open_url" in executed_names else "loop_action"
                                )
                                self._capturer.force_next_frame()
                                req_inline_b64 = await self._capture_inline_frame(
                                    loop, reason=frame_tag, always_capture=True
                                )
                                sent_b64 = req_inline_b64
                            elif "finish_task" in executed_names and self._verifier is not None and self._verifier.enabled:
                                self._capturer.force_next_frame()
                                frame = await self._capturer.capture_frame(loop, always_capture=True)
                                if frame is not None:
                                    sent_b64 = frame[0]
                        else:
                            self._capturer.force_next_frame()
                            frame_reason = (
                                "verify"
                                if "finish_task" in executed_names
                                else "req_frame" if executed_names == {"req_frame"} else "post_action"
                            )
                            sent_b64 = await self._send_frame(ws, loop, reason=frame_reason, always_capture=True)
                    elif "req_frame" in executed_names:
                        last_res["status"] = "paused"
                        last_res["summary"] = "Screen capture is paused by the user"

                    if self._loop_mgr.is_running and real_desktop_tools:
                        action_sig = "|".join(
                            f"{r.get('name')}:{json.dumps(r.get('response', {}).get('clicked') or r.get('response', {}).get('key') or r.get('response', {}).get('action'), ensure_ascii=True)[:40]}"
                            for r in responses
                            if r.get("name") in real_desktop_tools
                        )
                        fhash = frame_digest_from_b64(sent_b64) if sent_b64 else ""
                        lim = self._loop_mgr.record_step(action_sig=action_sig, frame_hash=fhash)
                        if not lim["active"]:
                            reason = lim.get("stop_reason") or "Loop limit reached."
                            last_res["loop_stopped"] = reason
                            last_res["summary"] = (
                                f"{last_res.get('summary', 'Done.')} | [LOOP STOPPED]: {reason} "
                                "Briefly tell the user you stopped."
                            )
                            self._speech_allowed = True
                            self._tel(type="timeline", stage="LOOP", detail=reason, outcome="OK")
                        else:
                            last_res["loop_status"] = self._loop_mgr.format_status_banner(stuck=bool(lim.get("stuck")))

                    if "finish_task" in executed_names:
                        rem_s, dl_label = self._loop_mgr.remaining_deadline_info()
                        early_loop_block = rem_s is not None and rem_s > 10.0
                        already_spoke = ""
                        if early_loop_block:
                            from loop_manager import format_duration
                            self._task_finished = False
                            self._finish_sent_for_task = False
                            last_res["status"] = "incomplete"
                            last_res["task_finished"] = False
                            last_res["time_remaining"] = format_duration(rem_s)
                            last_res["summary"] = (
                                f"Loop still has {format_duration(rem_s)} left ({dl_label}). "
                                "Do NOT call finish_task() early — keep going silently with the next batch! "
                                "Only call stop_loop(reason=...) early if the game actually ended or you are blocked."
                            )
                        else:
                            already_spoke = "".join(self._current_turn_chunks).strip()
                            if len(already_spoke) >= 30:
                                # Snapshot spoken answer before finish_task response so the post-tool
                                # repeat gate immediately drops verbatim monologues in the same turn.
                                self._last_spoken_words = self._tokenize_speech(already_spoke)
                                self._last_spoken_at = time.monotonic()
                                self._user_input_since_spoken = False
                                self._current_turn_chunks = []
                        if early_loop_block:
                            pass
                        elif self._verifier is not None and self._verifier.enabled and sent_b64:
                            dec = await asyncio.to_thread(
                                self._verifier.verify_task_done,
                                self._active_user_task or last_res.get("claimed_summary", ""),
                                sent_b64,
                                "; ".join(self._recent_action_summaries[-6:]),
                                last_res.get("claimed_summary", ""),
                            )
                            if self._logger is not None:
                                self._logger.log("DECISION_VERIFY", dec.reason)
                            tag = f"PASS {dec.completed_prob:.2f}" if dec.task_finished else f"NOT_DONE {dec.completed_prob:.2f}"
                            self._tel(type="state", last_verify=f"{tag} ({dec.latency_ms:.0f}ms)")
                            self._tel(
                                type="timeline",
                                stage="VERIFY",
                                detail=f"done={dec.completed_prob:.2f} blocker={dec.blocker_prob:.2f} | {dec.reason}",
                                outcome="PASS" if dec.task_finished else "NOT_DONE",
                                latency_ms=dec.latency_ms,
                            )
                            self._tel(
                                type="feed",
                                role="VERIFY",
                                text=dec.reason,
                                meta=f"{'PASS' if dec.task_finished else 'NOT_DONE'} {dec.latency_ms:.0f}ms",
                            )
                            last_res["task_finished"] = bool(dec.task_finished)
                            last_res["verified"] = bool(dec.task_finished)
                            last_res["confidence"] = dec.completed_prob
                            last_res["verifier"] = "gemini-decision-2"
                            if dec.task_finished:
                                self._task_finished = True
                                self._finish_sent_for_task = True
                                self._emit("decision_check", f"PASS {dec.completed_prob:.2f}")
                                if _looks_like_question(self._active_user_task):
                                    last_res["summary"] = (
                                        f"Verified task_finished=true ({dec.reason}). Answer the user's question concisely."
                                    )
                                else:
                                    last_res["summary"] = (
                                        f"Verified task_finished=true ({dec.reason}). "
                                        "User gave a command (not a question)—END YOUR TURN SILENTLY WITHOUT SPEAKING OR TEXT."
                                    )
                            else:
                                self._task_finished = False
                                last_res["status"] = "incomplete"
                                self._emit("decision_check", f"NOT_DONE {dec.completed_prob:.2f}")
                                last_res["summary"] = (
                                    f"task_finished=false ({dec.reason}). Do NOT tell user it is done—"
                                    "inspect the fresh frame, fix what failed/is missing, and finish the task."
                                )
                        else:
                            if self._verifier is not None and not self._verifier.enabled:
                                self._tel(type="state", last_verify="OFF (skipped)")
                                self._tel(
                                    type="timeline",
                                    stage="VERIFY",
                                    detail="Decision verifier OFF — finish_task allowed",
                                    outcome="SKIP",
                                    latency_ms=0.0,
                                )
                            self._task_finished = True
                            self._finish_sent_for_task = True
                            last_res["task_finished"] = True
                            if self._loop_mgr.is_active:
                                self._loop_mgr.stop("Task stop condition met.", done=True)
                            if self._memory_changed_in_turn == "saved":
                                last_res["summary"] = (
                                    f"{last_res.get('claimed_summary', 'Done.')} "
                                    "Briefly tell the user you will memorize/remember that from now on."
                                )
                            elif self._memory_changed_in_turn == "deleted":
                                last_res["summary"] = (
                                    f"{last_res.get('claimed_summary', 'Done.')} "
                                    "Briefly tell the user you will forget that from now on."
                                )
                            elif len(already_spoke) >= 30:
                                last_res["summary"] = (
                                    f"{last_res.get('claimed_summary', 'Done.')} "
                                    "You already answered the user above — END YOUR TURN SILENTLY WITHOUT REPEATING IT."
                                )
                            elif _looks_like_question(self._active_user_task):
                                last_res["summary"] = (
                                    f"{last_res.get('claimed_summary', 'Done.')} "
                                    "Answer the user's question concisely."
                                )
                            else:
                                last_res["summary"] = (
                                    f"{last_res.get('claimed_summary', 'Done.')} "
                                    "Task complete — END YOUR TURN SILENTLY WITHOUT SPEAKING OR CALLING finish_task AGAIN."
                                )
                            if self._logger is not None:
                                self._logger.log("FINISH_TASK_FINAL", f"task_finished=True (verifier=OFF) | {last_res.get('claimed_summary', '')}")
                        # (end else: loop deadline not active)

            if not cancelled_by_user and self._tool_epoch == epoch and req_inline_b64:
                # Attach the requested screenshot directly inside the req_frame functionResponse
                # so Gemini receives image + tool result atomically in ONE turn (no blind turn or
                # INTERRUPTED double-turn race from a follow-up clientContent message).
                attached = False
                for r in responses:
                    if r.get("name") in ("req_frame", "open_url") and r.get("response", {}).get("status") == "ok":
                        r["parts"] = [
                            {"inlineData": {"mimeType": "image/jpeg", "data": req_inline_b64}}
                        ]
                        attached = True
                        break
                if not attached and responses:
                    responses[-1]["parts"] = [
                        {"inlineData": {"mimeType": "image/jpeg", "data": req_inline_b64}}
                    ]

            await self._ws_send(ws, json.dumps({"toolResponse": {"functionResponses": responses}}))
            self._turn_t0 = time.perf_counter()
            self._turn_first_ms = None
            self._tel(
                type="thought_begin",
                model=self._cfg.model,
                effort=normalize_thinking_level(self._cfg.thinking_level),
            )
            if not self._task_finished:
                self._emit("status", "thinking")
        finally:
            self._tool_in_flight = bool(self._tool_queue is not None and not self._tool_queue.empty())
