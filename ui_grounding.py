import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from difflib import SequenceMatcher
import math
import re
import threading
import time
from typing import Optional

from PIL import Image, ImageDraw, ImageFont
import uiautomation as auto


_user32 = ctypes.windll.user32


@dataclass(frozen=True)
class UIElement:
    id: int
    name: str
    auto_id: str
    left: int
    top: int
    right: int
    bottom: int
    cx: int
    cy: int
    control_type: int = 0
    enabled: bool = True


_CONTROL_TYPE_LABELS: dict[int, str] = {
    auto.ControlType.ButtonControl: "button",
    auto.ControlType.EditControl: "edit",
    auto.ControlType.TabItemControl: "tab",
    auto.ControlType.MenuItemControl: "menu_item",
    auto.ControlType.HyperlinkControl: "link",
    auto.ControlType.CheckBoxControl: "checkbox",
    auto.ControlType.RadioButtonControl: "radio",
    auto.ControlType.ComboBoxControl: "combo",
    auto.ControlType.ListItemControl: "list_item",
    auto.ControlType.TreeItemControl: "tree_item",
    auto.ControlType.SplitButtonControl: "split_btn",
    auto.ControlType.SliderControl: "slider",
}


def control_type_name(ctype: int) -> str:
    """Return a short human-readable label for a UIA ControlType id."""
    return _CONTROL_TYPE_LABELS.get(ctype, "control")


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


_OVERLAY_TITLES: frozenset[str] = frozenset({
    "ai response box",
    "action target ring",
    "gemini 4 live overlay",
    "unhandy",
    "unhandy overlay",
    "unhandy response box",
    "free-drive overlay",
    "unhandy notch",
    "cursor fx test",
})


def is_overlay_title(title: str) -> bool:
    return (title or "").strip().lower() in _OVERLAY_TITLES


