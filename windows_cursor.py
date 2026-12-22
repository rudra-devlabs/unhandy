"""Safely apply or restore Unhandy's native Windows cursor kit (.cur / .ani).

Usage:
    python windows_cursor.py apply          # Back up current cursors & apply Unhandy (chrome.cur)
    python windows_cursor.py apply --shine  # Use animated shine.ani for the default arrow
    python windows_cursor.py restore        # Restore your original Windows cursors immediately
"""

from __future__ import annotations

import argparse
import ctypes
import json
from pathlib import Path
import sys
import winreg

ROOT = Path(__file__).resolve().parent
NATIVE_DIR = ROOT / "unhandy_assets" / "native"
BACKUP_PATH = ROOT / "unhandy_assets" / ".cursor_backup.json"
SESSION_MARKER_PATH = ROOT / "unhandy_assets" / ".cursor_session_active"
REG_PATH = r"Control Panel\Cursors"

SPI_SETCURSORS = 0x0057
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02

TARGET_ROLES = ("Arrow", "IBeam", "Wait", "AppStarting", "Hand")


def _reload_cursors() -> None:
    user32 = ctypes.windll.user32
    ok = user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, 0)
    if not ok:
        raise RuntimeError("SystemParametersInfoW(SPI_SETCURSORS) failed")


def _backup_current() -> dict[str, dict[str, object]]:
    if BACKUP_PATH.exists():
        return json.loads(BACKUP_PATH.read_text(encoding="utf-8"))
    saved: dict[str, dict[str, object]] = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
        for role in (*TARGET_ROLES, ""):
            try:
                val, reg_type = winreg.QueryValueEx(key, role)
                saved[role] = {"value": val, "type": reg_type}
            except FileNotFoundError:
                saved[role] = {"missing": True}
    BACKUP_PATH.write_text(json.dumps(saved, indent=2), encoding="utf-8")
    return saved


def apply_cursors(shine: bool = False) -> None:
    arrow = NATIVE_DIR / ("shine.ani" if shine else "chrome.cur")
    ibeam = NATIVE_DIR / "text.cur"
    thinking = NATIVE_DIR / "thinking.ani"
    verifying = NATIVE_DIR / "verifying.ani"
    for p in (arrow, ibeam, thinking, verifying):
        if not p.is_file():
            raise FileNotFoundError(f"Missing cursor asset: {p}")

    _backup_current()
    mapping = {
        "Arrow": str(arrow),
        "IBeam": str(ibeam),
        "Wait": str(thinking),
        "AppStarting": str(verifying),
        "Hand": str(arrow),
    }
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "Unhandy Chrome")
        for role, path_str in mapping.items():
            winreg.SetValueEx(key, role, 0, winreg.REG_EXPAND_SZ, path_str)
    _reload_cursors()
    print("APPLIED_UNHANDY_CURSORS:")
    for role, path_str in mapping.items():
        print(f"  {role:12s} -> {Path(path_str).name}")
    print(f"BACKUP_SAVED : {BACKUP_PATH}")
    print("RESTORE_CMD  : python windows_cursor.py restore")


def is_unhandy_cursor_active() -> bool:
    """Return True if the active Windows Arrow cursor currently points to Unhandy's native folder."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "Arrow")
        return "unhandy_assets" in str(val).lower() and "native" in str(val).lower()
    except OSError:
        return False


def apply_session_cursors(shine: bool = False) -> bool:
    """Apply Unhandy cursors for this session only. Returns True if this session should restore on exit."""
    if is_unhandy_cursor_active() and not SESSION_MARKER_PATH.exists():
        # User already opted into permanent system-wide cursors via the installer — leave them alone on quit.
        return False
    apply_cursors(shine=shine)
    try:
        SESSION_MARKER_PATH.write_text("active", encoding="utf-8")
    except OSError:
        pass
    return True


def restore_cursors(delete_backup: bool = False) -> None:
    if not BACKUP_PATH.exists():
        raise FileNotFoundError(f"No backup found at {BACKUP_PATH}")
    saved = json.loads(BACKUP_PATH.read_text(encoding="utf-8"))
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        for role, meta in saved.items():
            if meta.get("missing"):
                try:
                    winreg.DeleteValue(key, role)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(key, role, 0, int(meta["type"]), str(meta["value"]))
    _reload_cursors()
    if delete_backup:
        try:
            BACKUP_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    print("RESTORED_ORIGINAL_WINDOWS_CURSORS")


def restore_session_cursors() -> bool:
    """Restore original Windows cursors if a session backup exists and clear session marker."""
    restored = False
    try:
        if BACKUP_PATH.exists():
            restore_cursors(delete_backup=True)
            restored = True
    finally:
        try:
            SESSION_MARKER_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    return restored


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("windows_cursor.py only runs on Windows.")
    parser = argparse.ArgumentParser(description="Apply or restore Unhandy Windows cursors")
    sub = parser.add_subparsers(dest="cmd")
    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--shine", action="store_true", help="Use animated shine.ani for Arrow")
    sub.add_parser("restore")
    args = parser.parse_args()
    if args.cmd == "restore":
        restore_cursors()
    else:
        apply_cursors(shine=bool(getattr(args, "shine", False)))


if __name__ == "__main__":
    main()
