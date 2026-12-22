"""Deterministic local verification for desktop steps (0-3ms, zero API calls).

Replaces cloud `gemini-4-live` / `pplx-decider` observer calls for intermediate
steps whose outcome is objectively verifiable via Win32, filesystem read-back,
clipboard state, exit code, or perceptual frame change.

Returns `None` for visual/semantic/ambiguous expectations so the caller falls
back cleanly to `gemini-4-live` observe.
"""

from __future__ import annotations

import base64
import io
from pathlib import Path
import re
import time
from typing import Any, Optional

import numpy as np
from PIL import Image


_VISUAL_EXPECT_RE = re.compile(
    r"\b(button|icon|post|like|liked|heart|comment|reply|chart|graph|color|popup|dialog|modal|banner|login|loaded\s+results|table\s+visible|leaderboard\s+visible|appears?\s+on\s+screen|shown\s+on\s+screen)\b",
    re.I,
)

_STDERR_ERR_RE = re.compile(
    r"(ParserError|CommandNotFoundException|Traceback \(most recent call last\)|SyntaxError|FileNotFoundError|PermissionError|Access is denied|is not recognized)",
    re.I,
)

_APP_WIN_HINTS: dict[str, tuple[str, ...]] = {
    "edge": ("msedge", "edge"),
    "msedge": ("msedge", "edge"),
    "microsoft edge": ("msedge", "edge"),
    "chrome": ("chrome",),
    "brave": ("brave",),
    "firefox": ("firefox",),
    "notepad": ("notepad",),
    "calc": ("calc", "calculator"),
    "calculator": ("calc", "calculator"),
    "paint": ("mspaint", "paint"),
    "terminal": ("windowsterminal", "wt", "powershell", "cmd"),
    "powershell": ("powershell", "pwsh", "windowsterminal"),
    "cmd": ("cmd", "windowsterminal"),
    "explorer": ("explorer",),
    "vscode": ("code", "visual studio code"),
    "code": ("code", "visual studio code"),
    "taskmgr": ("taskmgr", "task manager"),
    "settings": ("systemsettings", "settings"),
    "clock": ("clock", "time"),
    "stopwatch": ("clock", "time"),
    "microsoft store": ("winstore", "store"),
    "store": ("winstore", "store"),
}


def frame_diff_ratio(prev_b64: str, cur_b64: str) -> float:
    """Fast 64x36 grayscale mean absolute diff ratio in [0.0, 1.0]."""
    if not prev_b64 or not cur_b64:
        return 0.0
    if prev_b64 == cur_b64:
        return 0.0
    try:
        a = Image.open(io.BytesIO(base64.b64decode(prev_b64))).convert("L").resize((64, 36), Image.Resampling.BILINEAR)
        b = Image.open(io.BytesIO(base64.b64decode(cur_b64))).convert("L").resize((64, 36), Image.Resampling.BILINEAR)
        arr_a = np.asarray(a, dtype=np.int16)
        arr_b = np.asarray(b, dtype=np.int16)
        return float(np.mean(np.abs(arr_a - arr_b))) / 255.0
    except Exception:
        return 0.0


def _result_dict(
    *,
    exp_met: bool,
    proof: str,
    note: str,
    latency_ms: float,
) -> dict[str, Any]:
    return {
        "is_task_done": False,  # Never close the overall goal locally; only verify intermediate step readiness
        "expectations_met": bool(exp_met),
        "done_prob": 0.0,
        "exp_prob": 1.0 if exp_met else 0.0,
        "needs_screenshot": False,
        "needs_screenshot_prob": 0.0,
        "which_step": "step_0",
        "observer_model": f"local_verify:{proof}",
        "observer_event": "page_loaded" if exp_met else "step_issue",
        "observer_note": note,
        "local_verified": True,
        "proof": proof,
        "latency_ms": round(latency_ms, 2),
        "usage": {},
    }


