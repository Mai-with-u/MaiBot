"""插件磁盘信息索引：只在初始化和文件变更时读取，查询不访问文件系统。"""

from configparser import ConfigParser, Error as ConfigParserError
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import asyncio
import json
import tomllib

from src.common.logger import get_logger
from src.common.paths import resolve_plugin_config_path
from src.config.file_watcher import FileChange, FileWatcher
from src.plugin_runtime.runner.manifest_validator import is_reserved_plugin_directory
from src.plugin_runtime.runner.plugin_enabled import parse_plugin_enabled

logger = get_logger("plugin_runtime.catalog")
RECEIPT_NAME = ".maibot-release.json"
_METADATA_FILES = {"_manifest.json", "config.toml", RECEIPT_NAME}


def plugin_runtime_group(builtin: bool, plugin_type: str) -> str:
    """内置插件和所有适配器在核心组运行，第三方扩展在扩展组运行。"""
    return "builtin" if builtin or plugin_type.strip().lower() == "adapter" else "third_party"


@dataclass(frozen=True)
class PluginCatalogEntry:
    """一次完整读取的插件元数据；发布后只替换记录，不原地修改。"""

    plugin_id: str
    path: Path
    manifest: Dict[str, Any]
    builtin: bool
    enabled: Optional[bool]
    metadata_error: str
    release: Optional[Dict[str, Any]]
    has_entrypoint: bool = True
    git_info: Optional[Dict[str, str]] = None

    @property
    def group_name(self) -> str:
        plugin_type = str(self.manifest.get("plugin_type", self.manifest.get("type", "extension")))
        return plugin_runtime_group(self.builtin, plugin_type)


def _resource_path(plugin_path: Path, filename: str) -> Path:
    """索引刷新时检查文件边界，查询阶段不重复解析已验证的路径。"""
    if filename == "config.toml":
        config_path = resolve_plugin_config_path(plugin_path)
        if config_path != plugin_path / filename:
            return config_path  # 受管内置配置路径已由 resolver 校验实例边界。
    path = plugin_path / filename
    if path.is_symlink():
        raise ValueError(f"插件元数据文件不能是符号链接: {path}")
    resolved = path.resolve()
    if not resolved.is_relative_to(plugin_path):
        raise ValueError(f"插件元数据文件超出插件目录: {path}")
    return resolved


def _read_git_info(plugin_path: Path) -> Optional[Dict[str, str]]:
    """纯文件读取第三方插件的 Git 信息；只暴露无凭据的 HTTP/HTTPS 源与当前分支。"""
    git_dir = plugin_path / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        return None
    try:
        resolved_git_dir = git_dir.resolve()
        if not resolved_git_dir.is_relative_to(plugin_path):
            return None
        config_path = git_dir / "config"
        if (
            config_path.is_symlink()
            or not config_path.is_file()
            or not config_path.resolve().is_relative_to(resolved_git_dir)
        ):
            return None
        parser = ConfigParser(interpolation=None)
        parser.read_string(config_path.read_text(encoding="utf-8"))
        section = 'remote "origin"'
        if not parser.has_option(section, "url"):
            return None
        raw_url = parser.get(section, "url").strip()
        parsed = urlparse(raw_url)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            return None
        info: Dict[str, str] = {"remote_url": raw_url}
        head_path = git_dir / "HEAD"
        if not head_path.is_symlink() and head_path.is_file() and head_path.resolve().is_relative_to(resolved_git_dir):
            head_text = head_path.read_text(encoding="utf-8").strip()
            if head_text.startswith("ref: refs/heads/"):
                branch = head_text.removeprefix("ref: refs/heads/").strip()
                if branch:
                    info["branch"] = branch
        return info
    except (OSError, UnicodeError, ConfigParserError):
        return None


