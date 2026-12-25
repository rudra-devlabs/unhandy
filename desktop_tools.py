import ctypes
from ctypes import wintypes
import glob
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Optional
import webbrowser

from agent_input import Target, independent_mode


_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

# Explicit 64-bit safe ctypes signatures for Win32 clipboard APIs
_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9
WM_CLOSE = 0x0010
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SPI_GETWORKAREA = 0x0030
MONITOR_DEFAULTTONEAREST = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14

try:
    from ui_grounding import is_overlay_title as _is_overlay_title
except Exception:
    def _is_overlay_title(title: str) -> bool:
        t = (title or "").strip().lower()
        return any(tok in t for tok in ("unhandy", "gemini 4 live overlay", "action target ring", "ai response box"))

_NOISY_WINDOW_EXES = {"textinputhost.exe"}
_NOISY_WINDOW_TITLES = {
    "program manager",
    "windows input experience",
    "microsoft text input application",
    "default ime",
    "msctfime ui",
}

_TAB_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:"
    r"(?:high\s+)?memory usage\s*-\s*[^-]+|"
    r"playing audio|"
    r"audio muted|"
    r"part of group\s+.+"
    r")$",
    re.IGNORECASE,
)


def _clean_tab_title(value: str) -> str:
    """Strip Chromium/Brave/Edge UIA status suffixes and invisible characters from tab titles."""
    cleaned = _clean_window_text(value)
    while True:
        updated = _TAB_SUFFIX_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000


class _DT_MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _DT_INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", _DT_MOUSEINPUT)]

    _anonymous_ = ("_u",)
    _fields_ = [("type", wintypes.DWORD), ("_u", _U)]


def _middle_click_screen_px(px: int, py: int) -> None:
    vx = int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(_user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
    vh = max(1, int(_user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
    ax = int(round((px - vx) * 65535.0 / max(1, vw - 1)))
    ay = int(round((py - vy) * 65535.0 / max(1, vh - 1)))
    ax = max(0, min(65535, ax))
    ay = max(0, min(65535, ay))
    move = _DT_INPUT(type=0, mi=_DT_MOUSEINPUT(dx=ax, dy=ay, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK))
    down = _DT_INPUT(type=0, mi=_DT_MOUSEINPUT(dwFlags=MOUSEEVENTF_MIDDLEDOWN))
    up = _DT_INPUT(type=0, mi=_DT_MOUSEINPUT(dwFlags=MOUSEEVENTF_MIDDLEUP))
    _user32.SendInput(1, ctypes.byref(move), ctypes.sizeof(_DT_INPUT))
    time.sleep(0.015)
    _user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_DT_INPUT))
    time.sleep(0.012)
    _user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_DT_INPUT))


APP_ALIASES: dict[str, list[str]] = {
    "brave": [
        "brave.exe",
        r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe",
    ],
    "chrome": [
        "chrome.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    ],
    "edge": [
        "msedge.exe",
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    ],
    "msedge": ["msedge.exe"],
    "notepad": ["notepad.exe"],
    "calc": ["calc.exe"],
    "calculator": ["calc.exe"],
    "paint": ["mspaint.exe"],
    "mspaint": ["mspaint.exe"],
    "cmd": ["cmd.exe"],
    "powershell": ["powershell.exe"],
    "terminal": ["wt.exe", "powershell.exe"],
    "wt": ["wt.exe"],
    "explorer": ["explorer.exe"],
    "code": [
        "code.cmd",
        "code.exe",
        r"%LocalAppData%\Programs\Microsoft VS Code\Code.exe",
        r"%ProgramFiles%\Microsoft VS Code\Code.exe",
    ],
    "vscode": [
        r"%LocalAppData%\Programs\Microsoft VS Code\Code.exe",
        r"%ProgramFiles%\Microsoft VS Code\Code.exe",
    ],
    "antigravity": [
        "antigravity.cmd",
        "antigravity.exe",
        r"%LocalAppData%\Programs\Antigravity\Antigravity.exe",
    ],
    "taskmgr": ["taskmgr.exe"],
    "settings": ["ms-settings:"],
    "store": ["ms-windows-store:"],
    "microsoft store": ["ms-windows-store:"],
    "clock": ["ms-clock:"],
    "stopwatch": ["ms-clock:"],
    "timer": ["ms-clock:"],
    "snippingtool": ["SnippingTool.exe", "ms-screenclip:"],
    "camera": ["microsoft.windows.camera:"],
    "photos": ["ms-photos:"],
    "calendar": ["outlookcal:"],
}


def _resolve_executable(candidates: list[str]) -> Optional[str]:
    cwd_norm = os.path.normcase(os.path.abspath(os.getcwd()))
    raw_path = os.environ.get("PATH", "")
    safe_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for entry in raw_path.split(os.pathsep):
        e = entry.strip().strip('"')
        if not e or e in (".", "./", ".\\"):
            continue
        norm = os.path.normcase(os.path.abspath(e))
        if norm == cwd_norm or norm in seen_dirs:
            continue
        seen_dirs.add(norm)
        safe_dirs.append(e)
    pathext = [ext for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if ext]
    for raw in candidates:
        expanded = os.path.expandvars(raw)
        if expanded.endswith(":"):
            return expanded
        has_dir = os.sep in expanded or "/" in expanded
        if has_dir and os.path.isfile(expanded):
            return expanded
        names = [expanded] if os.path.splitext(expanded)[1] else [expanded] + [expanded + ext for ext in pathext]
        for d in safe_dirs:
            for nm in names:
                cand = os.path.join(d, nm)
                if os.path.isfile(cand):
                    return cand
    return None


def _find_start_menu_shortcut(query: str) -> Optional[str]:
    q = query.strip().lower()
    if not q:
        return None
    roots = [
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
    ]
    best_exact: Optional[str] = None
    best_partial: Optional[str] = None
    for root in roots:
        if not os.path.isdir(root):
            continue
        for path in glob.glob(os.path.join(root, "**", "*.lnk"), recursive=True):
            stem = Path(path).stem.lower()
            if stem == q:
                best_exact = path
                break
            if q in stem and best_partial is None:
                best_partial = path
        if best_exact:
            break
    return best_exact or best_partial


import unicodedata


_INVISIBLE_CHARS_TRANS = dict.fromkeys(
    [0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2060, 0xFEFF],
    None,
)


def _clean_window_text(value: str) -> str:
    """Strip invisible/format characters (e.g. Edge's 'Microsoft\\u200b Edge' ZWSP) and trim."""
    cleaned = str(value or "").translate(_INVISIBLE_CHARS_TRANS)
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
    return " ".join(cleaned.split())


def _is_window_cloaked(hwnd: int) -> bool:
    """Return True for DWM-cloaked UWP/background windows that report IsWindowVisible=True."""
    try:
        cloaked = wintypes.DWORD(0)
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd,
            wintypes.DWORD(DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            wintypes.DWORD(ctypes.sizeof(cloaked)),
        )
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def _enum_visible_windows(exclude_hwnd: int = 0) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        if hwnd == exclude_hwnd or not _user32.IsWindowVisible(hwnd):
            return True
        length = int(_user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        title = _clean_window_text(buf.value)
        title_low = title.lower()
        if not title or title_low in _NOISY_WINDOW_TITLES or _is_overlay_title(title):
            return True
        if _is_window_cloaked(int(hwnd)):
            return True
        is_minimized = bool(_user32.IsIconic(hwnd))
        rect = wintypes.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        # Minimized windows report off-screen taskbar bounds (h ≈ 28px), so keep them visible in lists/focus.
        if (not is_minimized) and (w < 80 or h < 60):
            return True

        exe_name = ""
        exe_path = ""
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            h_proc = _kernel32.OpenProcess(0x1000, False, pid.value)
            if h_proc:
                try:
                    p_buf = ctypes.create_unicode_buffer(512)
                    p_len = wintypes.DWORD(512)
                    if _kernel32.QueryFullProcessImageNameW(h_proc, 0, p_buf, ctypes.byref(p_len)):
                        exe_path = p_buf.value
                        exe_name = os.path.basename(exe_path)
                finally:
                    _kernel32.CloseHandle(h_proc)

        if exe_name.lower() in _NOISY_WINDOW_EXES:
            return True

        windows.append({
            "hwnd": int(hwnd),
            "title": title[:100],
            "exe": exe_name,
            "exe_path": exe_path,
            "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
        })
        return True

    _user32.EnumWindows(EnumWindowsProc(callback), 0)
    return windows


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _get_monitor_work_area(hwnd: int = 0) -> tuple[list[int], list[int], float]:
    """Return (work_rect [l,t,r,b], monitor_rect [l,t,r,b], dpi_scale) in physical pixels."""
    try:
        if hwnd:
            hmon = _user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        else:
            pt = wintypes.POINT(0, 0)
            hmon = _user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if hmon and _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            work = [int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom)]
            mon = [int(mi.rcMonitor.left), int(mi.rcMonitor.top), int(mi.rcMonitor.right), int(mi.rcMonitor.bottom)]
        else:
            rc = wintypes.RECT()
            _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0)
            work = [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)]
            mon = [0, 0, int(_user32.GetSystemMetrics(0)), int(_user32.GetSystemMetrics(1))]
    except Exception:
        sw = max(1, int(_user32.GetSystemMetrics(0)))
        sh = max(1, int(_user32.GetSystemMetrics(1)))
        work = [0, 0, sw, sh]
        mon = [0, 0, sw, sh]

    dpi_scale = 1.0
    try:
        if hwnd and hasattr(_user32, "GetDpiForWindow"):
            dpi = int(_user32.GetDpiForWindow(hwnd) or 96)
            dpi_scale = round(dpi / 96.0, 2)
        else:
            dpi_scale = round(int(_user32.GetDpiForSystem() or 96) / 96.0, 2)
    except Exception:
        dpi_scale = 1.0
    return work, mon, dpi_scale


