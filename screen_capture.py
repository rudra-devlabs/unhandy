"""Native screenshot and screen-recording engine for Unhandy.

Supports three capture modes:
  - 'fullscreen': primary (or requested) monitor
  - 'window'    : specific open window by title_query or hwnd (DWM bounds)
  - 'rect'      : arbitrary rectangle given by two diagonally opposite corners (x1, y1), (x2, y2)

In 'rect' mode, animates the agent pointer dragging diagonally from (x1, y1) to (x2, y2)
while drawing a crisp click-through dotted orange rectangle overlay (excluded from capture).
Video recording pipes raw BGRA frames from `mss` into `ffmpeg.exe` (H.264 MP4 or GIF).
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import glob
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

import mss
import numpy as np
from PIL import Image

from selection_overlay import SelectionRectOverlay


DWMWA_EXTENDED_FRAME_BOUNDS = 9
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_ffmpeg() -> Optional[str]:
    """Locate ffmpeg executable via PATH or standard WinGet package directory."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            patterns = [
                os.path.join(local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "ffmpeg.exe"),
                os.path.join(local, "Microsoft", "WinGet", "Links", "ffmpeg.exe"),
            ]
            for pat in patterns:
                matches = sorted(glob.glob(pat, recursive=True))
                if matches:
                    return matches[0]
        for fallback in (r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"):
            if os.path.isfile(fallback):
                return fallback
    return None


def _primary_screen_size() -> tuple[int, int]:
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            sw = int(u32.GetSystemMetrics(0))
            sh = int(u32.GetSystemMetrics(1))
            if sw > 0 and sh > 0:
                return sw, sh
        except Exception:
            pass
    return 1920, 1080


def _get_dwm_window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """Return (left, top, right, bottom) excluding Windows 11 invisible drop-shadow margins."""
    if os.name != "nt" or not hwnd:
        return None
    try:
        rc = wintypes.RECT()
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            int(hwnd),
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rc),
            wintypes.DWORD(ctypes.sizeof(rc)),
        )
        if hr == 0 and rc.right > rc.left and rc.bottom > rc.top:
            return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
    except Exception:
        pass
    try:
        rc = wintypes.RECT()
        if ctypes.windll.user32.GetWindowRect(int(hwnd), ctypes.byref(rc)):
            if rc.right > rc.left and rc.bottom > rc.top:
                return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
    except Exception:
        pass
    return None


def normalize_rect_points(
    x1: Any,
    y1: Any,
    x2: Any,
    y2: Any,
    *,
    coord_space: str = "auto",
    screen_w: Optional[int] = None,
    screen_h: Optional[int] = None,
) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int, int, int]]:
    """Convert any two diagonally opposite points into ((px1, py1), (px2, py2), (left, top, right, bottom)).

    Accepts normalized 0-1000 coordinates (default, matching click/drag) or pixel coordinates
    when `coord_space='px'` or any input exceeds 1000. Preserves the start->end direction for
    cursor drag animation while computing sorted rectangle bounds.
    """
    sw, sh = (screen_w, screen_h) if (screen_w and screen_h) else _primary_screen_size()
    fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
    cs = str(coord_space or "auto").strip().lower()
    use_px = cs in ("px", "pixel", "pixels") or (
        cs == "auto" and max(abs(fx1), abs(fy1), abs(fx2), abs(fy2)) > 1000.0
    )
    if use_px:
        px1 = int(round(fx1))
        py1 = int(round(fy1))
        px2 = int(round(fx2))
        py2 = int(round(fy2))
    else:
        px1 = int(round(max(0.0, min(1000.0, fx1)) * (sw - 1) / 1000.0))
        py1 = int(round(max(0.0, min(1000.0, fy1)) * (sh - 1) / 1000.0))
        px2 = int(round(max(0.0, min(1000.0, fx2)) * (sw - 1) / 1000.0))
        py2 = int(round(max(0.0, min(1000.0, fy2)) * (sh - 1) / 1000.0))

    px1 = max(0, min(sw - 1, px1))
    py1 = max(0, min(sh - 1, py1))
    px2 = max(0, min(sw - 1, px2))
    py2 = max(0, min(sh - 1, py2))

    left = min(px1, px2)
    top = min(py1, py2)
    right = max(px1, px2)
    bottom = max(py1, py2)
    if right - left < 2 or bottom - top < 2:
        raise ValueError(
            f"Rectangle area too small ({right - left}x{bottom - top}px). "
            "Provide two distinct diagonally opposite points (x1, y1) and (x2, y2)."
        )
    return (px1, py1), (px2, py2), (left, top, right, bottom)