def _read_entry(path: Path, root: Path, builtin: bool) -> Optional[PluginCatalogEntry]:
    if is_reserved_plugin_directory(path) or not path.is_dir():
        return None
    resolved = path.resolve()
    if path.is_symlink() or not resolved.is_relative_to(root):
        logger.warning(f"拒绝索引包含链接或超出插件根目录的路径: {path}")
        return None
    path = resolved
    try:
        manifest_path = _resource_path(path, "_manifest.json")
        if not manifest_path.is_file():
            return None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning(f"插件清单无效或不可读取: {path}", exc_info=True)
        return None
    if not isinstance(manifest, dict) or not all(
        isinstance(manifest.get(key), str) and manifest[key].strip() for key in ("id", "name", "version")
    ):
        logger.warning(f"插件清单缺少有效的 id、name 或 version: {manifest_path}")
        return None
    plugin_id = str(manifest["id"]).strip()
    enabled: Optional[bool] = True
    errors: List[str] = []
    try:
        config_path = _resource_path(path, "config.toml")
        if config_path.is_file():
            with config_path.open("rb") as handle:
                config = tomllib.load(handle)
            section = config.get("plugin", {})
            if isinstance(section, dict) and "enabled" in section:
                enabled = parse_plugin_enabled(section["enabled"])
    except (OSError, ValueError) as exc:
        enabled = None
        errors.append(f"读取插件 {plugin_id} 启用配置失败：{exc}")
    release = None
    try:
        receipt_path = _resource_path(path, RECEIPT_NAME)
        if receipt_path.is_file():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict):
                raise ValueError(f"插件安装记录必须是 JSON 对象: {receipt_path}")
            release = receipt
    except (OSError, ValueError) as exc:
        errors.append(f"读取插件 {plugin_id} 安装记录失败：{exc}")
    has_entrypoint = (path / "plugin.py").is_file()
    git_info = None if builtin else _read_git_info(path)
    return PluginCatalogEntry(
        plugin_id,
        path,
        manifest,
        builtin,
        enabled,
        "; ".join(errors),
        release,
        has_entrypoint,
        git_info,
    )


