"""桌宠 Windows ctypes 轻量辅助，跨平台导入时不触碰系统库。"""

from typing import TYPE_CHECKING, Any, Optional

import ctypes
import sys


def load_win_dll(name: str) -> Any:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinDLL(name, use_last_error=True)
    raise AttributeError(name)


def win_error(code: Optional[int] = None) -> OSError:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinError() if code is None else ctypes.WinError(code)
    raise OSError(code or 0)


def last_error() -> int:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.get_last_error()
    return 0