def resolve_capture_output_path(
    save_path: str,
    *,
    kind: str,
    fmt: str = "",
) -> Path:
    """Resolve user-chosen file path or directory, defaulting to Pictures/Unhandy or Videos/Unhandy."""
    is_video = kind == "video"
    valid_exts = (".mp4", ".gif") if is_video else (".png", ".jpg", ".jpeg", ".webp")
    clean_fmt = str(fmt or "").strip().lower().lstrip(".")
    if clean_fmt == "jpeg":
        clean_fmt = "jpg"
    default_ext = f".{clean_fmt}" if (clean_fmt and f".{clean_fmt}" in valid_exts) else (".mp4" if is_video else ".png")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = "recording" if is_video else "screenshot"
    default_dir = Path.home() / ("Videos" if is_video else "Pictures") / "Unhandy"

    raw = str(save_path or "").strip()
    if not raw:
        out = default_dir / f"{prefix}_{stamp}{default_ext}"
    else:
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        if raw.endswith(("/", "\\")) or (expanded.exists() and expanded.is_dir()) or expanded.suffix == "":
            # Treat bare path without file extension as a directory.
            out = expanded / f"{prefix}_{stamp}{default_ext}"
        else:
            ext_low = expanded.suffix.lower()
            if ext_low not in valid_exts:
                out = expanded.with_suffix(default_ext)
            else:
                out = expanded

    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def _parse_optional_seconds(duration_sec: Any = 0, for_time: str = "") -> float:
    sec = 0.0
    if duration_sec:
        try:
            sec = max(0.0, float(duration_sec))
        except (TypeError, ValueError):
            sec = 0.0
    if sec <= 0 and for_time:
        try:
            from loop_manager import parse_duration_seconds

            parsed = parse_duration_seconds(str(for_time))
            if parsed and parsed > 0:
                sec = float(parsed)
        except Exception:
            pass
    return sec


