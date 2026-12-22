"""Continuous task loop manager, time-bound limits, and out-of-band screen watcher for Unhandy.

Provides two clean primitives on top of Gemini 4 Live:
1. `LoopManager`: durable in-process loop state for multi-step / continuous tasks
   (e.g. "play 2048 till 2 am", "play for 5 minutes", "delete spam emails asking before each").
   Supports `max_steps`, `for_time`, `till_time`, per-item confirmation gates, and anti-stuck detection.
2. `ScreenWatcher`: passive background frame monitor using a fast stateless vision model
   (`models/gemini-3.5-flash-lite` by default) so watching a video or waiting for an event
   never bloats the main Gemini Live WebSocket context and reacts in <50ms once matched.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
import re
import threading
import time
from typing import Any, Callable, Optional

import httpx
import mss
import numpy as np
from PIL import Image


DEFAULT_WATCH_MODEL = os.environ.get("GEMINI_WATCH_MODEL", "models/gemini-3.5-flash-lite").strip() or "models/gemini-3.5-flash-lite"
MAX_DURATION_SEC = 12 * 3600  # 12 hour hard ceiling
DEFAULT_WATCH_MAX_SEC = 600   # 10 min default when no for_time / till_time specified

_STANDALONE_STOP_RE = re.compile(
    r"^(?:please\s+|ok(?:ay)?\s+|hey\s+|bro\s+)*"
    r"(?:stop(?:\s+(?:it|now|playing|watching|the\s+loop|loop|the\s+game|game|the\s+task|task|watcher))?|"
    r"cancel(?:\s+(?:the\s+)?(?:loop|task|watch|watcher))?|"
    r"abort(?:\s+(?:loop|task))?|halt|that'?s\s+enough|stop\s+everything)"
    r"[.!?]*$",
    re.IGNORECASE,
)


def is_stop_command(text: str) -> bool:
    """Return True for short standalone stop/cancel commands (not corrections like 'stop clicking X and click Y')."""
    t = " ".join(str(text or "").split()).strip()
    if not t or len(t) > 48:
        return False
    return bool(_STANDALONE_STOP_RE.match(t))


def parse_for_time(spec: Any) -> Optional[float]:
    """Parse a duration spec like '5 minutes', '1h 30m', '90s', '05:30', or 300 -> seconds."""
    if spec is None:
        return None
    if isinstance(spec, (int, float)):
        val = float(spec)
        return val if val > 0 else None
    raw = str(spec).strip().lower()
    if not raw:
        return None

    # Pure numeric string -> assume seconds if >= 1
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        val = float(raw)
        return val if val > 0 else None

    # Clock-style duration: HH:MM:SS or MM:SS
    m_col = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})", raw)
    if m_col:
        hrs = int(m_col.group(1) or 0)
        mins = int(m_col.group(2))
        secs = int(m_col.group(3))
        total = hrs * 3600 + mins * 60 + secs
        return float(total) if total > 0 else None

    # Compound human duration: "1h 30m", "5 minutes", "2.5 hrs", "45 sec", "2 mins 10s"
    raw_clean = re.sub(r"^(?:for|about|around)\s+", "", raw).strip()
    if raw_clean.startswith("-") or re.search(r"-\s*\d", raw_clean):
        return None
    pattern = re.compile(
        r"(\d+(?:\.\d+)?)\s*"
        r"(hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)\b"
    )
    matches = pattern.findall(raw_clean)
    if not matches:
        return None
    total_sec = 0.0
    for num_s, unit in matches:
        n = float(num_s)
        if unit.startswith("h"):
            total_sec += n * 3600.0
        elif unit.startswith("m"):
            total_sec += n * 60.0
        else:
            total_sec += n
    return total_sec if total_sec > 0 else None


def parse_till_time(spec: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse a wall-clock target like '2 am', '14:30', '2:15 PM', or '2026-12-23 02:00' into local datetime."""
    if spec is None:
        return None
    raw = str(spec).strip()
    if not raw:
        return None
    ref = now or datetime.now()
    cleaned = re.sub(r"^(?:till|until|by|at)\s+", "", raw, flags=re.IGNORECASE).strip()

    # Full ISO-like date+time
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt if dt > ref else None
        except ValueError:
            pass

    # Time of day: "2 am", "2:30pm", "14:00", "23:15:30"
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", cleaned, re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    second = int(m.group(3) or 0)
    ampm = (m.group(4) or "").replace(".", "").lower()

    if minute > 59 or second > 59:
        return None
    if ampm:
        if not (1 <= hour <= 12):
            return None
        if ampm == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if not (0 <= hour <= 23):
            return None

    target = ref.replace(hour=hour, minute=minute, second=second, microsecond=0)
    if target <= ref:
        target += timedelta(days=1)
    return target


