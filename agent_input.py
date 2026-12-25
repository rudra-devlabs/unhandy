"""Targeted Windows input for the virtual pointer. No global input injection."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import os

import uiautomation as auto


def independent_mode() -> bool:
    # Unknown settings must never silently grant control of the physical mouse.
    return os.getenv('UNHANDY_INPUT_MODE', '').strip().lower() != 'shared'


class UnsupportedInput(RuntimeError):
    pass


class _GuiInfo(C.Structure):
    _fields_ = [('cbSize', W.DWORD), ('flags', W.DWORD), ('active', W.HWND),
                ('focus', W.HWND), ('capture', W.HWND), ('menu', W.HWND),
                ('move', W.HWND), ('caret', W.HWND), ('rect', W.RECT)]


# Use a private DLL instance so these pointer-size signatures don't affect other tools.
_win = C.WinDLL('user32', use_last_error=True)
_win.WindowFromPoint.argtypes = [W.POINT]
_win.WindowFromPoint.restype = W.HWND
_win.GetAncestor.argtypes = [W.HWND, W.UINT]
_win.GetAncestor.restype = W.HWND
_win.GetShellWindow.restype = W.HWND
_win.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
_win.ScreenToClient.argtypes = [W.HWND, C.POINTER(W.POINT)]
_win.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
_win.IsWindowVisible.argtypes = _win.IsWindowEnabled.argtypes = [W.HWND]
_win.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
_win.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM,
                                     W.UINT, W.UINT, C.POINTER(C.c_size_t)]
_win.SendMessageTimeoutW.restype = C.c_ssize_t


def _pack(x: int, y: int) -> int:
    return (x & 0xffff) | ((y & 0xffff) << 16)


# WM_*BUTTONDOWN, MK_*BUTTON; UP and DBLCLK immediately follow DOWN.
BUTTONS = {'left': (0x201, 1), 'right': (0x204, 2), 'middle': (0x207, 16)}


@dataclass(frozen=True)
class Target:
    hwnd: int
    root: int
    pid: int
    thread: int

    @classmethod
    def window(cls, hwnd: int) -> Target:
        pid = W.DWORD()
        tid = _win.GetWindowThreadProcessId(hwnd, C.byref(pid)) if hwnd else 0
        root = _win.GetAncestor(hwnd, 2) if tid else 0  # GA_ROOT
        if not root or pid.value == os.getpid() or not _win.IsWindowEnabled(hwnd):
            raise UnsupportedInput('No available external application at the target.')
        return cls(hwnd, root, pid.value, tid)

    @classmethod
    def at(cls, x: int, y: int) -> Target:
        return cls.window(_win.WindowFromPoint(W.POINT(x, y)))

    def check_at(self, x: int, y: int) -> None:
        if self.at(x, y) != self:
            raise UnsupportedInput('Target changed during movement. Observe the screen again.')

    def check(self) -> None:
        if self.window(self.hwnd) != self or not _win.IsWindowVisible(self.hwnd):
            raise UnsupportedInput('Target window changed. Select the intended control again.')

    def post(self, msg: int, flags: int, data: int) -> None:
        self.check()
        if not _win.PostMessageW(self.hwnd, msg, flags, data):
            raise C.WinError(C.get_last_error())

    def send(self, msg: int, flags: int, data: int) -> None:
        self.check()
        result = C.c_size_t()
        # SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. Never retry a timed-out write.
        if not _win.SendMessageTimeoutW(self.hwnd, msg, flags, data, 0x22, 600, C.byref(result)):
            raise UnsupportedInput('Target did not acknowledge input. Verify before retrying.')

    def mouse(self, x: int, y: int, msg: int = 0x200, flags: int = 0) -> None:
        pt = W.POINT(x, y)
        if not _win.ScreenToClient(self.hwnd, C.byref(pt)):
            raise UnsupportedInput('Could not locate the target client area.')
        self.post(msg, flags, _pack(pt.x, pt.y))

    def wheel(self, x: int, y: int, dy: int, dx: int) -> None:
        # Unlike WM_MOUSEMOVE, wheel messages use screen coordinates.
        for msg, delta in ((0x20A, dy), (0x20E, dx)):
            if delta:
                self.post(msg, _pack(0, delta * 120), _pack(x, y))

    def native_edit(self) -> bool:
        name = C.create_unicode_buffer(256)
        _win.GetClassNameW(self.hwnd, name, len(name))
        cls = name.value.lower()
        return cls == 'edit' or cls.startswith(('richedit', 'windowsforms10.edit.'))


def _control(target: Target, x: int, y: int):
    control = auto.ControlFromPoint(x, y)
    if not control or control.ProcessId != target.pid:
        return None
    if not control.IsEnabled or control.IsOffscreen:
        raise UnsupportedInput('The targeted control is disabled or offscreen.')
    return control


def _id(control) -> tuple:
    return tuple(control.GetRuntimeId() or ()) if control else ()


def scroll_pattern(target: Target, x: int, y: int, dy: int, dx: int):
    """Called and consumed on the same initialized COM thread."""
    control = _control(target, x, y)
    for _ in range(6):
        if not control or control.ProcessId != target.pid:
            break
        pattern = control.GetPattern(auto.PatternId.ScrollPattern)
        if pattern and (not dy or pattern.VerticallyScrollable) and (not dx or pattern.HorizontallyScrollable):
            return pattern
        control = control.GetParentControl()
    return None


def scroll_steps(pattern, dy: int, dx: int, abort) -> None:
    amount = auto.ScrollAmount
    def step(n):
        return amount.SmallIncrement if n > 0 else amount.SmallDecrement if n < 0 else amount.NoAmount
    while dy or dx:
        if abort():
            raise InterruptedError('Scroll stopped.')
        if not pattern.Scroll(step(dx), step(-dy), waitTime=0):
            raise UnsupportedInput('Scroll was not acknowledged. Check the screen.')
        dy -= (dy > 0) - (dy < 0)
        dx -= (dx > 0) - (dx < 0)


class IndependentInput:
    """Pin the clicked HWND and UIA element across actions, never a COM object."""
    def __init__(self, use_focused_control=False, *, focus_root=None):
        self.target: Target | None = None
        self.element_id = ()
        self.point = None
        self.use_focused_control = use_focused_control
        self.focus_root = focus_root

    def bind(self, target: Target, x: int, y: int, *, single_left: bool, abort) -> str:
        self.target, self.point, self.element_id = target, (x, y), ()
        with auto.UIAutomationInitializerInThread():
            control = _control(target, x, y)
            if not control:
                return ''
            ct = auto.ControlType
            kind = control.ControlType
            if kind in (ct.EditControl, ct.DocumentControl):
                self.element_id = _id(control)
            if not single_left:
                return ''
            # Only invoke unambiguous actions. Invoking a list item can open it
            # when the intended single click should only change the selection.
            if kind in (ct.RadioButtonControl, ct.TabItemControl, ct.ListItemControl, ct.TreeItemControl):
                methods = [('SelectionItem', 'Select')]
            elif kind in (ct.ButtonControl, ct.CheckBoxControl, ct.MenuItemControl, ct.HyperlinkControl):
                methods = [('Toggle', 'Toggle'), ('Invoke', 'Invoke')]
            else:
                return ''
            for name, method in methods:
                pattern = control.GetPattern(getattr(auto.PatternId, name + 'Pattern'))
                if pattern:
                    target.check_at(x, y)
                    if abort():
                        raise InterruptedError('Stopped before control action.')
                    if not getattr(pattern, method)(waitTime=0):
                        raise UnsupportedInput('Control did not acknowledge the action. Verify before retrying.')
                    return 'UIA.' + method
        return ''

    def _keyboard(self) -> Target:
        if self.target is None:
            if not self.use_focused_control and not self.focus_root:
                raise UnsupportedInput('Click the intended field or focus the intended window first.')
            info = _GuiInfo(cbSize=C.sizeof(_GuiInfo))
            if not _win.GetGUIThreadInfo(0, C.byref(info)) or not info.focus:
                raise UnsupportedInput('Select an input field first.')
            target = Target.window(info.focus)
            if self.focus_root and target.root != self.focus_root:
                raise UnsupportedInput('The intended window lost focus. Click the intended field again.')
            with auto.UIAutomationInitializerInThread():
                control = auto.GetFocusedControl()
                if control and control.ProcessId == target.pid:
                    self.element_id = _id(control)
            self.target = target
        self.target.check()
        return self.target

    def _field(self, target: Target):
        control = _control(target, *self.point) if self.point else auto.GetFocusedControl()
        if (not self.element_id or _id(control) != self.element_id or control.ProcessId != target.pid
                or control.ControlType not in (auto.ControlType.EditControl, auto.ControlType.DocumentControl)):
            raise UnsupportedInput('Cannot confirm the text field. Click the intended field again.')
        return control

    def type_text(self, text: str, keystrokes_only: bool, abort) -> None:
        target = self._keyboard()
        if target.native_edit() and not keystrokes_only:
            # EM_REPLACESEL inserts at the caret and preserves undo and the clipboard.
            buf = C.create_unicode_buffer(text.replace('\r\n', '\n').replace('\n', '\r\n'))
            target.send(0xC2, 1, C.addressof(buf))
            return
        with auto.UIAutomationInitializerInThread():
            field = self._field(target)
            value = field.GetPattern(auto.PatternId.ValuePattern)
            if value and value.IsReadOnly:
                raise UnsupportedInput('The target field is read-only.')
            if (value and not keystrokes_only and not field.IsPassword and value.Value == ''
                    and field.ControlType == auto.ControlType.EditControl):
                if not value.SetValue(text, waitTime=0):
                    raise UnsupportedInput('Text input was not acknowledged. Verify before retrying.')
                return
            # Never replace existing text wholesale. Shared HWNDs (e.g. Chromium)
            # require a matching focused element before dispatching characters.
            raw = text.replace('\r\n', '\n').replace('\n', '\r').encode('utf-16-le')
            for i, unit in enumerate(memoryview(raw).cast('H')):
                if i % 16 == 0:
                    if abort():
                        raise InterruptedError('Typing stopped.')
                    if not field.HasKeyboardFocus:
                        raise UnsupportedInput('The selected field lost focus. Typing stopped.')
                target.send(0x102, unit, 1)  # WM_CHAR

    def key(self, vk: int) -> None:
        if vk in (0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3):
            # WM_APPCOMMAND (volume and transport), explicitly requested by media_control.
            shell = Target.window(_win.GetShellWindow())
            return shell.post(0x319, shell.hwnd, (vk - 0xA5) << 16)
        if vk in (0x10, 0x11, 0x12, 0x5B, 0x5C, 0x2C):
            raise UnsupportedInput('System keys require shared input.')
        target = self._keyboard()
        if self.element_id and not target.native_edit():
            with auto.UIAutomationInitializerInThread():
                if not self._field(target).HasKeyboardFocus:
                    raise UnsupportedInput('The selected field lost focus. Key was not sent.')
        scan = _win.MapVirtualKeyW(vk, 0) << 16
        target.post(0x100, vk, scan | 1)
        target.post(0x101, vk, scan | 0xC0000001)

    def hotkey(self, vks: list[int]) -> None:
        if len(vks) == 1:
            return self.key(vks[0])
        if len(vks) == 2 and vks[0] == 0x11:
            target = self._keyboard()
            if target.native_edit():
                # EM_SETSEL and WM_CUT/COPY/PASTE/UNDO are control-local.
                if vks[1] == ord('A'):
                    return target.send(0xB1, 0, -1)
                msg = {ord('X'): 0x300, ord('C'): 0x301, ord('V'): 0x302, ord('Z'): 0x304}.get(vks[1])
                if msg:
                    return target.send(msg, 0, 0)
            elif vks[1] == ord('A'):
                with auto.UIAutomationInitializerInThread():
                    pattern = self._field(target).GetPattern(auto.PatternId.TextPattern)
                    if pattern and pattern.DocumentRange.Select(waitTime=0):
                        return
        raise UnsupportedInput('This shortcut requires shared input. Use a visible control or a window tool.')
