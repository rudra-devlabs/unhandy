"""Hardware-composited per-pixel alpha WebView2 HUD overlay for Desktop Assistant.

Uses a minimal in-memory compiled C# WinForms Form (`TrueGlassForm` with
`WS_EX_NOREDIRECTIONBITMAP` + `DwmExtendFrameIntoClientArea(-1)`) hosting
Microsoft Edge WebView2 (`DefaultBackgroundColor = Color.Transparent`),
eliminating the WinForms GDI redirection surface (`(240,240,240)` / white box)
across initial creation, dynamic resizes, moves, and show/hide cycles.

Three independent always-on-top, capture-excluded (`WDA_EXCLUDEFROMCAPTURE`) windows:
1. Top-center AI Response Box: pinned to the top-center zone regardless of pill
   position; click-through (`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`,
   `WM_NCHITTEST -> HTTRANSPARENT`, WebView2 `Enabled = False`), circulating
   blurred rainbow neon border, italic serif typewriter reveal, auto-growing height.
2. Bottom draggable Control Pill + Collapsible Chatbox: switches between Gemini 4
   Live and compact Qwen 4 35B controls while preserving target window focus.
3. Pre-warmed Target Ring reticle: flashes at clicked screen coordinates.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import queue
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

import clr
import webview

clr.AddReference("System")
clr.AddReference("System.Drawing")
clr.AddReference("System.Windows.Forms")

from Microsoft.CSharp import CSharpCodeProvider
from System import Activator, IntPtr
from System.CodeDom.Compiler import CompilerParameters
from System.Drawing import Color, Point, Size
from System.Threading import ApartmentState, Thread as ClrThread, ThreadStart
import System.Windows.Forms as WinForms

_WV2_LIB_DIR = os.path.join(os.path.dirname(webview.__file__), "lib")
clr.AddReference(os.path.join(_WV2_LIB_DIR, "Microsoft.Web.WebView2.Core.dll"))
clr.AddReference(os.path.join(_WV2_LIB_DIR, "Microsoft.Web.WebView2.WinForms.dll"))
from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties, WebView2


# ---------------------------------------------------------------------------
# Compiled WinForms DWM DirectComposition Glass Form (WS_EX_NOREDIRECTIONBITMAP)
# ---------------------------------------------------------------------------

_GLASS_CS = r"""
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public class TrueGlassForm : Form {
    [StructLayout(LayoutKind.Sequential)]
    struct MARGINS { public int l, r, t, b; }

    [DllImport("dwmapi.dll")]
    static extern int DwmExtendFrameIntoClientArea(IntPtr hWnd, ref MARGINS m);

    [DllImport("user32.dll")]
    static extern bool SetLayeredWindowAttributes(IntPtr hwnd, uint crKey, byte bAlpha, uint dwFlags);

    protected virtual bool ClickThrough { get { return false; } }

    public TrueGlassForm() {
        this.SetStyle(ControlStyles.SupportsTransparentBackColor | ControlStyles.Opaque, true);
        this.FormBorderStyle = FormBorderStyle.None;
        this.ShowInTaskbar = false;
        this.TopMost = true;
        this.StartPosition = FormStartPosition.Manual;
        this.BackColor = Color.Transparent;
    }

    protected override bool ShowWithoutActivation {
        get { return ClickThrough; }
    }

    protected override CreateParams CreateParams {
        get {
            CreateParams cp = base.CreateParams;
            cp.ExStyle |= 0x00200000; // WS_EX_NOREDIRECTIONBITMAP
            cp.ExStyle |= 0x00000080; // WS_EX_TOOLWINDOW
            if (ClickThrough) {
                cp.ExStyle |= 0x00080000; // WS_EX_LAYERED (required for cross-thread WS_EX_TRANSPARENT hit-test pass-through)
                cp.ExStyle |= 0x08000000; // WS_EX_NOACTIVATE
                cp.ExStyle |= 0x00000020; // WS_EX_TRANSPARENT
            }
            return cp;
        }
    }

    protected override void OnHandleCreated(EventArgs e) {
        base.OnHandleCreated(e);
        MARGINS m = new MARGINS { l = -1, r = -1, t = -1, b = -1 };
        DwmExtendFrameIntoClientArea(this.Handle, ref m);
        if (ClickThrough) {
            SetLayeredWindowAttributes(this.Handle, 0, 255, 2); // LWA_ALPHA = 2
        }
    }

    protected override void OnPaintBackground(PaintEventArgs e) {
        // Keep redirection-free DWM composition transparent
    }

    protected override void WndProc(ref Message m) {
        if (ClickThrough && m.Msg == 0x0084) { // WM_NCHITTEST
            m.Result = (IntPtr)(-1); // HTTRANSPARENT
            return;
        }
        base.WndProc(ref m);
    }
}