def _smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def animate_rect_selection(
    overlay: SelectionRectOverlay,
    move_fn: Optional[Callable[[int, int], None]],
    start_px: tuple[int, int],
    end_px: tuple[int, int],
    *,
    duration_s: float = 0.45,
    hold_s: float = 0.18,
    badge_prefix: str = "",
    recording: bool = False,
    abort_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """Glide the cursor diagonally from start_px to end_px while growing the dotted rectangle.

    Returns False if aborted by Esc kill-switch, True when animation completed cleanly.
    """
    sx, sy = int(start_px[0]), int(start_px[1])
    ex, ey = int(end_px[0]), int(end_px[1])

    # Move pointer to the starting corner first.
    if move_fn is not None:
        move_fn(sx, sy)
    overlay.show_rect(sx, sy, sx + 2, sy + 2, badge_text="", recording=recording)

    steps = max(16, min(42, int(round(max(0.15, duration_s) / 0.016))))
    step_dt = max(0.008, duration_s / steps)
    t0 = time.perf_counter()
    for i in range(1, steps + 1):
        if abort_check is not None and abort_check():
            overlay.hide()
            return False
        u = _smoothstep(i / steps)
        cx = int(round(sx + (ex - sx) * u))
        cy = int(round(sy + (ey - sy) * u))
        if move_fn is not None:
            move_fn(cx, cy)
        rw = max(2, abs(cx - sx))
        rh = max(2, abs(cy - sy))
        badge = f"{badge_prefix}{rw}x{rh}" if badge_prefix else f"{rw}x{rh}"
        overlay.show_rect(
            min(sx, cx), min(sy, cy), max(sx, cx), max(sy, cy),
            badge_text=badge, recording=recording,
        )
        target_t = t0 + i * step_dt
        rem = target_t - time.perf_counter()
        if rem > 0:
            time.sleep(rem)

    # Final exact hold so the user sees the completed dotted rectangle.
    if hold_s > 0:
        deadline = time.perf_counter() + hold_s
        while time.perf_counter() < deadline:
            if abort_check is not None and abort_check():
                overlay.hide()
                return False
            time.sleep(0.02)
    return True


def _grab_region_pil(left: int, top: int, right: int, bottom: int) -> Image.Image:
    w = max(2, int(right) - int(left))
    h = max(2, int(bottom) - int(top))
    with mss.mss() as sct:
        shot = sct.grab({"left": int(left), "top": int(top), "width": w, "height": h})
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


class ScreenCaptureManager:
    """Manages native screenshots and background ffmpeg screen recordings."""

    def __init__(
        self,
        toolbox: Any = None,
        move_cursor_fn: Optional[Callable[[int, int], None]] = None,
        move_smooth_fn: Optional[Callable[[int, int], bool]] = None,
        overlay: Optional[SelectionRectOverlay] = None,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._toolbox = toolbox
        self._move_cursor_fn = move_cursor_fn
        self._move_smooth_fn = move_smooth_fn
        self._overlay = overlay if overlay is not None else SelectionRectOverlay()
        self._abort_check = abort_check

        self._rec_lock = threading.Lock()
        self._rec_thread: Optional[threading.Thread] = None
        self._rec_stop = threading.Event()
        self._rec_proc: Optional[subprocess.Popen] = None
        self._rec_state: dict[str, Any] = {}
        self._rec_last_error: str = ""

    def _resolve_target_region(
        self,
        mode: str,
        *,
        title_query: str = "",
        hwnd: int = 0,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        coord_space: str = "auto",
    ) -> tuple[str, tuple[int, int, int, int], Optional[tuple[int, int]], Optional[tuple[int, int]], dict[str, Any]]:
        m = str(mode or "fullscreen").strip().lower()
        if m in ("region", "area", "rectangle", "box", "crop"):
            m = "rect"
        elif m in ("full", "full_screen", "screen", "desktop", "monitor"):
            m = "fullscreen"
        elif m in ("win", "app"):
            m = "window"

        # Auto-infer mode if caller forgot `mode` but supplied rect coords or window target.
        if m == "fullscreen" and x1 is not None and y1 is not None and x2 is not None and y2 is not None:
            m = "rect"
        elif m == "fullscreen" and (title_query or hwnd):
            m = "window"

        sw, sh = _primary_screen_size()
        meta: dict[str, Any] = {"mode": m}

        if m == "fullscreen":
            return m, (0, 0, sw, sh), None, None, meta

        if m == "window":
            if self._toolbox is None:
                raise ValueError("Window lookup unavailable.")
            win = self._toolbox._find_window(title_query=title_query, hwnd=int(hwnd or 0))
            if win is None and (title_query or hwnd):
                for _ in range(3):
                    time.sleep(0.15)
                    win = self._toolbox._find_window(title_query=title_query, hwnd=int(hwnd or 0))
                    if win is not None:
                        break
            if win is None:
                raise ValueError(f"No open window matches '{title_query or hwnd}'.")
            from desktop_tools import _bring_hwnd_to_front

            _bring_hwnd_to_front(int(win["hwnd"]))
            time.sleep(0.18)
            rect = _get_dwm_window_rect(int(win["hwnd"]))
            if rect is None:
                raise ValueError(f"Could not read bounds for window '{win['title']}'.")
            l, t, r, b = rect
            l = max(0, min(sw - 2, l))
            t = max(0, min(sh - 2, t))
            r = max(l + 2, min(sw, r))
            b = max(t + 2, min(sh, b))
            meta["window_title"] = win["title"]
            meta["hwnd"] = int(win["hwnd"])
            return m, (l, t, r, b), None, None, meta

        if m == "rect":
            if x1 is None or y1 is None or x2 is None or y2 is None:
                raise ValueError("Rectangle mode requires two diagonally opposite points: x1, y1, x2, y2.")
            start_px, end_px, bounds = normalize_rect_points(
                x1, y1, x2, y2, coord_space=coord_space, screen_w=sw, screen_h=sh
            )
            meta["point1_px"] = list(start_px)
            meta["point2_px"] = list(end_px)
            return m, bounds, start_px, end_px, meta

        raise ValueError(f"Unknown capture mode '{mode}'. Use 'fullscreen', 'window', or 'rect'.")

    def _animate_rect_if_needed(
        self,
        start_px: tuple[int, int],
        end_px: tuple[int, int],
        *,
        hold_s: float = 0.2,
        badge_prefix: str = "",
        recording: bool = False,
    ) -> bool:
        if self._move_smooth_fn is not None:
            # Glide cleanly from wherever the cursor currently sits to the first corner.
            if not self._move_smooth_fn(start_px[0], start_px[1]):
                return False
        return animate_rect_selection(
            self._overlay,
            self._move_cursor_fn,
            start_px,
            end_px,
            duration_s=0.45,
            hold_s=hold_s,
            badge_prefix=badge_prefix,
            recording=recording,
            abort_check=self._abort_check,
        )

    def take_screenshot(
        self,
        mode: str = "fullscreen",
        save_path: str = "",
        title_query: str = "",
        hwnd: int = 0,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        coord_space: str = "auto",
        format: str = "png",
        delay_ms: int = 0,
    ) -> dict[str, Any]:
        """Take a native screenshot of fullscreen, a window, or a dotted-selection rectangle."""
        try:
            d_ms = max(0, min(5000, int(delay_ms or 0)))
            if d_ms > 0:
                time.sleep(d_ms / 1000.0)

            m, (l, t, r, b), start_px, end_px, meta = self._resolve_target_region(
                mode,
                title_query=title_query,
                hwnd=int(hwnd or 0),
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                coord_space=coord_space,
            )

            if m == "rect" and start_px is not None and end_px is not None:
                ok = self._animate_rect_if_needed(start_px, end_px, hold_s=0.2, recording=False)
                if not ok:
                    return {"status": "aborted", "action": "take_screenshot", "reason": "Esc pressed during region selection"}
                # Always hide overlay right before grabbing so zero dotted lines appear in the saved image.
                self._overlay.hide()
                time.sleep(0.03)

            out_path = resolve_capture_output_path(save_path, kind="image", fmt=format)
            img = _grab_region_pil(l, t, r, b)
            ext = out_path.suffix.lower()
            if ext in (".jpg", ".jpeg"):
                img.save(out_path, format="JPEG", quality=92)
            elif ext == ".webp":
                img.save(out_path, format="WEBP", quality=90)
            else:
                img.save(out_path, format="PNG")

            size_bytes = out_path.stat().st_size
            return {
                "status": "ok",
                "action": "take_screenshot",
                "path": str(out_path),
                "width": img.width,
                "height": img.height,
                "size_bytes": size_bytes,
                "region_px": [l, t, r, b],
                **meta,
                "summary": f"Saved {m} screenshot ({img.width}x{img.height}, {size_bytes // 1024} KB) to {out_path}",
            }
        except Exception as exc:
            self._overlay.hide()
            return {"status": "error", "action": "take_screenshot", "error": str(exc)}

    @property
    def is_recording(self) -> bool:
        with self._rec_lock:
            return self._rec_thread is not None and self._rec_thread.is_alive()

    def start_screen_record(
        self,
        mode: str = "fullscreen",
        save_path: str = "",
        title_query: str = "",
        hwnd: int = 0,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        coord_space: str = "auto",
        fps: int = 15,
        duration_sec: Any = 0,
        for_time: str = "",
        show_border: bool = True,
    ) -> dict[str, Any]:
        """Start recording fullscreen, a window, or a rectangular region to MP4 (or GIF)."""
        if self.is_recording:
            return {
                "status": "error",
                "action": "start_screen_record",
                "error": f"Already recording to {self._rec_state.get('path')}. Call stop_screen_record first.",
            }

        try:
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                return {
                    "status": "error",
                    "action": "start_screen_record",
                    "error": "ffmpeg.exe not found on PATH or WinGet packages. Install FFmpeg to enable screen recording.",
                }

            m, (l, t, r, b), start_px, end_px, meta = self._resolve_target_region(
                mode,
                title_query=title_query,
                hwnd=int(hwnd or 0),
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                coord_space=coord_space,
            )

            # Align encoder dimensions to even pixels for H.264 yuv420p.
            w = max(2, (r - l) - ((r - l) % 2))
            h = max(2, (b - t) - ((b - t) % 2))
            r = l + w
            b = t + h
            target_fps = max(5, min(30, int(fps or 15)))
            max_dur = _parse_optional_seconds(duration_sec=duration_sec, for_time=for_time)

            out_path = resolve_capture_output_path(save_path, kind="video")
            is_gif = out_path.suffix.lower() == ".gif"

            if m == "rect" and start_px is not None and end_px is not None:
                ok = self._animate_rect_if_needed(
                    start_px, end_px, hold_s=0.18, badge_prefix="REC ", recording=True
                )
                if not ok:
                    return {"status": "aborted", "action": "start_screen_record", "reason": "Esc pressed during region selection"}
                # Keep border visible during recording ONLY if Windows excludes it from capture.
                if show_border and self._overlay.exclude_from_capture_ok:
                    self._overlay.show_rect(l, t, r, b, badge_text=f"REC {w}x{h}", recording=True)
                else:
                    self._overlay.hide()
                    time.sleep(0.03)
            elif show_border and m == "window":
                self._overlay.show_rect(l, t, r, b, badge_text=f"REC {w}x{h}", recording=True)
                if not self._overlay.exclude_from_capture_ok:
                    self._overlay.hide()
                    time.sleep(0.03)

            cmd = [
                ffmpeg,
                "-y",
                "-loglevel", "error",
                "-f", "rawvideo",
                "-pix_fmt", "bgra",
                "-s", f"{w}x{h}",
                "-r", str(target_fps),
                "-i", "-",
            ]
            if is_gif:
                cmd += ["-vf", f"fps={min(target_fps, 12)},scale={min(w, 960)}:-1:flags=lanczos", str(out_path)]
            else:
                cmd += [
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-preset", "ultrafast",
                    "-crf", "23",
                    "-movflags", "+faststart",
                    str(out_path),
                ]

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_CREATE_NO_WINDOW,
            )

            self._rec_stop.clear()
            self._rec_last_error = ""
            state = {
                "path": str(out_path),
                "mode": m,
                "width": w,
                "height": h,
                "region_px": [l, t, r, b],
                "fps": target_fps,
                "max_duration_sec": max_dur,
                "started_at": time.monotonic(),
                "frames": 0,
                "hwnd": meta.get("hwnd", 0),
                "window_title": meta.get("window_title", ""),
                "auto_stopped": False,
            }
            with self._rec_lock:
                self._rec_proc = proc
                self._rec_state = state
                t_rec = threading.Thread(
                    target=self._record_loop,
                    args=(proc, state, l, t, w, h, target_fps, max_dur),
                    name="unhandy-screen-rec",
                    daemon=True,
                )
                self._rec_thread = t_rec
                t_rec.start()

            dur_note = f" for {max_dur:.1f}s" if max_dur > 0 else " (call stop_screen_record when done)"
            return {
                "status": "ok",
                "action": "start_screen_record",
                "path": str(out_path),
                "width": w,
                "height": h,
                "fps": target_fps,
                "region_px": [l, t, r, b],
                "duration_sec": max_dur or None,
                **meta,
                "summary": f"Started {m} recording ({w}x{h} @ {target_fps}fps) to {out_path}{dur_note}",
            }
        except Exception as exc:
            self._overlay.hide()
            return {"status": "error", "action": "start_screen_record", "error": str(exc)}

    def _record_loop(
        self,
        proc: subprocess.Popen,
        state: dict[str, Any],
        left: int,
        top: int,
        w: int,
        h: int,
        fps: int,
        max_dur: float,
    ) -> None:
        interval = 1.0 / max(1, fps)
        t0 = state["started_at"]
        track_hwnd = int(state.get("hwnd") or 0) if state.get("mode") == "window" else 0
        try:
            with mss.mss() as sct:
                next_t = time.monotonic()
                while not self._rec_stop.is_set():
                    now = time.monotonic()
                    if max_dur > 0 and (now - t0) >= max_dur:
                        state["auto_stopped"] = True
                        break
                    cur_l, cur_t = left, top
                    if track_hwnd:
                        dyn = _get_dwm_window_rect(track_hwnd)
                        if dyn is not None:
                            cur_l, cur_t = dyn[0], dyn[1]
                    shot = sct.grab({"left": cur_l, "top": cur_t, "width": w, "height": h})
                    raw = shot.bgra
                    if proc.stdin is None:
                        break
                    try:
                        proc.stdin.write(raw)
                        state["frames"] += 1
                    except (BrokenPipeError, OSError):
                        break
                    next_t += interval
                    sleep_s = next_t - time.monotonic()
                    if sleep_s > 0:
                        self._rec_stop.wait(timeout=sleep_s)
                    else:
                        next_t = time.monotonic()
        except Exception as exc:
            self._rec_last_error = str(exc)
        finally:
            self._overlay.hide()
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            try:
                if proc.stderr is not None:
                    err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                    if err:
                        self._rec_last_error = err[:400]
            except Exception:
                pass
            state["ended_at"] = time.monotonic()
            state["duration_sec"] = round(state["ended_at"] - t0, 2)

    def stop_screen_record(self) -> dict[str, Any]:
        with self._rec_lock:
            t = self._rec_thread
            proc = self._rec_proc
            state = dict(self._rec_state)
        if t is None and proc is None:
            return {"status": "ok", "action": "stop_screen_record", "was_recording": False, "summary": "No active screen recording."}
        self._rec_stop.set()
        if t is not None and t.is_alive():
            t.join(timeout=12.0)
        self._overlay.hide()
        with self._rec_lock:
            final_state = dict(self._rec_state)
            self._rec_thread = None
            self._rec_proc = None
        path_str = str(final_state.get("path") or state.get("path") or "")
        out_p = Path(path_str) if path_str else None
        size_bytes = out_p.stat().st_size if (out_p and out_p.is_file()) else 0
        dur = float(final_state.get("duration_sec") or round(time.monotonic() - float(final_state.get("started_at", time.monotonic())), 2))
        frames = int(final_state.get("frames") or 0)
        if self._rec_last_error and size_bytes == 0:
            return {
                "status": "error",
                "action": "stop_screen_record",
                "path": path_str,
                "error": self._rec_last_error,
            }
        return {
            "status": "ok",
            "action": "stop_screen_record",
            "was_recording": True,
            "path": path_str,
            "frames": frames,
            "duration_sec": dur,
            "size_bytes": size_bytes,
            "width": final_state.get("width"),
            "height": final_state.get("height"),
            "mode": final_state.get("mode"),
            "summary": f"Saved recording ({dur:.1f}s, {frames} frames, {size_bytes // 1024} KB) to {path_str}",
        }

    def screen_record_status(self) -> dict[str, Any]:
        active = self.is_recording
        with self._rec_lock:
            st = dict(self._rec_state)
        if not st:
            return {"status": "ok", "action": "screen_record_status", "recording": False, "summary": "Not recording."}
        elapsed = round(
            (st.get("ended_at") or time.monotonic()) - float(st.get("started_at", time.monotonic())),
            2,
        )
        return {
            "status": "ok",
            "action": "screen_record_status",
            "recording": active,
            "path": st.get("path", ""),
            "mode": st.get("mode", ""),
            "frames": st.get("frames", 0),
            "elapsed_sec": elapsed,
            "auto_stopped": bool(st.get("auto_stopped", False)),
            "summary": (
                f"Recording {st.get('mode')} ({elapsed:.1f}s, {st.get('frames', 0)} frames) -> {st.get('path')}"
                if active
                else f"Idle (last recording: {elapsed:.1f}s -> {st.get('path')})"
            ),
        }

    def shutdown(self) -> None:
        if self.is_recording:
            try:
                self.stop_screen_record()
            except Exception:
                pass
        try:
            self._overlay.close()
        except Exception:
            pass
