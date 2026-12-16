from pathlib import Path
from typing import TypeAlias

import atexit
import json
import os
import tempfile
import threading

from src.common.logger import get_logger
from src.common.paths import get_instance_root

LOCAL_STORE_FILE_PATH = "data/local_store.json"
LocalStoreValue: TypeAlias = str | list | dict | int | float | bool

logger = get_logger("local_storage")


class LocalStoreManager:
    """管理本地 JSON 存储文件的加载、保存和损坏恢复。"""

    store: dict[str, LocalStoreValue]
    """本地存储数据"""

    def __init__(self, local_store_path: str | Path | None = None):
        """初始化本地存储管理器；未传路径时延后到首次访问再按实例根目录加载。"""
        self._explicit_path: Path | None = Path(local_store_path) if local_store_path is not None else None
        self._loaded_path: Path | None = None
        self._loaded = False
        self._dirty = False
        self.store: dict[str, LocalStoreValue] = {}
        self._lock = threading.RLock()
        self._debounce_timer: threading.Timer | None = None
        self._write_generation = 0
        if self._explicit_path is not None:
            self.load_local_store()

    @property
    def file_path(self) -> str:
        """返回当前本地存储文件路径。"""
        return str(self._resolve_file_path())

    @file_path.setter
    def file_path(self, value: str | Path) -> None:
        with self._lock:
            self._explicit_path = Path(value)

    def _resolve_file_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return get_instance_root() / LOCAL_STORE_FILE_PATH

    def _ensure_loaded_locked(self) -> Path:
        target_path = self._resolve_file_path()
        if not self._loaded or (self._explicit_path is None and self._loaded_path != target_path):
            if self._loaded and self._dirty and self._loaded_path is not None:
                self._write_generation += 1
                if self._debounce_timer is not None:
                    self._debounce_timer.cancel()
                    self._debounce_timer = None
                self._write_store_atomically(self._loaded_path, self.store)
                self._dirty = False
            self._load_path_locked(target_path)
        return target_path

    def __getitem__(self, item: str) -> LocalStoreValue | None:
        """获取本地存储数据"""
        with self._lock:
            self._ensure_loaded_locked()
            return self.store.get(item)

    def __setitem__(self, key: str, value: LocalStoreValue):
        """设置本地存储数据"""
        with self._lock:
            self._ensure_loaded_locked()
            self.store[key] = value
            self._dirty = True
            self._schedule_save()

    def __delitem__(self, key: str):
        """删除本地存储数据"""
        with self._lock:
            self._ensure_loaded_locked()
            if key not in self.store:
                missing = True
            else:
                del self.store[key]
                missing = False
                self._dirty = True
                self._schedule_save()
        if missing:
            logger.warning(f"尝试删除不存在的键: {key}")

    def __contains__(self, item: str) -> bool:
        """检查本地存储数据是否存在"""
        with self._lock:
            self._ensure_loaded_locked()
            return item in self.store

    def load_local_store(self) -> None:
        """加载本地存储数据"""
        with self._lock:
            self._load_path_locked(self._resolve_file_path())

    def _load_path_locked(self, file_path: Path) -> None:
        self._write_generation += 1
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
            self._debounce_timer = None
        if file_path.exists():
            # 存在本地存储文件，加载数据
            logger.info("正在阅读记事本......我在看，我真的在看！")
            logger.debug(f"加载本地存储数据: {file_path}")
            try:
                with file_path.open("r", encoding="utf-8") as f:
                    loaded_store = json.load(f)
                if not isinstance(loaded_store, dict):
                    raise ValueError("本地存储根节点必须是 JSON 对象")
                self.store = loaded_store
                logger.info("全都记起来了！")
            except (json.JSONDecodeError, ValueError) as exc:
                logger.warning("啊咧？记事本被弄脏了，正在重建记事本......")
                logger.debug(f"本地存储文件无法读取: {exc}")
                self._backup_broken_store(file_path)
                self.store = {}
                self._write_store_atomically(file_path, self.store)
                logger.info("记事本重建成功！")
        else:
            # 不存在本地存储文件，创建新的目录和文件
            logger.warning("啊咧？记事本不存在，正在创建新的记事本......")
            self.store = {}
            self._write_store_atomically(file_path, self.store)
            logger.info("记事本创建成功！")
        self._loaded_path = file_path
        self._loaded = True
        self._dirty = False

    def save_local_store(self):
        """保存本地存储数据"""
        self.flush()

    def _schedule_save(self) -> None:
        """1 秒内的连续修改合并为一次落盘。调用方需已持有锁。"""
        self._write_generation += 1
        generation = self._write_generation
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
        timer = threading.Timer(1.0, self._debounced_write, args=(generation,))
        timer.daemon = True
        self._debounce_timer = timer
        timer.start()

    def _debounced_write(self, generation: int) -> None:
        with self._lock:
            if generation != self._write_generation:
                return
            self._debounce_timer = None
            if not self._dirty:
                return
            target_path = self._loaded_path or self._resolve_file_path()
            logger.debug(f"保存本地存储数据: {target_path}")
            self._write_store_atomically(target_path, self.store)
            self._dirty = False

    def flush(self) -> None:
        """立即原子落盘，供退出和测试使用。"""
        with self._lock:
            self._write_generation += 1
            timer = self._debounce_timer
            self._debounce_timer = None
            if timer is not None:
                timer.cancel()
            if not self._dirty:
                return
            target_path = self._loaded_path or self._resolve_file_path()
            logger.debug(f"保存本地存储数据: {target_path}")
            self._write_store_atomically(target_path, self.store)
            self._dirty = False

    def _write_store_atomically(self, file_path: Path, store: dict[str, LocalStoreValue]) -> None:
        """将本地存储写入临时文件后原子替换目标文件。"""
        file_path.parent.mkdir(parents=True, exist_ok=True)
        temp_file_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=file_path.parent,
                prefix=f".{file_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_file_path = temp_file.name
                json.dump(store, temp_file, ensure_ascii=False, separators=(",", ":"))
            os.replace(temp_file_path, file_path)
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                os.unlink(temp_file_path)

    def _backup_broken_store(self, file_path: Path) -> None:
        """备份无法读取的本地存储文件，避免重建时覆盖现场。"""
        backup_path = self._next_backup_path(file_path)
        file_path.replace(backup_path)
        logger.warning(f"已将损坏的本地存储备份到: {backup_path}")

    @staticmethod
    def _next_backup_path(file_path: Path) -> Path:
        """生成不会覆盖已有文件的损坏备份路径。"""
        backup_path = file_path.with_name(f"{file_path.name}.corrupt")
        if not backup_path.exists():
            return backup_path

        index = 1
        while True:
            indexed_backup_path = file_path.with_name(f"{file_path.name}.corrupt.{index}")
            if not indexed_backup_path.exists():
                return indexed_backup_path
            index += 1


local_storage = LocalStoreManager()  # 全局单例化，首次访问时按实例目录加载
atexit.register(local_storage.flush)