public class TrueGlassClickThroughForm : TrueGlassForm {
    protected override bool ClickThrough { get { return true; } }
}
"""


def _compile_glass_forms():
    provider = CSharpCodeProvider()
    cp = CompilerParameters()
    cp.GenerateInMemory = True
    cp.ReferencedAssemblies.Add("System.dll")
    cp.ReferencedAssemblies.Add("System.Drawing.dll")
    cp.ReferencedAssemblies.Add("System.Windows.Forms.dll")
    res = provider.CompileAssemblyFromSource(cp, _GLASS_CS)
    if res.Errors.HasErrors:
        msgs = "; ".join(str(e) for e in res.Errors)
        raise RuntimeError(f"Failed to compile TrueGlassForm: {msgs}")
    asm = res.CompiledAssembly
    return asm.GetType("TrueGlassForm"), asm.GetType("TrueGlassClickThroughForm")


_TrueGlassFormType, _TrueGlassClickThroughFormType = _compile_glass_forms()


# ---------------------------------------------------------------------------
# Win32 constants & helpers
# ---------------------------------------------------------------------------

WDA_EXCLUDEFROMCAPTURE = 0x00000011
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
VK_SPACE = 0x20
WH_MOUSE_LL = 14
LLMHF_INJECTED = 0x00000001

HOTKEYS = [
    (1, MOD_ALT | MOD_NOREPEAT, VK_SPACE, "chat"),
    (2, MOD_ALT | MOD_NOREPEAT, ord("S"), "subtitles"),
    (4, MOD_ALT | MOD_NOREPEAT, ord("V"), "toggle_mic"),
    (5, MOD_ALT | MOD_NOREPEAT, ord("Q"), "quit"),
    (10, MOD_ALT | MOD_NOREPEAT, ord("R"), "toggle_actions"),
]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", ctypes.wintypes.POINT),
        ("mouseData", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


_MOUSE_HOOK_PROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM
)


def _win32_activate_hwnd(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd):
            return
        cur_fg = int(user32.GetForegroundWindow() or 0)
        if cur_fg == hwnd:
            return
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        a_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        a_tg = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.SetForegroundWindow(hwnd)
        finally:
            if a_tg:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if a_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def _win32_exclude_capture(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def _win32_dpi_scale(hwnd: int = 0) -> float:
    if sys.platform != "win32":
        return 1.0
    try:
        dpi = int(ctypes.windll.user32.GetDpiForWindow(hwnd)) if hwnd else int(ctypes.windll.user32.GetDpiForSystem())
        if dpi > 0:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _win32_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _win32_restore_focus(target_hwnd: int, blocked_hwnds: set[int]) -> None:
    if sys.platform != "win32" or not target_hwnd or target_hwnd in blocked_hwnds:
        return
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(target_hwnd):
            return
        cur_fg = int(user32.GetForegroundWindow() or 0)
        if cur_fg == target_hwnd:
            return
        fg_tid = user32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(target_hwnd, None)
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        attached_tgt = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.SetForegroundWindow(target_hwnd)
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# HTML / CSS / JS templates (using native WebView2 postMessage bridge)
# ---------------------------------------------------------------------------

_BOX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  @font-face {
    font-family: "Fraunces";
    src: url("__FRAUNCES_ITALIC_DATA_URI__") format("woff2");
    font-style: italic;
    font-weight: 400 700;
    font-display: block;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: transparent !important;
    overflow: hidden;
    user-select: none;
    pointer-events: none;
  }
  .stage {
    position: relative;
    width: 100%;
    padding: 0 24px 28px 24px;
    display: flex;
    justify-content: center;
    align-items: flex-start;
  }
  .notch-wrap {
    position: relative;
    display: inline-flex;
    align-items: stretch;
    justify-content: center;
    max-width: 100%;
    min-width: 170px;
    opacity: 0;
    transform: translateY(-108%);
    transition:
      opacity 0.22s ease,
      transform 0.34s cubic-bezier(0.22, 1, 0.36, 1);
    filter:
      drop-shadow(0 12px 24px rgba(0, 0, 0, 0.46))
      drop-shadow(0 4px 16px rgba(255, 80, 23, 0.28));
    will-change: transform, opacity;
  }
  .notch-wrap.visible {
    opacity: 1;
    transform: translateY(0);
  }
  .notch-svg {
    position: absolute;
    left: 0;
    top: 0;
    width: 100%;
    height: 100%;
    overflow: visible;
    pointer-events: none;
    z-index: 0;
  }
  .notch-content {
    position: relative;
    z-index: 2;
    padding: 5px 30px 8px 30px;
    min-height: 32px;
    max-width: min(560px, calc(100vw - 96px));
    max-height: 240px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 1px;
  }
  .badge {
    display: none;
    font-family: "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
    font-size: 9px;
    font-weight: 800;
    letter-spacing: 0.11em;
    text-transform: uppercase;
    color: #ff6b2f;
    background: #09090b;
    padding: 2px 7px;
    border-radius: 999px;
    line-height: 1.2;
    box-shadow: 0 1px 0 rgba(255, 255, 255, 0.32);
  }
  .notch-wrap.notice .badge { display: inline-block; }
  .card-text {
    width: 100%;
    font-family: "Fraunces", "Palatino Linotype", "Book Antiqua", Georgia, serif;
    font-style: italic;
    font-size: 16px;
    font-weight: 600;
    line-height: 1.24;
    letter-spacing: -0.005em;
    font-variation-settings: "SOFT" 100, "WONK" 1;
    color: #09090b;
    text-align: center;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 214px;
    overflow-y: auto;
    scrollbar-width: none;
    text-shadow: 0 1px 0 rgba(255, 196, 152, 0.38);
  }
  .card-text::-webkit-scrollbar { display: none; }
  .caret {
    display: inline-block;
    width: 2px;
    height: 1.0em;
    vertical-align: -0.13em;
    margin-left: 2px;
    background: #09090b;
    border-radius: 1px;
    opacity: 0;
    transition: opacity 0.18s ease;
  }
  .caret.active {
    opacity: 0.92;
    animation: blink 0.8s ease-in-out infinite;
  }
  @keyframes blink {
    0%, 100% { opacity: 0.92; }
    50% { opacity: 0.12; }
  }
  @media (prefers-reduced-motion: reduce) {
    .notch-wrap { transition: opacity 0.12s ease; transform: none; }
    .sheen-anim { display: none; }
  }
</style>
</head>
<body>
<div class="stage" id="stage">
  <div class="notch-wrap" id="shell">
    <svg class="notch-svg" id="notchSvg" xmlns="http://www.w3.org/2000/svg" preserveAspectRatio="none">
      <defs>
        <!-- Polished brushed chrome rim matching Unhandy Chrome cursor -->
        <linearGradient id="chromeRim" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stop-color="#f7f9fc"/>
          <stop offset="14%" stop-color="#cfd5de"/>
          <stop offset="28%" stop-color="#4d535d"/>
          <stop offset="44%" stop-color="#ffffff"/>
          <stop offset="58%" stop-color="#8b929d"/>
          <stop offset="72%" stop-color="#22252b"/>
          <stop offset="86%" stop-color="#e9edf3"/>
          <stop offset="100%" stop-color="#aeb4be"/>
        </linearGradient>

        <!-- Animated specular glint gliding along the chrome edge -->
        <linearGradient id="chromeSheen" x1="-60%" y1="0%" x2="40%" y2="0%">
          <stop offset="0%" stop-color="#ffffff" stop-opacity="0"/>
          <stop offset="45%" stop-color="#ffffff" stop-opacity="0.92"/>
          <stop offset="55%" stop-color="#fff4ec" stop-opacity="0.72"/>
          <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
          <animate attributeName="x1" values="-80%;140%;140%" keyTimes="0;0.55;1" dur="4.8s" repeatCount="indefinite"/>
          <animate attributeName="x2" values="-10%;210%;210%" keyTimes="0;0.55;1" dur="4.8s" repeatCount="indefinite"/>
        </linearGradient>

        <!-- Signature Unhandy orange enamel fill (#ff5017) -->
        <linearGradient id="orangeFill" x1="0%" y1="0%" x2="0%" y2="100%">
          <stop offset="0%" stop-color="#ff7439"/>
          <stop offset="32%" stop-color="#ff5017"/>
          <stop offset="100%" stop-color="#db3805"/>
        </linearGradient>

        <!-- Amber enamel fill for NOTICE/CLI alerts -->
        <linearGradient id="noticeFill" x1="0%" y1="0%" x2="0%" y2="100%">
          <stop offset="0%" stop-color="#ffc347"/>
          <stop offset="42%" stop-color="#ff8a1f"/>
          <stop offset="100%" stop-color="#e05208"/>
        </linearGradient>

        <!-- Subtle lacquered top gloss reflection -->
        <radialGradient id="topGlaze" cx="50%" cy="0%" r="72%">
          <stop offset="0%" stop-color="#ffffff" stop-opacity="0.30"/>
          <stop offset="55%" stop-color="#ffd2b8" stop-opacity="0.08"/>
          <stop offset="100%" stop-color="#ff5017" stop-opacity="0"/>
        </radialGradient>

        <!-- Hard clip at y=0 so top edge stays razor-flush with monitor bezel -->
        <clipPath id="topFlushClip">
          <rect id="clipRect" x="-30" y="0" width="900" height="400"/>
        </clipPath>
      </defs>

      <g clip-path="url(#topFlushClip)">
        <!-- Outer gunmetal enamel thickness rim -->
        <path id="pDark" fill="#0d0e12" stroke="#0d0e12" stroke-width="9" stroke-linejoin="round"/>
        <!-- Main polished chrome bevel -->
        <path id="pChrome" fill="url(#chromeRim)" stroke="url(#chromeRim)" stroke-width="5.5" stroke-linejoin="round"/>
        <!-- Crisp specular edge highlight -->
        <path id="pSpec" fill="none" stroke="rgba(255,255,255,0.78)" stroke-width="1.2" stroke-linejoin="round"/>
        <!-- Animated chrome glint sweep -->
        <path id="pSheen" class="sheen-anim" fill="none" stroke="url(#chromeSheen)" stroke-width="4.2" stroke-linejoin="round"/>
        <!-- Orange enamel interior sitting inside the chrome lip -->
        <path id="pFill" fill="url(#orangeFill)"/>
        <!-- Subtle top glaze for glossy enamel feel -->
        <path id="pGlaze" fill="url(#topGlaze)"/>
        <!-- Recessed dark-orange inner crease where orange meets chrome -->
        <path id="pInnerCrease" fill="none" stroke="rgba(92,18,0,0.46)" stroke-width="1.35" stroke-linejoin="round"/>
      </g>
    </svg>

    <div class="notch-content" id="content">
      <div class="badge" id="badge">NOTICE</div>
      <div class="card-text" id="textScroll"><span id="typed"></span><span class="caret" id="caret"></span></div>
    </div>
  </div>
</div>
<script>
(() => {
  const shell = document.getElementById("shell");
  const svg = document.getElementById("notchSvg");
  const clipRect = document.getElementById("clipRect");
  const pDark = document.getElementById("pDark");
  const pChrome = document.getElementById("pChrome");
  const pSpec = document.getElementById("pSpec");
  const pSheen = document.getElementById("pSheen");
  const pFill = document.getElementById("pFill");
  const pGlaze = document.getElementById("pGlaze");
  const pInnerCrease = document.getElementById("pInnerCrease");
  const badge = document.getElementById("badge");
  const typedEl = document.getElementById("typed");
  const textScroll = document.getElementById("textScroll");
  const caret = document.getElementById("caret");
  const stage = document.getElementById("stage");

  let targetText = "";
  let shownLen = 0;
  let typing = false;
  let turnDone = true;
  let lastTick = 0;
  let lastHeightSent = 0;

  // Generates a classic MacBook-style top-flush notch:
  // tight concave top fillets -> vertical side walls -> rounded bottom corners -> flat bottom.
  function buildNotchPath(w, h, inset) {
    const x0 = inset;
    const x1 = w - inset;
    const bot = h - inset;
    const topY = inset > 0 ? -1.5 : -4.5;
    const ear = Math.min(11, Math.max(8, h * 0.24));
    const xL = x0 + ear;
    const xR = x1 - ear;
    const br = Math.min(14, Math.max(8, (bot - (topY + ear)) * 0.50));

    return [
      `M ${x0} ${topY}`,
      `Q ${xL} ${topY}, ${xL} ${topY + ear}`,
      `L ${xL} ${bot - br}`,
      `Q ${xL} ${bot}, ${xL + br} ${bot}`,
      `L ${xR - br} ${bot}`,
      `Q ${xR} ${bot}, ${xR} ${bot - br}`,
      `L ${xR} ${topY + ear}`,
      `Q ${xR} ${topY}, ${x1} ${topY}`,
      `Z`,
    ].join(" ");
  }

  function redrawNotch() {
    const rect = shell.getBoundingClientRect();
    const w = Math.max(180, Math.ceil(rect.width));
    const h = Math.max(32, Math.ceil(rect.height));
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    clipRect.setAttribute("width", String(w + 60));
    clipRect.setAttribute("height", String(h + 40));

    const outer = buildNotchPath(w, h, 0);
    const inner = buildNotchPath(w, h, 4.6);

    pDark.setAttribute("d", outer);
    pChrome.setAttribute("d", outer);
    pSpec.setAttribute("d", outer);
    pSheen.setAttribute("d", outer);
    pFill.setAttribute("d", inner);
    pGlaze.setAttribute("d", inner);
    pInnerCrease.setAttribute("d", inner);
  }

  function post(type, payload) {
    if (window.chrome && window.chrome.webview) {
      window.chrome.webview.postMessage(JSON.stringify({ type, ...payload }));
    }
  }

  function notifyHeight() {
    redrawNotch();
    const h = Math.ceil(stage.getBoundingClientRect().height);
    if (h > 30 && Math.abs(h - lastHeightSent) >= 2) {
      lastHeightSent = h;
      post("box_resize", { height: h });
    }
  }

  function stepTypewriter(ts) {
    if (shownLen < targetText.length) {
      if (!lastTick || ts - lastTick >= 15) {
        lastTick = ts;
        const backlog = targetText.length - shownLen;
        const step = backlog > 80 ? 5 : backlog > 36 ? 3 : backlog > 14 ? 2 : 1;
        shownLen = Math.min(targetText.length, shownLen + step);
        typedEl.textContent = targetText.slice(0, shownLen);
        textScroll.scrollTop = textScroll.scrollHeight;
        notifyHeight();
      }
      caret.classList.add("active");
      requestAnimationFrame(stepTypewriter);
    } else {
      typing = false;
      if (turnDone) caret.classList.remove("active");
      else caret.classList.add("active");
      notifyHeight();
    }
  }

  function ensurePump() {
    if (!typing) {
      typing = true;
      lastTick = 0;
      requestAnimationFrame(stepTypewriter);
    }
  }

  window.__boxUpdate = (payload) => {
    const { visible, text, isNotice, badgeText, reset, complete } = payload;
    if (!visible) {
      shell.classList.remove("visible");
      caret.classList.remove("active");
      targetText = "";
      shownLen = 0;
      typedEl.textContent = "";
      lastHeightSent = 0;
      return;
    }
    shell.classList.add("visible");
    if (isNotice) {
      shell.classList.add("notice");
      pFill.setAttribute("fill", "url(#noticeFill)");
      badge.textContent = badgeText || "NOTICE";
    } else {
      shell.classList.remove("notice");
      pFill.setAttribute("fill", "url(#orangeFill)");
    }
    turnDone = !!complete;
    if (reset || !text.startsWith(targetText.slice(0, Math.min(targetText.length, shownLen)))) {
      targetText = text;
      shownLen = 0;
      typedEl.textContent = "";
      lastHeightSent = 0;
    } else {
      targetText = text;
    }
    if (shownLen < targetText.length) {
      ensurePump();
    } else {
      typedEl.textContent = targetText;
      if (turnDone) caret.classList.remove("active");
      else caret.classList.add("active");
      notifyHeight();
    }
  };

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      redrawNotch();
      if (shell.classList.contains("visible")) notifyHeight();
    }).observe(shell);
  }
  redrawNotch();
})();
</script>
</body>
</html>
"""