def resolve_deadline(
    *,
    for_time: Any = "",
    till_time: Any = "",
    fallback_seconds: Optional[float] = None,
    now_dt: Optional[datetime] = None,
) -> tuple[Optional[float], str, Optional[str]]:
    """Compute `(deadline_epoch, human_label, error_msg)` from `for_time` and/or `till_time`."""
    ref_dt = now_dt or datetime.now()
    ref_epoch = time.time() if now_dt is None else ref_dt.timestamp()
    candidates: list[tuple[float, str]] = []

    if str(for_time or "").strip():
        dur = parse_for_time(for_time)
        if dur is None:
            return None, "", f"Could not parse for_time={for_time!r} (try e.g. '5 minutes', '1h 30m', '90s')."
        if dur > MAX_DURATION_SEC:
            dur = float(MAX_DURATION_SEC)
        target_dt = ref_dt + timedelta(seconds=dur)
        candidates.append((ref_epoch + dur, f"for {format_duration(dur)} (until {target_dt.strftime('%I:%M %p').lstrip('0')})"))

    if str(till_time or "").strip():
        target_dt = parse_till_time(till_time, now=ref_dt)
        if target_dt is None:
            return None, "", f"Could not parse till_time={till_time!r} (try e.g. '2 am', '14:30', '6:15 PM')."
        dur = (target_dt - ref_dt).total_seconds()
        if dur > MAX_DURATION_SEC:
            return None, "", f"till_time={till_time!r} is more than 12 hours away."
        candidates.append((ref_epoch + dur, f"until {target_dt.strftime('%I:%M %p').lstrip('0')}"))

    if not candidates and fallback_seconds is not None and fallback_seconds > 0:
        dur = min(float(fallback_seconds), float(MAX_DURATION_SEC))
        target_dt = ref_dt + timedelta(seconds=dur)
        candidates.append((ref_epoch + dur, f"for {format_duration(dur)} (until {target_dt.strftime('%I:%M %p').lstrip('0')})"))

    if not candidates:
        return None, "", None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][0], candidates[0][1], None


def format_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m" if m else f"{h}h"
    if m > 0:
        return f"{m}m {sec}s" if sec and m < 10 else f"{m}m"
    return f"{sec}s"


