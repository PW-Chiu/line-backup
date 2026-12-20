# -*- coding: utf-8 -*-
"""
黑屏偵測與還原。

備份開始前看一下螢幕是不是黑的，備份完再把它關回去：
- 「螢幕關閉」：像 BlackTop（Ctrl+Alt+B）、Windows 省電關螢幕，都是讓顯示器斷電，
  用 GUID_CONSOLE_DISPLAY_STATE 問 Windows。
- 「全黑遮罩」：有些黑屏工具是蓋一個全黑視窗，用截圖看整個畫面是不是全黑。
還原一律用 Windows 內建的關閉顯示器（SC_MONITORPOWER），不按任何快捷鍵，
不會有按鍵跑進 LINE 的風險；動一下滑鼠或鍵盤螢幕就會亮。
"""
import ctypes
import ctypes.wintypes as wt
import time
import uuid

user32 = ctypes.windll.user32
WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
HWND_BROADCAST = 0xFFFF
GUID_CONSOLE_DISPLAY_STATE = uuid.UUID("6fe69556-704a-47a0-8f24-c28d936fda47")


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [("PowerSetting", GUID), ("DataLength", wt.DWORD), ("Data", wt.DWORD)]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
ctypes.windll.kernel32.GetModuleHandleW.restype = wt.HMODULE
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.RegisterPowerSettingNotification.restype = wt.HANDLE
user32.RegisterPowerSettingNotification.argtypes = [wt.HANDLE, ctypes.POINTER(GUID), wt.DWORD]
user32.UnregisterPowerSettingNotification.argtypes = [wt.HANDLE]


def display_state(timeout=1.0):
    """0=螢幕關閉，1=開著，2=變暗；問不到回傳 None"""
    g = GUID.from_buffer_copy(GUID_CONSOLE_DISPLAY_STATE.bytes_le)
    got = []

    def proc(hwnd, msg, wp, lp):
        if msg == WM_POWERBROADCAST and wp == PBT_POWERSETTINGCHANGE and lp:
            s = POWERBROADCAST_SETTING.from_address(lp)
            if bytes(s.PowerSetting) == bytes(g):
                got.append(s.Data)
            return 1
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    cb = WNDPROC(proc)
    cls = "LineBackupDisplayProbe"
    wc = WNDCLASSW(lpfnWndProc=cb, lpszClassName=cls, hInstance=ctypes.windll.kernel32.GetModuleHandleW(None))
    user32.RegisterClassW(ctypes.byref(wc))
    hwnd = user32.CreateWindowExW(0, cls, cls, 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
    if not hwnd:
        return None
    h = user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(g), 0)
    try:
        msg = wt.MSG()
        end = time.time() + timeout
        while not got and time.time() < end:      # 註冊後 Windows 會馬上送一次目前狀態
            while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.02)
    finally:
        if h:
            user32.UnregisterPowerSettingNotification(h)
        user32.DestroyWindow(hwnd)
        user32.UnregisterClassW(cls, wc.hInstance)
    return got[-1] if got else None


def looks_black():
    """整個畫面幾乎全黑（黑色遮罩型的黑屏工具）"""
    try:
        from PIL import ImageGrab
        im = ImageGrab.grab(all_screens=True).convert("L").resize((160, 90))
        px = list(im.getdata())
        return sum(1 for v in px if v > 16) <= len(px) * 0.01
    except Exception:
        return False


def is_dark():
    """回傳 'off'（螢幕關閉）、'black'（全黑遮罩）或 None（亮著）"""
    st = display_state()
    if st == 0:
        return "off"
    if looks_black():
        return "black"
    return None


def turn_off():
    """關閉顯示器（跟按 BlackTop 的 Ctrl+Alt+B 效果一樣）"""
    user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)


if __name__ == "__main__":
    import sys
    if "--off" in sys.argv:
        time.sleep(1)
        turn_off()
    else:
        print("display_state =", display_state(), " looks_black =", looks_black(), " is_dark =", is_dark())
