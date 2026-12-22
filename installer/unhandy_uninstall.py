"""Matching matte-dark GUI uninstaller for unhandy (zero outer orange glow).

Safely stops running unhandy processes, restores Windows cursor if backed up,
removes shortcuts & HKCU Installed Apps registry entry, cleans optional logs,
.env, and Potion-8M cache, and schedules self-deletion of its own folder.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from typing import Any, Optional

import webview


APP_VERSION = "1.0.0"
REPO_URL = "https://github.com/rudra-devlabs/unhandy"
UNINSTALL_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Unhandy"


def _resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _detect_install_dir() -> Path:
    if len(sys.argv) > 1 and sys.argv[1].strip():
        p = Path(sys.argv[1].strip().strip('"')).resolve()
        if p.is_dir():
            return p
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    cand = Path(local_app) / "Programs" / "unhandy"
    return cand if cand.exists() else Path(__file__).resolve().parent.parent


def _data_uri(path: Path, mime: str) -> str:
    if not path.is_file():
        return ""
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def _is_safe_install_dir(dest: Path) -> bool:
    """Refuse to recursively delete system roots or home directory by accident."""
    if not dest.exists():
        return False
    low = str(dest.resolve()).lower().rstrip("\\/")
    if len(low) <= 3:  # e.g. C:
        return False
    home = str(Path.home().resolve()).lower().rstrip("\\/")
    if low == home:
        return False
    # Must look like an unhandy install folder
    return any((dest / marker).exists() for marker in ("main.py", "unhandy.cmd", "Launch Unhandy.vbs", "UnhandyUninstall.exe"))


class UninstallAPI:
    def __init__(self, install_dir: Path) -> None:
        self._window: Optional[webview.Window] = None
        self._install_dir = install_dir.resolve()
        self._working = False
        self._done = False
        self._schedule_self_delete = False
        self._steps = [
            "Stopping any running unhandy processes",
            "Restoring default Windows cursor",
            "Removing Desktop, Start Menu & Startup shortcuts",
            "Removing Windows Installed Apps entry",
            "Deleting virtual environment & app files",
            "Finishing selected cleanup options",
        ]

    def attach(self, window: webview.Window) -> None:
        self._window = window

    def _emit(self, payload: dict[str, Any]) -> None:
        if self._window is None:
            return
        try:
            self._window.evaluate_js(f"window.__setProgress({json.dumps(payload)})")
        except Exception:
            pass

    def _set_step(self, idx: int, status: str, text: Optional[str] = None) -> list[dict[str, str]]:
        out = []
        for i, base in enumerate(self._steps):
            if i < idx:
                st = "done"
            elif i == idx:
                st = status
            else:
                st = "pending"
            out.append({"label": text if (i == idx and text) else base, "status": st})
        return out

    def minimize(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def open_repo(self) -> None:
        webbrowser.open(REPO_URL)

    def close(self) -> None:
        if self._working:
            return
        if self._done and self._schedule_self_delete:
            self._spawn_self_delete()
        if self._window is not None:
            self._window.destroy()

    def finish_and_close(self) -> None:
        if self._schedule_self_delete:
            self._spawn_self_delete()
        if self._window is not None:
            self._window.destroy()

    def _spawn_self_delete(self) -> None:
        if not _is_safe_install_dir(self._install_dir):
            return
        target = str(self._install_dir)
        cmd = f'ping 127.0.0.1 -n 3 >nul && rmdir /s /q "{target}"'
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", cmd],
                cwd=tempfile.gettempdir(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
                close_fds=True,
            )
        except Exception:
            pass

    def start_uninstall(self, opts: dict[str, Any]) -> None:
        if self._working:
            return
        self._working = True
        threading.Thread(target=self._run_uninstall, args=(opts,), daemon=True).start()

    def _run_uninstall(self, opts: dict[str, Any]) -> None:
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        dest = self._install_dir
        restore_cursor = bool(opts.get("restore_cursor", True))
        remove_logs = bool(opts.get("remove_logs", True))
        remove_env = bool(opts.get("remove_env", True))
        remove_cache = bool(opts.get("remove_cache", False))

        try:
            if not _is_safe_install_dir(dest):
                raise RuntimeError(f"Could not verify unhandy installation at: {dest}")

            # 0. Stop running unhandy python/pythonw processes pointing at dest
            self._emit({
                "mode": "working",
                "pct": 12,
                "headline": "Uninstalling unhandy",
                "subtitle": "Cleaning up files, shortcuts, and settings...",
                "label": "Stopping running unhandy processes...",
                "error": "",
                "steps": self._set_step(0, "active"),
            })
            ps_kill = (
                f"$t = '{str(dest).replace(chr(39), chr(39)*2)}'; "
                "Get-CimInstance Win32_Process | Where-Object { "
                "($_.Name -in @('python.exe','pythonw.exe')) -and "
                "($_.CommandLine -like '*main.py*' -and $_.ExecutablePath -like ($t + '*')) "
                "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_kill],
                creationflags=no_win,
                timeout=10,
            )
            time.sleep(0.35)

            # 1. Restore default Windows cursor if backup exists
            self._emit({
                "pct": 28,
                "label": "Checking Windows cursor backup...",
                "steps": self._set_step(1, "active"),
            })
            backup_file = dest / "unhandy_assets" / ".cursor_backup.json"
            cursor_py = dest / "windows_cursor.py"
            venv_py = dest / ".venv" / "Scripts" / "python.exe"
            if restore_cursor and backup_file.is_file() and cursor_py.is_file():
                py_cmd = str(venv_py) if venv_py.is_file() else (shutil.which("python") or "")
                if py_cmd:
                    subprocess.run([py_cmd, str(cursor_py), "restore"], cwd=str(dest), creationflags=no_win, timeout=10)

            # 2. Remove shortcuts
            self._emit({
                "pct": 46,
                "label": "Removing Desktop, Start Menu & Startup shortcuts...",
                "steps": self._set_step(2, "active"),
            })
            appdata = Path(os.environ.get("APPDATA", ""))
            for lnk in (
                Path.home() / "Desktop" / "unhandy.lnk",
                appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "unhandy.lnk",
                appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Uninstall unhandy.lnk",
                appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "unhandy.lnk",
            ):
                try:
                    if lnk.is_file():
                        lnk.unlink()
                except Exception:
                    pass

            # 3. Remove Windows Installed Apps registry entry (HKCU)
            self._emit({
                "pct": 60,
                "label": "Removing Windows Installed Apps entry...",
                "steps": self._set_step(3, "active"),
            })
            if sys.platform == "win32":
                import winreg
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REG_KEY)
                except FileNotFoundError:
                    pass
                except Exception:
                    pass

            # 4. Delete virtual environment & app files (skip running uninstaller exe itself)
            self._emit({
                "pct": 76,
                "label": "Removing virtual environment & app files...",
                "steps": self._set_step(4, "active"),
            })
            keep_names = {"UnhandyUninstall.exe"}
            if not remove_logs:
                keep_names.add("logs")
            if not remove_env:
                keep_names.add(".env")
            self_exe_name = Path(sys.executable).name if getattr(sys, "frozen", False) else ""
            if self_exe_name:
                keep_names.add(self_exe_name)

            for child in list(dest.iterdir()):
                if child.name in keep_names:
                    continue
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                except Exception:
                    pass

            # 5. Selected cleanup options
            self._emit({
                "pct": 92,
                "label": "Finishing cleanup...",
                "steps": self._set_step(5, "active"),
            })
            if remove_cache:
                cache_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Unhandy"
                if cache_dir.is_dir():
                    shutil.rmtree(cache_dir, ignore_errors=True)

            # Only schedule full folder removal if user didn't choose to keep logs or .env
            self._schedule_self_delete = bool(remove_logs and remove_env)

            self._done = True
            self._working = False
            self._emit({
                "mode": "done",
                "pct": 100,
                "headline": "unhandy was removed",
                "subtitle": "All selected files, shortcuts, and settings have been cleaned up.",
                "label": "Uninstall complete!",
                "error": "",
                "steps": self._set_step(6, "done"),
            })
        except Exception as exc:
            self._working = False
            self._emit({
                "mode": "error",
                "headline": "Uninstall interrupted",
                "subtitle": "Check the message below and try again.",
                "label": "Uninstall failed",
                "error": str(exc),
            })


def main() -> None:
    root = _resource_root()
    install_dir = _detect_install_dir()
    html_path = root / "installer" / "uninstall_ui.html"
    if not html_path.is_file():
        html_path = Path(__file__).resolve().parent / "uninstall_ui.html"

    icon_data = _data_uri(root / "installer" / "chrome-32.png", "image/png") or _data_uri(
        install_dir / "unhandy_assets" / "art" / "chrome-32.png", "image/png"
    )
    cursor_data = _data_uri(root / "installer" / "chrome-512.png", "image/png") or _data_uri(
        install_dir / "unhandy_assets" / "art" / "chrome-512.png", "image/png"
    )

    api = UninstallAPI(install_dir)
    win = webview.create_window(
        f"unhandy Uninstall (v{APP_VERSION})",
        url=html_path.as_uri(),
        js_api=api,
        width=920,
        height=610,
        resizable=False,
        frameless=True,
        background_color="#101012",
    )
    api.attach(win)

    def _on_loaded() -> None:
        win.evaluate_js(
            f"window.__setAssets({json.dumps({'iconData': icon_data, 'cursorData': cursor_data, 'installDir': str(install_dir)})})"
        )

    win.events.loaded += _on_loaded
    webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    main()