def frame_digest_from_b64(b64_jpeg: str) -> str:
    """Compute a fast perceptual-ish hash from a downsampled grayscale frame."""
    if not b64_jpeg:
        return ""
    try:
        raw = base64.b64decode(b64_jpeg)
        img = Image.open(io.BytesIO(raw)).convert("L").resize((16, 9))
        arr = (np.asarray(img, dtype=np.uint8) // 16).tobytes()
        return hashlib.blake2b(arr, digest_size=8).hexdigest()
    except Exception:
        return ""


@dataclass
class LoopState:
    goal: str = ""
    stop_condition: str = ""
    needs_confirmation: bool = False
    status: str = "idle"  # idle | running | waiting_confirm | stopped | done
    step_count: int = 0
    max_steps: Optional[int] = None
    deadline_epoch: Optional[float] = None
    deadline_label: str = ""
    tick_delay_ms: int = 350
    started_at: float = 0.0
    confirm_question: str = ""
    confirm_context: str = ""
    last_user_reply: str = ""
    processed_items: list[str] = field(default_factory=list)
    recent_action_sigs: list[str] = field(default_factory=list)
    recent_frame_hashes: list[str] = field(default_factory=list)
    stop_reason: str = ""


class LoopManager:
    """Thread-safe controller for continuous / multi-step agent loops."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = LoopState()

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._state.status in ("running", "waiting_confirm")

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._state.status == "running"

    @property
    def is_waiting_confirm(self) -> bool:
        with self._lock:
            return self._state.status == "waiting_confirm"

    @property
    def tick_delay_ms(self) -> int:
        with self._lock:
            return self._state.tick_delay_ms

    def remaining_deadline_info(self, now_epoch: Optional[float] = None) -> tuple[Optional[float], str]:
        """Return `(remaining_seconds, deadline_label)` if the active loop has a time limit."""
        with self._lock:
            if self._state.status != "running" or self._state.deadline_epoch is None:
                return None, ""
            now_ts = time.time() if now_epoch is None else now_epoch
            return self._state.deadline_epoch - now_ts, self._state.deadline_label

    def start(
        self,
        goal: str,
        stop_condition: str = "",
        *,
        needs_confirmation: bool = False,
        max_steps: Optional[int] = None,
        for_time: Any = "",
        till_time: Any = "",
        tick_delay_ms: int = 350,
        now_dt: Optional[datetime] = None,
    ) -> dict[str, Any]:
        g = str(goal or "").strip()
        if not g:
            return {"status": "error", "action": "start_loop", "error": "goal is required"}
        sc = str(stop_condition or "").strip() or "until user asks to stop"

        ms: Optional[int] = None
        if max_steps is not None and str(max_steps).strip() != "":
            try:
                ms_val = int(max_steps)
                if ms_val > 0:
                    ms = min(ms_val, 5000)
            except Exception:
                return {"status": "error", "action": "start_loop", "error": f"Invalid max_steps={max_steps!r}"}

        deadline_epoch, deadline_label, err = resolve_deadline(
            for_time=for_time,
            till_time=till_time,
            fallback_seconds=None,
            now_dt=now_dt,
        )
        if err:
            return {"status": "error", "action": "start_loop", "error": err}

        delay = max(100, min(5000, int(tick_delay_ms or 350)))
        with self._lock:
            self._state = LoopState(
                goal=g,
                stop_condition=sc,
                needs_confirmation=bool(needs_confirmation),
                status="running",
                step_count=0,
                max_steps=ms,
                deadline_epoch=deadline_epoch,
                deadline_label=deadline_label,
                tick_delay_ms=delay,
                started_at=time.time(),
            )

        limits = []
        if ms is not None:
            limits.append(f"max_steps={ms}")
        if deadline_label:
            limits.append(deadline_label)
        lim_str = ", ".join(limits) if limits else "until stop_condition or user says stop"
        mode_note = (
            " Pause with ask_user_confirm() for each item/turn that requires user interaction."
            if needs_confirmation
            else " Continue each step silently (zero speech/text narration) unless the task explicitly requires repetitive user interaction, you are blocked, or it stops/finishes."
        )
        return {
            "status": "ok",
            "action": "start_loop",
            "goal": g,
            "stop_condition": sc,
            "needs_confirmation": bool(needs_confirmation),
            "max_steps": ms,
            "deadline": deadline_label or None,
            "summary": f"Loop started: '{g}' (stop: {sc}; limits: {lim_str}).{mode_note}",
        }

    def record_progress(self, item: str) -> dict[str, Any]:
        clean = " ".join(str(item or "").split()).strip()[:160]
        if not clean:
            return {"status": "error", "action": "record_loop_progress", "error": "item is required"}
        with self._lock:
            if self._state.status not in ("running", "waiting_confirm"):
                return {"status": "error", "action": "record_loop_progress", "error": "No active loop."}
            self._state.processed_items.append(clean)
            if len(self._state.processed_items) > 50:
                self._state.processed_items = self._state.processed_items[-50:]
            cnt = len(self._state.processed_items)
        return {
            "status": "ok",
            "action": "record_loop_progress",
            "item": clean,
            "processed_count": cnt,
            "summary": f"Recorded progress #{cnt}: {clean}",
        }

    def ask_confirm(self, question: str, context: str = "") -> dict[str, Any]:
        q = str(question or "").strip()
        if not q:
            return {"status": "error", "action": "ask_user_confirm", "error": "question is required"}
        with self._lock:
            if self._state.status not in ("running", "waiting_confirm"):
                # Still allow standalone question cleanly
                return {
                    "status": "ok",
                    "action": "ask_user_confirm",
                    "question": q,
                    "summary": f"Ask the user clearly: {q}",
                }
            self._state.status = "waiting_confirm"
            self._state.confirm_question = q
            self._state.confirm_context = str(context or "").strip()[:300]
        return {
            "status": "ok",
            "action": "ask_user_confirm",
            "waiting_confirm": True,
            "question": q,
            "summary": f"Loop paused waiting for user confirmation. Ask the user now: {q}",
        }

    def handle_user_reply(self, text: str) -> Optional[str]:
        """Handle a user reply while `waiting_confirm`. Returns 'resumed' | 'stopped' | None."""
        cleaned = str(text or "").strip()
        if not cleaned:
            return None
        with self._lock:
            if self._state.status != "waiting_confirm":
                return None
            if is_stop_command(cleaned):
                self._state.status = "stopped"
                self._state.stop_reason = "User requested stop during confirmation."
                self._state.confirm_question = ""
                return "stopped"
            q = self._state.confirm_question
            self._state.last_user_reply = f"User answered '{q}': {cleaned}"
            self._state.confirm_question = ""
            self._state.confirm_context = ""
            self._state.recent_action_sigs.clear()
            self._state.recent_frame_hashes.clear()
            self._state.status = "running"
            return "resumed"

    def record_step(self, action_sig: str = "", frame_hash: str = "") -> dict[str, Any]:
        """Advance step counter, update anti-stuck trackers, and check time/step limits."""
        with self._lock:
            if self._state.status != "running":
                return {"active": False, "status": self._state.status, "stop_reason": self._state.stop_reason}
            self._state.step_count += 1
            if action_sig:
                self._state.recent_action_sigs.append(action_sig[:120])
                self._state.recent_action_sigs = self._state.recent_action_sigs[-4:]
            if frame_hash:
                self._state.recent_frame_hashes.append(frame_hash)
                self._state.recent_frame_hashes = self._state.recent_frame_hashes[-4:]
            return self._check_limits_locked(time.time())

    def check_limits(self, now_epoch: Optional[float] = None) -> dict[str, Any]:
        with self._lock:
            return self._check_limits_locked(time.time() if now_epoch is None else now_epoch)

    def _check_limits_locked(self, now_epoch: float) -> dict[str, Any]:
        st = self._state
        if st.status != "running":
            return {"active": False, "status": st.status, "stop_reason": st.stop_reason, "stuck": False}
        if st.deadline_epoch is not None and now_epoch >= st.deadline_epoch:
            st.status = "stopped"
            st.stop_reason = f"Reached time limit ({st.deadline_label})."
            return {"active": False, "status": "stopped", "stop_reason": st.stop_reason, "stuck": False}
        if st.max_steps is not None and st.step_count >= st.max_steps:
            st.status = "stopped"
            st.stop_reason = f"Reached max_steps ({st.max_steps})."
            return {"active": False, "status": "stopped", "stop_reason": st.stop_reason, "stuck": False}

        stuck = False
        if len(st.recent_frame_hashes) >= 3 and len(set(st.recent_frame_hashes[-3:])) == 1:
            stuck = True
        elif len(st.recent_action_sigs) >= 3 and len(set(st.recent_action_sigs[-3:])) == 1:
            stuck = True
        return {"active": True, "status": "running", "stop_reason": "", "stuck": stuck}

    def stop(self, reason: str = "Stopped by user", *, done: bool = False) -> dict[str, Any]:
        with self._lock:
            was_active = self._state.status in ("running", "waiting_confirm")
            prev_goal = self._state.goal
            steps = self._state.step_count
            items = len(self._state.processed_items)
            self._state.status = "done" if done else "stopped"
            self._state.stop_reason = reason
            self._state.confirm_question = ""
            self._state.confirm_context = ""
        return {
            "status": "ok",
            "action": "stop_loop",
            "was_active": was_active,
            "steps_completed": steps,
            "items_processed": items,
            "reason": reason,
            "summary": (
                f"Loop finished ({prev_goal}): {reason} ({steps} steps, {items} items)."
                if was_active
                else "No active loop was running."
            ),
        }

    def format_status_banner(self, *, stuck: bool = False, now_epoch: Optional[float] = None) -> str:
        with self._lock:
            st = self._state
            if st.status != "running":
                return ""
            now_ts = time.time() if now_epoch is None else now_epoch
            step_lbl = f"#{st.step_count}/{st.max_steps}" if st.max_steps is not None else f"#{st.step_count}"
            parts = [f"LOOP TICK {step_lbl}"]
            if st.deadline_epoch is not None:
                rem = max(0.0, st.deadline_epoch - now_ts)
                parts.append(f"{format_duration(rem)} left ({st.deadline_label})")
            header = " | ".join(parts)
            lines = [
                f"[{header}]",
                f"Goal: {st.goal}",
                f"Stop when: {st.stop_condition}",
            ]
            if st.processed_items:
                tail = "; ".join(st.processed_items[-5:])
                lines.append(f"Done so far ({len(st.processed_items)}): {tail}")
            if st.last_user_reply:
                lines.append(f"Latest confirmation: {st.last_user_reply}")
                st.last_user_reply = ""
            if st.needs_confirmation:
                lines.append("IMPORTANT: Before each destructive/irreversible item, call ask_user_confirm(question, context) and wait for the user's answer.")
            if stuck:
                lines.append("[STUCK WARNING]: The screen/action repeated 3 times with no change. Try a different approach, scroll, inspect with req_frame(), or ask the user.")
            if st.needs_confirmation:
                lines.append("Take the NEXT step now (call ask_user_confirm(question, context) when user interaction/confirmation is needed). Call finish_task() ONLY when the stop condition is met, or stop_loop() if blocked.")
            else:
                lines.append("Take the NEXT step SILENTLY (zero speech/text narration) unless this loop explicitly requires repetitive interaction with the user, you are blocked, or the stop condition is met. Call finish_task() ONLY when the stop condition is met, or stop_loop() if blocked.")
            return "\n".join(lines)


class ScreenWatcher:
    """Out-of-band passive visual watcher that fires a local action the moment `condition` appears."""

    def __init__(
        self,
        api_key: str,
        execute_action: Callable[[str, dict[str, Any]], dict[str, Any]],
        on_event: Optional[Callable[[str, str], None]] = None,
        on_matched: Optional[Callable[[str, str, str], None]] = None,
        on_stopped: Optional[Callable[[str], None]] = None,
        model: str = DEFAULT_WATCH_MODEL,
    ) -> None:
        self._api_key = api_key
        self._execute_action = execute_action
        self._on_event = on_event
        self._on_matched = on_matched
        self._on_stopped = on_stopped
        self._model = model
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._condition: str = ""
        self._action_on_match: str = "press_space"
        self._deadline_label: str = ""
        self._checks_run: int = 0

    @property
    def is_watching(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def _run_match_action(self, spec: str) -> str:
        low = str(spec or "notify_only").strip().lower()
        if low in ("none", "notify", "notify_only", ""):
            return "notified user"
        if low in ("pause_media", "play_pause", "pause_video", "pause"):
            res = self._execute_action("media_control", {"action": "play_pause"})
            return res.get("summary") or "media_control(play_pause)"
        if low in ("mute", "mute_media"):
            res = self._execute_action("media_control", {"action": "mute"})
            return res.get("summary") or "media_control(mute)"
        if low in ("press_space", "space"):
            res = self._execute_action("press_key", {"key": "space"})
            return res.get("summary") or "press_key(space)"
        if low in ("press_enter", "enter"):
            res = self._execute_action("press_key", {"key": "enter"})
            return res.get("summary") or "press_key(enter)"
        if low in ("press_escape", "escape", "esc"):
            res = self._execute_action("press_key", {"key": "escape"})
            return res.get("summary") or "press_key(escape)"
        if low in ("press_k", "k"):
            res = self._execute_action("press_key", {"key": "k"})
            return res.get("summary") or "press_key(k)"
        if low.startswith("key:"):
            key_name = low.split(":", 1)[1].strip()
            if key_name:
                res = self._execute_action("press_key", {"key": key_name})
                return res.get("summary") or f"press_key({key_name})"
        # Fallback: treat bare single key names like 'f' or 'm' cleanly
        if re.fullmatch(r"[a-z0-9]{1,12}", low):
            res = self._execute_action("press_key", {"key": low})
            return res.get("summary") or f"press_key({low})"
        return f"skipped unsupported action '{spec}'"

    def start(
        self,
        condition: str,
        action_on_match: str = "press_space",
        *,
        interval_ms: int = 1000,
        for_time: Any = "",
        till_time: Any = "",
        max_seconds: int = DEFAULT_WATCH_MAX_SEC,
        diff_threshold: float = 2.5,
        now_dt: Optional[datetime] = None,
    ) -> dict[str, Any]:
        cond = str(condition or "").strip()
        if not cond:
            return {"status": "error", "action": "watch_screen", "error": "condition is required"}

        fallback = max(5, min(MAX_DURATION_SEC, int(max_seconds or DEFAULT_WATCH_MAX_SEC)))
        deadline_epoch, deadline_label, err = resolve_deadline(
            for_time=for_time,
            till_time=till_time,
            fallback_seconds=fallback,
            now_dt=now_dt,
        )
        if err:
            return {"status": "error", "action": "watch_screen", "error": err}

        self.stop("replaced by new watch_screen")
        interval_s = max(0.4, min(10.0, float(interval_ms or 1000) / 1000.0))
        act = str(action_on_match or "press_space").strip()

        with self._lock:
            self._stop_event.clear()
            self._condition = cond
            self._action_on_match = act
            self._deadline_label = deadline_label
            self._checks_run = 0
            self._thread = threading.Thread(
                target=self._worker,
                args=(cond, act, interval_s, deadline_epoch, deadline_label, float(diff_threshold)),
                daemon=True,
                name="unhandy-screen-watcher",
            )
            self._thread.start()

        return {
            "status": "ok",
            "action": "watch_screen",
            "condition": cond,
            "action_on_match": act,
            "interval_ms": int(interval_s * 1000),
            "deadline": deadline_label,
            "model": self._model,
            "summary": f"Watching screen for '{cond}' ({deadline_label}); will run '{act}' on match.",
        }

    def stop(self, reason: str = "Stopped by user") -> dict[str, Any]:
        with self._lock:
            th = self._thread
            was_running = th is not None and th.is_alive() and not self._stop_event.is_set()
            self._stop_event.set()
            checks = self._checks_run
            self._thread = None
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=1.5)
        return {
            "status": "ok",
            "action": "stop_watch",
            "was_active": was_running,
            "checks_run": checks,
            "reason": reason,
            "summary": f"Stopped screen watcher ({reason}; {checks} checks run)." if was_running else "No active screen watcher.",
        }

    def _check_frame_with_gemini(self, client: httpx.Client, b64_img: str, condition: str) -> tuple[bool, float, str]:
        model_id = self._model
        if model_id.startswith("models/"):
            model_id = model_id[len("models/"):]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={self._api_key}"
        prompt = (
            f"Check if this screenshot currently satisfies the condition: {condition!r}.\n"
            "Respond ONLY with JSON: "
            '{"matched": true or false, "confidence": 0.0 to 1.0, "reason": "short phrase"}'
        )
        payload = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}},
                    {"text": prompt},
                ]
            }],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 96,
                "responseMimeType": "application/json",
            },
        }
        resp = client.post(url, json=payload, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        text = ""
        for cand in data.get("candidates", []):
            for part in (cand.get("content") or {}).get("parts", []):
                if part.get("text"):
                    text += part["text"]
        text = text.strip()
        parsed = json.loads(text) if text else {}
        return (
            bool(parsed.get("matched", False)),
            float(parsed.get("confidence", 0.0) or 0.0),
            str(parsed.get("reason", "")).strip()[:120],
        )

    def _worker(
        self,
        condition: str,
        action_on_match: str,
        interval_s: float,
        deadline_epoch: Optional[float],
        deadline_label: str,
        diff_threshold: float,
    ) -> None:
        prev_thumb: Optional[np.ndarray] = None
        sct = None
        try:
            sct = mss.mss()
            with httpx.Client(http2=False) as client:
                while not self._stop_event.is_set():
                    if deadline_epoch is not None and time.time() >= deadline_epoch:
                        if self._on_stopped is not None:
                            self._on_stopped(f"Watch timed out ({deadline_label}) without seeing: {condition}")
                        return
                    t0 = time.monotonic()
                    try:
                        raw = sct.grab(sct.monitors[1])
                        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                        thumb = np.asarray(img.resize((64, 36)).convert("L"), dtype=np.int16)
                        if prev_thumb is not None:
                            diff = float(np.mean(np.abs(thumb - prev_thumb)))
                            if diff < diff_threshold:
                                self._stop_event.wait(max(0.1, interval_s - (time.monotonic() - t0)))
                                continue
                        prev_thumb = thumb

                        img.thumbnail((768, 432), Image.Resampling.BILINEAR)
                        buf = io.BytesIO()
                        img.save(buf, format="JPEG", quality=60)
                        b64_img = base64.b64encode(buf.getvalue()).decode("ascii")

                        matched, conf, reason = self._check_frame_with_gemini(client, b64_img, condition)
                        with self._lock:
                            self._checks_run += 1
                        if self._stop_event.is_set():
                            return
                        if matched and conf >= 0.65:
                            action_summary = self._run_match_action(action_on_match)
                            if self._on_event is not None:
                                self._on_event("watch_match", f"{condition} -> {action_summary}")
                            if self._on_matched is not None:
                                self._on_matched(condition, reason or "Condition detected on screen", action_summary)
                            return
                    except Exception as exc:
                        if self._on_event is not None:
                            self._on_event("watch_error", str(exc)[:140])
                    elapsed = time.monotonic() - t0
                    self._stop_event.wait(max(0.1, interval_s - elapsed))
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass
