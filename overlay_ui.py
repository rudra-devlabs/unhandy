"""Hardware-composited per-pixel alpha WebView2 HUD overlay for Desktop Assistant.

Uses a minimal in-memory compiled C# WinForms Form (`TrueGlassForm` with
`WS_EX_NOREDIRECTIONBITMAP` + `DwmExtendFrameIntoClientArea(-1)`) hosting
Microsoft Edge WebView2 (`DefaultBackgroundColor = Color.Transparent`),
eliminating the WinForms GDI redirection surface (`(240,240,240)` / white box)
across initial creation, dynamic resizes, moves, and show/hide cycles.

The top status and transcript share a click-through surface. Only Stop has a
native, non-activating mouse target. The bottom controller clips its input
region to the animated prompt. A separate reticle follows agent actions.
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
from unhandy_assets import with_typewriter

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
using System.Drawing.Drawing2D;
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
        get { return true; }
    }

    // The WebView stays fixed while its contents expand. Clip the HWND too:
    // transparent CSS pixels would otherwise eat clicks in the application below.
    public void ClipToPrompt(int x, int y, int width, int height, int radius) {
        if (width <= 0 || height <= 0) {
            this.Region = new Region(Rectangle.Empty);
            return;
        }
        int d = Math.Min(2 * radius, Math.Min(width, height));
        using (GraphicsPath p = new GraphicsPath()) {
            p.AddArc(x, y, d, d, 180, 90);
            p.AddArc(x+width-d, y, d, d, 270, 90);
            p.AddArc(x+width-d, y+height-d, d, d, 0, 90);
            p.AddArc(x, y+height-d, d, d, 90, 90);
            p.CloseFigure();
            this.Region = new Region(p);
        }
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

// Child WebView HWNDs capture mouse input themselves. Keep the entire status
// WebView transparent to input, with a single sibling over its Stop glyph.
public class StopTarget : Form {
    public StopTarget() {
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        TopMost = true;
        StartPosition = FormStartPosition.Manual;
        Cursor = Cursors.Hand;
        Text = AccessibleName = "Stop agent";
        AccessibleRole = AccessibleRole.PushButton;
        BackColor = Color.Black;
        Opacity = 1.0 / 255.0; // Zero-alpha layered windows are click-through.
    }
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get {
            CreateParams cp = base.CreateParams;
            cp.ExStyle |= 0x08000080; // WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
            return cp;
        }
    }
    protected override void WndProc(ref Message m) {
        if (m.Msg == 0x0021) { // WM_MOUSEACTIVATE
            m.Result = (IntPtr)3; // MA_NOACTIVATE, deliver the click
            return;
        }
        base.WndProc(ref m);
    }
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
    return asm.GetType("TrueGlassForm"), asm.GetType("TrueGlassClickThroughForm"), asm.GetType("StopTarget")


_TrueGlassFormType, _TrueGlassClickThroughFormType, _StopTargetType = _compile_glass_forms()


# ---------------------------------------------------------------------------
# Win32 constants & helpers
# ---------------------------------------------------------------------------

WDA_EXCLUDEFROMCAPTURE = 0x00000011
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
VK_SPACE = 0x20

HOTKEYS = [
    (1, MOD_ALT | MOD_NOREPEAT, VK_SPACE, "chat"),
    (2, MOD_ALT | MOD_NOREPEAT, ord("S"), "subtitles"),
    (4, MOD_ALT | MOD_NOREPEAT, ord("V"), "toggle_mic"),
    (5, MOD_ALT | MOD_NOREPEAT, ord("Q"), "quit"),
    (10, MOD_ALT | MOD_NOREPEAT, ord("R"), "toggle_actions"),
]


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


def _exclude_capture_enabled() -> bool:
    raw = os.environ.get("SHOW_OVERLAY_IN_CAPTURE", "").strip().lower()
    return raw not in ("1", "true", "yes", "on")


def _win32_exclude_capture(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    if not _exclude_capture_enabled():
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

_BOX_HTML = r"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; }
  html, body { margin: 0; overflow: hidden; background: transparent; user-select: none; }
  body {
    --ink: #101012;
    --paper: #242426;
    --ease: cubic-bezier(.18,.84,.22,1);
    font: 400 15px/22px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
    color: #f6f6f7;
    pointer-events: none;
  }
  #stage {
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 0 18px 24px;
    opacity: 0;
    transform: translateY(-9px);
    transition: opacity 140ms ease, transform 220ms var(--ease);
  }
  #stage.visible { opacity: 1; transform: none; }
  #statusRow {
    position: relative;
    z-index: 1;
    width: 174px;
    height: 0;
    transition: height 200ms var(--ease);
  }
  .working #statusRow { height: 36px; }
  #notch {
    position: relative;
    display: grid;
    grid-template-columns: 34px 1fr 34px;
    align-items: center;
    height: 36px;
    padding: 0 8px 2px;
    border-radius: 0 0 15px 15px;
    background: var(--ink);
    box-shadow: 0 3px 9px rgb(0 0 0 / 16%);
    transform: translateY(-150%);
    transition: transform 200ms var(--ease);
  }
  .working #notch { transform: none; }
  /* Small concave shoulders meet the top edge of the monitor. */
  #notch::before, #notch::after {
    content: "";
    position: absolute;
    top: 0;
    width: 10px;
    height: 10px;
  }
  #notch::before { right: 100%; border-top-right-radius: 10px; box-shadow: 4px -4px 0 3px var(--ink); }
  #notch::after { left: 100%; border-top-left-radius: 10px; box-shadow: -4px -4px 0 3px var(--ink); }
  #dart { width: 21px; height: 18px; justify-self: center; }
  .working #dart { animation: glide 1.45s ease-in-out infinite; }
  @keyframes glide {
    0%, 100% { transform: translateX(-1px); }
    45% { transform: translateX(2px) scaleX(1.04); }
  }
  #status { text-align: center; font-size: 14px; font-weight: 500; letter-spacing: .005em; }
  #stop {
    width: 34px;
    height: 34px;
    padding: 0;
    border: 0;
    background: none;
    display: grid;
    place-items: center;
    cursor: pointer;
    pointer-events: auto;
  }
  #stop::after {
    content: "";
    width: 13px;
    height: 13px;
    border-radius: 3px;
    background: #ff5056;
    transition: transform 120ms ease, background 120ms ease;
  }
  #stop:is(:hover,.hover)::after { transform: scale(1.14); background: #ff6a70; }
  #message {
    position: relative;
    width: fit-content;
    min-width: min(204px, 100%);
    max-width: min(580px, 100%);
    background: var(--paper);
    padding: 10px 19px 12px;
    border-radius: 0 0 15px 15px;
    box-shadow: 0 5px 14px rgb(0 0 0 / 20%);
    transition: border-radius 200ms var(--ease);
  }
  .working #message { border-radius: 13px 13px 15px 15px; }
  .working #message::before {
    content: "";
    position: absolute;
    width: 174px;
    height: 16px;
    bottom: calc(100% - 1px);
    left: calc(50% - 87px);
    background: var(--paper);
  }
  #message.reveal { animation: unfold 240ms var(--ease); }
  @keyframes unfold {
    from { opacity: .3; clip-path: inset(0 0 90% round 0 0 14px 14px); }
    to { opacity: 1; clip-path: inset(-22px); }
  }
  #badge { display: block; color: #c5c5cb; font-size: 12px; line-height: 18px; font-weight: 600; }
  #badge:empty { display: none; }
  #textScroll {
    max-height: 220px;
    overflow: hidden;
    overflow-wrap: anywhere;
    white-space: pre-wrap;
    text-align: start;
    text-wrap: pretty;
  }
  #textScroll.short { text-align: center; }
  #textScroll::before {
    /* Reserve the line width once per chunk, so the notch stays still as it types. */
    content: attr(data-transcript);
    display: block;
    height: 0;
    overflow: hidden;
    visibility: hidden;
  }
  #caret.active {
    display: inline-block;
    width: 2px;
    height: 15px;
    vertical-align: -2px;
    margin-left: 2px;
    background: #dadade;
    animation: blink 1s ease-in-out infinite;
  }
  @keyframes blink { 50% { opacity: .24; } }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
  }
</style>
<body>
<div id="stage">
  <div id="statusRow">
    <div id="notch">
      <svg id="dart" viewBox="0 0 24 20" aria-hidden="true">
        <path fill="#fafafa" d="M2.2 1.5Q1.5 .2 3.1 .8L22.6 9.2Q24 10 22.6 10.8L3.1 19.2Q1.5 19.8 2.2 18.5Q8.7 10 2.2 1.5Z"/>
      </svg>
      <span id="status" role="status"></span>
      <button id="stop" type="button" aria-label="Stop agent"></button>
    </div>
  </div>
  <div id="message" hidden>
    <span id="badge"></span>
    <div id="textScroll" dir="auto" role="log"><span id="typed"></span><span id="caret"></span></div>
  </div>
</div>
<script>
(() => {
  const $ = id => document.getElementById(id);
  const stage = $('stage'), message = $('message'), scroll = $('textScroll');
  const status = $('status'), stop = $('stop');
  const reply = transcriptWriter($('typed'), {
    interval: 25, maxLag: 700,
    onPaint(done) {
      $('caret').classList.toggle('active', !done);
      scroll.classList.toggle('short', scroll.scrollHeight <= 22);
      scroll.scrollTop = scroll.scrollHeight;
    }
  });
  const post = data => window.chrome?.webview?.postMessage(JSON.stringify(data));
  // The host creates a non-activating window above just this rectangle. Use
  // layout offsets so entry transforms never shift the final hit target.
  function reportStop() {
    if (!stage.classList.contains('working')) return;
    post({type: 'stop_bounds', x: $('statusRow').offsetLeft + stop.offsetLeft,
          y: stop.offsetTop, width: stop.offsetWidth, height: stop.offsetHeight,
          scale: devicePixelRatio});
  }
  stop.onclick = () => post({type: 'stop'});
  window.addEventListener('resize', reportStop);
  window.__boxUpdate = ({visible, status: label = '', text = '', isNotice, badgeText, reset, complete, instant}) => {
    const entering = !stage.classList.contains('visible');
    stage.classList.toggle('visible', !!visible);
    if (!visible) { reply.cancel(); return; }
    if (entering || status.textContent !== label) {
      status.textContent = label;
      stage.classList.toggle('working', !!label);
      stop.classList.remove('hover');
      if (label) reportStop();
    }
    const reveal = message.hidden || reset;
    message.hidden = !text;
    if (!text) { reply.cancel(); return; }
    $('badge').textContent = isNotice ? badgeText || 'NOTICE' : '';
    scroll.dataset.transcript = text;
    reply.update(text, {done: complete, reset, instant: isNotice || instant});
    if (reveal) {
      message.classList.remove('reveal');
      void message.offsetWidth;
      message.classList.add('reveal');
    }
  };
})();
</script>
</body></html>
"""