def _load_box_html() -> str:
    """Return _BOX_HTML with the local Fraunces Italic variable font inlined as a data URI."""
    font_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unhandy_assets", "fonts", "Fraunces-Italic.woff2")
    if os.path.isfile(font_path):
        import base64
        with open(font_path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        return _BOX_HTML.replace("__FRAUNCES_ITALIC_DATA_URI__", f"data:font/woff2;base64,{b64}")
    return _BOX_HTML


_CTRL_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: transparent !important;
    overflow: hidden;
    font-family: "Segoe UI Variable Text", "Segoe UI", -apple-system, sans-serif;
    user-select: none;
  }
  .dock {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    padding: 8px 14px 10px 14px;
    display: flex;
    justify-content: center;
    align-items: flex-end;
  }
  .prompt-box {
    position: relative;
    width: 100%;
    max-width: 650px;
    min-height: 52px;
    display: flex;
    align-items: center;
    gap: 10px;
    background: rgba(11, 11, 13, 0.96);
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 26px;
    padding: 7px 14px 7px 16px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.58), inset 0 1px 0 rgba(255, 255, 255, 0.05);
    transition: border-color 0.16s ease, box-shadow 0.16s ease;
    cursor: grab;
  }
  .prompt-box:active { cursor: grabbing; }
  .prompt-box:focus-within {
    border-color: rgba(255, 80, 23, 0.48);
    box-shadow: 0 12px 34px rgba(0, 0, 0, 0.62), 0 0 0 1px rgba(255, 80, 23, 0.12);
  }
  .prompt-box.voice-active {
    border-color: rgba(255, 80, 23, 0.62);
    box-shadow: 0 12px 34px rgba(0, 0, 0, 0.62), 0 0 18px rgba(255, 80, 23, 0.18);
  }

  /* Left metallic orange unhandy cursor emblem */
  .brand-cursor {
    width: 32px;
    height: 32px;
    flex-shrink: 0;
    display: grid;
    place-items: center;
    pointer-events: none;
  }
  .brand-cursor img {
    width: 30px;
    height: 30px;
    object-fit: contain;
    filter: drop-shadow(0 3px 8px rgba(0, 0, 0, 0.65));
  }

  /* Input slot */
  .input-wrap {
    position: relative;
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
  }
  .prompt-box textarea {
    width: 100%;
    border: none;
    outline: none;
    resize: none;
    background: transparent;
    color: #f7f6f2;
    font-family: inherit;
    font-size: 16px;
    font-weight: 450;
    line-height: 1.38;
    letter-spacing: -0.01em;
    max-height: 92px;
    min-height: 24px;
    padding: 2px 0;
    caret-color: #ff5017;
  }
  .prompt-box textarea::placeholder {
    color: #9e9d9a;
  }
  .prompt-box.voice-active textarea::placeholder {
    color: transparent;
  }
  .prompt-box.voice-active textarea {
    position: absolute;
    opacity: 0;
    pointer-events: auto;
    inset: 0;
    width: 100%;
    height: 100%;
  }
  .voice-preview {
    display: none;
    width: 100%;
    pointer-events: none;
    color: #ffe9de;
    font-size: 15.5px;
    line-height: 1.38;
    padding: 2px 0;
    max-height: 92px;
    overflow-y: auto;
    scrollbar-width: none;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .voice-preview::-webkit-scrollbar { display: none; }
  .prompt-box.voice-active .voice-preview {
    display: block;
  }
  .voice-caret {
    display: inline-block;
    width: 2.2px;
    height: 1.04em;
    vertical-align: -0.14em;
    margin-left: 2px;
    background: #ff5017;
    border-radius: 1px;
    opacity: 0;
    transition: opacity 0.18s ease;
  }
  .voice-caret.active {
    opacity: 0.96;
    animation: voiceBlink 0.85s ease-in-out infinite;
  }
  @keyframes voiceBlink {
    0%, 100% { opacity: 0.96; }
    50% { opacity: 0.14; }
  }

  /* Right toggle icons: Speaker (TTS) + Mic (STT) */
  .controls {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  .icon-btn {
    position: relative;
    width: 38px;
    height: 38px;
    border: 0;
    border-radius: 50%;
    background: transparent;
    color: #67676f; /* dull grey when OFF */
    display: grid;
    place-items: center;
    cursor: pointer;
    padding: 0;
    transition: color 0.16s ease, transform 0.12s ease, background 0.16s ease;
  }
  .icon-btn:hover {
    background: rgba(255, 255, 255, 0.05);
    color: #8f8f97;
  }
  .icon-btn:active {
    transform: scale(0.93);
  }
  .icon-btn svg {
    position: relative;
    z-index: 2;
    width: 21px;
    height: 21px;
    transition: filter 0.16s ease;
  }
  /* Subtle concentric orange ring beneath active icon (matches reference) */
  .icon-btn::after {
    content: "";
    position: absolute;
    left: 50%;
    bottom: 2px;
    width: 28px;
    height: 10px;
    transform: translateX(-50%) scale(0.75);
    border-radius: 50%;
    border: 1.4px solid rgba(255, 80, 23, 0);
    background: radial-gradient(ellipse at center, rgba(255, 80, 23, 0) 0%, transparent 72%);
    box-shadow: 0 0 0 rgba(255, 80, 23, 0);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.2s ease, transform 0.2s ease;
  }
  .icon-btn.on {
    color: #ff5017; /* vibrant orange when ON */
  }
  .icon-btn.on:hover {
    color: #ff6b35;
    background: rgba(255, 80, 23, 0.08);
  }
  .icon-btn.on svg {
    filter: drop-shadow(0 0 6px rgba(255, 80, 23, 0.45));
  }
  .icon-btn.on::after {
    opacity: 1;
    transform: translateX(-50%) scale(1);
    border-color: rgba(255, 80, 23, 0.65);
    background: radial-gradient(ellipse at center, rgba(255, 80, 23, 0.36) 0%, transparent 72%);
    box-shadow: 0 0 10px rgba(255, 80, 23, 0.42);
  }
  .icon-btn .slash {
    opacity: 1;
    transition: opacity 0.14s ease;
  }
  .icon-btn.on .slash {
    opacity: 0;
  }
  .icon-btn .wave {
    opacity: 0;
    transition: opacity 0.14s ease;
  }
  .icon-btn.on .wave {
    opacity: 1;
  }
</style>
</head>
<body>
<div class="dock" id="dock">
  <div class="prompt-box" id="promptBox">
    <div class="brand-cursor" aria-hidden="true">
      <img id="cursorImg" src="__CURSOR_DATA_URI__" alt="" />
    </div>

    <div class="input-wrap">
      <div class="voice-preview" id="voicePreview"><span id="voiceTyped"></span><span class="voice-caret" id="voiceCaret"></span></div>
      <textarea id="chatInput" rows="1" placeholder="Ask unhandy..."></textarea>
    </div>

    <div class="controls">
      <button class="icon-btn" id="btnTts" type="button" title="Toggle voice output (TTS)" aria-label="Toggle TTS" aria-pressed="false">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
          <path d="M11 5L6 9H3v6h3l5 4V5z"/>
          <path d="M15.5 8.5a5 5 0 0 1 0 7" class="wave"/>
          <path d="M18.8 5.8a9 9 0 0 1 0 12.4" class="wave"/>
          <line x1="22" y1="9" x2="16" y2="15" class="slash"/>
          <line x1="16" y1="9" x2="22" y2="15" class="slash"/>
        </svg>
      </button>

      <button class="icon-btn" id="btnMic" type="button" title="Toggle microphone (STT · Alt+V)" aria-label="Toggle STT mic" aria-pressed="false">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
          <rect x="9" y="3" width="6" height="11" rx="3"/>
          <path d="M5 10.5a7 7 0 0 0 14 0"/>
          <line x1="12" y1="17.5" x2="12" y2="21"/>
          <line x1="8.5" y1="21" x2="15.5" y2="21"/>
          <line x1="4" y1="4" x2="20" y2="20" class="slash"/>
        </svg>
      </button>
    </div>
  </div>
</div>

<script>
(() => {
  const dock = document.getElementById("dock");
  const promptBox = document.getElementById("promptBox");
  const chatInput = document.getElementById("chatInput");
  const voicePreview = document.getElementById("voicePreview");
  const voiceTypedEl = document.getElementById("voiceTyped");
  const voiceCaret = document.getElementById("voiceCaret");
  const btnTts = document.getElementById("btnTts");
  const btnMic = document.getElementById("btnMic");
  const cursorImg = document.getElementById("cursorImg");

  if (!cursorImg.getAttribute("src") || cursorImg.getAttribute("src").startsWith("__")) {
    cursorImg.parentElement.style.display = "none";
  }

  let lastRequiredH = 0;
  let dragging = false;

  // Smooth typewriter state matching _BOX_HTML's agent animation
  let vTargetText = "";
  let vShownLen = 0;
  let vTyping = false;
  let vDone = true;
  let vLastTick = 0;
  let vClearTimer = null;

  function commonPrefixLen(a, b) {
    const n = Math.min(a.length, b.length);
    let i = 0;
    while (i < n && a.charCodeAt(i) === b.charCodeAt(i)) i++;
    return i;
  }

  function clearVoicePreview() {
    if (vClearTimer) {
      clearTimeout(vClearTimer);
      vClearTimer = null;
    }
    vTargetText = "";
    vShownLen = 0;
    vTyping = false;
    vDone = true;
    voiceTypedEl.textContent = "";
    voiceCaret.classList.remove("active");
    promptBox.classList.remove("voice-active");
    syncDockHeight();
  }

  function stepVoiceTypewriter(ts) {
    if (chatInput.value.trim().length > 0) {
      promptBox.classList.remove("voice-active");
      vTyping = false;
      voiceCaret.classList.remove("active");
      return;
    }
    if (vShownLen < vTargetText.length) {
      if (!vLastTick || ts - vLastTick >= 15) {
        vLastTick = ts;
        const backlog = vTargetText.length - vShownLen;
        const step = backlog > 80 ? 5 : backlog > 36 ? 3 : backlog > 14 ? 2 : 1;
        vShownLen = Math.min(vTargetText.length, vShownLen + step);
        voiceTypedEl.textContent = vTargetText.slice(0, vShownLen);
        voicePreview.scrollTop = voicePreview.scrollHeight;
        syncDockHeight();
      }
      voiceCaret.classList.add("active");
      requestAnimationFrame(stepVoiceTypewriter);
    } else {
      vTyping = false;
      if (vDone) voiceCaret.classList.remove("active");
      else voiceCaret.classList.add("active");
      syncDockHeight();
      if (vDone && vTargetText) {
        if (vClearTimer) clearTimeout(vClearTimer);
        vClearTimer = setTimeout(() => {
          if (vDone) clearVoicePreview();
        }, 1800);
      }
    }
  }

  function updateVoiceTypewriter(text, isFinal) {
    if (vClearTimer) {
      clearTimeout(vClearTimer);
      vClearTimer = null;
    }
    if (!text) {
      clearVoicePreview();
      return;
    }
    if (chatInput.value.trim().length > 0) {
      return;
    }
    promptBox.classList.add("voice-active");
    vDone = !!isFinal;
    const shownSoFar = vTargetText.slice(0, vShownLen);
    const keepLen = commonPrefixLen(shownSoFar, text);
    vTargetText = text;
    vShownLen = Math.min(vShownLen, keepLen);
    if (vShownLen < vTargetText.length) {
      if (!vTyping) {
        vTyping = true;
        vLastTick = 0;
        requestAnimationFrame(stepVoiceTypewriter);
      }
    } else {
      voiceTypedEl.textContent = vTargetText;
      if (vDone) {
        voiceCaret.classList.remove("active");
        vClearTimer = setTimeout(() => {
          if (vDone) clearVoicePreview();
        }, 1800);
      } else {
        voiceCaret.classList.add("active");
      }
      syncDockHeight();
    }
  }

  function post(type, payload = {}) {
    if (window.chrome && window.chrome.webview) {
      window.chrome.webview.postMessage(JSON.stringify({ type, ...payload }));
    }
  }

  function syncDockHeight() {
    const needed = Math.max(66, Math.ceil(dock.getBoundingClientRect().height));
    if (Math.abs(needed - lastRequiredH) >= 2) {
      lastRequiredH = needed;
      post("ctrl_resize", { height: needed });
    }
  }

  function autoSizeTextarea() {
    chatInput.style.height = "auto";
    chatInput.style.height = Math.min(92, Math.max(24, chatInput.scrollHeight)) + "px";
    syncDockHeight();
  }

  let typingActive = false;
  let typingPauseTimer = null;

  function clearTypingTimer() {
    if (typingPauseTimer) {
      clearTimeout(typingPauseTimer);
      typingPauseTimer = null;
    }
  }

  function setTypingActive(active) {
    if (typingActive === active) return;
    typingActive = active;
    post("set_typing", { active: !!active });
  }

  function sendChat() {
    const txt = chatInput.value.trim();
    if (!txt) return;
    clearTypingTimer();
    typingActive = false;
    chatInput.value = "";
    autoSizeTextarea();
    chatInput.blur();
    post("send_text", { text: txt });
  }

  function applyToggleUI(state) {
    if (!state) return;
    const micOn = !state.micMuted;
    const ttsOn = !!state.ttsEnabled;
    btnMic.classList.toggle("on", micOn);
    btnMic.setAttribute("aria-pressed", String(micOn));
    btnTts.classList.toggle("on", ttsOn);
    btnTts.setAttribute("aria-pressed", String(ttsOn));
  }

  btnMic.addEventListener("mousedown", (e) => e.stopPropagation());
  btnMic.addEventListener("click", (e) => {
    e.stopPropagation();
    post("action", { kind: "toggle_mic" });
  });

  btnTts.addEventListener("mousedown", (e) => e.stopPropagation());
  btnTts.addEventListener("click", (e) => {
    e.stopPropagation();
    post("action", { kind: "toggle_tts" });
  });

  promptBox.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || e.target === chatInput || e.target.closest(".icon-btn")) return;
    dragging = true;
    post("drag_begin", {});
  });
  window.addEventListener("mousemove", () => {
    if (dragging) post("drag_move", {});
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    post("drag_end", {});
  });

  chatInput.addEventListener("mousedown", () => post("before_chat_focus"));
  chatInput.addEventListener("input", () => {
    const hasText = chatInput.value.trim().length > 0;
    if (hasText) {
      clearVoicePreview();
      setTypingActive(true);
      clearTypingTimer();
      typingPauseTimer = setTimeout(() => {
        typingPauseTimer = null;
        if (chatInput.value.trim().length > 0) {
          post("typing_pause", {});
        }
      }, 2000);
    } else {
      clearTypingTimer();
      setTypingActive(false);
    }
    autoSizeTextarea();
  });
  chatInput.addEventListener("blur", () => {
    clearTypingTimer();
    setTypingActive(false);
  });
  chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChat();
    } else if (e.key === "Escape") {
      clearTypingTimer();
      setTypingActive(false);
      chatInput.blur();
      post("restore_focus");
    }
  });

  window.__ctrlSync = (patch) => {
    if (patch.state) {
      applyToggleUI(patch.state);
    }
    if (patch.focusChat) {
      chatInput.focus();
    }
    if (typeof patch.voiceFinal === "string" && patch.voiceFinal) {
      updateVoiceTypewriter(patch.voiceFinal, true);
    } else if (typeof patch.voiceInterim === "string") {
      if (patch.voiceInterim) {
        updateVoiceTypewriter(patch.voiceInterim, false);
      } else if (!vDone || !vTargetText) {
        if (!vDone) updateVoiceTypewriter("", true);
      }
    }
  };

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => syncDockHeight()).observe(dock);
  }
})();
</script>
</body>
</html>
"""


_RING_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: transparent !important;
    overflow: hidden;
    pointer-events: none;
  }
  svg { width: 100%; height: 100%; display: block; }
  .pulse {
    transform-origin: 32px 32px;
    animation: ping 0.45s cubic-bezier(0.16, 1, 0.3, 1) forwards;
  }
  @keyframes ping {
    0% { transform: scale(0.55); opacity: 0.98; }
    65% { transform: scale(1.04); opacity: 0.92; }
    100% { transform: scale(1.18); opacity: 0.15; }
  }
</style>
</head>
<body>
<svg viewBox="0 0 64 64">
  <g id="reticle" style="opacity:0;">
    <circle cx="32" cy="32" r="22" fill="none" stroke="rgba(56, 189, 248, 0.35)" stroke-width="6"/>
    <circle cx="32" cy="32" r="18" fill="none" stroke="#60a5fa" stroke-width="2.6"/>
    <circle cx="32" cy="32" r="3.5" fill="#bfdbfe"/>
  </g>
</svg>
<script>
  window.__ringPing = () => {
    const g = document.getElementById("reticle");
    g.style.opacity = "";
    g.classList.remove("pulse");
    void g.getBBox();
    g.classList.add("pulse");
  };
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# WebView2 host helper
# ---------------------------------------------------------------------------

class _GlassWebViewHost:
    """Pairs a TrueGlassForm with a transparent WebView2 control on the WinForms UI thread."""

    def __init__(
        self,
        title: str,
        html: str,
        x: int,
        y: int,
        w: int,
        h: int,
        user_data_dir: str,
        click_through: bool,
        start_hidden: bool,
        on_message: Optional[Callable[[dict], None]] = None,
        on_navigated: Optional[Callable[[], None]] = None,
    ) -> None:
        self._html = html
        self._click_through = click_through
        self._start_hidden = start_hidden
        self._on_message = on_message
        self._on_navigated = on_navigated
        self.ready = False
        self.hwnd = 0

        cls = _TrueGlassClickThroughFormType if click_through else _TrueGlassFormType
        self.form = Activator.CreateInstance(cls)
        self.form.Text = title
        self.form.Location = Point(int(x), int(y))
        self.form.Size = Size(int(w), int(h))

        self.wv = WebView2()
        props = CoreWebView2CreationProperties()
        props.UserDataFolder = user_data_dir
        self.wv.CreationProperties = props
        self.wv.Dock = WinForms.DockStyle.Fill
        self.wv.DefaultBackgroundColor = Color.Transparent
        self.form.Controls.Add(self.wv)

        self.wv.CoreWebView2InitializationCompleted += self._handle_init
        self.wv.WebMessageReceived += self._handle_web_message

        # Force handle creation & exclude from screen capture immediately
        self.hwnd = int(self.form.Handle.ToInt64())
        _win32_exclude_capture(self.hwnd)

        self.form.Show()
        self.wv.EnsureCoreWebView2Async(None)

    def _handle_init(self, sender, args) -> None:
        if not args.IsSuccess:
            return
        try:
            self.wv.CoreWebView2.Settings.AreDefaultContextMenusEnabled = False
            self.wv.CoreWebView2.Settings.AreDevToolsEnabled = False
        except Exception:
            pass
        self.wv.NavigationCompleted += self._handle_nav_done
        self.wv.NavigateToString(self._html)

    def _handle_nav_done(self, sender, args) -> None:
        self.wv.NavigationCompleted -= self._handle_nav_done
        self.ready = True
        if self._click_through:
            self.wv.Enabled = False
        if self._start_hidden:
            self.form.Visible = False
        if self._on_navigated:
            self._on_navigated()

    def _handle_web_message(self, sender, args) -> None:
        if not self._on_message:
            return
        try:
            raw = args.TryGetWebMessageAsString()
            data = json.loads(raw)
            if isinstance(data, dict):
                self._on_message(data)
        except Exception:
            pass

    def eval_js(self, script: str) -> None:
        if self.ready and self.wv.CoreWebView2 is not None:
            try:
                self.wv.ExecuteScriptAsync(script)
            except Exception:
                pass

    def set_bounds(self, x: int, y: int, w: int, h: int) -> None:
        self.form.SetBounds(int(x), int(y), int(w), int(h))

    def move(self, x: int, y: int) -> None:
        self.form.Location = Point(int(x), int(y))

    def raise_topmost(self) -> None:
        if self.hwnd and sys.platform == "win32":
            try:
                # HWND_TOPMOST = -1, SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE = 0x13
                ctypes.windll.user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, 0x0013)
            except Exception:
                pass

    def show(self) -> None:
        if not self.form.Visible:
            self.form.Visible = True
            _win32_exclude_capture(self.hwnd)
        self.raise_topmost()

    def hide(self) -> None:
        if self.form.Visible:
            self.form.Visible = False

    def close(self) -> None:
        try:
            self.form.Close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# OverlayWindow
# ---------------------------------------------------------------------------

class OverlayWindow:
    """Per-pixel transparent DWM + WebView2 floating overlay with independent AI box."""

    CTRL_W_DIP = 680
    CTRL_PILL_H_DIP = 70
    RING_SIZE_DIP = 64

    def __init__(
        self,
        on_send_text: Callable[[str], None],
        on_toggle_mic: Callable[[bool], None],
        on_toggle_screen: Callable[[bool], None],
        on_toggle_actions: Callable[[bool], None],
        on_quit: Callable[[], None],
        on_user_typing: Optional[Callable[[bool], None]] = None,
        on_typing_pause: Optional[Callable[[], None]] = None,
        on_change_effort: Optional[Callable[[str], None]] = None,
        on_change_model: Optional[Callable[[str], None]] = None,
        on_toggle_thinking: Optional[Callable[[bool], None]] = None,
        on_change_qwen_mode: Optional[Callable[[str], None]] = None,
        on_cycle_nim_model: Optional[Callable[[], str]] = None,
        on_cycle_effort: Optional[Callable[[], str]] = None,
        on_toggle_verifier: Optional[Callable[[], bool]] = None,
        on_cycle_decision: Optional[Callable[[], str]] = None,
        on_toggle_tts: Optional[Callable[[], bool]] = None,
        on_ready_hwnd: Optional[Callable[[int], None]] = None,
        initial_subtitles: bool = True,
        initial_effort: str = "LOW",
        initial_model: str = "qwen",
        initial_thinking: bool = False,
        initial_qwen_mode: str = "computer_use",
        initial_tts: bool = True,
        fps: float = 1.5,
    ) -> None:
        self._on_send_text = on_send_text
        self._on_toggle_mic = on_toggle_mic
        self._on_toggle_screen = on_toggle_screen
        self._on_toggle_actions = on_toggle_actions
        self._on_quit = on_quit
        self._on_user_typing = on_user_typing
        self._on_typing_pause = on_typing_pause
        self._on_change_effort = on_change_effort
        self._on_change_model = on_change_model
        self._on_toggle_thinking = on_toggle_thinking
        self._on_change_qwen_mode = on_change_qwen_mode
        self._on_cycle_nim_model = on_cycle_nim_model
        self._on_cycle_effort = on_cycle_effort
        self._on_toggle_verifier = on_toggle_verifier
        self._on_cycle_decision = on_cycle_decision
        self._on_toggle_tts = on_toggle_tts
        self._on_ready_hwnd = on_ready_hwnd

        self.subtitles_enabled = True
        self.effort_level = (
            initial_effort.upper()
            if initial_effort.upper() in ("MINIMAL", "LOW", "MEDIUM", "HIGH")
            else "LOW"
        )
        self.active_model = initial_model if initial_model in ("gemini", "qwen") else "qwen"
        self.qwen_thinking = bool(initial_thinking)
        self.qwen_mode = initial_qwen_mode if initial_qwen_mode in ("normal", "computer_use") else "computer_use"
        self.chat_open = True
        self.mic_muted = True
        self.tts_enabled = bool(initial_tts)
        self.screen_paused = False
        self.actions_enabled = True
        self._fps = fps
        self._pointer_locked = False

        self._events: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()

        # Physical screen metrics (all WinForms Form coordinates are physical pixels under SetProcessDpiAwareness(1))
        self._phys_sw = int(ctypes.windll.user32.GetSystemMetrics(0)) if sys.platform == "win32" else 1536
        self._phys_sh = int(ctypes.windll.user32.GetSystemMetrics(1)) if sys.platform == "win32" else 864
        self._dpi_scale = _win32_dpi_scale()

        self._ctrl_w = min(round(self.CTRL_W_DIP * self._dpi_scale), self._phys_sw - 24)
        self._ctrl_h = round(self.CTRL_PILL_H_DIP * self._dpi_scale)
        self._ctrl_x = max(12, (self._phys_sw - self._ctrl_w) // 2)
        self._anchor_bottom_y = max(160, self._phys_sh - round(62 * self._dpi_scale))
        self._ctrl_y = self._anchor_bottom_y - self._ctrl_h

        self._box_w = min(round(720 * self._dpi_scale), max(round(480 * self._dpi_scale), int(self._phys_sw * 0.44)))
        self._box_h = round(76 * self._dpi_scale)
        self._box_x = max(0, (self._phys_sw - self._box_w) // 2)
        self._box_y = 0

        self._cursor_fx = None
        self._cursor_audio = os.getenv('UNHANDY_CURSOR_SOUND', 'off').lower() in ('1','true','on','yes')
        self._ring_html = _RING_HTML
        self._ctrl_html = _CTRL_HTML
        self._cursor_state = ''
        self._cursor_xy = None
        self._verify_count = 0
        if os.getenv('UNHANDY_CURSOR', 'chrome').lower() == 'chrome' or self._cursor_audio:
            try:
                import unhandy_assets
                if os.getenv('UNHANDY_CURSOR', 'chrome').lower() == 'chrome':
                    self._ctrl_html = unhandy_assets.style_prompt(
                        _CTRL_HTML.replace("__CURSOR_DATA_URI__", unhandy_assets.image_url("chrome-64.png"))
                    )
                    self._ring_html = unhandy_assets.overlay_html()
                self._cursor_fx = unhandy_assets
            except (ImportError, OSError):
                pass  # A partial installation can still use the original ring.
        if "__CURSOR_DATA_URI__" in self._ctrl_html:
            try:
                import unhandy_assets
                self._ctrl_html = self._ctrl_html.replace("__CURSOR_DATA_URI__", unhandy_assets.image_url("chrome-64.png"))
            except (ImportError, OSError):
                self._ctrl_html = self._ctrl_html.replace("__CURSOR_DATA_URI__", "")
        size = 100 if self._ring_html != _RING_HTML else self.RING_SIZE_DIP
        self._ring_size = round(size * self._dpi_scale)

        # Drag state (cursor screen coordinates directly)
        self._drag_origin_cursor: tuple[int, int] = (0, 0)
        self._drag_origin_pos: tuple[int, int] = (self._ctrl_x, self._ctrl_y)

        # Win32 handles & focus
        self._own_hwnds: set[int] = set()
        self._ctrl_hwnd = 0
        self._box_hwnd = 0
        self._ring_hwnd = 0
        self._target_hwnd = 0

        # Hosts (created inside run() on WinForms STA thread)
        self._ctrl_host: Optional[_GlassWebViewHost] = None
        self._box_host: Optional[_GlassWebViewHost] = None
        self._ring_host: Optional[_GlassWebViewHost] = None
        self._timer: Optional[WinForms.Timer] = None
        self._ring_hide_deadline: float = 0.0

        # Transcript & notice state
        self._box_visible = False
        self._ai_line = ""
        self._ai_turn_done = True
        self._box_hide_deadline: float = 0.0

        # Tokens & status
        self._token_log: list[tuple[float, int]] = []
        self._last_qwen_metric = ""
        self._last_status = "Connecting"
        self._last_status_dot = "connecting"
        self._last_tpm_tick = 0.0

        self._hotkey_thread: Optional[threading.Thread] = None
        self._hotkey_tid: int = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def run(self) -> None:
        if sys.platform == "win32":
            self._hotkey_thread = threading.Thread(target=self._hotkey_loop, daemon=True)
            self._hotkey_thread.start()

        sta_thread = ClrThread(ThreadStart(self._run_sta))
        sta_thread.IsBackground = True
        sta_thread.SetApartmentState(ApartmentState.STA)
        sta_thread.Start()
        sta_thread.Join()

    def _run_sta(self) -> None:
        udf = os.path.join(tempfile.gettempdir(), "desktop_assistant_wv2")
        os.makedirs(udf, exist_ok=True)

        self._box_host = _GlassWebViewHost(
            title="AI Response Box",
            html=_load_box_html(),
            x=self._box_x,
            y=self._box_y,
            w=self._box_w,
            h=self._box_h,
            user_data_dir=udf,
            click_through=True,
            start_hidden=True,
            on_message=self._on_box_message,
            on_navigated=self._check_all_ready,
        )
        self._ctrl_host = _GlassWebViewHost(
            title="Gemini 4 Live Overlay",
            html=self._ctrl_html,
            x=self._ctrl_x,
            y=self._ctrl_y,
            w=self._ctrl_w,
            h=self._ctrl_h,
            user_data_dir=udf,
            click_through=False,
            start_hidden=False,
            on_message=self._on_ctrl_message,
            on_navigated=self._check_all_ready,
        )
        self._ring_host = _GlassWebViewHost(
            title="Action Target Ring",
            html=self._ring_html,
            x=100,
            y=100,
            w=self._ring_size,
            h=self._ring_size,
            user_data_dir=udf,
            click_through=True,
            start_hidden=True,
            on_navigated=self._check_all_ready,
        )

        self._ctrl_hwnd = self._ctrl_host.hwnd
        self._box_hwnd = self._box_host.hwnd
        self._ring_hwnd = self._ring_host.hwnd
        self._own_hwnds = {h for h in (self._ctrl_hwnd, self._box_hwnd, self._ring_hwnd) if h}
        self._dpi_scale = _win32_dpi_scale(self._ctrl_hwnd)

        if self._ctrl_hwnd and self._on_ready_hwnd:
            try:
                self._on_ready_hwnd(self._ctrl_hwnd)
            except Exception:
                pass

        self._timer = WinForms.Timer()
        self._timer.Interval = 16
        self._timer.Tick += self._on_timer_tick
        self._timer.Start()

        WinForms.Application.Run()

    def _check_all_ready(self) -> None:
        if (
            self._ctrl_host
            and self._box_host
            and self._ring_host
            and self._ctrl_host.ready
            and self._box_host.ready
            and self._ring_host.ready
            and not self._ready_event.is_set()
        ):
            self._ready_event.set()
            self._sync_ctrl(
                state=self._state_dict(),
                status=self._last_status,
                statusDot=self._last_status_dot,
            )

    def close(self) -> None:
        self._stop_event.set()
        if sys.platform == "win32" and self._hotkey_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._hotkey_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        # Shutdown happens cleanly inside _on_timer_tick if called from background thread
        if self._ctrl_host is not None:
            try:
                if not self._ctrl_host.form.InvokeRequired:
                    self._shutdown_on_ui_thread()
            except Exception:
                pass

    def _shutdown_on_ui_thread(self) -> None:
        if self._timer is not None:
            try:
                self._timer.Stop()
            except Exception:
                pass
        for host in (self._ring_host, self._box_host, self._ctrl_host):
            if host is not None:
                host.close()
        try:
            WinForms.Application.ExitThread()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public thread-safe API
    # ------------------------------------------------------------------

    def push_event(self, kind: str, payload: str = "") -> None:
        self._events.put((kind, payload))

    def show_target_ring(self, px: int, py: int, label: str = 'click') -> None:
        self.push_event("visual_ring", f"{px},{py},{label}")

    def set_pointer_locked(self, locked: bool) -> None:
        self._pointer_locked = bool(locked)

    def _call_on_ui(self, kind: str, payload: str = "") -> None:
        if self._ctrl_host is not None and not self._ctrl_host.form.InvokeRequired:
            self._handle_event(kind, payload)
        else:
            self._events.put((kind, payload))

    def toggle_subtitles(self) -> None:
        self._call_on_ui("_cmd_toggle_subtitles")

    def toggle_chatbox(self) -> None:
        self._call_on_ui("_cmd_toggle_chat")

    def toggle_mic(self) -> None:
        self._call_on_ui("_cmd_toggle_mic")

    def toggle_screen(self) -> None:
        self._call_on_ui("_cmd_toggle_screen")

    def toggle_actions(self) -> None:
        self._call_on_ui("_cmd_toggle_actions")

    def set_model(self, model: str) -> None:
        self._call_on_ui("_cmd_set_model", model)

    def set_effort(self, level: str) -> None:
        self._call_on_ui("_cmd_set_effort", level)

    def set_qwen_mode(self, mode: str) -> None:
        self._call_on_ui("_cmd_set_qwen_mode", mode)

    def toggle_qwen_thinking(self) -> None:
        self._call_on_ui("_cmd_toggle_qwen_thinking")

    def trigger_hotkey(self, action_name: str) -> None:
        self.push_event("hotkey", action_name)

    # ------------------------------------------------------------------
    # Internal command implementations (WinForms UI thread)
    # ------------------------------------------------------------------

    def _impl_toggle_subtitles(self) -> None:
        self.subtitles_enabled = True
        if self._ai_line:
            self._show_box_text(self._ai_line, reset=False, complete=self._ai_turn_done)
        self._sync_ctrl(state=self._state_dict())

    def _impl_toggle_chatbox(self) -> None:
        self._capture_target_hwnd()
        _win32_activate_hwnd(self._ctrl_hwnd)
        if self._ctrl_host is not None:
            try:
                self._ctrl_host.form.Activate()
                self._ctrl_host.wv.Focus()
            except Exception:
                pass
        self._sync_ctrl(focusChat=True)

    def _impl_toggle_mic(self) -> None:
        self.mic_muted = not self.mic_muted
        self._on_toggle_mic(self.mic_muted)
        self._sync_ctrl(state=self._state_dict(), voiceInterim="")
        self._restore_target_focus()

    def _impl_toggle_tts(self) -> None:
        if self._on_toggle_tts is not None:
            try:
                self.tts_enabled = bool(self._on_toggle_tts())
            except Exception:
                self.tts_enabled = not self.tts_enabled
        else:
            self.tts_enabled = not self.tts_enabled
        self._sync_ctrl(state=self._state_dict())
        self._restore_target_focus()

    def _impl_toggle_screen(self) -> None:
        if self.active_model == "qwen":
            return
        self.screen_paused = not self.screen_paused
        self._on_toggle_screen(self.screen_paused)
        self._sync_ctrl(state=self._state_dict())
        self._restore_target_focus()

    def _impl_toggle_actions(self) -> None:
        if self.active_model == "qwen":
            return
        self.actions_enabled = not self.actions_enabled
        self._on_toggle_actions(self.actions_enabled)
        self._sync_ctrl(state=self._state_dict())
        self._restore_target_focus()

    def _impl_set_model(self, model: str, notify: bool = True) -> None:
        model_norm = "qwen" if model == "qwen" else "gemini"
        if model_norm == self.active_model:
            return
        self.active_model = model_norm
        if model_norm == "qwen":
            self.chat_open = True
            metric_txt = f" · {self._last_qwen_metric}" if self._last_qwen_metric else " · Ready"
            self._sync_ctrl(
                state=self._state_dict(),
                status="Ready",
                statusDot="ready",
                metric=metric_txt,
                metricTone="",
                focusChat=True,
            )
        else:
            self._refresh_tpm_metric()
        if notify and self._on_change_model:
            self._on_change_model(model_norm)
        self._sync_ctrl(state=self._state_dict())

    def _impl_set_effort(self, level: str) -> None:
        norm = level.strip().upper()
        if norm not in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
            return
        if norm != self.effort_level:
            self.effort_level = norm
            if self._on_change_effort:
                self._on_change_effort(norm)
        self._sync_ctrl(state=self._state_dict())
        self._restore_target_focus()

    def _impl_set_qwen_mode(self, mode: str) -> None:
        norm = "computer_use" if mode == "computer_use" else "normal"
        if norm != self.qwen_mode:
            self.qwen_mode = norm
            if self._on_change_qwen_mode:
                self._on_change_qwen_mode(norm)
        self._sync_ctrl(state=self._state_dict())

    def _impl_toggle_qwen_thinking(self) -> None:
        self.qwen_thinking = not self.qwen_thinking
        if self._on_toggle_thinking:
            self._on_toggle_thinking(self.qwen_thinking)
        self._sync_ctrl(state=self._state_dict())

    # ------------------------------------------------------------------
    # WebMessage handlers (UI thread)
    # ------------------------------------------------------------------

    def _on_box_message(self, msg: dict) -> None:
        if msg.get("type") == "box_resize" and self._box_host is not None:
            css_h = max(34, min(360, int(msg.get("height", 72))))
            phys_h = max(round(54 * self._dpi_scale), round(css_h * self._dpi_scale))
            if abs(phys_h - self._box_h) >= 2:
                self._box_h = phys_h
                self._box_host.set_bounds(self._box_x, self._box_y, self._box_w, self._box_h)

    def _on_ctrl_message(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "ctrl_resize" and self._ctrl_host is not None:
            css_h = max(self.CTRL_PILL_H_DIP, min(360, int(msg.get("height", self.CTRL_PILL_H_DIP))))
            phys_h = round(css_h * self._dpi_scale)
            if abs(phys_h - self._ctrl_h) >= 2:
                self._ctrl_h = phys_h
                self._ctrl_y = max(8, self._anchor_bottom_y - self._ctrl_h)
                self._ctrl_host.set_bounds(self._ctrl_x, self._ctrl_y, self._ctrl_w, self._ctrl_h)

        elif mtype == "drag_begin":
            pos = WinForms.Cursor.Position
            self._drag_origin_cursor = (int(pos.X), int(pos.Y))
            self._drag_origin_pos = (self._ctrl_x, self._ctrl_y)

        elif mtype == "drag_move" and self._ctrl_host is not None:
            pos = WinForms.Cursor.Position
            dx = int(pos.X) - self._drag_origin_cursor[0]
            dy = int(pos.Y) - self._drag_origin_cursor[1]
            nx = max(0, min(self._phys_sw - self._ctrl_w, self._drag_origin_pos[0] + dx))
            ny = max(0, min(self._phys_sh - self._ctrl_h, self._drag_origin_pos[1] + dy))
            self._ctrl_x = nx
            self._ctrl_y = ny
            self._anchor_bottom_y = ny + self._ctrl_h
            self._ctrl_host.move(nx, ny)

        elif mtype == "drag_end":
            self._restore_target_focus()

        elif mtype == "before_chat_focus":
            self._capture_target_hwnd()

        elif mtype == "set_typing":
            self._set_user_typing(bool(msg.get("active", False)))

        elif mtype == "typing_pause":
            if self._on_typing_pause:
                try:
                    self._on_typing_pause()
                except Exception:
                    pass

        elif mtype == "restore_focus":
            self._restore_target_focus()

        elif mtype == "send_text":
            cleaned = str(msg.get("text", "")).strip()
            if cleaned:
                self._set_user_typing(False)
                self._restore_target_focus()
                self._on_send_text(cleaned)

        elif mtype == "action":
            kind = str(msg.get("kind", ""))
            arg = str(msg.get("arg", ""))
            if kind == "set_model":
                self._impl_set_model(arg)
            elif kind == "set_effort":
                self._impl_set_effort(arg)
            elif kind == "set_qwen_mode":
                self._impl_set_qwen_mode(arg)
            elif kind == "toggle_thinking":
                self._impl_toggle_qwen_thinking()
            elif kind == "toggle_subtitles":
                self._impl_toggle_subtitles()
            elif kind == "toggle_chat":
                self._impl_toggle_chatbox()
            elif kind == "toggle_mic":
                self._impl_toggle_mic()
            elif kind == "toggle_tts":
                self._impl_toggle_tts()
            elif kind == "toggle_screen":
                self._impl_toggle_screen()
            elif kind == "toggle_actions":
                self._impl_toggle_actions()
            elif kind == "quit":
                self._stop_event.set()
                self._shutdown_on_ui_thread()
                self._on_quit()

    # ------------------------------------------------------------------
    # Focus & hotkeys
    # ------------------------------------------------------------------

    def _capture_target_hwnd(self) -> None:
        fg = _win32_foreground_hwnd()
        if fg and fg not in self._own_hwnds:
            self._target_hwnd = fg

    def _restore_target_focus(self) -> None:
        _win32_restore_focus(self._target_hwnd, self._own_hwnds)

    def _set_user_typing(self, active: bool) -> None:
        if self._on_user_typing:
            try:
                self._on_user_typing(active)
            except Exception:
                pass

    def _hotkey_loop(self) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _MOUSE_HOOK_PROC, ctypes.c_void_p, ctypes.wintypes.DWORD]

        @_MOUSE_HOOK_PROC
        def _mouse_proc(nCode, wParam, lParam):
            if nCode >= 0 and self._pointer_locked and not self._stop_event.is_set():
                info = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                if not (info.flags & LLMHF_INJECTED):
                    return 1
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        hhk = user32.SetWindowsHookExW(WH_MOUSE_LL, _mouse_proc, None, 0)
        self._hotkey_tid = int(ctypes.windll.kernel32.GetCurrentThreadId())
        for hk_id, mod, vk, _ in HOTKEYS:
            user32.RegisterHotKey(None, hk_id, mod, vk)
        msg = ctypes.wintypes.MSG()
        try:
            while not self._stop_event.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    for item_id, _, _, action_name in HOTKEYS:
                        if item_id == hk_id:
                            self.push_event("hotkey", action_name)
                            break
        finally:
            self._pointer_locked = False
            if hhk:
                try:
                    user32.UnhookWindowsHookEx(hhk)
                except Exception:
                    pass
            for hk_id, _, _, _ in HOTKEYS:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Timer & event loop (UI thread)
    # ------------------------------------------------------------------

    def _state_dict(self) -> dict:
        return {
            "model": self.active_model,
            "effort": self.effort_level,
            "qwenThinking": self.qwen_thinking,
            "qwenMode": self.qwen_mode,
            "subtitles": self.subtitles_enabled,
            "chatOpen": self.chat_open,
            "micMuted": self.mic_muted,
            "ttsEnabled": self.tts_enabled,
            "screenPaused": self.screen_paused,
            "actionsEnabled": self.actions_enabled,
        }

    def _sync_ctrl(self, **patch) -> None:
        if self._ctrl_host and self._ctrl_host.ready:
            self._ctrl_host.eval_js(f"window.__ctrlSync({json.dumps(patch)})")

    def _show_box_text(
        self,
        text: str,
        *,
        is_notice: bool = False,
        badge: str = "",
        reset: bool = False,
        complete: bool = True,
        hold_seconds: float = 14.0,
    ) -> None:
        if not text or not self._box_host:
            return
        if not self._box_visible:
            self._box_visible = True
            self._box_host.show()
        self._box_hide_deadline = time.monotonic() + hold_seconds
        payload = {
            "visible": True,
            "text": text,
            "isNotice": is_notice,
            "badgeText": badge,
            "reset": reset,
            "complete": complete,
        }
        self._box_host.eval_js(f"window.__boxUpdate({json.dumps(payload)})")

    def _hide_box(self) -> None:
        if not self._box_visible or not self._box_host:
            return
        self._box_visible = False
        self._box_hide_deadline = 0.0
        self._box_host.eval_js("window.__boxUpdate({visible: false})")
        self._box_host.hide()

    def _position_cursor_state(self) -> None:
        pos = WinForms.Cursor.Position
        xy = (int(pos.X), int(pos.Y))
        if xy != self._cursor_xy:
            self._cursor_xy = xy
            half = self._ring_size // 2
            self._ring_host.move(xy[0] - half, xy[1] - half)

    def _set_cursor_state(self, state: str) -> None:
        if not self._ring_host or self._ring_html == _RING_HTML or state == self._cursor_state:
            return
        self._cursor_state = state
        self._cursor_xy = None
        self._ring_hide_deadline = 0.0
        self._ring_host.eval_js(f'window.__cursorState({json.dumps(state)})')
        if state:
            self._position_cursor_state()
            self._ring_host.show()
            if self._cursor_audio:
                self._cursor_fx.play_sound(state)
        else:
            self._ring_host.hide()

    def _flash_ring(self, px: int, py: int, label: str = 'click') -> None:
        if not self._ring_host:
            return
        if label == 'type start':
            if self._cursor_state == 'type':
                self._ring_hide_deadline = 0.0
            self._set_cursor_state('type')
            return
        if label == 'type end':
            if self._cursor_state == 'type':
                # Keep the I-beam readable even on a one-character input.
                self._ring_hide_deadline = time.monotonic() + .24
            return
        self._cursor_state = ''
        self._cursor_xy = None
        lx = px - self._ring_size // 2
        ly = py - self._ring_size // 2
        self._ring_host.move(lx, ly)
        self._ring_host.show()
        cue = self._cursor_fx.event_name(label) if self._cursor_fx else 'click'
        self._ring_host.eval_js(f"window.__ringPing({json.dumps(cue)})")
        self._ring_hide_deadline = time.monotonic() + 0.65
        if self._cursor_audio and self._cursor_fx:
            self._cursor_fx.play_sound(cue)

    def _record_tokens(self, n: int) -> None:
        now = time.monotonic()
        self._token_log.append((now, max(0, n)))
        cutoff = now - 60.0
        while self._token_log and self._token_log[0][0] < cutoff:
            self._token_log.pop(0)
        self._refresh_tpm_metric()

    def _refresh_tpm_metric(self) -> None:
        if self.active_model == "qwen":
            return
        now = time.monotonic()
        cutoff = now - 60.0
        while self._token_log and self._token_log[0][0] < cutoff:
            self._token_log.pop(0)
        total = sum(tok for _, tok in self._token_log)
        tone = "danger" if total >= 58000 else ("warn" if total >= 44000 else "")
        k_str = f"{total / 1000:.1f}k" if total >= 1000 else str(total)
        self._sync_ctrl(metric=f" · {k_str}/65k TPM (60s)", metricTone=tone)

    def _on_timer_tick(self, sender, args) -> None:
        if self._stop_event.is_set():
            self._shutdown_on_ui_thread()
            return

        if not self._ready_event.is_set():
            return

        self._capture_target_hwnd()

        for _ in range(40):
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(kind, payload)

        now = time.monotonic()
        if self._box_visible and self._box_hide_deadline and now >= self._box_hide_deadline:
            self._hide_box()

        if self._cursor_state:
            self._position_cursor_state()
        if self._ring_hide_deadline and now >= self._ring_hide_deadline and self._ring_host:
            self._ring_hide_deadline = 0.0
            if self._cursor_state:
                self._set_cursor_state('')
            else:
                self._ring_host.hide()

        if self.active_model == "gemini" and now - self._last_tpm_tick >= 1.5:
            self._last_tpm_tick = now
            self._refresh_tpm_metric()

    def _handle_event(self, kind: str, payload: str) -> None:
        if kind == 'cursor_verify':
            self._verify_count = max(0, self._verify_count + (1 if payload == 'start' else -1))
            if self._verify_count:
                self._set_cursor_state('verifying')
            elif self._cursor_state == 'verifying':
                self._set_cursor_state('')
            return
        if kind in ('error','actions_paused','interrupted','turn_complete'):
            self._verify_count = 0
            self._set_cursor_state('')
        elif kind == 'status':
            if payload in ('thinking','verifying'):
                self._set_cursor_state(payload)
            elif self._cursor_state != 'type' or not self._ring_hide_deadline:
                self._set_cursor_state('')
        elif kind in ('action_log','ai_transcript') and self._cursor_state == 'thinking':
            self._set_cursor_state('')
        if kind == "_cmd_toggle_subtitles":
            self._impl_toggle_subtitles()
        elif kind == "_cmd_toggle_chat":
            self._impl_toggle_chatbox()
        elif kind == "_cmd_toggle_mic":
            self._impl_toggle_mic()
        elif kind == "_cmd_toggle_screen":
            self._impl_toggle_screen()
        elif kind == "_cmd_toggle_actions":
            self._impl_toggle_actions()
        elif kind == "_cmd_set_model":
            self._impl_set_model(payload)
        elif kind == "_cmd_set_effort":
            self._impl_set_effort(payload)
        elif kind == "_cmd_set_qwen_mode":
            self._impl_set_qwen_mode(payload)
        elif kind == "_cmd_toggle_qwen_thinking":
            self._impl_toggle_qwen_thinking()
        elif kind == "status":
            dot_map = {
                "live": ("Live", "live"),
                "ready": ("Ready", "ready"),
                "thinking": ("Thinking", "thinking"),
                "verifying": ("Verifying", "verifying"),
                "connecting": ("Connecting", "connecting"),
                "reconnecting": ("Reconnecting", "reconnecting"),
                "disconnected": ("Offline", "offline"),
            }
            lbl, dot = dot_map.get(payload, (payload.capitalize() or "Working", "working"))
            self._last_status = lbl
            self._last_status_dot = dot
            self._sync_ctrl(status=lbl, statusDot=dot)

        elif kind == "qwen_metric":
            self._last_qwen_metric = payload
            if self.active_model == "qwen":
                self._sync_ctrl(metric=f" · {payload}", metricTone="")

        elif kind == "tokens_est":
            try:
                self._record_tokens(int(payload))
            except ValueError:
                pass

        elif kind == "tokens_usage":
            try:
                total = int(payload)
                if self.active_model == "gemini":
                    tone = "danger" if total >= 58000 else ("warn" if total >= 44000 else "")
                    self._sync_ctrl(metric=f" · {total / 1000:.1f}k ctx", metricTone=tone)
            except ValueError:
                pass

        elif kind == "user_text":
            self._ai_line = ""
            self._ai_turn_done = False

        elif kind == "voice_interim":
            self._sync_ctrl(voiceInterim=payload)

        elif kind == "voice_final":
            self._sync_ctrl(voiceFinal=payload)

        elif kind == "user_transcript":
            if payload:
                self._sync_ctrl(voiceFinal=payload)
            if self.chat_open and payload:
                self._sync_ctrl(feedAdd={"role": "user", "text": payload})

        elif kind == "ai_transcript":
            reset = self._ai_turn_done or not self._ai_line
            if reset:
                self._ai_line = payload
                self._ai_turn_done = False
            else:
                self._ai_line += payload
            if self.subtitles_enabled:
                self._show_box_text(
                    self._ai_line,
                    is_notice=False,
                    reset=reset,
                    complete=False,
                    hold_seconds=30.0,
                )
            if self.chat_open:
                self._sync_ctrl(feedAdd={"role": "ai", "text": self._ai_line})

        elif kind == "turn_complete":
            self._ai_turn_done = True
            if self.subtitles_enabled and self._ai_line:
                self._show_box_text(
                    self._ai_line,
                    is_notice=False,
                    reset=False,
                    complete=True,
                    hold_seconds=14.0,
                )
            if self.chat_open:
                self._sync_ctrl(feedFinish=True)

        elif kind == "interrupted":
            self._ai_turn_done = True
            if self.chat_open:
                self._sync_ctrl(feedFinish=True)

        elif kind == "action_log":
            short = payload[:24] + ("…" if len(payload) > 24 else "")
            self._sync_ctrl(status=f"Working · {short}", statusDot="working")
            if self.chat_open:
                self._sync_ctrl(feedAdd={"role": "sys", "text": f"⚡ {payload}"})

        elif kind == "decision_check":
            if payload.startswith("NOT_DONE"):
                self._sync_ctrl(status="Verifying · Retry", statusDot="verifying")
            elif payload.startswith("PASS"):
                self._sync_ctrl(status="Verified", statusDot="live")

        elif kind == "actions_paused":
            self._pointer_locked = False
            self.actions_enabled = False
            self._sync_ctrl(state=self._state_dict())
            self._show_box_text(
                "Actions paused (Esc kill switch).",
                is_notice=True,
                badge="FAILSAFE",
                reset=True,
                complete=True,
                hold_seconds=6.0,
            )

        elif kind == "visual_ring":
            try:
                sx, sy, *label = payload.split(",", 2)
                self._flash_ring(int(sx), int(sy), *label)
            except Exception:
                pass

        elif kind == "hotkey":
            if payload == "chat":
                self._impl_toggle_chatbox()
            elif payload == "subtitles":
                self._impl_toggle_subtitles()
            elif payload == "toggle_mic":
                self._impl_toggle_mic()
            elif payload == "cycle_model" and self._on_cycle_nim_model is not None:
                try:
                    new_m = self._on_cycle_nim_model()
                except Exception:
                    new_m = ""
                if new_m:
                    target_backend = "gemini" if new_m.startswith("models/gemini") else "qwen"
                    if target_backend != self.active_model:
                        self._impl_set_model(target_backend, notify=False)
                    self._show_box_text(
                        f"Active model: {new_m}",
                        is_notice=True,
                        badge="MODEL",
                        reset=True,
                        complete=True,
                        hold_seconds=3.0,
                    )
            elif payload == "cycle_effort" and self._on_cycle_effort is not None:
                try:
                    new_eff = self._on_cycle_effort()
                except Exception:
                    new_eff = ""
                if new_eff:
                    self.effort_level = new_eff
                    self.qwen_thinking = new_eff != "MINIMAL"
                    self._sync_ctrl(state=self._state_dict())
                    self._show_box_text(
                        f"Thinking effort: {new_eff}",
                        is_notice=True,
                        badge="EFFORT",
                        reset=True,
                        complete=True,
                        hold_seconds=2.5,
                    )
            elif payload == "toggle_verifier" and self._on_toggle_verifier is not None:
                try:
                    enabled = bool(self._on_toggle_verifier())
                except Exception:
                    enabled = True
                self._show_box_text(
                    f"Decision Verifier: {'ON' if enabled else 'OFF'}",
                    is_notice=True,
                    badge="VERIFIER",
                    reset=True,
                    complete=True,
                    hold_seconds=2.5,
                )
            elif payload == "cycle_decision" and self._on_cycle_decision is not None:
                try:
                    dec_m = self._on_cycle_decision()
                except Exception:
                    dec_m = ""
                if dec_m:
                    self._show_box_text(
                        f"Decision model: {dec_m}",
                        is_notice=True,
                        badge="DECIDER",
                        reset=True,
                        complete=True,
                        hold_seconds=2.8,
                    )
            elif payload == "toggle_actions":
                self.actions_enabled = not self.actions_enabled
                if not self.actions_enabled:
                    self._pointer_locked = False
                if self._on_toggle_actions is not None:
                    try:
                        self._on_toggle_actions(self.actions_enabled)
                    except Exception:
                        pass
                self._sync_ctrl(state=self._state_dict())
                self._show_box_text(
                    f"Actions: {'RESUMED' if self.actions_enabled else 'PAUSED'} (Alt+R)",
                    is_notice=True,
                    badge="ACTIONS",
                    reset=True,
                    complete=True,
                    hold_seconds=2.5,
                )
            elif payload == "toggle_tts":
                self._impl_toggle_tts()
            elif payload == "toggle_thinking":
                if self.active_model == "qwen":
                    self._impl_toggle_qwen_thinking()
                    eff = self.effort_level if self.qwen_thinking else "MINIMAL"
                    self._show_box_text(
                        f"Thinking: {'ON' if self.qwen_thinking else 'OFF'} ({eff})",
                        is_notice=True,
                        badge="THINK",
                        reset=True,
                        complete=True,
                        hold_seconds=2.5,
                    )
                elif self._on_cycle_effort is not None:
                    self.push_event("hotkey", "cycle_effort")
            elif payload == "quit":
                self._pointer_locked = False
                self._stop_event.set()
                self._shutdown_on_ui_thread()
                self._on_quit()

        elif kind == "error":
            self._show_box_text(
                payload,
                is_notice=True,
                badge="NOTICE",
                reset=True,
                complete=True,
                hold_seconds=8.0,
            )
