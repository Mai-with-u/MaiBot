"""桌宠热路径性能契约：非 Windows 可导入、Win32 不启 PowerShell、区域打包、皮肤单趟扫描、静止帧跳过 PNG。"""

from ctypes import wintypes
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List

import ast
import ctypes
import json
import struct
import subprocess

import pytest
from PIL import Image

from src.desktop_pet import app_conditions, exploration, pet_window, screen, skins


def _module_level_win32_loads(module_path: Path) -> List[str]:
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    found = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Attribute) and child.attr in {"windll", "WinDLL"}:
                found.append(child.attr)
            elif isinstance(child, ast.Name) and child.id in {"windll", "WinDLL"}:
                found.append(child.id)
    return found


def test_app_conditions_import_on_non_windows_and_win32_path_skips_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (app_conditions, pet_window):
        module_file = module.__file__
        assert module_file is not None
        assert _module_level_win32_loads(Path(module_file)) == []

    spawned = []

    def fail_run(*args: Any, **kwargs: Any) -> None:
        spawned.append((args, kwargs))
        raise AssertionError(f"不应启动子进程: {args}")

    monkeypatch.setattr(subprocess, "run", fail_run)
    monkeypatch.setattr(app_conditions.sys, "platform", "win32")

    class User32:
        def EnumWindows(self, callback: Any, lparam: int) -> int:
            assert callback(11, 0)
            assert callback(22, 0)
            return 1

        def IsWindowVisible(self, hwnd: int) -> bool:
            return int(hwnd) == 11

        def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: Any) -> int:
            ctypes.cast(pid_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = 77
            return 3

        def GetWindowTextLengthW(self, hwnd: int) -> int:
            return 7

        def GetWindowTextW(self, hwnd: int, buffer: Any, size: int) -> int:
            buffer.value = "Notepad"
            return 7

    class Kernel32:
        def __init__(self) -> None:
            self.closed = []

        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            assert access == 0x1000
            assert inherit is False
            assert pid == 77
            return 99

        def QueryFullProcessImageNameW(self, handle: int, flags: int, buffer: Any, size_ptr: Any) -> int:
            assert handle == 99 and flags == 0
            buffer.value = "C:\\Windows\\notepad.exe"
            return 1

        def CloseHandle(self, handle: int) -> int:
            self.closed.append(handle)
            return 1

    kernel32 = Kernel32()
    monkeypatch.setattr(app_conditions, "_load_win32", lambda: (User32(), kernel32), raising=False)
    assert app_conditions.running_applications() == [{"process": "notepad.exe", "title": "Notepad"}]
    assert kernel32.closed == [99]
    assert spawned == []


def test_ext_create_region_packs_rgndata_and_releases_hrgn_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    blob = pet_window.pack_rgndata([(1, 2, 4, 6), (0, 10, 10, 16)])
    assert struct.unpack_from("<IIII", blob, 0) == (32, 1, 2, 32)
    assert len(blob) == 32 + 2 * 16
    assert struct.unpack_from("<iiii", blob, 16) == (0, 2, 10, 16)
    assert struct.unpack_from("<iiii", blob, 32) == (1, 2, 4, 6)
    assert struct.unpack_from("<iiii", blob, 48) == (0, 10, 10, 16)

    class Gdi:
        def __init__(self) -> None:
            self.deleted = []
            self.blob = b""

        def ExtCreateRegion(self, xform: Any, count: int, data: Any) -> int:
            assert xform is None
            self.blob = ctypes.string_at(data, count)
            return 77

        def DeleteObject(self, handle: int) -> int:
            self.deleted.append(handle)
            return 1

    class Reject:
        def SetWindowRgn(self, hwnd: int, region: int, redraw: bool) -> int:
            assert hwnd == 5 and region == 77 and redraw is True
            raise OSError("region rejected")

    class Fail:
        def SetWindowRgn(self, hwnd: int, region: int, redraw: bool) -> int:
            return 0

    class Ok:
        def SetWindowRgn(self, hwnd: int, region: int, redraw: bool) -> int:
            return 1

    css: List[List[float]] = [[1.0, 2.0, 3.0, 4.0, 0.0], [0.0, 10.0, 10.0, 6.0, 0.0]]
    expected = pet_window.pack_rgndata([(1, 2, 4, 6), (0, 10, 10, 16)])
    rejected = Gdi()
    monkeypatch.setattr(pet_window, "user32", Reject())
    monkeypatch.setattr(pet_window, "gdi32", rejected)
    with pytest.raises(OSError, match="region rejected"):
        pet_window.apply_region(5, css, 1)
    assert rejected.deleted == [77]
    assert rejected.blob == expected

    failed = Gdi()
    single: List[List[float]] = [[1.0, 2.0, 3.0, 4.0, 0.0]]
    monkeypatch.setattr(pet_window, "user32", Fail())
    monkeypatch.setattr(pet_window, "gdi32", failed)
    with pytest.raises(OSError):
        pet_window.apply_region(5, single, 1)
    assert failed.deleted == [77]

    kept = Gdi()
    monkeypatch.setattr(pet_window, "user32", Ok())
    monkeypatch.setattr(pet_window, "gdi32", kept)
    pet_window.apply_region(5, single, 1)
    assert kept.deleted == []


def _write_skin(directory: Path, skin_id: str) -> None:
    directory.mkdir(parents=True)
    Image.new("RGBA", (2, 2), (255, 160, 80, 255)).save(directory / "frame.png")
    manifest: Dict[str, Any] = {
        "schema_version": 1,
        "id": skin_id,
        "name": skin_id,
        "version": "1",
        "canvas": {
            "width": 160, "height": 160, "anchor": [80, 160],
            "bubble_anchor": [80, 0], "hitbox": [0, 0, 160, 160],
        },
        "states": {state: "idle" for state in skins.STATES},
        "events": {"click": "idle"},
        "animations": {"idle": {"file": "frame.png", "fps": 8}},
    }
    (directory / "skin.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_list_skins_scans_directories_once_without_find_skin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setattr(skins, "BUNDLED_SKIN_ROOT", bundled)
    root = tmp_path / "instance"
    _write_skin(root / "data/desktop_pet/skins/alpha", "alpha")
    _write_skin(root / "plugins/demo/skins/beta", "beta")
    _write_skin(root / "data/desktop_pet/skins/gamma", "gamma")

    scans = 0
    find_calls = []
    original_directories = skins.skin_directories
    original_find = skins.find_skin

    def counting(path: Path):
        nonlocal scans
        scans += 1
        return original_directories(path)

    def spy(path: Path, skin_id: str, **kwargs: Any):
        find_calls.append(skin_id)
        return original_find(path, skin_id, **kwargs)

    monkeypatch.setattr(skins, "skin_directories", counting)
    monkeypatch.setattr(skins, "find_skin", spy)
    result = skins.list_skins(root)
    ids = [item["id"] for item in result["skins"]]
    assert scans == 1
    assert find_calls == []
    assert ids[0] == "builtin"
    assert set(ids) == {"builtin", "alpha", "beta", "gamma"}
    assert result["errors"] == []


def test_identical_desktop_frames_skip_second_png_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screen.sys, "platform", "win32")

    def grab(*args: Any, **kwargs: Any) -> Image.Image:
        return Image.new("RGB", (640, 360), (9, 8, 7))

    monkeypatch.setattr(screen.ImageGrab, "grab", grab)
    saves = []
    real_save = Image.Image.save

    def spy(self: Image.Image, fp: Any, format: Any = None, **params: Any) -> None:
        if format == "PNG":
            saves.append(format)
        real_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", spy)
    first = screen.capture_desktop()
    second = screen.capture_desktop()
    assert saves == ["PNG"]
    assert second is first


def test_screen_timeline_caches_thumbnails_without_redecoding_previous_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    def png_bytes(color: tuple[int, int, int]) -> bytes:
        buf = BytesIO()
        Image.new("RGB", (640, 360), color).save(buf, format="PNG")
        return buf.getvalue()

    img1 = Image.new("RGB", (640, 360), (0, 0, 0))
    img2 = Image.new("RGB", (640, 360), (255, 255, 255))
    encoder = screen.ScreenshotEncoder()
    shot1 = encoder.encode(img1, "2026-12-16T00:00:00+00:00")
    shot2 = encoder.encode(img2, "2026-12-16T00:00:01+00:00")
    assert len(shot1.thumbnail) == 320 * 180 * 3

    open_calls = 0
    real_open = screen.Image.open

    def count_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal open_calls
        open_calls += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(screen.Image, "open", count_open)
    timeline = screen.ScreenTimeline()
    assert timeline.add(shot1, 0.01) is True
    assert timeline.add(shot2, 0.01) is True
    assert open_calls == 0

    # Remote frames arriving without precomputed thumbnails decode once on arrival, never on subsequent comparisons.
    remote1 = screen.DesktopScreenshot(png_bytes((10, 10, 10)), "2026-12-16T00:00:02+00:00", 640, 360, "h1")
    remote2 = screen.DesktopScreenshot(png_bytes((200, 200, 200)), "2026-12-16T00:00:03+00:00", 640, 360, "h2")
    remote_timeline = screen.ScreenTimeline()
    assert remote_timeline.add(remote1, 0.01) is True
    assert open_calls == 1
    assert remote_timeline.add(remote2, 0.01) is True
    assert open_calls == 2


def test_exploration_tasks_uses_memory_cache_when_file_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(exploration, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(exploration, "_tasks_cache", None)
    created = exploration.exploration_tasks("owner-session", "create", goal="探索目标")
    assert created["status"] == "queued"

    reads = 0
    real_read_text = Path.read_text

    def spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        if self.name == "exploration_tasks.json":
            reads += 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    first = exploration.exploration_tasks("owner-session")
    second = exploration.exploration_tasks("owner-session")
    assert len(first) == 1 and len(second) == 1
    assert reads == 0
