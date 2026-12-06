"""应用条件的确定性检测。Windows 上枚举可见窗口，不启动子进程。"""

from ctypes import wintypes
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import ctypes
import sys
import unicodedata

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _windll(name: str) -> Any:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinDLL(name, use_last_error=True)
    raise AttributeError(name)


def _win_error(code: Optional[int] = None) -> OSError:
    if not TYPE_CHECKING or sys.platform == "win32":
        return ctypes.WinError() if code is None else ctypes.WinError(code)
    raise OSError(code or 0)


def _window_enum_proc() -> Any:
    # stdcall 只在 Windows 的 ctypes 里提供；其它平台的单测用 cdecl 包装同一回调。
    try:
        if not TYPE_CHECKING or sys.platform == "win32":
            factory = ctypes.WINFUNCTYPE
        else:
            raise AttributeError
    except AttributeError:
        factory = ctypes.CFUNCTYPE
    return factory(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _load_win32() -> Tuple[Any, Any]:
    user32 = _windll("user32")
    kernel32 = _windll("kernel32")
    user32.EnumWindows.argtypes = [_window_enum_proc(), wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_wchar_p, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return user32, kernel32


def _process_name(image_path: str) -> str:
    return image_path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]


def _window_title(user32: Any, hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(max(length, 0) + 1)
    user32.GetWindowTextW(hwnd, buffer, len(buffer))
    return buffer.value


def _image_path(kernel32: Any, process: int) -> str:
    capacity = wintypes.DWORD(32767)
    buffer = ctypes.create_unicode_buffer(capacity.value)
    if not kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(capacity)):
        return ""
    return buffer.value


def _collect_visible_applications(user32: Any, kernel32: Any) -> List[Dict[str, str]]:
    found: List[Dict[str, str]] = []

    def _enum(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not process:
            return True
        try:
            image = _image_path(kernel32, process)
            if image:
                found.append({"process": _process_name(image), "title": _window_title(user32, hwnd)})
        finally:
            kernel32.CloseHandle(process)
        return True

    callback = _window_enum_proc()(_enum)
    if not user32.EnumWindows(callback, 0):
        raise _win_error()
    return found


def running_applications() -> List[Dict[str, str]]:
    if sys.platform != "win32":
        raise RuntimeError("应用打开检测目前仅支持 Windows")
    user32, kernel32 = _load_win32()
    return _collect_visible_applications(user32, kernel32)


def matching_application(query: str, applications: List[Dict[str, str]]) -> str:
    def normalize(value: str) -> str:
        return unicodedata.normalize("NFKC", value).strip().casefold().removesuffix(".exe")
    keyword = normalize(query)
    if not keyword:
        raise ValueError("应用匹配内容不能为空")
    for app in applications:
        if keyword in normalize(app["process"]) or keyword in normalize(app["title"]):
            return f"检测到进程 {app['process']}；窗口标题：{app['title']}"[:1000]
    return ""
