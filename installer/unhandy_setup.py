"""Real Windows GUI installer for unhandy (frameless matte-dark WebView2, zero outer glow).

Runs either directly from source (`python installer/unhandy_setup.py`) or bundled
inside `UnhandySetup.exe` via PyInstaller (`installer/build_installer.ps1`).
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import webbrowser
from typing import Any, Optional

import webview


APP_VERSION = "1.0.0"
REPO_URL = "https://github.com/rudra-devlabs/unhandy"

# Explicit allow-list of runtime files copied into the user's install directory.
# Never copies .env, .env.hybrid.backup, logs/, edit/, or local experiments.
RUNTIME_FILES = [
    "actions.py",
    "agent_input.py",
    "chotu_tts_fallback.py",
    "decision_verifier.py",
    "desktop_tools.py",
    "free_drive_cli.py",
    "hybrid_engine.py",
    "live_client.py",
    "live_grounder.py",
    "live_ledger.py",
    "live_tts.py",
    "live_web.py",
    "local_matcher.py",
    "local_verify.py",
    "loop_manager.py",
    "main.py",
    "memory_store.py",
    "overlay_ui.py",
    "qwen_client.py",
    "request_control.py",
    "requirements.txt",
    "README.md",
    "screen_capture.py",
    "screen_space.py",
    "selection_overlay.py",
    "session_logger.py",
    "session_report.py",
    "stt_vocab.py",
    "task_ledger.py",
    "terminal_tui.py",
    "transcribe_client.py",
    "ui_grounding.py",
    "viewer.py",
    "windows_cursor.py",
    ".env.example",
]
RUNTIME_DIRS = [
    "chotu_assets",
    "unhandy_assets",
    "viewer_static",
]
SKIP_NAMES = {"__pycache__", ".cursor_backup.json", ".DS_Store", "Thumbs.db"}


def _resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _payload_root() -> Path:
    root = _resource_root()
    bundled = root / "app_payload"
    return bundled if bundled.is_dir() else root


def _data_uri(path: Path, mime: str) -> str:
    if not path.is_file():
        return ""
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def _default_install_dir() -> str:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(local_app) / "Programs" / "unhandy")


def _find_python_exe() -> Optional[str]:
    """Locate a real python.exe (needed when running as a frozen PyInstaller binary)."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    for cand in ("python", "py"):
        found = shutil.which(cand)
        if found:
            if cand == "py":
                try:
                    out = subprocess.check_output(
                        [found, "-3", "-c", "import sys; print(sys.executable)"],
                        text=True,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    ).strip()
                    if out and Path(out).is_file():
                        return out
                except Exception:
                    pass
            elif "WindowsApps" not in found:
                return found
    for ver in ("Python313", "Python312", "Python311", "Python310"):
        p = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / ver / "python.exe"
        if p.is_file():
            return str(p)
    return None