def _get_dwm_frame_insets(hwnd: int) -> tuple[int, int, int, int]:
    """Return invisible Win10/11 drop-shadow border insets (left, top, right, bottom)."""
    try:
        dwmapi = ctypes.windll.dwmapi
        win_r = wintypes.RECT()
        ext_r = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(win_r)):
            return (0, 0, 0, 0)
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(ext_r),
            wintypes.DWORD(ctypes.sizeof(ext_r)),
        )
        if hr != 0:
            return (0, 0, 0, 0)
        return (
            max(0, int(ext_r.left - win_r.left)),
            max(0, int(ext_r.top - win_r.top)),
            max(0, int(win_r.right - ext_r.right)),
            max(0, int(win_r.bottom - ext_r.bottom)),
        )
    except Exception:
        return (0, 0, 0, 0)


def _get_visible_rect(hwnd: int) -> list[int]:
    try:
        dwmapi = ctypes.windll.dwmapi
        ext_r = wintypes.RECT()
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(ext_r),
            wintypes.DWORD(ctypes.sizeof(ext_r)),
        )
        if hr == 0:
            return [int(ext_r.left), int(ext_r.top), int(ext_r.right), int(ext_r.bottom)]
    except Exception:
        pass
    r = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return [int(r.left), int(r.top), int(r.right), int(r.bottom)]


def _bring_hwnd_to_front(hwnd: int) -> None:
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    fg = _user32.GetForegroundWindow()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(fg_tid, cur_tid, False)