def verify_step_local(
    tool: str,
    args: dict[str, Any],
    result: dict[str, Any],
    *,
    prev_b64: str = "",
    cur_b64: str = "",
    active_window_title: str = "",
    active_window_exe: str = "",
    prev_expectation: str = "",
) -> Optional[dict[str, Any]]:
    """Deterministically verify an intermediate step result when possible.

    Returns a gate-compatible dict (0-3ms) or None to delegate to `gemini-4-live`.
    """
    t0 = time.perf_counter()
    if not tool or not isinstance(result, dict):
        return None
    if str(result.get("status", "")).lower() != "ok":
        return None

    t_low = tool.strip().lower()
    exp_low = (prev_expectation or "").strip().lower()
    win_blob = f"{active_window_title} {active_window_exe}".lower()

    # 1. File write -> verify on disk (+ exact content if non-append)
    if t_low == "write_file":
        raw_path = str(args.get("path") or result.get("path") or "").strip()
        if raw_path:
            p = Path(raw_path)
            if p.is_absolute():
                if not p.is_file():
                    return _result_dict(
                        exp_met=False,
                        proof="file_missing",
                        note=f"write_file reported ok but '{raw_path}' does not exist on disk",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                if not args.get("append") and "content" in args:
                    try:
                        actual = p.read_text(encoding="utf-8", errors="replace")
                        expected = str(args["content"])
                        if actual != expected:
                            return _result_dict(
                                exp_met=False,
                                proof="file_mismatch",
                                note=f"File '{p.name}' content mismatch after write",
                                latency_ms=(time.perf_counter() - t0) * 1000.0,
                            )
                    except Exception:
                        pass
                return _result_dict(
                    exp_met=True,
                    proof="file_readback",
                    note=f"Verified '{p.name}' exists on disk",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
        return None

    # 2. Clipboard get/set
    if t_low == "clipboard":
        act = str(args.get("action") or "get").lower()
        if act == "get":
            txt = str(result.get("text") or "")
            if txt.strip():
                return _result_dict(
                    exp_met=True,
                    proof="clipboard_nonempty",
                    note=f"Clipboard returned {len(txt)} chars",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            return _result_dict(
                exp_met=False,
                proof="clipboard_empty",
                note="Clipboard returned empty text",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return _result_dict(
            exp_met=True,
            proof="clipboard_set",
            note="Clipboard set returned ok",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 3. Focus window -> verify foreground HWND/title/exe matches
    if t_low == "focus_window":
        q = str(args.get("title_query") or "").strip().lower()
        if q and q in win_blob:
            return _result_dict(
                exp_met=True,
                proof="foreground_match",
                note=f"Active window matches '{q}' ({active_window_title[:48]})",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        if q:
            return _result_dict(
                exp_met=False,
                proof="foreground_mismatch",
                note=f"Expected '{q}' focused, got '{active_window_title[:48]}'",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return None

    # 4. Open app -> verify foreground window matches expected app/alias
    if t_low == "open_app":
        raw_app = str(args.get("app_name") or "").strip().lower()
        hints = _APP_WIN_HINTS.get(raw_app, (raw_app,) if raw_app else ())
        if hints and any(h in win_blob for h in hints):
            return _result_dict(
                exp_met=True,
                proof="app_foreground",
                note=f"App '{raw_app}' is active ({active_window_title[:48]})",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return None  # App might still be loading -> let Live observer check!

    # 5. Structured read/list tools (skip if expectation demands visual check)
    if t_low in ("read_file", "list_dir", "list_windows", "list_tabs", "read_artifact"):
        if exp_low and _VISUAL_EXPECT_RE.search(exp_low):
            return None
        return _result_dict(
            exp_met=True,
            proof="structured_tool_ok",
            note=f"{t_low} succeeded with structured output",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 6. Shell command -> verify exit_code == 0 and no known stderr error markers
    if t_low == "run_command":
        if exp_low and _VISUAL_EXPECT_RE.search(exp_low):
            return None
        stderr = str(result.get("stderr") or "")
        exit_code = result.get("exit_code")
        if exit_code == 0 and not _STDERR_ERR_RE.search(stderr):
            return _result_dict(
                exp_met=True,
                proof="exit_zero",
                note="Command exited 0 without stderr errors",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        if _STDERR_ERR_RE.search(stderr):
            return _result_dict(
                exp_met=False,
                proof="stderr_error",
                note=f"Command reported error on stderr: {stderr[:100]}",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return None

    # 7. Scroll -> perceptual frame change (only when expectation doesn't ask for a specific target)
    if t_low == "scroll":
        if exp_low and _VISUAL_EXPECT_RE.search(exp_low):
            return None
        if prev_b64 and cur_b64:
            diff = frame_diff_ratio(prev_b64, cur_b64)
            if diff >= 0.012:
                return _result_dict(
                    exp_met=True,
                    proof=f"frame_changed({diff:.3f})",
                    note=f"Screen scrolled (diff={diff:.3f})",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
        return None

    return None