class PluginCatalog:
    """维护静态索引；文件变更与版本替换共用事务锁，刷新结果原子发布。"""

    def __init__(self, on_changed: Callable[[], None], update_lock: asyncio.Lock) -> None:
        self._on_changed = on_changed
        self._update_lock = update_lock
        self._refresh_lock = asyncio.Lock()
        self._roots: Dict[Path, bool] = {}
        self._entries: Dict[Path, PluginCatalogEntry] = {}
        self._initialized = False
        self._refresh_error: Optional[Exception] = None
        self._watcher: Optional[FileWatcher] = None
        self._watcher_subscription_id: Optional[str] = None
        self._watched_paths: Tuple[Path, ...] = ()
        self._pending_paths: Set[Path] = set()
        self._refresh_task: Optional[asyncio.Task[None]] = None

    @property
    def watcher(self) -> Optional[FileWatcher]:
        """返回目录索引持有的共享文件监视器实例。"""
        return self._watcher

    @property
    def watched_paths(self) -> Tuple[Path, ...]:
        """返回当前文件监视器已覆盖的监听根路径。"""
        return self._watched_paths

    @property
    def is_initialized(self) -> bool:
        """返回目录索引是否已完成初始化且当前无刷新异常。"""
        return self._initialized and self._refresh_error is None

    def entries_for_roots(self, plugin_dirs: Sequence[Path]) -> Optional[Tuple[PluginCatalogEntry, ...]]:
        """当目录索引已覆盖给定插件根目录时，返回对应的内存快照；否则返回 ``None``。"""
        if not self.is_initialized or not self._roots:
            return None
        requested_roots = {Path(path).resolve() for path in plugin_dirs}
        if not requested_roots.issubset(self._roots):
            return None
        return tuple(entry for entry in self._entries.values() if entry.path.parent in requested_roots)

    @property
    def entries(self) -> Tuple[PluginCatalogEntry, ...]:
        if self._refresh_error is not None:
            raise RuntimeError("插件目录索引更新失败") from self._refresh_error
        if not self._initialized:
            raise RuntimeError("插件目录索引尚未初始化")
        return tuple(self._entries.values())

    async def start(
        self,
        builtin_dirs: Sequence[Path],
        plugin_dirs: Sequence[Path],
        extra_watch_paths: Sequence[Path] = (),
    ) -> None:
        """先接管元数据事件再扫描，配置热更新仍由运行时在加载结束后订阅。"""
        self._roots = {path.resolve(): True for path in builtin_dirs}
        self._roots.update({path.resolve(): False for path in plugin_dirs})
        if self._watcher is None and self._roots:
            watch_paths = tuple(dict.fromkeys([*self._roots.keys(), *(Path(p).resolve() for p in extra_watch_paths)]))
            self._watcher = FileWatcher(
                watch_paths,
                debounce_ms=600,
                callback_timeout_s=15.0,
                callback_failure_threshold=3,
                callback_cooldown_s=30.0,
            )
            self._watched_paths = watch_paths
            self._watcher_subscription_id = self._watcher.subscribe(self._handle_changes, paths=list(self._roots))
            await self._watcher.start()
        await self.refresh()

    async def stop(self) -> None:
        if self._watcher is not None:
            if self._watcher_subscription_id is not None:
                self._watcher.unsubscribe(self._watcher_subscription_id)
                self._watcher_subscription_id = None
            await self._watcher.stop()
            self._watcher = None
            self._watched_paths = ()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
            self._refresh_task = None
        self._pending_paths.clear()

    def _read_entries(self, paths: Optional[Sequence[Path]]) -> Dict[Path, PluginCatalogEntry]:
        entries = {} if paths is None else self._entries.copy()
        candidates = (
            [(path, root, builtin) for root, builtin in self._roots.items() for path in root.iterdir()]
            if paths is None
            else [(path, path.parent, self._roots[path.parent]) for path in paths if path.parent in self._roots]
        )
        for path, root, builtin in candidates:
            entry = _read_entry(path, root, builtin)
            if entry is None:
                entries.pop(path, None)
            else:
                entries[path] = entry
        return entries

    async def refresh(self, paths: Optional[Sequence[Path]] = None) -> None:
        """只读取受影响的目录；整次读取成功后一次性替换索引。"""
        async with self._refresh_lock:
            try:
                entries = await asyncio.to_thread(self._read_entries, paths)
            except Exception as exc:
                self._refresh_error = exc
                self._on_changed()
                raise
            changed = not self._initialized or entries != self._entries or self._refresh_error is not None
            self._entries = entries
            self._initialized = True
            # 意外错误需要完整重建确认恢复，其他插件的局部更新不能掩盖该错误。
            if paths is None:
                self._refresh_error = None
            if changed:
                self._on_changed()

    async def refresh_plugins(self, plugin_ids: Sequence[str]) -> None:
        requested = set(plugin_ids)
        paths = [entry.path for entry in self._entries.values() if entry.plugin_id in requested]
        if paths:
            await self.refresh(paths)

    async def _handle_changes(self, changes: Sequence[FileChange]) -> None:
        for change in changes:
            for root in self._roots:
                if not change.path.is_relative_to(root):
                    continue
                parts = change.path.relative_to(root).parts
                if len(parts) == 1 or (len(parts) == 2 and parts[1] in _METADATA_FILES):
                    path = root / parts[0]
                    if not is_reserved_plugin_directory(path):
                        self._pending_paths.add(path)
        # 回调只登记工作，不在文件监听器的回调限时内等待插件事务。
        if self._pending_paths and (self._refresh_task is None or self._refresh_task.done()):
            self._refresh_task = asyncio.create_task(self._drain_changes())

    async def _drain_changes(self) -> None:
        try:
            while self._pending_paths:
                paths = list(self._pending_paths)
                self._pending_paths.clear()
                async with self._update_lock:
                    await self.refresh(paths)
        except Exception:
            logger.exception("插件目录索引更新失败")
