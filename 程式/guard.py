# -*- coding: utf-8 -*-
"""
安全守衛：所有滑鼠動作都經過這裡。

- 緊急停止：執行中只要「你」動了滑鼠（游標不在程式剛放的位置），或按下 F12，就立刻中止
- 螢幕鎖定或螢幕保護程式啟動時中止（模擬滑鼠、截圖在鎖定時都會失效）
"""
import ctypes
import ctypes.wintypes
import time

import psutil
from pywinauto import mouse as _mouse

user32 = ctypes.windll.user32
VK_F12 = 0x7B
SPI_GETSCREENSAVERRUNNING = 0x0072
DESKTOP_SWITCHDESKTOP = 0x0100


class Aborted(Exception):
    """使用者中止或環境不允許繼續"""


def cursor_pos():
    pt = ctypes.wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def screensaver_running():
    v = ctypes.wintypes.BOOL()
    user32.SystemParametersInfoW(SPI_GETSCREENSAVERRUNNING, 0, ctypes.byref(v), 0)
    return bool(v.value)


def is_locked():
    """Windows 鎖定畫面、登入畫面或螢幕保護程式"""
    if screensaver_running():
        return True
    h = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not h:
        return True
    try:
        return not user32.SwitchDesktop(h)
    finally:
        user32.CloseDesktop(h)


def logon_ui_running():
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() == "logonui.exe":
                return True
        except Exception:
            pass
    return False


class Guard:
    TOL = 6

    def __init__(self):
        self.expected = None
        self.enabled = True
        user32.GetAsyncKeyState(VK_F12)  # 清掉之前的按鍵紀錄

    def reset(self):
        self.expected = cursor_pos()

    def check(self):
        if not self.enabled:
            return
        if user32.GetAsyncKeyState(VK_F12) & 0x8001:
            raise Aborted("按下 F12，緊急停止")
        if self.expected is not None:
            x, y = cursor_pos()
            ex, ey = self.expected
            if abs(x - ex) > self.TOL or abs(y - ey) > self.TOL:
                raise Aborted("偵測到滑鼠被移動，緊急停止")
        if is_locked():
            raise Aborted("螢幕已鎖定或螢幕保護程式啟動")

    def sleep(self, sec):
        """等待時也持續檢查"""
        end = time.time() + sec
        while True:
            self.check()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.1, left))

    # ---- 滑鼠動作 ----
    def move(self, x, y):
        self.check()
        _mouse.move(coords=(int(x), int(y)))
        self.expected = (int(x), int(y))

    def click(self, x, y):
        self.check()
        _mouse.click(coords=(int(x), int(y)))
        self.expected = (int(x), int(y))

    def right_click(self, x, y):
        self.check()
        _mouse.right_click(coords=(int(x), int(y)))
        self.expected = (int(x), int(y))

    def scroll(self, x, y, n):
        self.check()
        _mouse.scroll(coords=(int(x), int(y)), wheel_dist=n)
        self.expected = (int(x), int(y))

    def after_ui_click(self):
        """pywinauto 的 click_input() 會自己移動游標，之後重新記錄位置"""
        self.expected = cursor_pos()


G = Guard()