def _window_title(hwnd: int) -> str:
    try:
        length = int(_user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()
    except Exception:
        return ""


def _get_target_hwnd(exclude_hwnd: int = 0) -> int:
    """Return foreground window HWND, skipping all Unhandy overlay windows if focused."""
    fg = _user32.GetForegroundWindow()
    if fg and fg != exclude_hwnd and not is_overlay_title(_window_title(int(fg))):
        return int(fg)

    GW_HWNDNEXT = 2
    hwnd = _user32.GetTopWindow(None)
    while hwnd:
        if hwnd != exclude_hwnd and _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
            if not is_overlay_title(_window_title(int(hwnd))):
                rect = wintypes.RECT()
                if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    if (rect.right - rect.left) > 100 and (rect.bottom - rect.top) > 100:
                        return int(hwnd)
        hwnd = _user32.GetWindow(hwnd, GW_HWNDNEXT)
    return 0


class UIAScanner:
    """Asynchronous Windows UI Automation scanner for semantic coordinate snapping."""

    MAX_ELEMENTS = 160

    def __init__(self, exclude_hwnd: int = 0) -> None:
        self._exclude_hwnd = exclude_hwnd
        self._lock = threading.Lock()
        self._elements: list[UIElement] = []
        self._screen_size: tuple[int, int] = (1920, 1080)
        self._last_hwnd: int = 0
        self._refresh_event = threading.Event()
        self._scan_done_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def set_exclude_hwnd(self, hwnd: int) -> None:
        self._exclude_hwnd = hwnd

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, daemon=True, name="uia-scanner")
        self._thread.start()
        self._refresh_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._refresh_event.set()

    def trigger_refresh(self) -> None:
        self._refresh_event.set()

    def begin_refresh(self) -> None:
        """Start an asynchronous UIA refresh now so callers can overlap capture/encoding."""
        self._scan_done_event.clear()
        self._refresh_event.set()

    def wait_refresh(self, timeout: float = 0.22) -> None:
        """Wait for an in-flight `begin_refresh()` to complete."""
        self._scan_done_event.wait(timeout=timeout)

    def refresh_and_wait(self, timeout: float = 0.25) -> None:
        self.begin_refresh()
        self.wait_refresh(timeout=timeout)

    def get_snapshot(self) -> tuple[list[UIElement], tuple[int, int]]:
        with self._lock:
            return list(self._elements), self._screen_size

    def get_foreground_target_info(self) -> tuple[int, str]:
        """Return (hwnd, title) for the current non-overlay target foreground window."""
        hwnd = _get_target_hwnd(self._exclude_hwnd)
        if not hwnd:
            return 0, ""
        return int(hwnd), _window_title(int(hwnd))

    def scan_vocab_texts(self, max_items: int = 180) -> tuple[int, str, list[str]]:
        """Collect visible UIA text/label strings from the active window for STT vocabulary.

        Runs independently from `_scan_once()` so visual clicking snapshot size and latency
        are completely unaffected. Password controls and offscreen nodes are skipped.
        """
        fg_hwnd = _get_target_hwnd(self._exclude_hwnd)
        fg_title = _window_title(fg_hwnd) if fg_hwnd else ""
        if not fg_hwnd:
            return 0, "", []

        collected: list[str] = []
        seen: set[str] = set()

        def _push(raw: str) -> None:
            if not raw:
                return
            clean = " ".join(raw.replace("\r", " ").replace("\n", " ").split()).strip()
            if len(clean) < 2 or len(clean) > 160:
                return
            key = clean.lower()
            if key in seen:
                return
            seen.add(key)
            collected.append(clean)

        # Always include the foreground window title first.
        _push(fg_title)

        # Also harvest already-cached interactive element names (0 ms, no extra COM calls).
        with self._lock:
            cached = list(self._elements)
        for el in cached:
            if el.name:
                _push(el.name)
            if len(collected) >= max_items:
                return int(fg_hwnd), fg_title, collected[:max_items]

        # Lightweight COM scan for non-interactive visible text nodes (titles, labels, headers, docs).
        try:
            with auto.UIAutomationInitializerInThread():
                uia = auto.uiautomation._AutomationClient.instance().IUIAutomation
                root = uia.ElementFromHandle(fg_hwnd)
                if root is None:
                    return int(fg_hwnd), fg_title, collected[:max_items]
                text_types = [
                    auto.ControlType.TextControl,
                    auto.ControlType.HeaderItemControl,
                    auto.ControlType.TitleBarControl,
                    auto.ControlType.DataItemControl,
                    auto.ControlType.DocumentControl,
                ]
                conds = [uia.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, t) for t in text_types]
                cond = conds[0]
                for c in conds[1:]:
                    cond = uia.CreateOrCondition(cond, c)
                not_off = uia.CreatePropertyCondition(auto.PropertyId.IsOffscreenProperty, False)
                final_cond = uia.CreateAndCondition(cond, not_off)
                arr = root.FindAll(4, final_cond)  # 4 = TreeScope_Descendants
                if arr:
                    limit = min(int(arr.Length), max_items * 2)
                    for i in range(limit):
                        if len(collected) >= max_items:
                            break
                        try:
                            el = arr.GetElement(i)
                            if bool(el.CurrentIsPassword):
                                continue
                            name = (el.CurrentName or "").strip()
                            if name:
                                _push(name)
                        except Exception:
                            continue
        except Exception:
            pass

        return int(fg_hwnd), fg_title, collected[:max_items]

    def get_by_id(self, element_id: int) -> Optional[UIElement]:
        """Return the UIElement matching 1-based element_id from the latest snapshot."""
        with self._lock:
            for el in self._elements:
                if el.id == element_id:
                    return el
        return None

    def format_elements_text(self, max_items: int = 120) -> str:
        """Format the current UIA elements as a compact numbered list for the agent."""
        elements, (sw, sh) = self.get_snapshot()
        sw = max(1, sw)
        sh = max(1, sh)
        if not elements:
            return "UIA elements: (none detected)"
        lines: list[str] = []
        for el in elements[:max_items]:
            label = (el.name or el.auto_id or "").replace("\r", " ").replace("\n", " ").strip()
            if len(label) > 60:
                label = label[:57] + "..."
            nx = int(round(el.cx * 1000.0 / sw))
            ny = int(round(el.cy * 1000.0 / sh))
            ctype = control_type_name(el.control_type)
            state_tag = "" if el.enabled else " [disabled]"
            lines.append(f"[{el.id}] {ctype} {label!r} @({nx},{ny}){state_tag}")
        if len(elements) > max_items:
            lines.append(f"... ({len(elements) - max_items} more elements omitted)")
        return "\n".join(lines)

    def _ensure_fresh_snapshot(self) -> list[UIElement]:
        current_hwnd = _get_target_hwnd(self._exclude_hwnd)
        if current_hwnd and current_hwnd != self._last_hwnd and self._thread and self._thread.is_alive():
            self.refresh_and_wait(timeout=0.45)

        with self._lock:
            return list(self._elements)

    def find_element_at(self, px: int, py: int) -> Optional[str]:
        """Return a short label for the UI control at (px, py), checking cache then live UIA."""
        elements = self._ensure_fresh_snapshot()
        best_area: Optional[int] = None
        best_label: Optional[str] = None
        for el in elements:
            if el.left <= px <= el.right and el.top <= py <= el.bottom:
                label = (el.name or el.auto_id).strip()
                if not label:
                    continue
                area = max(1, (el.right - el.left) * (el.bottom - el.top))
                if best_area is None or area < best_area:
                    best_area = area
                    best_label = label
        if best_label:
            return best_label[:64]

        try:
            with auto.UIAutomationInitializerInThread():
                ctrl = auto.ControlFromPoint(int(px), int(py))
                if ctrl is not None:
                    raw_name = (ctrl.Name or "").strip()
                    auto_id = (ctrl.AutomationId or "").strip()
                    label = raw_name or auto_id
                    if label:
                        return label[:64]
        except Exception:
            pass
        return None

    @staticmethod
    def _score_label(query: str, q_tokens: set[str], el: UIElement) -> float:
        label_l = el.name.strip().lower()
        auto_l = el.auto_id.strip().lower()
        haystack_l = f"{label_l} {auto_l}".strip()
        if not haystack_l:
            return 0.0
        if label_l == query:
            return 1.0
        if query in label_l:
            len_penalty = min(0.18, max(0.0, (len(label_l) - len(query)) * 0.006))
            return 0.94 - len_penalty
        if q_tokens:
            h_tokens = _tokenize(haystack_l)
            overlap = len(q_tokens & h_tokens)
            ratio = overlap / len(q_tokens)
            # Require strong token coverage (>= 85%) so single-word overlap never hijacks unrelated controls.
            if ratio >= 0.85:
                return 0.86 + 0.08 * ratio
        if label_l:
            sim = SequenceMatcher(None, query, label_l[: max(len(query) + 8, 28)]).ratio()
            if sim >= 0.86:
                return sim * 0.92
        return 0.0

    def find_by_name(self, target_name: str, min_score: float = 0.90) -> Optional[tuple[UIElement, float]]:
        """Find the best matching UIA element anywhere on the active window/taskbar by name."""
        query = (target_name or "").strip().lower()
        if not query:
            return None
        q_tokens = _tokenize(query)
        elements = self._ensure_fresh_snapshot()
        best: Optional[tuple[UIElement, float]] = None
        for el in elements:
            score = self._score_label(query, q_tokens, el)
            if score >= min_score and (best is None or score > best[1]):
                best = (el, score)
        return best

    def find_nearest_match(
        self,
        target_name: str,
        px: int,
        py: int,
        max_radius_px: int = 75,
    ) -> Optional[tuple[UIElement, float, float]]:
        """Find nearest UIA element near (px, py) matching target_name strictly."""
        query = (target_name or "").strip().lower()
        if not query:
            return None
        q_tokens = _tokenize(query)
        elements = self._ensure_fresh_snapshot()

        wants_close = "close" in q_tokens
        wants_input = bool(q_tokens & {"search", "input", "box", "field", "filter"})
        canvas_shape_tokens = {"rectangle", "ellipse", "circle", "line", "arrow", "diamond", "text", "shape"}
        wants_shape = bool(q_tokens & canvas_shape_tokens)

        best: Optional[tuple[UIElement, float, float, float]] = None  # (el, dist, score, rank)
        for el in elements:
            if not el.name.strip() and not el.auto_id.strip():
                continue

            dist = math.hypot(el.cx - px, el.cy - py)
            if dist > max_radius_px:
                continue

            # Guard against snapping canvas shape clicks below a toolbar upward onto tool buttons
            if wants_shape and py > 200 and el.cy < 180 and (py - el.cy) > 40:
                continue

            haystack_l = f"{el.name.strip().lower()} {el.auto_id.strip().lower()}".strip()

            # Guard against snapping close/input clicks onto wrong tab headers
            if wants_close and "close" not in haystack_l and "dismiss" not in haystack_l:
                continue
            if wants_input and el.control_type == auto.ControlType.TabItemControl:
                continue

            score = self._score_label(query, q_tokens, el)
            if score < 0.85:
                continue

            rank = score * 1000.0 - dist
            if best is None or rank > best[3]:
                best = (el, dist, score, rank)

        if best is not None:
            return best[0], best[1], best[2]
        return None

    def _worker(self) -> None:
        with auto.UIAutomationInitializerInThread():
            uia = auto.uiautomation._AutomationClient.instance().IUIAutomation
            types = [
                auto.ControlType.ButtonControl,
                auto.ControlType.EditControl,
                auto.ControlType.TabItemControl,
                auto.ControlType.MenuItemControl,
                auto.ControlType.HyperlinkControl,
                auto.ControlType.CheckBoxControl,
                auto.ControlType.RadioButtonControl,
                auto.ControlType.ComboBoxControl,
                auto.ControlType.ListItemControl,
                auto.ControlType.TreeItemControl,
                auto.ControlType.SplitButtonControl,
                auto.ControlType.SliderControl,
            ]
            conds = [uia.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, t) for t in types]
            cond = conds[0]
            for c in conds[1:]:
                cond = uia.CreateOrCondition(cond, c)
            not_off = uia.CreatePropertyCondition(auto.PropertyId.IsOffscreenProperty, False)
            final_cond = uia.CreateAndCondition(cond, not_off)

            while not self._stop_event.is_set():
                self._refresh_event.wait(timeout=1.2)
                self._refresh_event.clear()
                if self._stop_event.is_set():
                    break
                try:
                    self._scan_once(uia, final_cond)
                except Exception:
                    pass
                finally:
                    self._scan_done_event.set()
                if not self._refresh_event.is_set():
                    self._refresh_event.wait(timeout=0.10)

    def _scan_once(self, uia, final_cond) -> None:
        sw = max(1, int(_user32.GetSystemMetrics(0)))
        sh = max(1, int(_user32.GetSystemMetrics(1)))
        fg_hwnd = _get_target_hwnd(self._exclude_hwnd)
        tray_hwnd = _user32.FindWindowW("Shell_TrayWnd", None)

        # Also include visible popup/menu windows owned by the foreground process (e.g. open File menu)
        scan_hwnds: list[int] = []
        if fg_hwnd:
            fg_pid = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
            if fg_pid.value:
                top_hwnd = _user32.GetTopWindow(None)
                checked = 0
                while top_hwnd and checked < 25:
                    checked += 1
                    if top_hwnd != fg_hwnd and top_hwnd != self._exclude_hwnd and _user32.IsWindowVisible(top_hwnd):
                        p = wintypes.DWORD(0)
                        _user32.GetWindowThreadProcessId(top_hwnd, ctypes.byref(p))
                        if p.value == fg_pid.value:
                            r_pop = wintypes.RECT()
                            if _user32.GetWindowRect(top_hwnd, ctypes.byref(r_pop)):
                                pw = r_pop.right - r_pop.left
                                ph = r_pop.bottom - r_pop.top
                                if pw > 30 and ph > 30 and not (pw > int(sw * 0.9) and ph > int(sh * 0.9)):
                                    scan_hwnds.append(int(top_hwnd))
                    top_hwnd = _user32.GetWindow(top_hwnd, 2)  # GW_HWNDNEXT
            scan_hwnds.append(fg_hwnd)
        if tray_hwnd:
            scan_hwnds.append(int(tray_hwnd))

        roots = []
        for h in scan_hwnds:
            if h:
                try:
                    el = uia.ElementFromHandle(h)
                    if el:
                        roots.append((h, el))
                except Exception:
                    pass

        candidates: list[tuple[int, UIElement]] = []
        seen: set[tuple[int, int, str]] = set()

        for h, root in roots:
            try:
                arr = root.FindAll(4, final_cond)  # 4 = TreeScope_Descendants
            except Exception:
                continue
            if not arr:
                continue
            limit = min(arr.Length, 320)
            for i in range(limit):
                try:
                    el = arr.GetElement(i)
                    rect = el.CurrentBoundingRectangle
                    w = rect.right - rect.left
                    h_box = rect.bottom - rect.top
                    if w < 12 or h_box < 12 or (w * h_box) < 200:
                        continue
                    if w > int(sw * 0.85) and h_box > int(sh * 0.85):
                        continue
                    if rect.right <= 0 or rect.bottom <= 0 or rect.left >= sw or rect.top >= sh:
                        continue
                    name = (el.CurrentName or "").strip()
                    auto_id = (el.CurrentAutomationId or "").strip()
                    ctype = int(el.CurrentControlType or 0)
                    is_enabled = bool(el.CurrentIsEnabled)
                except Exception:
                    continue

                vis_left = max(0, int(rect.left))
                vis_top = max(0, int(rect.top))
                vis_right = min(sw - 1, int(rect.right))
                vis_bottom = min(sh - 1, int(rect.bottom))
                vis_w = vis_right - vis_left
                vis_h = vis_bottom - vis_top
                # Ignore elements scrolled almost entirely off-screen so cx/cy never clamps to y=0 / x=0.
                if vis_w < 12 or vis_h < 12 or (vis_w * vis_h) < 200:
                    continue
                if vis_h < min(20, max(12, int(h_box * 0.25))) or vis_w < min(20, max(12, int(w * 0.25))):
                    continue

                cx = (vis_left + vis_right) // 2
                cy = (vis_top + vis_bottom) // 2
                dedup_key = (cx // 14, cy // 14, name[:24])
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                # Prioritize popup menus first, then top bars/taskbar, then main body
                if h != fg_hwnd and h != tray_hwnd:
                    priority = 0
                elif h == tray_hwnd or vis_top < 140:
                    priority = 1
                else:
                    priority = 2
                candidates.append(
                    (
                        priority,
                        UIElement(
                            id=0,
                            name=name,
                            auto_id=auto_id,
                            left=vis_left,
                            top=vis_top,
                            right=vis_right,
                            bottom=vis_bottom,
                            cx=cx,
                            cy=cy,
                            control_type=ctype,
                            enabled=is_enabled,
                        ),
                    )
                )

        candidates.sort(key=lambda pair: (pair[0], pair[1].top, pair[1].left))
        items: list[UIElement] = []
        for idx, (_, elem) in enumerate(candidates[: self.MAX_ELEMENTS], 1):
            items.append(
                UIElement(
                    id=idx,
                    name=elem.name,
                    auto_id=elem.auto_id,
                    left=elem.left,
                    top=elem.top,
                    right=elem.right,
                    bottom=elem.bottom,
                    cx=elem.cx,
                    cy=elem.cy,
                    control_type=elem.control_type,
                    enabled=elem.enabled,
                )
            )

        with self._lock:
            self._elements = items
            self._screen_size = (sw, sh)
            self._last_hwnd = fg_hwnd


# ------------------------------------------------------------------ Frame Annotator
_FONT = ImageFont.load_default()


def annotate_frame(img: Image.Image) -> Image.Image:
    """Draw a clean 0-1000 cyan coordinate grid (100..900 lines & ticks) on the AI frame copy."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    w, h = base.size
    grid_color = (0, 220, 255, 55)
    half_grid_color = (0, 220, 255, 22)
    label_bg = (15, 18, 24, 175)
    label_fg = (120, 235, 255, 225)
    # Subtle 50-unit midpoint guides so visual clicks don't drift 15-20px off between 100-unit lines.
    for half_tick in range(50, 1000, 100):
        hx = int(round(w * half_tick / 1000.0))
        hy = int(round(h * half_tick / 1000.0))
        draw.line([(hx, 0), (hx, h)], fill=half_grid_color, width=1)
        draw.line([(0, hy), (w, hy)], fill=half_grid_color, width=1)
    for tick in range(100, 1000, 100):
        gx = int(round(w * tick / 1000.0))
        gy = int(round(h * tick / 1000.0))
        draw.line([(gx, 0), (gx, h)], fill=grid_color, width=1)
        draw.line([(0, gy), (w, gy)], fill=grid_color, width=1)

        t_str = str(tick)
        draw.rectangle([gx + 2, 2, gx + 26, 14], fill=label_bg)
        draw.text((gx + 4, 2), t_str, fill=label_fg, font=_FONT)
        draw.rectangle([2, gy + 2, 26, gy + 14], fill=label_bg)
        draw.text((4, gy + 2), t_str, fill=label_fg, font=_FONT)

    return Image.alpha_composite(base, overlay).convert("RGB")
