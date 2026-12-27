"""Windows 独立启动管理：开机自启注册表、专属图标生成与桌面/开始菜单快捷方式。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
from pathlib import Path

from PIL import Image

APP_RUN_NAME = "RurukaAntigravityPet"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
SHORTCUT_NAME = "森亚露露卡桌宠.lnk"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LAUNCH_SCRIPT = PROJECT_ROOT / "launch_pet.py"
ICON_PATH = PROJECT_ROOT / "assets" / "ruruka.ico"


def find_pythonw() -> Path:
    """定位当前 Python 环境对应的无控制台 pythonw.exe。"""
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        return exe
    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return candidate
    return exe


def build_autostart_command() -> str:
    """构造无黑框独立启动命令行。"""
    return f'"{find_pythonw()}" "{LAUNCH_SCRIPT}"'


def ensure_app_icon(force: bool = False) -> Path | None:
    """用露露卡透明立绘生成多尺寸 Windows 专属 .ico 图标。"""
    if ICON_PATH.exists() and not force:
        return ICON_PATH

    candidates = [
        PROJECT_ROOT / "assets" / "sprites" / "2d" / "ruruka_idle.png",
        PROJECT_ROOT / "assets" / "sprites" / "3d" / "ruruka_idle.png",
    ]
    src = next((p for p in candidates if p.exists()), None)
    if src is None:
        return None

    try:
        with Image.open(src) as raw:
            img = raw.convert("RGBA")
            bbox = img.getbbox()
            if bbox:
                img = img.crop(bbox)
            side = max(img.width, img.height)
            pad = max(8, int(side * 0.06))
            canvas_size = side + pad * 2
            canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
            offset_x = (canvas_size - img.width) // 2
            offset_y = (canvas_size - img.height) // 2
            canvas.paste(img, (offset_x, offset_y), img)
            ICON_PATH.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(
                ICON_PATH,
                format="ICO",
                sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
            )
        return ICON_PATH
    except Exception:
        return None


def is_windows_autostart_enabled(app_name: str = APP_RUN_NAME) -> bool:
    """检查当前用户是否已开启 Windows 开机自启。"""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, app_name)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_windows_autostart(enabled: bool, app_name: str = APP_RUN_NAME) -> bool:
    """开启或关闭当前用户 Windows 开机自启（无需管理员权限）。"""
    if os.name != "nt":
        return False
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, build_autostart_command())
        else:
            try:
                winreg.DeleteValue(key, app_name)
            except FileNotFoundError:
                pass
    return is_windows_autostart_enabled(app_name)


def get_desktop_dir() -> Path:
    """获取真实的 Windows 桌面路径（兼容 OneDrive 重定向桌面）。"""
    if os.name == "nt":
        try:
            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
                p = Path(buf.value)
                if p.exists():
                    return p
        except Exception:
            pass
    return Path.home() / "Desktop"


def get_start_menu_programs_dir() -> Path:
    """获取当前用户开始菜单“程序”目录。"""
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        p = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if p.exists():
            return p
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        import uuid

        u = uuid.UUID(text)
        b = u.bytes_le
        return cls.from_buffer_copy(b)


_CLSID_SHELL_LINK = _GUID.from_str("{00021401-0000-0000-C000-000000000046}")
_IID_ISHELL_LINK_W = _GUID.from_str("{000214F9-0000-0000-C000-000000000046}")
_IID_IPERSIST_FILE = _GUID.from_str("{0000010b-0000-0000-C000-000000000046}")
_CLSCTX_INPROC_SERVER = 0x1


def _vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype: object, *argtypes: object):
    vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _write_lnk(lnk_path: Path, icon_path: Path | None) -> Path:
    """使用 Windows 原生 Unicode COM (IShellLinkW + IPersistFile) 创建快捷方式。

    纯 UTF-16 实现，兼容任意 Windows 非 Unicode 区域设置（如日语 CP932 下也能无损写入中文路径）。
    """
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitialize.argtypes = [ctypes.c_void_p]
    ole32.CoInitialize.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    hr_init = ole32.CoInitialize(None)
    need_uninit = hr_init in (0, 1)  # S_OK or S_FALSE
    shell_link = ctypes.c_void_p()
    persist_file = ctypes.c_void_p()

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_SHELL_LINK),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_IID_ISHELL_LINK_W),
            ctypes.byref(shell_link),
        )
        if hr < 0 or not shell_link.value:
            raise OSError(f"CoCreateInstance(IShellLinkW) 失败: HRESULT=0x{hr & 0xFFFFFFFF:08X}")

        def _check(code: int, name: str) -> None:
            if code < 0:
                raise OSError(f"{name} 失败: HRESULT=0x{code & 0xFFFFFFFF:08X}")

        set_path = _vtable_fn(shell_link, 20, ctypes.c_long, wintypes.LPCWSTR)
        set_args = _vtable_fn(shell_link, 11, ctypes.c_long, wintypes.LPCWSTR)
        set_workdir = _vtable_fn(shell_link, 9, ctypes.c_long, wintypes.LPCWSTR)
        set_desc = _vtable_fn(shell_link, 7, ctypes.c_long, wintypes.LPCWSTR)
        set_icon = _vtable_fn(shell_link, 17, ctypes.c_long, wintypes.LPCWSTR, ctypes.c_int)
        query_iface = _vtable_fn(
            shell_link, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        )

        _check(set_path(shell_link, str(find_pythonw())), "IShellLinkW.SetPath")
        _check(set_args(shell_link, f'"{LAUNCH_SCRIPT}"'), "IShellLinkW.SetArguments")
        _check(set_workdir(shell_link, str(PROJECT_ROOT)), "IShellLinkW.SetWorkingDirectory")
        _check(set_desc(shell_link, "森亚露露卡 Antigravity 桌面宠物与模型额度看板"), "IShellLinkW.SetDescription")
        if icon_path and icon_path.exists():
            _check(set_icon(shell_link, str(icon_path), 0), "IShellLinkW.SetIconLocation")

        _check(
            query_iface(shell_link, ctypes.byref(_IID_IPERSIST_FILE), ctypes.byref(persist_file)),
            "QueryInterface(IPersistFile)",
        )
        save_fn = _vtable_fn(persist_file, 6, ctypes.c_long, wintypes.LPCWSTR, wintypes.BOOL)
        _check(save_fn(persist_file, str(lnk_path), True), "IPersistFile.Save")
        return lnk_path
    finally:
        if persist_file.value:
            _vtable_fn(persist_file, 2, wintypes.ULONG)(persist_file)
        if shell_link.value:
            _vtable_fn(shell_link, 2, wintypes.ULONG)(shell_link)
        if need_uninit:
            ole32.CoUninitialize()


def create_windows_shortcuts(
    desktop: bool = True,
    start_menu: bool = True,
    desktop_dir: Path | None = None,
    start_menu_dir: Path | None = None,
) -> list[Path]:
    """创建带露露卡专属图标的桌面 / 开始菜单独立启动快捷方式。"""
    if os.name != "nt":
        return []
    icon = ensure_app_icon()
    created: list[Path] = []
    if desktop:
        d_dir = desktop_dir or get_desktop_dir()
        created.append(_write_lnk(d_dir / SHORTCUT_NAME, icon))
    if start_menu:
        s_dir = start_menu_dir or get_start_menu_programs_dir()
        created.append(_write_lnk(s_dir / SHORTCUT_NAME, icon))
    return created
