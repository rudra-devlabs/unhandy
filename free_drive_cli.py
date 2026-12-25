"""Headless Windows desktop driver CLI for OpenCode subagents (no STT, TTS, or overlay).

Reuses free-drive's battle-tested UIAScanner, DesktopToolbox, and DesktopActionExecutor.
Caches the latest UIA snapshot to `.cli_uia_cache.json` so `--id` works across shell calls.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import mss
from PIL import Image

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from actions import DesktopActionExecutor
from decision_verifier import DecisionVerifier, load_decision_keys_from_opencode
from desktop_tools import DesktopToolbox
from ui_grounding import UIAScanner, _get_target_hwnd, control_type_name

CACHE_PATH = ROOT / ".cli_uia_cache.json"


def _enable_dpi_awareness() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def _fg_info() -> dict[str, Any]:
    hwnd = _get_target_hwnd(0)
    if not hwnd:
        return {"hwnd": 0, "title": ""}
    try:
        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(hwnd))
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        return {"hwnd": int(hwnd), "title": title[:120]}
    except Exception:
        return {"hwnd": int(hwnd), "title": ""}


def _save_cache(elems: list[dict[str, Any]], sw: int, sh: int, fg: dict[str, Any]) -> None:
    payload = {"ts": time.time(), "screen": [sw, sh], "window": fg, "elements": elems}
    CACHE_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load_cache() -> dict[str, Any]:
    if not CACHE_PATH.exists():
        return {"screen": [1920, 1080], "window": {}, "elements": []}
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"screen": [1920, 1080], "window": {}, "elements": []}


def _lookup_cached_id(element_id: int) -> dict[str, Any] | None:
    cache = _load_cache()
    for el in cache.get("elements") or []:
        if int(el.get("id", -1)) == int(element_id):
            return el
    return None


def _scan_uia(limit: int = 100, text_filter: str = "") -> dict[str, Any]:
    scanner = UIAScanner(exclude_hwnd=0)
    scanner.start()
    try:
        scanner.refresh_and_wait(timeout=0.9)
        elems, (sw, sh) = scanner.get_snapshot()
    finally:
        scanner.stop()

    sw = max(1, int(sw))
    sh = max(1, int(sh))
    fg = _fg_info()
    saved: list[dict[str, Any]] = []
    lines: list[str] = []
    flt = (text_filter or "").strip().lower()
    for el in elems:
        label = (el.name or el.auto_id or "").replace("\r", " ").replace("\n", " ").strip()
        if len(label) > 65:
            label = label[:62] + "..."
        nx = int(round(el.cx * 1000.0 / sw))
        ny = int(round(el.cy * 1000.0 / sh))
        ctype = control_type_name(el.control_type)
        rec = {
            "id": int(el.id),
            "type": ctype,
            "name": label,
            "nx": nx,
            "ny": ny,
            "cx": int(el.cx),
            "cy": int(el.cy),
            "enabled": bool(el.enabled),
        }
        saved.append(rec)
        if flt and flt not in label.lower() and flt not in ctype.lower():
            continue
        if len(lines) < limit:
            dis = "" if el.enabled else " [disabled]"
            lines.append(f"[{el.id}] {ctype} {label!r} @({nx},{ny}){dis}")

    _save_cache(saved, sw, sh, fg)
    return {
        "status": "ok",
        "window": fg,
        "screen": [sw, sh],
        "total_elements": len(saved),
        "shown": len(lines),
        "elements_text": "\n".join(lines) if lines else "(no matching UIA elements)",
    }


def _resolve_point(element_id: int | None, nx: int | None, ny: int | None) -> tuple[int, int] | None:
    if element_id is not None:
        rec = _lookup_cached_id(element_id)
        if rec is None:
            # Auto-refresh once if cache is missing/stale
            _scan_uia(limit=120)
            rec = _lookup_cached_id(element_id)
        if rec is None:
            return None
        return int(rec["nx"]), int(rec["ny"])
    if nx is not None and ny is not None:
        return int(nx), int(ny)
    return None


def _build_executor() -> tuple[DesktopActionExecutor, DesktopToolbox]:
    toolbox = DesktopToolbox(workspace_dir=ROOT)
    # Each standalone CLI invocation is a fresh process. Its explicit keyboard
    # commands address the focused control; the long-lived agent pins its own.
    executor = DesktopActionExecutor(toolbox=toolbox, use_focused_control=True)
    toolbox._key_tapper = executor.tap_key
    return executor, toolbox


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _load_decision_verifier(model_alias: str = "") -> DecisionVerifier:
    _load_dotenv(ROOT / ".env")
    oc_or, oc_subq = load_decision_keys_from_opencode()
    or_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip() or oc_or
    gem_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    subq_key = (os.environ.get("SUBQ_API_KEY") or os.environ.get("SUBQUADRATIC_API_KEY") or "").strip() or oc_subq
    env_model = (os.environ.get("DECISION_MODEL") or "").strip()
    dv = DecisionVerifier(
        api_key=gem_key,
        model=env_model,
        enabled=True,
        subq_api_key=subq_key,
        openrouter_api_key=or_key,
    )
    if model_alias:
        dv.set_model(model_alias)
    return dv


def _grab_screen_pil() -> Image.Image:
    with mss.mss() as sct:
        mon = sct.monitors[1]
        raw = sct.grab(mon)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def _take_screenshot(out_path: str = "", max_width: int = 1280, quality: int = 75) -> dict[str, Any]:
    target = Path(out_path) if out_path else (ROOT / "logs" / "cli_latest.jpg")
    target.parent.mkdir(parents=True, exist_ok=True)
    img = _grab_screen_pil()
    if max_width > 0 and img.width > max_width:
        scale = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(round(img.height * scale)))), Image.Resampling.LANCZOS)
    img.save(target, format="JPEG", quality=quality)
    return {
        "status": "ok",
        "path": str(target.resolve()),
        "width": img.width,
        "height": img.height,
        "bytes": target.stat().st_size,
        "window": _fg_info(),
    }


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _maybe_observe_after(res: dict[str, Any], do_obs: bool, limit: int = 80) -> dict[str, Any]:
    if do_obs and res.get("status") == "ok":
        time.sleep(0.18)
        obs = _scan_uia(limit=limit)
        res["window"] = obs["window"]
        res["elements_text"] = obs["elements_text"]
    return res


def _run_step(executor: DesktopActionExecutor, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    # Resolve element_id against CLI cache into normalized coords for executor
    mapped = dict(args or {})
    if tool in ("decider_click", "decider_click_and_type"):
        desc = str(mapped.get("description") or mapped.get("desc") or mapped.get("target_name") or "").strip()
        if not desc:
            return {"status": "error", "error": f"{tool} requires 'description'"}
        quads = mapped.get("quadrants") if "quadrants" in mapped else mapped.get("quadrant")
        dv = _load_decision_verifier(str(mapped.get("model") or ""))
        try:
            found = dv.locate_element_zoom(_grab_screen_pil(), desc, quadrants=quads)
        except Exception as exc:
            return {"status": "error", "error": f"{tool} locate failed: {type(exc).__name__}: {exc}"}
        finally:
            dv.close()
        if tool == "decider_click":
            tool = "click"
            mapped = {
                "x": found["x"],
                "y": found["y"],
                "button": mapped.get("button", "left"),
                "clicks": int(mapped.get("clicks", 1) or 1),
                "hold_ms": int(mapped.get("hold_ms", 0) or 0),
                "target_name": desc,
            }
        else:
            tool = "click_and_type"
            mapped = {
                "x": found["x"],
                "y": found["y"],
                "text": str(mapped.get("text", "")),
                "press_enter": bool(mapped.get("press_enter", True)),
                "target_name": desc,
            }
        t0 = time.perf_counter()
        res = executor.execute(tool, mapped)
        res["exec_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        res["find"] = found
        return res
    if tool in ("click", "click_and_type", "move_mouse", "scroll") and mapped.get("element_id") is not None:
        pt = _resolve_point(int(mapped["element_id"]), None, None)
        if pt is None:
            return {"status": "error", "error": f"UIA element_id={mapped['element_id']} not found; run observe first"}
        mapped.pop("element_id", None)
        mapped["x"], mapped["y"] = pt
    if tool == "drag":
        if mapped.get("from_element_id") is not None:
            p1 = _resolve_point(int(mapped.pop("from_element_id")), None, None)
            if p1 is None:
                return {"status": "error", "error": "from_element_id not found; run observe first"}
            mapped["x1"], mapped["y1"] = p1
        if mapped.get("to_element_id") is not None:
            p2 = _resolve_point(int(mapped.pop("to_element_id")), None, None)
            if p2 is None:
                return {"status": "error", "error": "to_element_id not found; run observe first"}
            mapped["x2"], mapped["y2"] = p2
    t0 = time.perf_counter()
    res = executor.execute(tool, mapped)
    res["exec_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return res


def main() -> None:
    _enable_dpi_awareness()
    p = argparse.ArgumentParser(description="Headless free-drive desktop CLI (JSON output)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_obs = sub.add_parser("observe", help="Scan foreground UIA controls and cache element IDs")
    sp_obs.add_argument("--limit", type=int, default=100)
    sp_obs.add_argument("--filter", default="")

    sp_ss = sub.add_parser("screenshot", help="Save a JPEG screenshot of the primary monitor")
    sp_ss.add_argument("--out", default="")
    sp_ss.add_argument("--width", type=int, default=1280)
    sp_ss.add_argument("--quality", type=int, default=75)

    sp_fnd = sub.add_parser("find", help="2-pass zoom visual grounding for unlabeled icons/canvas targets")
    sp_fnd.add_argument("description")
    sp_fnd.add_argument("--quadrant", "--quadrants", dest="quadrants", default="", help="TL|TR|BL|BR|top|bottom|left|right|TL,TR|full")
    sp_fnd.add_argument("--model", default="", help="pplx|latest|gemini|subq")
    sp_fnd.add_argument("--image", default="", help="Optional image path instead of live screenshot")

    sp_cd = sub.add_parser("click-desc", help="Locate target with 2-pass zoom visual grounding and click it")
    sp_cd.add_argument("description")
    sp_cd.add_argument("--quadrant", "--quadrants", dest="quadrants", default="", help="TL|TR|BL|BR|top|bottom|left|right|TL,TR|full")
    sp_cd.add_argument("--model", default="", help="pplx|latest|gemini|subq")
    sp_cd.add_argument("--button", choices=["left", "right", "middle"], default="left")
    sp_cd.add_argument("--clicks", type=int, default=1)
    sp_cd.add_argument("--hold-ms", type=int, default=0)
    sp_cd.add_argument("--observe-after", action="store_true")

    sp_app = sub.add_parser("open-app")
    sp_app.add_argument("app_name")
    sp_app.add_argument("--observe-after", action="store_true")

    sp_url = sub.add_parser("open-url")
    sp_url.add_argument("url")
    sp_url.add_argument("--browser", default="default")
    sp_url.add_argument("--new-window", action="store_true")
    sp_url.add_argument("--observe-after", action="store_true")

    sub.add_parser("windows")
    sp_si = sub.add_parser("screen-info", help="Return DPI-aware monitor bounds, work area, and scale factor")
    sp_si.add_argument("--hwnd", type=int, default=0)

    sp_foc = sub.add_parser("focus")
    sp_foc.add_argument("query", nargs="?", default="")
    sp_foc.add_argument("--hwnd", type=int, default=0)

    sp_win = sub.add_parser("window")
    sp_win.add_argument("action", choices=["minimize", "maximize", "restore", "close", "focus", "tile", "move"])
    sp_win.add_argument("position", nargs="?", default="", help="For tile: left|right|top|bottom|top-left|top-right|bottom-left|bottom-right|center|full")
    sp_win.add_argument("--query", default="")
    sp_win.add_argument("--hwnd", type=int, default=0)
    sp_win.add_argument("--x", type=int, default=None)
    sp_win.add_argument("--y", type=int, default=None)
    sp_win.add_argument("--w", type=int, default=None)
    sp_win.add_argument("--h", type=int, default=None)
    sp_win.add_argument("--norm", action="store_true", help="Interpret --x/--y/--w/--h as 0-1000 relative to work area")
    sp_win.add_argument("--no-focus", action="store_true")

    sp_tabs = sub.add_parser("tabs")
    sp_tabs.add_argument("--query", default="")
    sp_tabs.add_argument("--hwnd", type=int, default=0)

    sp_ct = sub.add_parser("close-tabs")
    sp_ct.add_argument("numbers", help="Comma-separated 1-based tab numbers, e.g. 2,3")
    sp_ct.add_argument("--query", default="")
    sp_ct.add_argument("--hwnd", type=int, default=0)

    sp_clk = sub.add_parser("click")
    sp_clk.add_argument("--id", type=int, dest="element_id", default=None)
    sp_clk.add_argument("--x", type=int, default=None)
    sp_clk.add_argument("--y", type=int, default=None)
    sp_clk.add_argument("--button", choices=["left", "right", "middle"], default="left")
    sp_clk.add_argument("--clicks", type=int, default=1)
    sp_clk.add_argument("--hold-ms", type=int, default=0)
    sp_clk.add_argument("--observe-after", action="store_true")

    sp_cty = sub.add_parser("click-type")
    sp_cty.add_argument("text")
    sp_cty.add_argument("--id", type=int, dest="element_id", default=None)
    sp_cty.add_argument("--x", type=int, default=None)
    sp_cty.add_argument("--y", type=int, default=None)
    sp_cty.add_argument("--enter", action="store_true")
    sp_cty.add_argument("--observe-after", action="store_true")

    sp_typ = sub.add_parser("type")
    sp_typ.add_argument("text")
    sp_typ.add_argument("--enter", action="store_true")
    sp_typ.add_argument("--observe-after", action="store_true")

    sp_drg = sub.add_parser("drag")
    sp_drg.add_argument("--from-id", type=int, default=None)
    sp_drg.add_argument("--to-id", type=int, default=None)
    sp_drg.add_argument("--x1", type=int, default=None)
    sp_drg.add_argument("--y1", type=int, default=None)
    sp_drg.add_argument("--x2", type=int, default=None)
    sp_drg.add_argument("--y2", type=int, default=None)
    sp_drg.add_argument("--observe-after", action="store_true")

    sp_scr = sub.add_parser("scroll")
    sp_scr.add_argument("dy", type=int, nargs="?", default=None, help="Vertical notches (-50..50; neg=down, pos=up)")
    sp_scr.add_argument("--dx", type=int, default=None, help="Horizontal notches (-50..50; neg=left, pos=right)")
    sp_scr.add_argument("--direction", choices=["down", "up", "left", "right"], default="")
    sp_scr.add_argument("--amount", default="", help="Notches or tiny|small|medium|large|half_page|page|full_page")
    sp_scr.add_argument("--pixels", type=int, default=None)
    sp_scr.add_argument("--unit", choices=["notches", "pages", "pixels"], default="notches")
    sp_scr.add_argument("--no-smooth", action="store_true")
    sp_scr.add_argument("--x", type=int, default=None)
    sp_scr.add_argument("--y", type=int, default=None)
    sp_scr.add_argument("--observe-after", action="store_true")

    sp_key = sub.add_parser("key")
    sp_key.add_argument("key")
    sp_key.add_argument("--observe-after", action="store_true")

    sp_hk = sub.add_parser("hotkey")
    sp_hk.add_argument("keys", help="Comma-separated keys, e.g. ctrl,l")
    sp_hk.add_argument("--observe-after", action="store_true")

    sp_cb = sub.add_parser("clipboard")
    sp_cb.add_argument("action", choices=["get", "set"])
    sp_cb.add_argument("--text", default="")

    sp_med = sub.add_parser("media")
    sp_med.add_argument("action", choices=["play_pause", "next", "prev", "mute"])

    sp_bat = sub.add_parser("batch", help="Execute a JSON array of {tool, args} steps in one call")
    sp_bat.add_argument("steps_json")
    sp_bat.add_argument("--observe-after", action="store_true")

    args = p.parse_args()
    cmd = args.cmd

    if cmd == "observe":
        _emit(_scan_uia(limit=args.limit, text_filter=args.filter))
        return
    if cmd == "screenshot":
        _emit(_take_screenshot(out_path=args.out, max_width=args.width, quality=args.quality))
        return
    if cmd == "find":
        dv = _load_decision_verifier(args.model)
        try:
            src: Any = args.image if args.image else _grab_screen_pil()
            res = dv.locate_element_zoom(src, args.description, quadrants=(args.quadrants or None))
            res["description"] = args.description
            _emit(res)
        except Exception as exc:
            _emit({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        finally:
            dv.close()
        return

    executor, toolbox = _build_executor()

    if cmd == "click-desc":
        dv = _load_decision_verifier(args.model)
        try:
            found = dv.locate_element_zoom(_grab_screen_pil(), args.description, quadrants=(args.quadrants or None))
        except Exception as exc:
            _emit({"status": "error", "error": f"find failed: {type(exc).__name__}: {exc}"})
            return
        finally:
            dv.close()
        params = {
            "x": found["x"],
            "y": found["y"],
            "button": args.button,
            "clicks": args.clicks,
            "hold_ms": args.hold_ms,
        }
        clk = _run_step(executor, "click", params)
        clk["find"] = found
        _emit(_maybe_observe_after(clk, args.observe_after))
        return

    if cmd == "open-app":
        res = toolbox.open_app(args.app_name)
        _emit(_maybe_observe_after(res, args.observe_after))
    elif cmd == "open-url":
        res = toolbox.open_url(args.url, browser=args.browser, new_window=args.new_window)
        _emit(_maybe_observe_after(res, args.observe_after))
    elif cmd == "windows":
        _emit(toolbox.list_windows())
    elif cmd == "screen-info":
        _emit(toolbox.get_display_info(hwnd=args.hwnd))
    elif cmd == "focus":
        _emit(toolbox.focus_window(args.query, hwnd=args.hwnd))
    elif cmd == "window":
        if args.action == "tile":
            if not args.position:
                _emit({"status": "error", "error": "Provide tile position: left|right|top|bottom|top-left|top-right|bottom-left|bottom-right|center|full"})
                return
            _emit(toolbox.tile_window(args.position, title_query=args.query, hwnd=args.hwnd, focus=not args.no_focus))
        elif args.action == "move":
            if None in (args.x, args.y, args.w, args.h):
                _emit({"status": "error", "error": "Provide --x, --y, --w, and --h for window move"})
                return
            _emit(toolbox.move_window(args.x, args.y, args.w, args.h, title_query=args.query, hwnd=args.hwnd, normalized=args.norm, focus=not args.no_focus))
        else:
            _emit(toolbox.window_control(args.action, title_query=args.query, hwnd=args.hwnd))
    elif cmd == "tabs":
        _emit(toolbox.list_tabs(window_query=args.query, hwnd=args.hwnd))
    elif cmd == "close-tabs":
        nums = [int(x.strip()) for x in args.numbers.split(",") if x.strip().isdigit()]
        _emit(toolbox.close_tab(window_query=args.query, tab_numbers=nums, hwnd=args.hwnd))
    elif cmd == "click":
        params: dict[str, Any] = {"button": args.button, "clicks": args.clicks, "hold_ms": args.hold_ms}
        if args.element_id is not None:
            params["element_id"] = args.element_id
        elif args.x is not None and args.y is not None:
            params["x"], params["y"] = args.x, args.y
        else:
            _emit({"status": "error", "error": "Provide --id or both --x and --y"})
            return
        _emit(_maybe_observe_after(_run_step(executor, "click", params), args.observe_after))
    elif cmd == "click-type":
        params = {"text": args.text, "press_enter": bool(args.enter)}
        if args.element_id is not None:
            params["element_id"] = args.element_id
        elif args.x is not None and args.y is not None:
            params["x"], params["y"] = args.x, args.y
        else:
            _emit({"status": "error", "error": "Provide --id or both --x and --y"})
            return
        _emit(_maybe_observe_after(_run_step(executor, "click_and_type", params), args.observe_after))
    elif cmd == "type":
        res = _run_step(executor, "type_text", {"text": args.text, "press_enter": bool(args.enter)})
        _emit(_maybe_observe_after(res, args.observe_after))
    elif cmd == "drag":
        params = {}
        if args.from_id is not None:
            params["from_element_id"] = args.from_id
        if args.to_id is not None:
            params["to_element_id"] = args.to_id
        if args.x1 is not None and args.y1 is not None:
            params["x1"], params["y1"] = args.x1, args.y1
        if args.x2 is not None and args.y2 is not None:
            params["x2"], params["y2"] = args.x2, args.y2
        _emit(_maybe_observe_after(_run_step(executor, "drag", params), args.observe_after))
    elif cmd == "scroll":
        params = {"unit": args.unit, "smooth": not args.no_smooth}
        if args.dy is not None:
            params["dy"] = args.dy
        if args.dx is not None:
            params["dx"] = args.dx
        if args.direction:
            params["direction"] = args.direction
        if args.amount:
            params["amount"] = args.amount
        if args.pixels is not None:
            params["pixels"] = args.pixels
        if args.x is not None and args.y is not None:
            params["x"], params["y"] = args.x, args.y
        _emit(_maybe_observe_after(_run_step(executor, "scroll", params), args.observe_after))
    elif cmd == "key":
        _emit(_maybe_observe_after(_run_step(executor, "press_key", {"key": args.key}), args.observe_after))
    elif cmd == "hotkey":
        keys = [k.strip() for k in args.keys.split(",") if k.strip()]
        _emit(_maybe_observe_after(_run_step(executor, "hotkey", {"keys": keys}), args.observe_after))
    elif cmd == "clipboard":
        _emit(toolbox.clipboard(args.action, args.text))
    elif cmd == "media":
        _emit(toolbox.media_control(args.action))
    elif cmd == "batch":
        try:
            steps = json.loads(args.steps_json)
            assert isinstance(steps, list)
        except Exception as exc:
            _emit({"status": "error", "error": f"Invalid batch JSON: {exc}"})
            return
        results = []
        for idx, st in enumerate(steps):
            if not isinstance(st, dict) or not st.get("tool"):
                results.append({"index": idx, "status": "error", "error": "Missing tool"})
                break
            r = _run_step(executor, str(st["tool"]), dict(st.get("args") or {}))
            results.append({"index": idx, "tool": st["tool"], **r})
            if r.get("status") != "ok":
                break
        out = {"status": "ok" if all(x.get("status") == "ok" for x in results) else "error", "results": results}
        _emit(_maybe_observe_after(out, args.observe_after))


if __name__ == "__main__":
    main()
