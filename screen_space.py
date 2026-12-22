"""MSS, UIA and SendInput share physical pixels. Only DIPs use DPI scaling."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass


@dataclass(frozen=True)
class Screen:
    left: int
    top: int
    width: int
    height: int
    dpi: int = 96

    def check(self, x, y):
        if not (self.left <= x < self.left+self.width and self.top <= y < self.top+self.height):
            raise ValueError('Point outside captured monitor')
        return x, y

    def from_dip(self, x, y):
        return self.check(self.left+round(x*self.dpi/96), self.top+round(y*self.dpi/96))

    def pixel(self, nx, ny, crop=None):
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            raise ValueError('Invalid normalized coordinates')
        x, y, right, bottom = crop or (0, 0, self.width, self.height)
        if not (0 <= x < right <= self.width and 0 <= y < bottom <= self.height):
            raise ValueError('Invalid crop')
        return self.check(self.left+x+round(nx*(right-x-1)/1000), self.top+y+round(ny*(bottom-y-1)/1000))

    def normalized(self, x, y, scale=1000):
        self.check(x, y)
        return round((x-self.left)*scale/max(1,self.width-1)), round((y-self.top)*scale/max(1,self.height-1))

    @property
    def box(self):
        return dict(left=self.left, top=self.top, width=self.width, height=self.height)


class Info(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('monitor', wintypes.RECT), ('work', wintypes.RECT), ('flags', wintypes.DWORD)]


def monitor(hwnd):
    user = ctypes.windll.user32
    # MSS and UIA report physical pixels even if the process started DPI-unaware.
    user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    user.MonitorFromWindow.restype = wintypes.HANDLE
    handle = user.MonitorFromWindow(wintypes.HWND(hwnd), 1)
    info = Info(ctypes.sizeof(Info))
    if not user.GetMonitorInfoW(wintypes.HANDLE(handle), ctypes.byref(info)):
        raise RuntimeError('Monitor unavailable')
    r = info.monitor
    return Screen(r.left,r.top,r.right-r.left,r.bottom-r.top, user.GetDpiForWindow(hwnd) or 96)