class DesktopToolbox:
    """Fast deterministic OS, app, browser, window, filesystem, shell, and clipboard tools."""

    def __init__(
        self,
        workspace_dir: Optional[Path] = None,
        exclude_hwnd: int = 0,
        key_tapper: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._workspace = (workspace_dir or Path.cwd()).resolve()
        self._exclude_hwnd = exclude_hwnd
        self._key_tapper = key_tapper
        self._independent = independent_mode()
        self._last_browser: str = ""
        self._last_abs_dir: Optional[Path] = None

    def set_exclude_hwnd(self, hwnd: int) -> None:
        self._exclude_hwnd = hwnd

    def _resolve_path(self, raw_path: str) -> Path:
        p = Path(os.path.expandvars(str(raw_path or "."))).expanduser()
        return p if p.is_absolute() else (self._workspace / p).resolve()

    _BROWSER_EXE_MAP: dict[str, str] = {
        "brave.exe": "brave",
        "chrome.exe": "chrome",
        "msedge.exe": "edge",
        "firefox.exe": "firefox",
        "opera.exe": "opera",
        "vivaldi.exe": "vivaldi",
        "arc.exe": "arc",
    }

    def _find_open_browser_window(self, browser_pref: str = "default") -> Optional[dict[str, Any]]:
        """Return the topmost real open browser window (skipping small permission/modal popups)."""
        wins = _enum_visible_windows(self._exclude_hwnd)
        open_browsers = []
        for w in wins:
            if str(w.get("exe") or "").strip().lower() not in self._BROWSER_EXE_MAP:
                continue
            r = w.get("rect") or [0, 0, 0, 0]
            ww = int(r[2]) - int(r[0])
            wh = int(r[3]) - int(r[1])
            t_low = str(w.get("title") or "").lower()
            if ww < 400 or wh < 300:
                continue
            if any(p in t_low for p in ("is asking you to", "leave site", "permission requested")):
                continue
            open_browsers.append(w)
        if not open_browsers:
            return None
        b_key = str(browser_pref or "default").strip().lower()
        if b_key and b_key not in ("default", "any"):
            for w in open_browsers:
                exe_low = str(w.get("exe") or "").lower()
                if self._BROWSER_EXE_MAP.get(exe_low) == b_key or b_key in exe_low:
                    return w
            return None
        return open_browsers[0]

    def open_app(self, app_name: str) -> dict[str, Any]:
        cleaned = str(app_name or "").strip()
        if not cleaned:
            return {"status": "error", "error": "app_name is required"}

        key = cleaned.lower()
        # If targeting a browser that already has an open window, focus it instead of spawning a duplicate window
        if key in ("brave", "chrome", "edge", "msedge", "firefox", "opera", "vivaldi", "arc", "microsoft edge"):
            norm_b = "edge" if key in ("msedge", "microsoft edge") else key
            self._last_browser = norm_b
            existing_browser = self._find_open_browser_window(norm_b)
            if existing_browser and norm_b in (
                self._BROWSER_EXE_MAP.get(str(existing_browser.get("exe") or "").lower(), ""),
                str(existing_browser.get("exe") or "").lower().removesuffix(".exe"),
            ):
                _bring_hwnd_to_front(existing_browser["hwnd"])
                return {
                    "status": "ok",
                    "action": "open_app",
                    "app": cleaned,
                    "reused_window": existing_browser["title"],
                    "summary": f"Focused already-open browser '{existing_browser['title']}'",
                }

        target = _resolve_executable(APP_ALIASES.get(key, [cleaned, f"{cleaned}.exe"]))
        extra_args: list[str] = []
        if target is None:
            target = _find_start_menu_shortcut(cleaned)
        if target is None and any(ch.isspace() for ch in cleaned):
            head, tail = cleaned.split(None, 1)
            head_key = head.strip().strip('"').lower()
            head_target = _resolve_executable(APP_ALIASES.get(head_key, [head_key, f"{head_key}.exe"]))
            if head_target and not head_target.endswith(":") and not head_target.lower().endswith(".lnk"):
                raw_tail = tail.strip()
                unquoted_tail = raw_tail.strip('"')
                if unquoted_tail and os.path.exists(unquoted_tail):
                    target = head_target
                    extra_args = [unquoted_tail]
                elif raw_tail:
                    import shlex
                    try:
                        extra_args = [p.strip('"') for p in shlex.split(raw_tail, posix=False) if p]
                    except ValueError:
                        extra_args = [unquoted_tail]
                    target = head_target

        try:
            if target and target.endswith(":"):
                os.startfile(target)
            elif target and target.lower().endswith(".lnk"):
                os.startfile(target)
            elif target:
                creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen([target, *extra_args], creationflags=creation_flags, close_fds=True)
            else:
                os.startfile(cleaned)
            return {
                "status": "ok",
                "action": "open_app",
                "app": cleaned,
                "launched": target or cleaned,
                "summary": f"Launched '{cleaned}'",
            }
        except Exception as exc:
            return {"status": "error", "action": "open_app", "error": f"Failed to launch '{cleaned}': {exc}"}

    def open_url(self, url: str, browser: str = "default", new_window: bool = False) -> dict[str, Any]:
        cleaned = str(url or "").strip()
        if not cleaned:
            return {"status": "error", "error": "url is required"}
        # Route local Windows paths (e.g. C:\Users\..., ~/Documents) to File Explorer instead of prepending https://
        import re as _re
        if "://" not in cleaned and (_re.match(r"^[a-zA-Z]:[\\/]", cleaned) or cleaned.startswith(("~\\", "~/"))):
            local_path = Path(os.path.expandvars(cleaned)).expanduser()
            if not local_path.exists():
                return {"status": "error", "action": "open_url", "error": f"Local path not found: {local_path}"}
            try:
                if local_path.is_dir():
                    subprocess.Popen(["explorer.exe", str(local_path)], close_fds=True)
                    return {
                        "status": "ok",
                        "action": "open_url",
                        "path": str(local_path),
                        "summary": f"Opened local folder '{local_path}' in File Explorer",
                    }
                os.startfile(str(local_path))
                return {
                    "status": "ok",
                    "action": "open_url",
                    "path": str(local_path),
                    "summary": f"Opened local file '{local_path}'",
                }
            except Exception as exc:
                return {"status": "error", "action": "open_url", "error": f"Failed to open local path '{local_path}': {exc}"}
        if "://" not in cleaned:
            m_scheme = _re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$", cleaned)
            if m_scheme and m_scheme.group(1).lower() not in ("localhost", "http", "https"):
                try:
                    os.startfile(cleaned)
                    return {
                        "status": "ok",
                        "action": "open_url",
                        "url": cleaned,
                        "summary": f"Opened URI '{cleaned}'",
                    }
                except Exception as exc:
                    return {"status": "error", "action": "open_url", "error": f"Failed to open URI '{cleaned}': {exc}"}
            cleaned = f"https://{cleaned}"

        b_key = str(browser or "default").strip().lower()
        if b_key in ("msedge", "microsoft edge"):
            b_key = "edge"
        if b_key in ("", "default", "any") and self._last_browser:
            b_key = self._last_browser
        try:
            if not new_window:
                existing = self._find_open_browser_window(b_key)
                if existing is not None:
                    _bring_hwnd_to_front(existing["hwnd"])
                    exe_path = str(existing.get("exe_path") or "").strip()
                    if not exe_path or not os.path.isfile(exe_path):
                        exe_low = str(existing.get("exe") or "").lower()
                        alias_key = self._BROWSER_EXE_MAP.get(exe_low, exe_low)
                        exe_path = _resolve_executable(APP_ALIASES.get(alias_key, [exe_low])) or ""
                    if exe_path and not exe_path.endswith(":"):
                        subprocess.Popen([exe_path, cleaned], close_fds=True)
                        time.sleep(0.06)
                        _bring_hwnd_to_front(existing["hwnd"])
                        b_lbl = self._BROWSER_EXE_MAP.get(str(existing.get("exe") or "").lower(), existing.get("exe") or "browser")
                        self._last_browser = b_lbl
                        return {
                            "status": "ok",
                            "action": "open_url",
                            "url": cleaned,
                            "browser": b_lbl,
                            "reused_window": existing["title"],
                            "summary": f"Opened '{cleaned}' in already-open {b_lbl} window and focused it",
                        }

            if b_key and b_key != "default":
                exe = _resolve_executable(APP_ALIASES.get(b_key, [b_key, f"{b_key}.exe"]))
                if exe and not exe.endswith(":"):
                    cmd = [exe, "--new-window", cleaned] if new_window else [exe, cleaned]
                    subprocess.Popen(cmd, close_fds=True)
                    self._last_browser = b_key
                    return {
                        "status": "ok",
                        "action": "open_url",
                        "url": cleaned,
                        "browser": b_key,
                        "summary": f"Opened '{cleaned}' in {b_key}",
                    }
                return {
                    "status": "error",
                    "action": "open_url",
                    "url": cleaned,
                    "browser": b_key,
                    "error": f"Requested browser '{b_key}' is not open or installed; refusing to substitute another browser",
                }
            webbrowser.open(cleaned, new=1 if new_window else 2)
            return {
                "status": "ok",
                "action": "open_url",
                "url": cleaned,
                "browser": "default",
                "summary": f"Opened '{cleaned}' in default browser",
            }
        except Exception as exc:
            return {"status": "error", "action": "open_url", "error": str(exc)}

    def list_windows(self) -> dict[str, Any]:
        wins = _enum_visible_windows(self._exclude_hwnd)
        short = []
        preview = []
        for idx, w in enumerate(wins[:25], 1):
            exe_low = str(w.get("exe") or "").lower()
            b_name = self._BROWSER_EXE_MAP.get(exe_low, "")
            minimized = bool(_user32.IsIconic(w["hwnd"]))
            item = {
                "index": idx,
                "hwnd": w["hwnd"],
                "title": w["title"],
                "exe": w["exe"],
                "is_browser": bool(b_name),
                "minimized": minimized,
            }
            if b_name:
                item["browser"] = b_name
            short.append(item)
            if idx <= 10:
                tag = f"[{idx} hwnd={w['hwnd']}] {w['title'][:38]} ({w['exe']})"
                preview.append(tag)
        return {
            "status": "ok",
            "action": "list_windows",
            "count": len(wins),
            "windows": short,
            "summary": f"Found {len(wins)} open windows: " + "; ".join(preview),
        }

    def _find_window(self, title_query: str = "", hwnd: int = 0) -> Optional[dict[str, Any]]:
        wins = _enum_visible_windows(self._exclude_hwnd)
        if not wins:
            return None
        if hwnd:
            for w in wins:
                if int(w["hwnd"]) == int(hwnd):
                    return w
            return None
        q = _clean_window_text(title_query).lower()
        if not q:
            return wins[0]
        if q.isdigit():
            val = int(q)
            for w in wins:
                if int(w["hwnd"]) == val:
                    return w
        alias_exe = {
            "edge": "msedge.exe",
            "microsoft edge": "msedge.exe",
            "ms edge": "msedge.exe",
            "chrome": "chrome.exe",
            "google chrome": "chrome.exe",
            "brave": "brave.exe",
            "brave browser": "brave.exe",
            "firefox": "firefox.exe",
            "mozilla firefox": "firefox.exe",
            "opera": "opera.exe",
            "vs code": "code.exe",
            "vscode": "code.exe",
        }.get(q)
        for w in wins:
            t_low = _clean_window_text(w["title"]).lower()
            e_low = str(w["exe"]).lower()
            if q in t_low or q in e_low or (alias_exe and e_low == alias_exe):
                return w
        return None

    def focus_window(self, title_query: str = "", hwnd: int = 0) -> dict[str, Any]:
        match = self._find_window(title_query, hwnd=hwnd)
        # Retry briefly when a UWP app (e.g. Calculator, Settings) is mid-transition into ApplicationFrameHost.
        if match is None and (title_query or hwnd):
            for _ in range(3):
                time.sleep(0.15)
                match = self._find_window(title_query, hwnd=hwnd)
                if match is not None:
                    break
        if match is None:
            return {"status": "error", "action": "focus_window", "error": f"No open window matches '{title_query or hwnd}'"}
        _bring_hwnd_to_front(match["hwnd"])
        return {
            "status": "ok",
            "action": "focus_window",
            "hwnd": match["hwnd"],
            "active_window": match["title"],
            "exe": match["exe"],
            "summary": f"Focused window '{match['title']}' ({match['exe']})",
        }

    def window_control(self, action: str, title_query: str = "", hwnd: int = 0) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        match = self._find_window(title_query, hwnd=hwnd)
        if match is None:
            return {"status": "error", "action": "window_control", "error": f"No window matches '{title_query or hwnd}'"}
        target_hwnd = match["hwnd"]
        if act == "minimize":
            _user32.ShowWindow(target_hwnd, SW_MINIMIZE)
        elif act == "maximize":
            _user32.ShowWindow(target_hwnd, SW_MAXIMIZE)
        elif act == "restore":
            _user32.ShowWindow(target_hwnd, SW_RESTORE)
        elif act in ("focus", "activate", "bring_to_front"):
            _bring_hwnd_to_front(target_hwnd)
        elif act == "close":
            _user32.PostMessageW(target_hwnd, WM_CLOSE, 0, 0)
        else:
            return {"status": "error", "action": "window_control", "error": f"Unknown window action '{act}'"}
        return {
            "status": "ok",
            "action": "window_control",
            "window_action": act,
            "hwnd": target_hwnd,
            "target": match["title"],
            "summary": f"{act.capitalize()}d window '{match['title']}'",
        }

    def get_display_info(self, hwnd: int = 0) -> dict[str, Any]:
        """Return DPI-aware monitor bounds, taskbar-free work area, and scale factor."""
        work, mon, dpi_scale = _get_monitor_work_area(hwnd)
        return {
            "status": "ok",
            "action": "display_info",
            "monitor_rect": mon,
            "monitor_size": [mon[2] - mon[0], mon[3] - mon[1]],
            "work_area": work,
            "work_size": [work[2] - work[0], work[3] - work[1]],
            "dpi_scale": dpi_scale,
        }

    def move_window(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        title_query: str = "",
        hwnd: int = 0,
        normalized: bool = False,
        focus: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Move and resize a window (DPI-aware, compensates for invisible DWM shadow borders)."""
        if focus is None:
            focus = not self._independent
        match = self._find_window(title_query, hwnd=hwnd)
        if match is None:
            return {"status": "error", "action": "move_window", "error": f"No window matches '{title_query or hwnd}'"}
        target_hwnd = int(match["hwnd"])
        work, mon, dpi_scale = _get_monitor_work_area(target_hwnd)
        if normalized:
            ww = max(1, work[2] - work[0])
            wh = max(1, work[3] - work[1])
            px = work[0] + int(round(x * ww / 1000.0))
            py = work[1] + int(round(y * wh / 1000.0))
            pw = max(160, int(round(w * ww / 1000.0)))
            ph = max(120, int(round(h * wh / 1000.0)))
        else:
            px, py, pw, ph = int(x), int(y), max(160, int(w)), max(120, int(h))

        if _user32.IsIconic(target_hwnd) or _user32.IsZoomed(target_hwnd):
            _user32.ShowWindow(target_hwnd, SW_RESTORE)
            time.sleep(0.05)

        il, it, ir, ib = _get_dwm_frame_insets(target_hwnd)
        flags = SWP_NOZORDER | (0 if focus else SWP_NOACTIVATE)
        ok = bool(_user32.SetWindowPos(target_hwnd, 0, px - il, py - it, pw + il + ir, ph + it + ib, flags))
        if focus:
            _bring_hwnd_to_front(target_hwnd)
        actual = _get_visible_rect(target_hwnd)
        return {
            "status": "ok" if ok else "error",
            "action": "move_window",
            "hwnd": target_hwnd,
            "target": match["title"],
            "requested_rect": [px, py, px + pw, py + ph],
            "rect": actual,
            "size": [actual[2] - actual[0], actual[3] - actual[1]],
            "work_area": work,
            "monitor_rect": mon,
            "dpi_scale": dpi_scale,
            "summary": f"Moved '{match['title']}' to [{actual[0]}, {actual[1]}, {actual[2] - actual[0]}x{actual[3] - actual[1]}]",
        }

    def tile_window(
        self,
        position: str,
        title_query: str = "",
        hwnd: int = 0,
        focus: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Snap/tile a window flush to the monitor work area without taskbar overlap."""
        pos = str(position or "").strip().lower().replace("_", "-")
        match = self._find_window(title_query, hwnd=hwnd)
        if match is None:
            return {"status": "error", "action": "tile_window", "error": f"No window matches '{title_query or hwnd}'"}
        target_hwnd = int(match["hwnd"])
        work, mon, dpi_scale = _get_monitor_work_area(target_hwnd)
        wl, wt, wr, wb = work
        ww = max(1, wr - wl)
        wh = max(1, wb - wt)
        hw = ww // 2
        hh = wh // 2

        slots: dict[str, tuple[int, int, int, int]] = {
            "left": (wl, wt, hw, wh),
            "right": (wl + hw, wt, ww - hw, wh),
            "top": (wl, wt, ww, hh),
            "bottom": (wl, wt + hh, ww, wh - hh),
            "top-left": (wl, wt, hw, hh),
            "top-right": (wl + hw, wt, ww - hw, hh),
            "bottom-left": (wl, wt + hh, hw, wh - hh),
            "bottom-right": (wl + hw, wt + hh, ww - hw, wh - hh),
            "center": (wl + ww // 8, wt + wh // 10, (ww * 3) // 4, (wh * 4) // 5),
            "full": (wl, wt, ww, wh),
        }
        if pos not in slots:
            return {
                "status": "error",
                "action": "tile_window",
                "error": f"Unknown tile position '{pos}'. Use one of: {', '.join(slots)}",
            }
        tx, ty, tw, th = slots[pos]
        res = self.move_window(tx, ty, tw, th, hwnd=target_hwnd, normalized=False, focus=focus)
        res["action"] = "tile_window"
        res["position"] = pos
        if res.get("status") == "ok":
            res["summary"] = (
                f"Tiled '{match['title']}' -> {pos} "
                f"[{res['rect'][0]}, {res['rect'][1]}, {res['size'][0]}x{res['size'][1]}]"
            )
        return res

    def _resolve_browser_window(self, window_query: str = "", hwnd: int = 0) -> Optional[dict[str, Any]]:
        if hwnd or str(window_query or "").strip():
            return self._find_window(window_query, hwnd=hwnd)
        return self._find_open_browser_window("default")

    @staticmethod
    def _inspect_window_tabs(hwnd: int) -> list[dict[str, Any]]:
        """Enumerate UIA TabItem elements of `hwnd` sorted left-to-right (1-based)."""
        import uiautomation as auto

        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.08)

        tabs: list[dict[str, Any]] = []
        with auto.UIAutomationInitializerInThread():
            uia = auto.uiautomation._AutomationClient.instance().IUIAutomation
            root = uia.ElementFromHandle(int(hwnd))
            if not root:
                return []
            cond = uia.CreatePropertyCondition(
                auto.PropertyId.ControlTypeProperty,
                auto.ControlType.TabItemControl,
            )
            arr = root.FindAll(4, cond)
            if not arr:
                return []
            btn_cond = uia.CreatePropertyCondition(
                auto.PropertyId.ControlTypeProperty,
                auto.ControlType.ButtonControl,
            )
            for i in range(arr.Length):
                el = arr.GetElement(i)
                try:
                    rect = el.CurrentBoundingRectangle
                except Exception:
                    continue
                left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
                if right <= left or bottom <= top:
                    continue
                try:
                    name = _clean_tab_title(str(el.CurrentName or ""))
                except Exception:
                    name = ""
                active = False
                try:
                    pat = el.GetCurrentPattern(auto.PatternId.SelectionItemPattern)
                    if pat:
                        sel = pat.QueryInterface(auto.uiautomation._AutomationClient.instance().IUIAutomationSelectionItemPattern)
                        active = bool(sel.CurrentIsSelected)
                except Exception:
                    pass
                has_close_btn = False
                try:
                    btns = el.FindAll(2, btn_cond)
                    if btns:
                        for b_idx in range(btns.Length):
                            b_el = btns.GetElement(b_idx)
                            b_name = str(b_el.CurrentName or "").lower()
                            if "close" in b_name:
                                has_close_btn = True
                                break
                except Exception:
                    pass
                tabs.append({
                    "title": name[:90] or "(untitled tab)",
                    "active": active,
                    "left": left,
                    "top": top,
                    "cx": (left + right) // 2,
                    "cy": (top + bottom) // 2,
                    "has_close_btn": has_close_btn,
                })
        tabs.sort(key=lambda t: (t["top"] // 16, t["left"]))
        for idx, t in enumerate(tabs, 1):
            t["tab_number"] = idx
        return tabs

    def _close_tab_uia_or_middle(self, hwnd: int, tab_idx_0: int) -> bool:
        """Close the tab at sorted position `tab_idx_0` via child Close button Invoke or middle-click."""
        import uiautomation as auto

        closed = False
        target_cx, target_cy = 0, 0
        with auto.UIAutomationInitializerInThread():
            uia = auto.uiautomation._AutomationClient.instance().IUIAutomation
            root = uia.ElementFromHandle(int(hwnd))
            if root:
                cond = uia.CreatePropertyCondition(
                    auto.PropertyId.ControlTypeProperty,
                    auto.ControlType.TabItemControl,
                )
                arr = root.FindAll(4, cond)
                btn_cond = uia.CreatePropertyCondition(
                    auto.PropertyId.ControlTypeProperty,
                    auto.ControlType.ButtonControl,
                )
                vis: list[tuple[int, int, Any, int, int]] = []
                if arr:
                    for i in range(arr.Length):
                        el = arr.GetElement(i)
                        try:
                            rect = el.CurrentBoundingRectangle
                        except Exception:
                            continue
                        l, t, r, b = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
                        if r > l and b > t:
                            vis.append((t // 16, l, el, (l + r) // 2, (t + b) // 2))
                vis.sort(key=lambda x: (x[0], x[1]))
                if 0 <= tab_idx_0 < len(vis):
                    _, _, el, target_cx, target_cy = vis[tab_idx_0]
                    try:
                        btns = el.FindAll(2, btn_cond)
                        if btns:
                            for b_idx in range(btns.Length):
                                b_el = btns.GetElement(b_idx)
                                if "close" in str(b_el.CurrentName or "").lower():
                                    inv = b_el.GetCurrentPattern(auto.PatternId.InvokePattern)
                                    if inv:
                                        iface = inv.QueryInterface(auto.uiautomation._AutomationClient.instance().IUIAutomationInvokePattern)
                                        iface.Invoke()
                                        closed = True
                                        break
                    except Exception:
                        pass
        if not closed and (target_cx or target_cy):
            if self._independent:
                target = Target.at(target_cx, target_cy)
                if target.root != hwnd:
                    return False
                target.mouse(target_cx, target_cy, 0x207, 16)
                target.mouse(target_cx, target_cy, 0x208)
            else:
                _middle_click_screen_px(target_cx, target_cy)
            closed = True
        return closed

    def list_tabs(self, window_query: str = "", hwnd: int = 0) -> dict[str, Any]:
        win = self._resolve_browser_window(window_query, hwnd=hwnd)
        if win is None:
            return {"status": "error", "action": "list_tabs", "error": f"No open browser window matches '{window_query or hwnd}'"}
        tabs = self._inspect_window_tabs(win["hwnd"])
        clean_tabs = [
            {"tab_number": t["tab_number"], "title": t["title"], "active": t["active"]}
            for t in tabs
        ]
        tab_str = " | ".join(
            f"[{t['tab_number']}{'*' if t['active'] else ''}] {t['title'][:36]}"
            for t in clean_tabs
        )
        return {
            "status": "ok",
            "action": "list_tabs",
            "window": win["title"],
            "hwnd": win["hwnd"],
            "count": len(clean_tabs),
            "tabs": clean_tabs,
            "summary": f"Tabs in '{win['title']}' ({len(clean_tabs)}): {tab_str or '(none)'}",
        }

    def close_tab(
        self,
        window_query: str = "",
        tab_numbers: Any = None,
        tab_number: Optional[int] = None,
        tab_title: str = "",
        hwnd: int = 0,
    ) -> dict[str, Any]:
        nums: list[int] = []
        raw_vals = tab_numbers if tab_numbers is not None else tab_number
        if isinstance(raw_vals, (int, float)):
            nums = [int(raw_vals)]
        elif isinstance(raw_vals, str):
            for tok in raw_vals.replace(";", ",").split(","):
                tok = tok.strip()
                if tok.lstrip("-").isdigit():
                    nums.append(int(tok))
        elif isinstance(raw_vals, (list, tuple)):
            for item in raw_vals:
                try:
                    nums.append(int(item))
                except (TypeError, ValueError):
                    pass

        t_query = _clean_window_text(tab_title).lower()
        targets = sorted({n for n in nums if n >= 1}, reverse=True)
        if not targets and not t_query:
            return {"status": "error", "action": "close_tab", "error": "Provide 1-based tab_number/tab_numbers (e.g. [2, 4]) or tab_title."}

        win = self._resolve_browser_window(window_query, hwnd=hwnd)
        if win is None:
            return {"status": "error", "action": "close_tab", "error": f"No open browser window matches '{window_query or hwnd}'"}

        if not self._independent:
            _bring_hwnd_to_front(win["hwnd"])
        tabs = self._inspect_window_tabs(win["hwnd"])
        if not tabs:
            return {"status": "error", "action": "close_tab", "error": f"No tabs detected in '{win['title']}'"}

        if t_query and not targets:
            if t_query in ("active", "current", "this"):
                targets = sorted([t["tab_number"] for t in tabs if t.get("active")], reverse=True)
            else:
                targets = sorted(
                    [t["tab_number"] for t in tabs if t_query in t["title"].lower()],
                    reverse=True,
                )
            if not targets:
                return {
                    "status": "error",
                    "action": "close_tab",
                    "error": f"No tab title matches '{tab_title}' in '{win['title']}'",
                    "tabs": [{"tab_number": t["tab_number"], "title": t["title"], "active": t["active"]} for t in tabs],
                }

        closed_info: list[dict[str, Any]] = []
        missing: list[int] = []
        # Close right-to-left so closing higher indices never shifts lower tab numbers
        for tno in targets:
            if tno > len(tabs):
                missing.append(tno)
                continue
            ok = self._close_tab_uia_or_middle(win["hwnd"], tno - 1)
            if ok:
                closed_info.append({"tab_number": tno, "title": tabs[tno - 1]["title"]})
                time.sleep(0.05)

        if not closed_info:
            return {
                "status": "error",
                "action": "close_tab",
                "error": f"Could not target tab(s) {missing or targets} in '{win['title']}'. Check the tab list and window visibility.",
            }
        # Give Chromium/Edge a brief beat to remove the closed TabItem from UIA so remaining_tabs isn't stale.
        time.sleep(0.15)
        remaining = [
            {"tab_number": i, "title": t["title"], "active": t["active"]}
            for i, t in enumerate(self._inspect_window_tabs(win["hwnd"]), 1)
        ]
        if self._independent and len(remaining) != len(tabs) - len(closed_info):
            return {"status": "error", "action": "close_tab", "remaining_tabs": remaining,
                    "error": "Could not confirm tab closure. Check the updated list before retrying."}
        labels = ", ".join(f"#{c['tab_number']} ({c['title'][:30]})" for c in reversed(closed_info))
        return {
            "status": "ok",
            "action": "close_tab",
            "window": win["title"],
            "hwnd": win["hwnd"],
            "closed_tabs": list(reversed(closed_info)),
            "skipped_out_of_range": missing,
            "remaining_tabs": remaining,
            "summary": f"Closed tab(s) {labels} in '{win['title']}' ({len(remaining)} tab(s) remaining)",
        }

    def close(
        self,
        target: str = "",
        app: str = "",
        hwnd: int = 0,
        tab_numbers: Any = None,
        tab_number: Optional[int] = None,
        tab_title: str = "",
        window_query: str = "",
    ) -> dict[str, Any]:
        """Unified close helper: closes browser tab(s) (by number or title) or window (by hwnd/app/title)."""
        has_tab_arg = (
            tab_numbers is not None
            or tab_number is not None
            or bool(str(tab_title or "").strip())
        )
        if has_tab_arg:
            return self.close_tab(
                window_query=window_query or app,
                tab_numbers=tab_numbers,
                tab_number=tab_number,
                tab_title=tab_title,
                hwnd=hwnd,
            )

        raw_tgt = _clean_window_text(target or app)
        m_tab = re.fullmatch(r"(?:tab\s*#?\s*)(\d+(?:\s*,\s*\d+)*)", raw_tgt, re.IGNORECASE)
        if m_tab:
            return self.close_tab(window_query=window_query, tab_numbers=m_tab.group(1), hwnd=hwnd)
        if raw_tgt.lower() in ("active tab", "current tab", "this tab"):
            return self.close_tab(window_query=window_query, tab_title="active", hwnd=hwnd)

        query = raw_tgt if not hwnd else ""
        if not hwnd and not query:
            return {
                "status": "error",
                "action": "close",
                "error": "Provide app, target, hwnd, tab_numbers/tab_number, or tab_title.",
            }
        res = self.window_control("close", title_query=query, hwnd=hwnd)
        if res.get("status") != "ok" and hwnd and raw_tgt:
            # Stale hwnd fallback: retry by target/app title if provided
            res = self.window_control("close", title_query=raw_tgt, hwnd=0)
        res["action"] = "close"
        return res

    def list_dir(self, path: str = ".") -> dict[str, Any]:
        target = self._resolve_path(path)
        if not target.exists():
            return {"status": "error", "action": "list_dir", "error": f"Path not found: {target}"}
        if not target.is_dir():
            return {"status": "error", "action": "list_dir", "error": f"Not a directory: {target}"}
        entries = []
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:120]:
            entries.append(f"{item.name}/" if item.is_dir() else item.name)
        return {
            "status": "ok",
            "action": "list_dir",
            "path": str(target),
            "entries": entries,
            "summary": f"Listed {len(entries)} items in {target}",
        }

    def read_file(self, path: str, start_line: int = 1, end_line: int = 150) -> dict[str, Any]:
        target = self._resolve_path(path)
        if not target.is_file():
            return {"status": "error", "action": "read_file", "error": f"File not found: {target}"}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, int(start_line or 1))
        e = min(len(lines), max(s, int(end_line or s + 149)))
        snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        return {
            "status": "ok",
            "action": "read_file",
            "path": str(target),
            "total_lines": len(lines),
            "range": [s, e],
            "content": snippet[:6000],
            "summary": f"Read {target.name} lines {s}-{e} (of {len(lines)})",
        }

    def write_file(self, path: str, content: str, append: bool = False) -> dict[str, Any]:
        raw_s = str(path or "").strip()
        if not raw_s:
            return {"status": "error", "action": "write_file", "error": "path is required"}
        expanded = Path(os.path.expandvars(raw_s)).expanduser()
        if not expanded.is_absolute():
            hints: list[str] = []
            if self._last_abs_dir is not None and self._last_abs_dir.is_dir():
                cand = self._last_abs_dir / expanded.name
                hints.append(str(cand))
            for base in (Path.home() / "Documents", Path.home() / "Desktop", Path.home()):
                cand = base / expanded
                if (cand.exists() or (len(expanded.parts) > 1 and cand.parent.exists())) and str(cand) not in hints:
                    hints.append(str(cand))
            hint_txt = f" Did you mean: {', '.join(hints[:3])}?" if hints else ""
            return {
                "status": "error",
                "action": "write_file",
                "error": (
                    f"Relative path '{raw_s}' is rejected by write_file — pass a full absolute path "
                    f"(e.g. under '{Path.home() / 'Documents'}' or '{Path.home() / 'Desktop'}') so files "
                    f"are never written inside Unhandy's app folder ('{self._workspace}').{hint_txt}"
                ),
            }
        target = expanded.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        text = str(content or "")
        if append and target.exists():
            with target.open("a", encoding="utf-8") as fh:
                fh.write(text)
        else:
            target.write_text(text, encoding="utf-8")
        self._last_abs_dir = target.parent
        return {
            "status": "ok",
            "action": "write_file",
            "path": str(target),
            "bytes": len(text.encode("utf-8")),
            "summary": f"{'Appended to' if append else 'Wrote'} {target} ({len(text)} chars)",
        }

    def search_files(
        self,
        pattern: str,
        path: str = ".",
        timeout_sec: float = 3.0,
        max_depth: int = 6,
    ) -> dict[str, Any]:
        import fnmatch
        root = self._resolve_path(path)
        if not root.exists():
            return {"status": "error", "action": "search_files", "error": f"Path not found: {root}"}
        pat = str(pattern or "*").strip()
        pat_low = pat.lower()
        deadline = time.monotonic() + max(0.5, min(15.0, float(timeout_sec or 3.0)))
        depth_limit = max(1, min(12, int(max_depth or 6)))
        skip_dirs = {
            ".git", ".venv", "venv", "env", "node_modules", "__pycache__",
            "appdata", ".cache", "site-packages", "dist", "build", "target",
            "$recycle.bin", "system volume information", ".npm", ".cargo",
            ".rustup", ".gradle", ".m2", "logs",
        }
        matches: list[str] = []
        timed_out = False
        root_str = str(root)
        root_depth = root_str.rstrip("\\/").count(os.sep)

        for cur_dir, dir_names, file_names in os.walk(root_str, topdown=True):
            if time.monotonic() > deadline or len(matches) >= 60:
                timed_out = time.monotonic() > deadline
                break
            cur_depth = cur_dir.rstrip("\\/").count(os.sep) - root_depth
            if cur_depth >= depth_limit:
                dir_names[:] = []
            else:
                dir_names[:] = [
                    d for d in dir_names
                    if d.lower() not in skip_dirs and not d.startswith(".Trash")
                ]
            for name in file_names:
                if fnmatch.fnmatch(name.lower(), pat_low):
                    try:
                        rel = os.path.relpath(os.path.join(cur_dir, name), root_str)
                    except ValueError:
                        rel = os.path.join(cur_dir, name)
                    matches.append(rel)
                    if len(matches) >= 60:
                        break
            if time.monotonic() > deadline:
                timed_out = True
                break

        note = " (search timed out — pass a more specific subfolder for deeper results)" if timed_out else ""
        return {
            "status": "ok",
            "action": "search_files",
            "path": str(root),
            "matches": matches,
            "timed_out": timed_out,
            "summary": f"Found {len(matches)} matches for '{pat}' in {root.name}{note}",
        }

    @staticmethod
    def _unwrap_nested_powershell(cmd: str) -> str:
        """Strip redundant outer `powershell -Command "..."` so inner `$vars` aren't expanded twice."""
        m = re.match(
            r'^(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+'
            r'(?:-(?:NoProfile|NonInteractive|NoLogo|Sta|Mta)\s+|-(?:ExecutionPolicy|WindowStyle)\s+\S+\s+)*'
            r'-(?:Command|c)\s+(.+)$',
            cmd,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not m:
            return cmd
        inner = m.group(1).strip()
        if len(inner) >= 2 and inner[0] == '"' and inner[-1] == '"':
            body = inner[1:-1]
            # Unescape \" -> " while leaving normal Windows paths like C:\Users\... untouched.
            body = body.replace('\\"', '"').replace('`"', '"')
            return body.strip()
        if len(inner) >= 2 and inner[0] == "'" and inner[-1] == "'":
            return inner[1:-1].replace("''", "'").strip()
        return inner

    def run_command(self, command: str, cwd: str = ".", timeout_sec: int = 15) -> dict[str, Any]:
        cmd = str(command or "").strip()
        if not cmd:
            return {"status": "error", "action": "run_command", "error": "command is required"}
        cmd = self._unwrap_nested_powershell(cmd)
        workdir = self._resolve_path(cwd)
        if not workdir.is_dir():
            workdir = self._workspace
        timeout = max(2, min(60, int(timeout_sec or 15)))
        proc: Optional[subprocess.Popen] = None
        out_f = None
        err_f = None
        try:
            # Write child output to temp files instead of OS pipes so spawned GUI children
            # (e.g. snippingtool) cannot keep pipes open and hang Python past timeout.
            out_f = tempfile.TemporaryFile(mode="w+b")
            err_f = tempfile.TemporaryFile(mode="w+b")
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                cwd=str(workdir),
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                creationflags=creation_flags,
            )
            rc = proc.wait(timeout=timeout)
            out_f.seek(0)
            err_f.seek(0)
            stdout = out_f.read().decode("utf-8", errors="replace").strip()[:2500]
            stderr = err_f.read().decode("utf-8", errors="replace").strip()[:1200]
            return {
                "status": "ok" if rc == 0 else "error",
                "action": "run_command",
                "exit_code": rc,
                "cwd": str(workdir),
                "stdout": stdout,
                "stderr": stderr,
                "summary": f"Command exited {rc}" + (f": {stdout.splitlines()[0][:60]}" if stdout else ""),
            }
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0,
                        check=False,
                    )
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            return {"status": "error", "action": "run_command", "error": f"Command timed out after {timeout}s (process tree killed)"}
        except Exception as exc:
            return {"status": "error", "action": "run_command", "error": str(exc)}
        finally:
            for f in (out_f, err_f):
                if f is not None:
                    try:
                        f.close()
                    except Exception:
                        pass

    def clipboard(self, action: str, text: str = "") -> dict[str, Any]:
        act = str(action or "get").strip().lower()
        if act == "get":
            if not _user32.OpenClipboard(0):
                return {"status": "error", "action": "clipboard", "error": "Could not open clipboard"}
            try:
                handle = _user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return {"status": "ok", "action": "clipboard", "text": "", "summary": "Clipboard is empty"}
                ptr = _kernel32.GlobalLock(handle)
                if not ptr:
                    return {"status": "ok", "action": "clipboard", "text": "", "summary": "Clipboard empty"}
                try:
                    val = ctypes.wstring_at(ptr)
                finally:
                    _kernel32.GlobalUnlock(handle)
                return {"status": "ok", "action": "clipboard", "text": val[:4000], "summary": f"Read {len(val)} chars from clipboard"}
            finally:
                _user32.CloseClipboard()
        elif act == "set":
            val = str(text or "")
            raw = (val + "\x00").encode("utf-16-le")
            if not _user32.OpenClipboard(0):
                return {"status": "error", "action": "clipboard", "error": "Could not open clipboard"}
            try:
                _user32.EmptyClipboard()
                hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
                if not hmem:
                    return {"status": "error", "action": "clipboard", "error": "GlobalAlloc failed"}
                ptr = _kernel32.GlobalLock(hmem)
                ctypes.memmove(ptr, raw, len(raw))
                _kernel32.GlobalUnlock(hmem)
                _user32.SetClipboardData(CF_UNICODETEXT, hmem)
            finally:
                _user32.CloseClipboard()
            return {"status": "ok", "action": "clipboard", "length": len(val), "summary": f"Copied {len(val)} chars to clipboard"}
        return {"status": "error", "action": "clipboard", "error": f"Unknown clipboard action '{act}'"}

    def media_control(self, action: str) -> dict[str, Any]:
        mapping = {
            "play_pause": "media_play_pause",
            "next": "media_next",
            "prev": "media_prev",
            "volume_up": "volume_up",
            "volume_down": "volume_down",
            "mute": "volume_mute",
        }
        key = mapping.get(str(action or "").strip().lower())
        if not key:
            return {"status": "error", "action": "media_control", "error": f"Unknown media action '{action}'"}
        if self._key_tapper is None:
            return {"status": "error", "action": "media_control", "error": "Key tapper unavailable"}
        self._key_tapper(key)
        return {"status": "ok", "action": "media_control", "media_action": action, "summary": f"Triggered media '{action}'"}
