"""Windows 原生 CF_DIB 图片剪贴板，无需浏览器权限。"""

from ctypes import wintypes
from io import BytesIO
from typing import TYPE_CHECKING, Any, Optional
from PIL import Image
import ctypes
import sys


def copy_image(image: Image.Image, hwnd: int) -> None:
    buffer = BytesIO()
    image.convert("RGB").save(buffer, "BMP")
    dib = buffer.getvalue()[14:]
    _copy_data(dib, 8, hwnd)


def copy_text(text: str, hwnd: int) -> None:
    _copy_data((text + "\0").encode("utf-16-le"), 13, hwnd)


def _windll(name: str) -> Any:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinDLL(name, use_last_error=True)
    raise AttributeError(name)


def _win_error(code: Optional[int] = None) -> OSError:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinError() if code is None else ctypes.WinError(code)
    raise OSError(code or 0)


def _last_error() -> int:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.get_last_error()
    return 0


def _copy_data(dib: bytes, format_id: int, hwnd: int) -> None:
    kernel = _windll("kernel32")
    user = _windll("user32")
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user.SetClipboardData.restype = wintypes.HANDLE
    handle = kernel.GlobalAlloc(0x0002, len(dib))
    if not handle:
        raise _win_error(_last_error())
    try:
        pointer = kernel.GlobalLock(handle)
        if not pointer:
            raise _win_error(_last_error())
        try:
            ctypes.memmove(pointer, dib, len(dib))
        finally:
            kernel.GlobalUnlock(handle)
        if not user.OpenClipboard(hwnd):
            raise _win_error(_last_error())
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(format_id, handle):
                raise _win_error(_last_error())
            handle = None  # 成功后内存归剪贴板所有，不能提前释放。
        finally:
            user.CloseClipboard()
    finally:
        if handle:
            kernel.GlobalFree(handle)