def _create_shortcut(lnk_path: Path, target: Path, args: str, workdir: Path, icon: Optional[Path] = None) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    def _ps(s: str) -> str:
        return s.replace("'", "''")
    icon_line = f"$s.IconLocation = '{_ps(str(icon))},0';" if icon and icon.is_file() else ""
    ps = (
        f"$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{_ps(str(lnk_path))}'); "
        f"$s.TargetPath = '{_ps(str(target))}'; "
        f"$s.Arguments = '{_ps(args)}'; "
        f"$s.WorkingDirectory = '{_ps(str(workdir))}'; "
        f"{icon_line} "
        f"$s.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _write_env_file(dest: Path, api_key: str) -> None:
    env_path = dest / ".env"
    if env_path.is_file():
        if not api_key:
            return
        lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        replaced = False
        new_lines = []
        for ln in lines:
            if ln.strip().startswith("GEMINI_API_KEY="):
                new_lines.append(f"GEMINI_API_KEY={api_key}")
                replaced = True
            else:
                new_lines.append(ln)
        if not replaced:
            new_lines.insert(0, f"GEMINI_API_KEY={api_key}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return

    content = "\n".join([
        f"GEMINI_API_KEY={api_key or 'your_gemini_api_key_here'}",
        "GEMINI_LIVE_MODEL=models/gemini-4-live",
        "ACTIVE_MODEL=gemini",
        "GEMINI_THINKING_LEVEL=MINIMAL",
        "DECISION_VERIFIER_ENABLED=false",
        "SCREEN_FPS=1.5",
        "SUBTITLES_ENABLED=true",
        "UNHANDY_INPUT_MODE=independent",
        "UNHANDY_CURSOR=chrome",
        "UNHANDY_CURSOR_SOUND=on",
        "",
    ])
    env_path.write_text(content, encoding="utf-8")


def _write_launchers(dest: Path) -> tuple[Path, Path]:
    launcher_vbs = dest / "Launch Unhandy.vbs"
    launcher_cmd = dest / "unhandy.cmd"
    uninstaller_cmd = dest / "Uninstall Unhandy.cmd"

    launcher_cmd.write_text(
        "@echo off\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if exist \".venv\\Scripts\\python.exe\" (\r\n"
        "  \".venv\\Scripts\\python.exe\" main.py %*\r\n"
        ") else (\r\n"
        "  python main.py %*\r\n"
        ")\r\n",
        encoding="utf-8",
    )
    launcher_vbs.write_text(
        'Set sh = CreateObject("WScript.Shell")\r\n'
        'dir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)\r\n'
        'sh.CurrentDirectory = dir\r\n'
        'py = dir & "\\.venv\\Scripts\\pythonw.exe"\r\n'
        'If Not CreateObject("Scripting.FileSystemObject").FileExists(py) Then py = "pythonw"\r\n'
        'sh.Run Chr(34) & py & Chr(34) & " " & Chr(34) & dir & "\\main.py" & Chr(34), 0, False\r\n',
        encoding="utf-8",
    )
    uninstaller_cmd.write_text(
        "@echo off\r\n"
        "echo Uninstalling unhandy...\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if exist \"unhandy_assets\\.cursor_backup.json\" if exist \".venv\\Scripts\\python.exe\" (\r\n"
        "  \".venv\\Scripts\\python.exe\" windows_cursor.py restore >nul 2>&1\r\n"
        ")\r\n"
        "del /f /q \"%USERPROFILE%\\Desktop\\unhandy.lnk\" >nul 2>&1\r\n"
        "del /f /q \"%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\unhandy.lnk\" >nul 2>&1\r\n"
        "del /f /q \"%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\unhandy.lnk\" >nul 2>&1\r\n"
        "set TARGET=%~dp0\r\n"
        "cd /d \"%TEMP%\"\r\n"
        "echo Removing files from %TARGET%...\r\n"
        "rmdir /s /q \"%TARGET%\"\r\n"
        "echo unhandy has been uninstalled.\r\n"
        "pause\r\n",
        encoding="utf-8",
    )
    return launcher_vbs, uninstaller_cmd


class SetupAPI:
    def __init__(self) -> None:
        self._window: Optional[webview.Window] = None
        self._cancel = threading.Event()
        self._installing = False
        self._done = False
        self._steps = [
            "Checking system requirements (Windows 10/11 x64)",
            "Creating installation folder and copying app files",
            "Setting up isolated Python virtual environment",
            "Installing runtime packages (requirements.txt)",
            "Configuring Gemini 4 Live + Potion-8M local config",
            "Creating shortcuts, Start Menu entry & uninstaller",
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

    def browse_folder(self, current: str = "") -> str:
        if self._window is None:
            return ""
        start = current if current and Path(current).exists() else str(Path.home())
        res = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=start)
        if res and len(res) > 0:
            return str(res[0])
        return ""

    def cancel(self) -> None:
        if self._installing and not self._done:
            self._cancel.set()
            return
        if self._window is not None:
            self._window.destroy()

    def launch_and_close(self, install_dir: str) -> None:
        dest = Path(install_dir)
        vbs = dest / "Launch Unhandy.vbs"
        if vbs.is_file():
            subprocess.Popen(["wscript.exe", str(vbs)], cwd=str(dest))
        if self._window is not None:
            self._window.destroy()

    def start_install(self, opts: dict[str, Any]) -> None:
        if self._installing:
            return
        self._cancel.clear()
        self._installing = True
        self._done = False
        threading.Thread(target=self._run_install, args=(opts,), daemon=True).start()

    def _run_install(self, opts: dict[str, Any]) -> None:
        try:
            dest_raw = str(opts.get("install_dir") or _default_install_dir()).strip()
            if not dest_raw:
                raise RuntimeError("Please choose a valid installation folder.")
            dest = Path(os.path.expandvars(dest_raw)).expanduser().resolve()
            api_key = str(opts.get("api_key") or "").strip()
            launch_after = bool(opts.get("launch_after", True))
            run_at_startup = bool(opts.get("run_at_startup", False))
            create_shortcuts = bool(opts.get("create_shortcuts", True))
            apply_cursor = bool(opts.get("apply_cursor", False))

            # Step 0: System checks
            self._emit({
                "mode": "installing",
                "pct": 6,
                "headline": "Installing unhandy",
                "subtitle": "Setting up your hands-free desktop agent.",
                "label": "Checking system requirements...",
                "error": "",
                "steps": self._set_step(0, "active"),
            })
            if sys.platform != "win32":
                raise RuntimeError("unhandy Setup requires Windows 10 or Windows 11 (x64).")
            py_exe = _find_python_exe()
            if not py_exe:
                raise RuntimeError("Python 3.10+ not found on PATH. Install Python from python.org and retry.")

            if self._cancel.is_set():
                raise RuntimeError("Installation cancelled.")

            # Step 1: Copy files
            self._emit({
                "pct": 18,
                "label": "Creating installation folder and copying files...",
                "steps": self._set_step(1, "active"),
            })
            src = _payload_root()
            dest.mkdir(parents=True, exist_ok=True)
            copied = 0
            total_items = len(RUNTIME_FILES) + len(RUNTIME_DIRS)
            for fname in RUNTIME_FILES:
                if self._cancel.is_set():
                    raise RuntimeError("Installation cancelled.")
                sp = src / fname
                if sp.is_file():
                    shutil.copy2(sp, dest / fname)
                copied += 1
                pct = 18 + int((copied / max(1, total_items)) * 20)
                self._emit({
                    "pct": pct,
                    "label": f"Copying {fname}...",
                    "steps": self._set_step(1, "active", f"Copying app files ({fname})"),
                })
            for dname in RUNTIME_DIRS:
                if self._cancel.is_set():
                    raise RuntimeError("Installation cancelled.")
                sd = src / dname
                if sd.is_dir():
                    td = dest / dname
                    if td.exists():
                        shutil.rmtree(td)
                    shutil.copytree(
                        sd,
                        td,
                        ignore=shutil.ignore_patterns(*SKIP_NAMES),
                    )
                copied += 1
                pct = 18 + int((copied / max(1, total_items)) * 20)
                self._emit({"pct": pct})

            # Step 2: Virtual environment
            self._emit({
                "pct": 44,
                "label": "Creating isolated virtual environment (.venv)...",
                "steps": self._set_step(2, "active"),
            })
            venv_dir = dest / ".venv"
            venv_py = venv_dir / "Scripts" / "python.exe"
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if not venv_py.is_file():
                subprocess.run([py_exe, "-m", "venv", str(venv_dir)], check=True, creationflags=no_win)
            if self._cancel.is_set():
                raise RuntimeError("Installation cancelled.")

            # Step 3: Install Python dependencies
            self._emit({
                "pct": 62,
                "label": "Installing dependencies (this can take a minute)...",
                "steps": self._set_step(3, "active"),
            })
            req = dest / "requirements.txt"
            proc = subprocess.Popen(
                [str(venv_py), "-m", "pip", "install", "--upgrade", "--no-input", "-r", str(req)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=no_win,
            )
            cur_pct = 62
            if proc.stdout is not None:
                for line in proc.stdout:
                    if self._cancel.is_set():
                        proc.terminate()
                        raise RuntimeError("Installation cancelled.")
                    ln = line.strip()
                    if ln.startswith(("Collecting ", "Downloading ", "Installing ", "Requirement already satisfied:")):
                        short = ln[:52]
                        cur_pct = min(84, cur_pct + 1)
                        self._emit({
                            "pct": cur_pct,
                            "label": short,
                            "steps": self._set_step(3, "active", f"Installing packages — {short}"),
                        })
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"pip install failed (exit code {rc}). Check your internet connection and retry.")

            # Step 4: Configure .env + optional cursor
            self._emit({
                "pct": 88,
                "label": "Configuring Gemini 4 Live + Potion-8M...",
                "steps": self._set_step(4, "active"),
            })
            _write_env_file(dest, api_key)
            if apply_cursor and (dest / "windows_cursor.py").is_file():
                subprocess.run(
                    [str(venv_py), str(dest / "windows_cursor.py"), "apply"],
                    cwd=str(dest),
                    creationflags=no_win,
                )

            # Step 5: Shortcuts & uninstaller
            self._emit({
                "pct": 94,
                "label": "Creating shortcuts & uninstaller...",
                "steps": self._set_step(5, "active"),
            })
            launcher_vbs, _ = _write_launchers(dest)
            src_ico = _resource_root() / "installer" / "unhandy.ico"
            if not src_ico.is_file():
                src_ico = Path(__file__).resolve().parent / "unhandy.ico"
            icon_path = dest / "unhandy.ico"
            if src_ico.is_file():
                shutil.copy2(src_ico, icon_path)
            elif (dest / "unhandy_assets" / "native" / "chrome.cur").is_file():
                icon_path = dest / "unhandy_assets" / "native" / "chrome.cur"

            # Copy standalone GUI uninstaller into install dir (works even if .venv is broken)
            src_uninst = _resource_root() / "installer" / "UnhandyUninstall.exe"
            if not src_uninst.is_file():
                src_uninst = _resource_root() / "dist" / "UnhandyUninstall.exe"
            uninst_exe = dest / "UnhandyUninstall.exe"
            if src_uninst.is_file():
                shutil.copy2(src_uninst, uninst_exe)

            start_programs = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if create_shortcuts:
                desktop_lnk = Path.home() / "Desktop" / "unhandy.lnk"
                start_lnk = start_programs / "unhandy.lnk"
                _create_shortcut(desktop_lnk, Path(r"C:\Windows\System32\wscript.exe"), f'"{launcher_vbs}"', dest, icon_path)
                _create_shortcut(start_lnk, Path(r"C:\Windows\System32\wscript.exe"), f'"{launcher_vbs}"', dest, icon_path)
                if uninst_exe.is_file():
                    _create_shortcut(start_programs / "Uninstall unhandy.lnk", uninst_exe, f'"{dest}"', dest, icon_path)
            if run_at_startup:
                startup_lnk = start_programs / "Startup" / "unhandy.lnk"
                _create_shortcut(startup_lnk, Path(r"C:\Windows\System32\wscript.exe"), f'"{launcher_vbs}"', dest, icon_path)

            # Register in Windows Settings -> Apps -> Installed apps (HKCU, no admin required)
            if sys.platform == "win32":
                import winreg
                uninst_cmd = f'"{uninst_exe}" "{dest}"' if uninst_exe.is_file() else f'cmd.exe /c "{dest / "Uninstall Unhandy.cmd"}"'
                try:
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Unhandy") as key:
                        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "unhandy")
                        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
                        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "rudra-devlabs")
                        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(icon_path))
                        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(dest))
                        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, uninst_cmd)
                        winreg.SetValueEx(key, "URLInfoAbout", 0, winreg.REG_SZ, REPO_URL)
                        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
                        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
                except Exception:
                    pass

            self._done = True
            self._installing = False
            self._emit({
                "mode": "done",
                "pct": 100,
                "headline": "unhandy is ready",
                "subtitle": f"Installed to {dest}",
                "label": "Installation complete!",
                "error": "",
                "steps": self._set_step(6, "done"),
            })
            env_txt = (dest / ".env").read_text(encoding="utf-8", errors="ignore")
            if launch_after and "your_gemini_api_key_here" not in env_txt:
                self.launch_and_close(str(dest))
        except Exception as exc:
            self._installing = False
            self._done = False
            self._emit({
                "mode": "error",
                "headline": "Setup interrupted",
                "subtitle": "Fix the issue below and click Retry.",
                "label": "Installation failed",
                "error": str(exc),
            })


def main() -> None:
    root = _resource_root()
    html_path = root / "installer" / "setup_ui.html"
    if not html_path.is_file():
        html_path = Path(__file__).resolve().parent / "setup_ui.html"

    assets_dir = _payload_root() / "unhandy_assets" / "art"
    icon_data = _data_uri(assets_dir / "chrome-32.png", "image/png")
    cursor_data = _data_uri(assets_dir / "chrome-512.png", "image/png")

    api = SetupAPI()
    win = webview.create_window(
        f"unhandy Setup (v{APP_VERSION})",
        url=html_path.as_uri(),
        js_api=api,
        width=920,
        height=630,
        resizable=False,
        frameless=True,
        background_color="#101012",
    )
    api.attach(win)

    def _on_loaded() -> None:
        payload = {
            "iconData": icon_data,
            "cursorData": cursor_data,
            "defaultDir": _default_install_dir(),
        }
        win.evaluate_js(f"window.__setAssets({json.dumps(payload)})")

    win.events.loaded += _on_loaded
    webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    main()
