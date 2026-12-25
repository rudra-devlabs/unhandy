"""Click-through, per-pixel-alpha dotted selection rectangle overlay (pure Win32 + Pillow).

Renders a crisp dotted Unhandy orange border (#FF4D00) with subtle interior tint,
corner brackets, and an optional dimension / REC badge. Uses WS_EX_TRANSPARENT +
WS_EX_NOACTIVATE so it never steals focus or blocks input, and WDA_EXCLUDEFROMCAPTURE
so screenshots and screen recordings never bake the border into the captured output.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

# Win32 constants
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOOWNERZORDER = 0x0200
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
WDA_EXCLUDEFROMCAPTURE = 0x00000011
PM_REMOVE = 0x0001
WM_QUIT = 0x0012
DIB_RGB_COLORS = 0
BI_RGB = 0

ORANGE_RGB = (255, 77, 0)
SHADOW_RGBA = (0, 0, 0, 175)
BORDER_RGBA = (255, 77, 0, 255)
CORNER_RGBA = (255, 255, 255, 245)
FILL_RGBA = (255, 77, 0, 22)
REC_RGBA = (239, 68, 68, 255)
BADGE_BG_RGBA = (18, 18, 22, 225)
BADGE_TEXT_RGBA = (255, 255, 255, 255)


def render_selection_rgba(
    rect_w: int,
    rect_h: int,
    *,
    pad: int = 4,
    badge_text: str = "",
    recording: bool = False,
) -> Image.Image:
    """Render a transparent RGBA image containing a dotted selection rectangle.

    The inner rectangle occupies (pad, pad) .. (pad + rect_w - 1, pad + rect_h - 1).
    """
    rw = max(2, int(rect_w))
    rh = max(2, int(rect_h))
    badge_h = 24 if badge_text else 0
    badge_gap = 6 if badge_text else 0
    img_w = rw + pad * 2
    img_h = rh + pad * 2 + (badge_h + badge_gap if badge_text else 0)

    # Ensure enough horizontal room for the badge if the rect is tiny.
    est_badge_w = (len(badge_text) * 7 + (32 if recording else 18)) if badge_text else 0
    if est_badge_w + pad * 2 > img_w:
        img_w = est_badge_w + pad * 2

    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")

    x0, y0 = pad, pad
    x1, y1 = pad + rw - 1, pad + rh - 1
    border_col = REC_RGBA if recording else BORDER_RGBA
    fill_col = (239, 68, 68, 14) if recording else FILL_RGBA

    # Subtle interior tint (skip during recording so live video stays visually clean).
    if not recording and rw >= 4 and rh >= 4:
        draw.rectangle([x0 + 1, y0 + 1, x1 - 1, y1 - 1], fill=fill_col)

    # Dotted rectangle helper (dark underlay dash + crisp orange/red dash on top).
    dash = 6
    gap = 5
    step = dash + gap

    def _draw_dotted_h(y: int, start_x: int, end_x: int) -> None:
        if end_x < start_x:
            return
        for sx in range(start_x, end_x + 1, step):
            ex = min(end_x, sx + dash - 1)
            draw.line([(sx, y + 1), (ex, y + 1)], fill=SHADOW_RGBA, width=2)
            draw.line([(sx, y), (ex, y)], fill=border_col, width=2)

    def _draw_dotted_v(x: int, start_y: int, end_y: int) -> None:
        if end_y < start_y:
            return
        for sy in range(start_y, end_y + 1, step):
            ey = min(end_y, sy + dash - 1)
            draw.line([(x + 1, sy), (x + 1, ey)], fill=SHADOW_RGBA, width=2)
            draw.line([(x, sy), (x, ey)], fill=border_col, width=2)

    _draw_dotted_h(y0, x0, x1)
    _draw_dotted_h(y1, x0, x1)
    _draw_dotted_v(x0, y0, y1)
    _draw_dotted_v(x1, y0, y1)

    # Crisp corner L-brackets.
    arm = max(4, min(14, min(rw, rh) // 4))
    corners = [
        ((x0, y0), (x0 + arm, y0), (x0, y0 + arm)),
        ((x1, y0), (x1 - arm, y0), (x1, y0 + arm)),
        ((x0, y1), (x0 + arm, y1), (x0, y1 - arm)),
        ((x1, y1), (x1 - arm, y1), (x1, y1 - arm)),
    ]
    for p0, p1, p2 in corners:
        draw.line([p0, p1], fill=CORNER_RGBA, width=2)
        draw.line([p0, p2], fill=CORNER_RGBA, width=2)

    # Optional pill badge underneath the rectangle.
    if badge_text:
        font = ImageFont.load_default()
        try:
            bbox = draw.textbbox((0, 0), badge_text, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
        except Exception:
            tw, th = len(badge_text) * 6, 12
        dot_space = 14 if recording else 0
        bw = tw + 16 + dot_space
        bh = max(20, th + 8)
        bx0 = x0
        by0 = min(img_h - bh, y1 + badge_gap)
        bx1 = min(img_w - 1, bx0 + bw)
        by1 = by0 + bh
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=10, fill=BADGE_BG_RGBA, outline=border_col, width=1)
        tx = bx0 + 8
        if recording:
            dy = (by0 + by1) // 2
            draw.ellipse([tx, dy - 4, tx + 8, dy + 4], fill=REC_RGBA)
            tx += dot_space
        ty = by0 + (bh - th) // 2 - 1
        draw.text((tx, ty), badge_text, fill=BADGE_TEXT_RGBA, font=font)

    return img


# ------------------------------------------------------------------ Win32 Layered Window
if os.name == "nt":
    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", _POINT),
        ]

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    _user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND, wintypes.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
        wintypes.HDC, ctypes.POINTER(_POINT), wintypes.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
    ]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE


_CLASS_NAME = "UnhandySelectionRectOverlay"
_CLASS_REGISTERED = False
_CLASS_LOCK = threading.Lock()


def _premultiplied_bgra_bytes(img: Image.Image) -> bytes:
    """Convert RGBA Pillow Image into premultiplied top-down BGRA bytes for UpdateLayeredWindow."""
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    import numpy as np

    arr = np.dstack([
        np.asarray(b, dtype=np.uint16),
        np.asarray(g, dtype=np.uint16),
        np.asarray(r, dtype=np.uint16),
        np.asarray(a, dtype=np.uint16),
    ])
    alpha = arr[..., 3:4]
    arr[..., :3] = (arr[..., :3] * alpha + 127) // 255
    return arr.astype(np.uint8).tobytes()


class SelectionRectOverlay:
    """Thread-safe topmost click-through dotted rectangle overlay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: Optional[tuple[str, tuple]] = None
        self._wake = threading.Event()
        self._ready = threading.Event()
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        self._hwnd: int = 0
        self._wndproc_ref = None
        self.exclude_from_capture_ok: bool = False

    def _ensure_started(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return bool(self._hwnd)
            self._stop = False
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="unhandy-sel-overlay", daemon=True
            )
            self._thread.start()
        self._ready.wait(timeout=2.0)
        return bool(self._hwnd)

    def _register_class(self) -> None:
        global _CLASS_REGISTERED
        with _CLASS_LOCK:
            if _CLASS_REGISTERED:
                return
            hinst = _kernel32.GetModuleHandleW(None)
            self._wndproc_ref = WNDPROC(lambda h, m, w, l: _user32.DefWindowProcW(h, m, w, l))
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = _CLASS_NAME
            _user32.RegisterClassExW(ctypes.byref(wc))
            _CLASS_REGISTERED = True

    def _run_loop(self) -> None:
        hwnd = 0
        try:
            self._register_class()
            hinst = _kernel32.GetModuleHandleW(None)
            ex_style = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            hwnd = int(
                _user32.CreateWindowExW(
                    ex_style, _CLASS_NAME, "Unhandy Selection", WS_POPUP,
                    0, 0, 10, 10, None, None, hinst, None,
                )
                or 0
            )
            self._hwnd = hwnd
            if hwnd:
                # Best-effort: keep dotted border invisible to screen capture/recording APIs on Win10 2004+.
                try:
                    self.exclude_from_capture_ok = bool(
                        _user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
                    )
                except Exception:
                    self.exclude_from_capture_ok = False
        finally:
            self._ready.set()

        if not hwnd:
            return

        msg = _MSG()
        try:
            while not self._stop:
                while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_QUIT:
                        self._stop = True
                        break
                    _user32.TranslateMessage(ctypes.byref(msg))
                    _user32.DispatchMessageW(ctypes.byref(msg))
                cmd = None
                with self._lock:
                    if self._pending is not None:
                        cmd = self._pending
                        self._pending = None
                if cmd is not None:
                    kind, args = cmd
                    if kind == "show":
                        self._apply_show(*args)
                    elif kind == "hide":
                        _user32.ShowWindow(hwnd, SW_HIDE)
                self._wake.wait(timeout=0.016)
                self._wake.clear()
        finally:
            if hwnd:
                try:
                    _user32.DestroyWindow(hwnd)
                except Exception:
                    pass
                self._hwnd = 0

    def _apply_show(self, left: int, top: int, right: int, bottom: int, badge_text: str, recording: bool) -> None:
        hwnd = self._hwnd
        if not hwnd:
            return
        pad = 4
        rw = max(2, int(right) - int(left))
        rh = max(2, int(bottom) - int(top))
        img = render_selection_rgba(rw, rh, pad=pad, badge_text=badge_text, recording=recording)
        iw, ih = img.size
        bgra = _premultiplied_bgra_bytes(img)

        wx = int(left) - pad
        wy = int(top) - pad

        screen_dc = _user32.GetDC(None)
        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        hbmp = None
        old_obj = None
        try:
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = iw
            bmi.bmiHeader.biHeight = -ih  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            bits = ctypes.c_void_p()
            hbmp = _gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                return
            ctypes.memmove(bits.value, bgra, len(bgra))
            old_obj = _gdi32.SelectObject(mem_dc, hbmp)

            pt_dst = _POINT(wx, wy)
            pt_src = _POINT(0, 0)
            sz = _SIZE(iw, ih)
            blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            _user32.UpdateLayeredWindow(
                hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
                mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
            )
            _user32.SetWindowPos(
                hwnd, HWND_TOPMOST, wx, wy, iw, ih,
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOOWNERZORDER,
            )
        finally:
            if old_obj:
                _gdi32.SelectObject(mem_dc, old_obj)
            if hbmp:
                _gdi32.DeleteObject(hbmp)
            _gdi32.DeleteDC(mem_dc)
            _user32.ReleaseDC(None, screen_dc)

    def show_rect(
        self,
        left: int,
        top: int,
        right: int,
        bottom: int,
        *,
        badge_text: str = "",
        recording: bool = False,
    ) -> bool:
        if not self._ensure_started():
            return False
        l, r = (int(left), int(right)) if int(left) <= int(right) else (int(right), int(left))
        t, b = (int(top), int(bottom)) if int(top) <= int(bottom) else (int(bottom), int(top))
        with self._lock:
            self._pending = ("show", (l, t, r, b, str(badge_text or ""), bool(recording)))
        self._wake.set()
        return True

    def hide(self) -> None:
        if not self._hwnd:
            return
        with self._lock:
            self._pending = ("hide", ())
        self._wake.set()
        time.sleep(0.025)

    def close(self) -> None:
        self._stop = True
        self._wake.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._thread = None