_CTRL_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; }
  html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; background: transparent; }
  body {
    display: flex;
    align-items: flex-end;
    justify-content: center;
    user-select: none;
    font: 400 16px/24px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
    color: #f7f7f8;
  }
  #promptBox {
    --ease: cubic-bezier(.18,.86,.24,1);
    position: relative;
    display: flex;
    align-items: center;
    width: 170px;
    max-width: 100%;
    min-height: 46px;
    padding: 0 5px;
    overflow: hidden;
    background: #101012;
    border-radius: 18px;
    box-shadow: inset 0 0 0 1px rgb(255 255 255 / 12%);
    cursor: grab;
    transition: width 260ms var(--ease), min-height 220ms var(--ease), border-radius 220ms var(--ease);
  }
  #promptBox.expanded { width: 640px; }
  #promptBox:active { cursor: grabbing; }
  #promptBox:focus-within { box-shadow: inset 0 0 0 1px rgb(255 255 255 / 27%); }
  button {
    position: relative;
    display: grid;
    place-items: center;
    padding: 0;
    height: 40px;
    border: 0;
    border-radius: 14px;
    background: none;
    color: inherit;
    font: inherit;
    cursor: pointer;
    transition: color 140ms ease, background 140ms ease;
  }
  button:hover { background: #252529; }
  button:active { background: #353539; }
  button:focus-visible { outline: 2px solid #d9d9de; outline-offset: -3px; }
  #btnType {
    position: absolute;
    inset: 50% 0 auto;
    transform: translateY(-50%);
    width: 100%;
    font-weight: 500;
    transition: opacity 110ms ease 90ms, background 140ms ease;
  }
  .expanded #btnType { pointer-events: none; opacity: 0; transition-delay: 0s; }
  .slot { position: relative; flex: 1; min-width: 0; }
  .editor {
    visibility: hidden;
    opacity: 0;
    height: 0;
    margin: 0 14px;
    transition: opacity 110ms ease;
  }
  .expanded .editor {
    visibility: visible;
    opacity: 1;
    height: auto;
    padding: 10px 0;
    /* Lay out drafts at the final width even during the opening animation. */
    width: calc(min(640px, 100vw) - 134px);
    transition: opacity 160ms ease 70ms;
  }
  #chatInput, #voicePreview {
    display: block;
    width: 100%;
    padding: 0;
    margin: 0;
    border: 0;
    outline: none;
    background: none;
    color: inherit;
    font: inherit;
    resize: none;
    max-height: 96px;
    overflow: auto;
    scrollbar-width: thin;
    scrollbar-color: #626267 transparent;
    overflow-wrap: anywhere;
    white-space: pre-wrap;
    caret-color: #fafafa;
  }
  #chatInput { height: 24px; user-select: text; overflow-y: hidden; }
  #chatInput::selection { background: #54545a; color: white; }
  #chatInput::placeholder { color: #ababb2; }
  #voicePreview { display: none; color: #e1e1e6; pointer-events: none; scrollbar-width: none; }
  .voice #voicePreview { display: block; }
  .voice #chatInput { position: absolute; inset: 0; width: 100%; height: 100% !important; opacity: 0; }
  .transcribing #voicePreview::after {
    content: "";
    display: inline-block;
    width: 2px;
    height: 15px;
    margin-left: 2px;
    vertical-align: -2px;
    background: currentColor;
    animation: blink .9s ease-in-out infinite;
  }
  @keyframes blink { 50% { opacity: .2; } }
  .audio { flex: none; width: 48px; color: #bcbcc3; }
  .audio::before {
    content: "";
    position: absolute;
    width: 1px;
    height: 21px;
    top: calc(50% - 10.5px);
    left: 0;
    background: #3b3b40;
  }
  .audio[aria-pressed=true], .audio:hover { color: #fafafa; }
  .audio svg {
    width: 22px;
    height: 22px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.8;
    stroke-linecap: round;
    stroke-linejoin: round;
    transition: transform 110ms ease;
  }
  .audio:active svg { transform: scale(.92); }
  .audio[aria-pressed=true] .off, .audio[aria-pressed=false] .on { display: none; }
  @media (prefers-reduced-motion: reduce) {
    *, *::after { transition: none !important; animation: none !important; }
  }
</style>
</head>
<body>
<div id="promptBox" role="group" aria-label="Assistant controls">
  <div class="slot">
    <button id="btnType" type="button" title="Type a prompt (Alt+Space)" aria-controls="chatInput" aria-expanded="false">Type</button>
    <div class="editor">
      <div id="voicePreview" dir="auto" role="status"></div>
      <textarea id="chatInput" rows="1" dir="auto" aria-label="Prompt" placeholder="Ask unhandy…"></textarea>
    </div>
  </div>
  <button class="audio" id="btnTts" type="button" aria-pressed="false" aria-label="Voice output" title="Voice output">
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="M11 4.8 5.8 9H3a.8.8 0 0 0-.8.8v4.4a.8.8 0 0 0 .8.8h2.8l5.2 4.2z"/>
      <path class="on" d="M15 8.5a5 5 0 0 1 0 7m3.4-10.4a9.7 9.7 0 0 1 0 13.8"/>
      <path class="off" d="m16 9.5 5 5m0-5-5 5"/>
    </svg>
  </button>
  <button class="audio" id="btnMic" type="button" aria-pressed="false" aria-label="Microphone" title="Microphone (Alt+V)">
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path class="on" d="M8.6 5.8a3.4 3.4 0 0 1 6.8 0V11a3.4 3.4 0 0 1-6.8 0zM5 10.5a7 7 0 0 0 14 0"/>
      <path class="off" d="M8.9 4.4a3.4 3.4 0 0 1 6.5 1.4v5.1M8.6 8.6V11a3.4 3.4 0 0 0 5.7 2.5M5 10.5a7 7 0 0 0 11.7 5.2M19 10.5q0 1.2-.4 2.3M3.2 3.2l17.6 17.6"/>
      <path d="M12 17.5v4M9 21.5h6"/>
    </svg>
  </button>
</div>
<script>
(() => {
  const $ = id => document.getElementById(id);
  const box = $('promptBox'), type = $('btnType'), input = $('chatInput'), voice = $('voicePreview');
  const post = (type, data = {}) => window.chrome?.webview?.postMessage(JSON.stringify({type, ...data}));
  let expanded = false, composing = false, typing = false, drag = null;
  let idleTimer, pauseTimer, voiceTimer, liveSpeech = '';
  const speech = transcriptWriter(voice, {
    interval: 18, maxLag: 400,
    onPaint(done) {
      box.classList.toggle('transcribing', !done);
      voice.scrollTop = voice.scrollHeight;
      if (done) voiceTimer = setTimeout(clearVoice, 1800);
    }
  });

  function syncBounds() {
    const {x, y, width, height} = box.getBoundingClientRect();
    post('ctrl_bounds', {x, y, width, height, scale: devicePixelRatio,
                         radius: parseFloat(getComputedStyle(box).borderTopLeftRadius)});
  }
  new ResizeObserver(syncBounds).observe(box);
  window.addEventListener('resize', syncBounds);
  box.addEventListener('transitionend', syncBounds);

  function sizeInput() {
    if (!expanded || voice.textContent) return;
    input.style.height = '24px';
    input.style.overflowY = 'hidden';
    if (!input.value) return;
    const height = input.scrollHeight;
    input.style.height = Math.min(96, height) + 'px';
    if (height > 96) input.style.overflowY = 'auto';
  }
  new ResizeObserver(() => {
    if (input.value) sizeInput();
    voice.scrollTop = voice.scrollHeight;
  }).observe(document.querySelector('.editor'));

  function scheduleClose() {
    clearTimeout(idleTimer);
    if (!expanded || composing || input.value || voice.textContent || drag) return;
    idleTimer = setTimeout(() => {
      if (!input.value && !voice.textContent && !composing && !drag) close();
    }, 5000);
  }
  function setExpanded(open) {
    if (open !== expanded) {
      expanded = open;
      box.classList.toggle('expanded', open);
      type.setAttribute('aria-expanded', String(open));
      type.tabIndex = open ? -1 : 0;
      post('chat_open', {open});
    }
    scheduleClose();
  }
  function openEditor() {
    post('before_chat_focus');
    clearVoice();
    setExpanded(true);
    input.focus({preventScroll: true});
    sizeInput();
  }
  function close(submit = false) {
    const text = input.value.trim();
    if (submit && !text) return;
    if (submit) input.value = '';
    clearVoice();
    input.blur();
    setExpanded(false);
    if (submit) post('send_text', {text});
    else post('restore_focus');
  }
  function clearVoice() {
    clearTimeout(voiceTimer);
    liveSpeech = '';
    speech.cancel();
    voice.textContent = '';
    box.classList.remove('voice', 'interim', 'transcribing');
    scheduleClose();
  }
  function preview(text, final) {
    if (input.value || composing) return;
    clearTimeout(voiceTimer);
    if (!text) return clearVoice();
    const reset = !box.classList.contains('voice') || (!final && !box.classList.contains('interim'));
    box.classList.add('voice');
    box.classList.toggle('interim', !final);
    setExpanded(true); // Voice never requests keyboard focus.
    speech.update(text, {done: final, reset});
  }
  function setTyping(active) {
    clearTimeout(pauseTimer);
    if (active !== typing) {
      typing = active;
      post('set_typing', {active});
    }
    if (active) pauseTimer = setTimeout(() => post('typing_pause'), 2000);
  }
  input.addEventListener('input', () => {
    clearVoice();
    sizeInput();
    setTyping(!!input.value.trim());
  });
  input.addEventListener('focus', () => setTyping(!!input.value.trim()));
  input.addEventListener('blur', () => setTyping(false));
  input.addEventListener('compositionstart', () => { composing = true; clearVoice(); });
  input.addEventListener('compositionend', () => { composing = false; scheduleClose(); });
  input.addEventListener('pointerdown', () => { post('before_chat_focus'); clearVoice(); });
  box.addEventListener('keydown', e => {
    scheduleClose();
    if (e.isComposing || composing || e.keyCode === 229) return;
    if (e.key === 'Escape' && expanded) { e.preventDefault(); close(); }
    else if (e.target === input && e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      close(true);
    }
  });
  type.onclick = openEditor;
  for (const [id, kind] of [['btnMic', 'toggle_mic'], ['btnTts', 'toggle_tts']]) {
    $(id).onmousedown = e => e.preventDefault();
    $(id).onclick = () => {
      scheduleClose();
      post('action', {kind, editing: document.activeElement === input});
    };
  }

  // Drag from the label or prompt padding. Leave native text selection alone.
  box.addEventListener('pointerdown', e => {
    scheduleClose();
    if (e.button !== 0 || e.target.closest('.audio, textarea')) return;
    drag = {x: e.screenX, y: e.screenY, moved: false};
    e.target.setPointerCapture(e.pointerId);
    clearTimeout(idleTimer);
    post('drag_begin');
  });
  box.addEventListener('pointermove', e => {
    if (!drag) return;
    if (Math.hypot(e.screenX - drag.x, e.screenY - drag.y) > 4) drag.moved = true;
    if (drag.moved) post('drag_move');
  });
  function endDrag() {
    if (!drag) return;
    if (drag.moved) {
      post('drag_end');
      const prevent = e => { e.preventDefault(); e.stopPropagation(); };
      box.addEventListener('click', prevent, {capture: true, once: true});
      setTimeout(() => box.removeEventListener('click', prevent, true), 0);
    }
    drag = null;
    scheduleClose();
  }
  box.addEventListener('pointerup', endDrag);
  box.addEventListener('pointercancel', endDrag);
  box.addEventListener('lostpointercapture', endDrag);
  function toggleUI(id, enabled, title) {
    $(id).setAttribute('aria-pressed', String(enabled));
    $(id).title = title;
  }
  window.__ctrlSync = patch => {
    if (patch.state) {
      const {micMuted, ttsEnabled} = patch.state;
      toggleUI('btnMic', !micMuted, `${micMuted ? 'Unmute' : 'Mute'} microphone (Alt+V)`);
      toggleUI('btnTts', !!ttsEnabled, ttsEnabled ? 'Mute voice output' : 'Enable voice output');
      if (micMuted && box.classList.contains('interim')) clearVoice();
    }
    if (patch.focusChat) openEditor();
    if (patch.closeChat) close();
    // Direct Gemini Live sends deltas. The dedicated transcriber sends revised
    // full utterances, so those must replace the target rather than append.
    if (patch.endSpeech) liveSpeech = '';
    if (patch.voiceDelta && !input.value && !composing) {
      liveSpeech += patch.voiceDelta;
      preview(liveSpeech, true);
    } else if (patch.voiceFinal) preview(patch.voiceFinal, true);
    else if (patch.voiceInterim || (patch.voiceInterim === '' && box.classList.contains('interim')))
      preview(patch.voiceInterim, false);
  };
  syncBounds();
})();
</script>
</body></html>
"""


_BOX_HTML, _CTRL_HTML = map(with_typewriter, (_BOX_HTML, _CTRL_HTML))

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

        if not click_through:
            # Do not block desktop input while the controller document loads.
            self.form.ClipToPrompt(0, 0, 0, 0, 0)
        self.form.Show()
        self.wv.EnsureCoreWebView2Async(None)

    def _handle_init(self, sender, args) -> None:
        if not args.IsSuccess:
            return
        try:
            self.wv.CoreWebView2.Settings.AreDefaultContextMenusEnabled = False
            self.wv.CoreWebView2.Settings.AreDevToolsEnabled = False
            self.wv.CoreWebView2.Settings.IsZoomControlEnabled = False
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

    CTRL_W_DIP = 640
    CTRL_H_DIP = 120  # Four lines plus prompt padding. The native region tracks the visible part.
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
        on_stop_work: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_send_text = on_send_text
        self._on_toggle_mic = on_toggle_mic
        self._on_toggle_screen = on_toggle_screen
        self._on_toggle_actions = on_toggle_actions
        self._on_stop_work = on_stop_work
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

        self.subtitles_enabled = bool(initial_subtitles)
        self.effort_level = (
            initial_effort.upper()
            if initial_effort.upper() in ("MINIMAL", "LOW", "MEDIUM", "HIGH")
            else "LOW"
        )
        self.active_model = initial_model if initial_model in ("gemini", "qwen") else "qwen"
        self.qwen_thinking = bool(initial_thinking)
        self.qwen_mode = initial_qwen_mode if initial_qwen_mode in ("normal", "computer_use") else "computer_use"
        self.chat_open = False
        self.mic_muted = True
        self.tts_enabled = bool(initial_tts)
        self.screen_paused = False
        self.actions_enabled = True
        self._fps = fps

        self._events: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()

        # Physical screen metrics (all WinForms Form coordinates are physical pixels under SetProcessDpiAwareness(1))
        self._phys_sw = int(ctypes.windll.user32.GetSystemMetrics(0)) if sys.platform == "win32" else 1536
        self._phys_sh = int(ctypes.windll.user32.GetSystemMetrics(1)) if sys.platform == "win32" else 864
        self._dpi_scale = _win32_dpi_scale()

        self._ctrl_w = min(round(self.CTRL_W_DIP * self._dpi_scale), self._phys_sw - 24)
        self._ctrl_h = round(self.CTRL_H_DIP * self._dpi_scale)
        self._ctrl_x = max(12, (self._phys_sw - self._ctrl_w) // 2)
        self._anchor_bottom_y = self._phys_sh - round(14 * self._dpi_scale)
        self._ctrl_y = self._anchor_bottom_y - self._ctrl_h

        self._box_w = min(round(620 * self._dpi_scale), self._phys_sw)
        self._box_h = round(324 * self._dpi_scale)
        self._box_x = max(0, (self._phys_sw - self._box_w) // 2)
        self._box_y = 0

        self._cursor_fx = None
        self._cursor_audio = os.getenv('UNHANDY_CURSOR_SOUND', 'off').lower() in ('1','true','on','yes')
        self._ring_html = _RING_HTML
        self._ctrl_html = _CTRL_HTML
        self._cursor_state = ''
        self._agent_xy = (self._phys_sw // 2, self._phys_sh // 2)
        self._cursor_xy = None
        self._verify_count = 0
        if os.getenv('UNHANDY_CURSOR', 'chrome').lower() == 'chrome' or self._cursor_audio:
            try:
                import unhandy_assets
                if os.getenv('UNHANDY_CURSOR', 'chrome').lower() == 'chrome':
                    self._ring_html = unhandy_assets.overlay_html()
                self._cursor_fx = unhandy_assets
            except (ImportError, OSError):
                pass  # A partial installation can still use the original ring.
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
        self._stop_target = None
        self._prompt_region = None
        self._timer: Optional[WinForms.Timer] = None
        self._ring_hide_deadline: float = 0.0

        # Transcript & notice state
        self._box_visible = False
        self._work_status = ""
        self._stopping = False
        self._message: dict = {}
        self._hide_host_at = 0.0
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
        # Keep the three views together but separate from legacy hosts: reusing
        # their browser process with different settings can fail with 0x8007139F.
        udf = os.path.join(tempfile.gettempdir(), "unhandy_overlay_wv2")
        os.makedirs(udf, exist_ok=True)

        self._capture_target_hwnd()
        # Use the actual taskbar edge (including auto-hide and side taskbars).
        self._anchor_bottom_y = int(WinForms.Screen.PrimaryScreen.WorkingArea.Bottom) - round(14 * self._dpi_scale)
        self._ctrl_y = max(0, self._anchor_bottom_y - self._ctrl_h)
        self._stop_target = Activator.CreateInstance(_StopTargetType)
        self._stop_target.MouseClick += self._on_stop_click
        self._stop_target.MouseEnter += self._on_stop_hover
        self._stop_target.MouseLeave += self._on_stop_leave
        self._box_host = _GlassWebViewHost(
            title="AI Response Box",
            html=_BOX_HTML,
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
        self._own_hwnds.add(int(self._stop_target.Handle.ToInt64()))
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
        if self._stop_target is not None:
            self._stop_target.Close()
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
        self.subtitles_enabled = not self.subtitles_enabled
        if self.subtitles_enabled and self._ai_line:
            self._show_box_text(self._ai_line, reset=False, complete=self._ai_turn_done)
        elif not self.subtitles_enabled and not self._message.get('isNotice'):
            self._hide_box()
        self._sync_ctrl(state=self._state_dict())

    def _impl_toggle_chatbox(self) -> None:
        if self.chat_open and _win32_foreground_hwnd() == self._ctrl_hwnd:
            self._sync_ctrl(closeChat=True)
            return
        self._capture_target_hwnd()
        _win32_activate_hwnd(self._ctrl_hwnd)
        if self._ctrl_host is not None:
            try:
                self._ctrl_host.form.Activate()
                self._ctrl_host.wv.Focus()
            except Exception:
                pass
        self._sync_ctrl(focusChat=True)

    def _impl_toggle_mic(self, *, editing: bool = False) -> None:
        self.mic_muted = not self.mic_muted
        self._on_toggle_mic(self.mic_muted)
        self._sync_ctrl(state=self._state_dict(), voiceInterim="")
        if not editing:
            self._restore_target_focus()

    def _impl_toggle_tts(self, *, editing: bool = False) -> None:
        if self._on_toggle_tts is not None:
            try:
                self.tts_enabled = bool(self._on_toggle_tts())
            except Exception:
                self.tts_enabled = not self.tts_enabled
        else:
            self.tts_enabled = not self.tts_enabled
        self._sync_ctrl(state=self._state_dict())
        if not editing:
            self._restore_target_focus()

    def _impl_toggle_screen(self) -> None:
        if self.active_model == "qwen":
            return
        self.screen_paused = not self.screen_paused
        self._on_toggle_screen(self.screen_paused)
        self._sync_ctrl(state=self._state_dict())
        self._restore_target_focus()

    def _impl_toggle_actions(self) -> None:
        self.actions_enabled = not self.actions_enabled
        if self.actions_enabled:
            self._stopping = False
        else:
            self._set_cursor_state('')
            self._set_work_status("")
        self._on_toggle_actions(self.actions_enabled)
        self._sync_ctrl(state=self._state_dict())
        hint = "Actions resumed." if self.actions_enabled else "Actions paused. Press Alt+R to resume."
        self._show_box_text(hint, is_notice=True, badge="ACTIONS", reset=True, hold_seconds=2.5)

    def _stop_work(self) -> None:
        if not self._work_status or self._stopping:
            return
        self._stopping = True
        self.actions_enabled = False  # Never toggle a paused executor back on.
        self._verify_count = 0
        self._set_cursor_state('')
        self._set_work_status("")
        self._ai_line = ""
        self._ai_turn_done = True
        self._sync_ctrl(state=self._state_dict())
        try:
            self._on_toggle_actions(False)
            if self._on_stop_work:
                self._on_stop_work()
            else:
                self._stopping = False
        except Exception as exc:
            self._stopping = False
            self._show_box_text(f"Could not stop: {exc}", is_notice=True, reset=True, hold_seconds=6)
            return
        self._show_box_text("Actions paused. Press Alt+R to resume.", is_notice=True,
                            badge="STOP", reset=True, hold_seconds=2.5)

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

    def _on_stop_click(self, sender, args) -> None:
        if args.Button == WinForms.MouseButtons.Left:
            self._stop_work()

    def _on_stop_hover(self, sender, args) -> None:
        self._box_host.eval_js("document.getElementById('stop').classList.add('hover')")

    def _on_stop_leave(self, sender, args) -> None:
        self._box_host.eval_js("document.getElementById('stop').classList.remove('hover')")

    def _physical_rect(self, msg: dict) -> tuple[int, int, int, int]:
        # Round edges independently to avoid a pixel of drift at fractional DPI.
        scale = float(msg.get('scale') or self._dpi_scale)
        x, y = float(msg['x']), float(msg['y'])
        left, top = round(x * scale), round(y * scale)
        return (left, top, round((x + msg['width']) * scale) - left,
                round((y + msg['height']) * scale) - top)

    def _on_box_message(self, msg: dict) -> None:
        if msg.get('type') == 'stop':
            self._stop_work()
        elif msg.get('type') == 'stop_bounds' and self._work_status and self._stop_target is not None:
            x, y, w, h = self._physical_rect(msg)
            self._stop_target.SetBounds(self._box_x + x, self._box_y + y, w, h)
            if not self._stop_target.Visible:
                _win32_exclude_capture(int(self._stop_target.Handle.ToInt64()))
                self._stop_target.Show()

    def _on_ctrl_message(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "ctrl_bounds" and self._ctrl_host is not None:
            radius = round(msg['radius'] * float(msg.get('scale') or self._dpi_scale))
            region = (*self._physical_rect(msg), radius)
            if region != self._prompt_region:
                self._ctrl_host.form.ClipToPrompt(*region)
                self._prompt_region = region

        elif mtype == "chat_open":
            self.chat_open = bool(msg.get("open"))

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
                self._impl_toggle_mic(editing=bool(msg.get("editing")))
            elif kind == "toggle_tts":
                self._impl_toggle_tts(editing=bool(msg.get("editing")))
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
        # An empty prompt can time out after the user has switched applications.
        if _win32_foreground_hwnd() == self._ctrl_hwnd:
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

    def _set_work_status(self, label: str) -> None:
        if label == self._work_status or (label and self._stopping):
            return
        self._work_status = label
        if not label and self._stop_target is not None:
            self._stop_target.Hide()
        self._render_box()

    def _render_box(self, *, reset: bool = False) -> None:
        if not self._box_host:
            return
        visible = bool(self._work_status or self._message)
        if visible and not self._box_visible:
            self._hide_host_at = 0.0
            self._box_host.show()
        elif self._box_visible and not visible:
            # Leave the click-through host up for the exit transition only.
            self._hide_host_at = time.monotonic() + .23
        self._box_visible = visible
        payload = dict(self._message, visible=visible, status=self._work_status, reset=reset)
        self._box_host.eval_js(f"window.__boxUpdate({json.dumps(payload)})")

    def _show_box_text(
        self,
        text: str,
        *,
        is_notice: bool = False,
        badge: str = "",
        reset: bool = False,
        complete: bool = True,
        hold_seconds: float = 14.0,
        instant: bool = False,
    ) -> None:
        if not text:
            return
        self._box_hide_deadline = time.monotonic() + hold_seconds
        self._message = {
            "text": text,
            "isNotice": is_notice,
            "badgeText": badge,
            "complete": complete,
            "instant": instant,
        }
        self._render_box(reset=reset)

    def _hide_box(self) -> None:
        self._box_hide_deadline = 0.0
        if self._message:
            self._message = {}
            self._render_box()

    def _position_cursor_state(self) -> None:
        xy = self._agent_xy
        if xy != self._cursor_xy:
            self._cursor_xy = xy
            half = self._ring_size // 2
            self._ring_host.move(xy[0] - half, xy[1] - half)

    def _set_cursor_state(self, state: str) -> None:
        if not self._ring_host:
            return
        if not state and self._ring_hide_deadline and not self._cursor_state:
            self._ring_hide_deadline = 0.0
            self._ring_host.hide()
        if self._ring_html == _RING_HTML or state == self._cursor_state:
            return
        self._cursor_state = state
        self._cursor_xy = None
        self._ring_hide_deadline = 0.0
        self._ring_host.eval_js(f'window.__cursorState({json.dumps(state)})')
        if state:
            self._position_cursor_state()
            self._ring_host.show()
            if self._cursor_audio and state != 'move':
                self._cursor_fx.play_sound(state)
        else:
            self._ring_host.hide()

    def _flash_ring(self, px: int, py: int, label: str = 'click') -> None:
        if not self._ring_host or not self.actions_enabled:
            return
        self._agent_xy = (px, py)
        if label == 'glide':
            # Move the host only; keep a single decoded arrow throughout the glide.
            self._set_cursor_state('move')
            self._ring_hide_deadline = time.monotonic() + .65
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
        self._position_cursor_state()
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
        if self._hide_host_at and now >= self._hide_host_at and self._box_host:
            self._hide_host_at = 0.0
            self._box_host.hide()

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
        if kind in ('user_text', 'user_transcript') or (kind == 'status' and payload in ('ready', 'live')):
            self._stopping = False
        if self._stopping and kind in ('action_log', 'ai_transcript', 'cursor_verify', 'decision_check', 'visual_ring'):
            return
        if kind == 'cursor_verify':
            self._verify_count = max(0, self._verify_count + (1 if payload == 'start' else -1))
            if self._verify_count:
                self._set_cursor_state('verifying')
                self._set_work_status('Verifying…')
            else:
                if self._cursor_state == 'verifying':
                    self._set_cursor_state('')
                if self._work_status == 'Verifying…':
                    self._set_work_status('Thinking…' if not self._ai_turn_done else '')
            return
        if kind in ('error','actions_paused','interrupted','turn_complete'):
            self._verify_count = 0
            self._set_cursor_state('')
            self._set_work_status('')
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
            work_labels = {
                'thinking': 'Thinking…', 'working': 'Working…', 'executing': 'Executing…',
                'verifying': 'Verifying…', 'watching': 'Watching…', 'planning': 'Planning…',
                'responding': 'Responding…', 'speaking': 'Speaking…', 'processing': 'Processing…',
            }
            self._set_work_status(work_labels.get(payload.strip().lower(), ''))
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
            self._hide_box()

        elif kind == "voice_interim":
            self._sync_ctrl(voiceInterim=payload)

        elif kind == "voice_final":
            self._sync_ctrl(voiceFinal=payload)

        elif kind == "user_transcript":
            if payload:
                self._sync_ctrl(voiceDelta=payload)
            if self.chat_open and payload:
                self._sync_ctrl(feedAdd={"role": "user", "text": payload})

        elif kind == "ai_transcript":
            if self._work_status and not self._verify_count:
                self._set_work_status('Responding…')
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
            self._sync_ctrl(endSpeech=True)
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
            self._sync_ctrl(endSpeech=True)
            if self._ai_line and self.subtitles_enabled:
                self._show_box_text(self._ai_line, hold_seconds=3, instant=True)
            if self.chat_open:
                self._sync_ctrl(feedFinish=True)

        elif kind == "action_log":
            if self.actions_enabled:
                tool = payload.partition('(')[0].removeprefix('local:').strip()
                label = {
                    'click': 'Clicking…', 'drag': 'Dragging…', 'scroll': 'Scrolling…',
                    'type_text': 'Typing…', 'move_mouse': 'Moving…', 'wait': 'Waiting…',
                    'open_url': 'Opening…', 'open_app': 'Opening…', 'read_file': 'Reading…',
                    'write_file': 'Writing…', 'observe_ui': 'Reading…', 'req_frame': 'Looking…',
                    'run_command': 'Running…', 'finish_task': 'Finishing…',
                }.get(tool, 'Executing…')
                self._set_work_status(label)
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
            self.actions_enabled = False
            self._ai_line = ""
            self._ai_turn_done = True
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
                self._impl_toggle_actions()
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
