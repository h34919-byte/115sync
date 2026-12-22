"""Windows 开机自启注册表管理工具。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "115sync"


def _build_launch_command() -> str:
    """构建开机自启命令（静默启动到托盘）。"""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable)
        return f'"{exe_path}" --minimized'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = pythonw if pythonw.exists() else Path(sys.executable)
    main_script = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{launcher}" "{main_script}" --minimized'


def is_autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_VALUE_NAME)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    """设置或取消 Windows 当前用户开机自启。"""
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, APP_VALUE_NAME, 0, winreg.REG_SZ, _build_launch_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, APP_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
