"""桌面空闲检测与全屏视频/游戏防打扰状态判断（纯 Windows Win32 API，零全局钩子）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Any

# SHQueryUserNotificationState 返回值（shellapi.h）
QUNS_NOT_PRESENT = 1  # 锁屏 / 屏保 / 用户离开
QUNS_BUSY = 2  # 全屏应用 / 全屏视频 / 演示
QUNS_RUNNING_D3D_FULL_SCREEN = 3  # Direct3D 独占全屏游戏
QUNS_PRESENTATION_MODE = 4  # 演示模式
QUNS_ACCEPTS_NOTIFICATIONS = 5  # 正常桌面状态
QUNS_QUIET_TIME = 7

_MONITOR_DEFAULTTONEAREST = 2
_DESKTOP_SHELL_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "Windows.UI.Core.CoreWindow",
    }
)


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def get_system_idle_seconds() -> float:
    """获取距离系统最后一次鼠标/键盘输入的空闲秒数（无需安装任何全局钩子）。"""
    if os.name != "nt":
        return 0.0
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        # GetTickCount 与 LASTINPUTINFO.dwTime 同为 32 位无符号毫秒计数器，模 2^32 防回绕
        now_ms = int(kernel32.GetTickCount()) & 0xFFFFFFFF
        delta_ms = (now_ms - int(lii.dwTime)) & 0xFFFFFFFF
        return delta_ms / 1000.0
    except Exception:
        return 0.0


def query_user_notification_state() -> int | None:
    """查询 Windows 官方通知状态（识别全屏视频、D3D 独占游戏、锁屏与演示模式）。"""
    if os.name != "nt":
        return QUNS_ACCEPTS_NOTIFICATIONS
    try:
        shell32 = ctypes.windll.shell32
        state = ctypes.c_int(0)
        hr = shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr == 0:
            return int(state.value)
    except Exception:
        pass
    return None


def is_foreground_window_fullscreen(own_hwnd: int = 0) -> bool:
    """检测当前前台窗口是否完全覆盖所在显示器（拦截浏览器全屏视频与无边框全屏游戏）。"""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd or (own_hwnd and hwnd == own_hwnd):
            return False
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return False

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        if cls_buf.value in _DESKTOP_SHELL_CLASSES:
            return False

        win_rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(win_rect)):
            return False
        if (win_rect.right - win_rect.left) <= 0 or (win_rect.bottom - win_rect.top) <= 0:
            return False

        hmon = user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return False
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False

        mon = mi.rcMonitor
        tol = 2
        return (
            win_rect.left <= mon.left + tol
            and win_rect.top <= mon.top + tol
            and win_rect.right >= mon.right - tol
            and win_rect.bottom >= mon.bottom - tol
        )
    except Exception:
        return False


def is_fullscreen_or_game_active(own_hwnd: int = 0) -> bool:
    """综合判断当前是否处于全屏看视频、全屏/无边框游戏、演示模式或锁屏状态。"""
    state = query_user_notification_state()
    if state is not None and state in (
        QUNS_NOT_PRESENT,
        QUNS_BUSY,
        QUNS_RUNNING_D3D_FULL_SCREEN,
        QUNS_PRESENTATION_MODE,
        6,  # QUNS_APP (全屏 UWP/沉浸式应用)
    ):
        return True
    return is_foreground_window_fullscreen(own_hwnd=own_hwnd)


def should_allow_roaming(
    *,
    roam_enabled: bool,
    lock_position: bool,
    is_visible: bool,
    is_dragging: bool,
    settings_open: bool,
    idle_seconds: float,
    idle_threshold_sec: float = 180.0,
    fullscreen_active: bool = False,
) -> bool:
    """纯函数判定当前是否满足桌面自由漫步条件（便于单元测试）。"""
    if not roam_enabled or lock_position or not is_visible or is_dragging or settings_open:
        return False
    if fullscreen_active:
        return False
    return idle_seconds >= max(10.0, float(idle_threshold_sec))
