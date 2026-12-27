"""森亚露露卡 Antigravity 桌宠启动入口。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import threading
import traceback

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication

from .config import CONFIG_DIR, load_config
from .ui_pet import RurukaPetWindow, _log

_MUTEX_NAME = "Local\\RurukaAntigravityPetSingleInstance"
_ERROR_ALREADY_EXISTS = 183
_USER_CLOSED_FILE = CONFIG_DIR / ".user_closed"


def _win32_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _acquire_single_instance_lock(mutex_name: str = _MUTEX_NAME) -> int | None:
    """在 Windows 下获取命名互斥锁；若已有实例运行则返回 None。"""
    if os.name != "nt":
        return 1
    kernel32 = _win32_kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    last_err = ctypes.get_last_error()
    if not handle:
        return 1
    if last_err == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def _release_single_instance_lock(handle: int | None) -> None:
    if os.name == "nt" and handle and handle > 1:
        _win32_kernel32().CloseHandle(wintypes.HANDLE(handle))


def is_pet_running(mutex_name: str = _MUTEX_NAME) -> bool:
    """检查桌宠是否已在运行（不占用锁）。"""
    handle = _acquire_single_instance_lock(mutex_name)
    if handle is None:
        return True
    _release_single_instance_lock(handle)
    return False


def _install_exception_hooks() -> None:
    def _excepthook(exc_type, exc_value, exc_tb) -> None:
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _log(f"Unhandled exception:\n{tb_text.rstrip()}")
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook

    if hasattr(threading, "excepthook"):
        def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
            tb_text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            _log(f"Unhandled thread exception ({args.thread}):\n{tb_text.rstrip()}")

        threading.excepthook = _thread_excepthook


def main() -> int:
    _install_exception_hooks()
    lock_handle = _acquire_single_instance_lock()
    if lock_handle is None:
        _log("RurukaPet already running, exiting duplicate instance")
        return 0

    try:
        try:
            _USER_CLOSED_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        _log("RurukaPet starting")
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        app.setApplicationName("RurukaAntigravityPet")
        app.setFont(QFont("Microsoft YaHei UI", 9))

        cfg = load_config()
        win = RurukaPetWindow(cfg)
        app.aboutToQuit.connect(win.close)
        win.show()
        return app.exec()
    finally:
        _release_single_instance_lock(lock_handle)


if __name__ == "__main__":
    raise SystemExit(main())
