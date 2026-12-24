# 使用基于时间戳的文件处理器，简单的轮转份数限制

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, TextIO

import asyncio
import json
import logging
import sys
import threading
import time

import structlog
import tomlkit

from .logger_color_and_mapping import CONVERTED_MODULE_COLORS as MODULE_COLORS, MODULE_ALIASES, RESET_COLOR
from .paths import get_instance_root


# 统一基于实例根目录定位日志目录与配置文件
PROJECT_ROOT = get_instance_root()
LOG_DIR = PROJECT_ROOT / "logs"
LOG_CONFIG_PATH = PROJECT_ROOT / "config" / "bot_config.toml"
LOG_DIR.mkdir(parents=True, exist_ok=True)
# 全局handler实例，避免重复创建
_file_handler = None
_console_handler = None
_ws_handler = None
# 全局标志，防止重复初始化
_logging_initialized = False
_cleanup_task_started = False
_ws_http_loop: Optional[asyncio.AbstractEventLoop] = None
_ws_http_loop_lock = threading.Lock()

DEFAULT_LIBRARY_LOG_LEVELS: Dict[str, str] = {
    "aiohttp": "WARNING",
    "PIL": "WARNING",
}


def _resolve_log_level(level_name: object, default: int = logging.INFO) -> int:
    """将日志级别名称解析为标准 logging 数值。"""
    return getattr(logging, str(level_name).upper(), default)


def get_file_handler():
    """获取文件handler单例"""
    global _file_handler
    if _file_handler is None:
        # 确保日志目录存在
        LOG_DIR.mkdir(parents=True, exist_ok=True)

        # 检查现有handler，避免重复创建
        root_logger = logging.getLogger()
        for handler in root_logger.handlers:
            if isinstance(handler, TimestampedFileHandler):
                _file_handler = handler
                return _file_handler

        # 使用基于时间戳的handler，简单的轮转份数限制
        _file_handler = TimestampedFileHandler(
            log_dir=LOG_DIR,
            max_bytes=max(1024, int(LOG_CONFIG.get("log_file_max_bytes", 5 * 1024 * 1024) or 5 * 1024 * 1024)),
            backup_count=max(1, int(LOG_CONFIG.get("max_log_files", 30) or 30)),
            encoding="utf-8",
        )
        # 设置文件handler的日志级别
        file_level = LOG_CONFIG.get("file_log_level", LOG_CONFIG.get("log_level", "INFO"))
        _file_handler.setLevel(_resolve_log_level(file_level))
    return _file_handler


def get_console_handler():
    """获取控制台handler单例"""
    global _console_handler
    if _console_handler is None:
        _console_handler = logging.StreamHandler()
        # 设置控制台handler的日志级别
        console_level = LOG_CONFIG.get("console_log_level", LOG_CONFIG.get("log_level", "INFO"))
        _console_handler.setLevel(_resolve_log_level(console_level))
    return _console_handler


@contextmanager
def redirect_console_logs(stream: TextIO) -> Iterator[None]:
    """临时把主控制台日志接到可安全重绘的输出流。"""

    handler = get_console_handler()
    original_stream = handler.stream
    handler.setStream(stream)
    try:
        yield
    finally:
        handler.setStream(original_stream)


def get_ws_handler():
    """获取 WebSocket handler 单例"""
    global _ws_handler
    if _ws_handler is None:
        _ws_handler = WebSocketLogHandler()
        # WebSocket handler 推送所有级别的日志
        _ws_handler.setLevel(logging.DEBUG)
    return _ws_handler


def bind_ws_http_loop(loop: asyncio.AbstractEventLoop) -> None:
    """将 WebSocket 日志广播绑定到 HTTP 专用事件循环。"""
    global _ws_http_loop
    with _ws_http_loop_lock:
        _ws_http_loop = loop
        handler = _ws_handler
    if handler is not None:
        handler.set_loop(loop)


async def unbind_ws_http_loop(loop: asyncio.AbstractEventLoop) -> None:
    """在 HTTP 专用循环退出前解绑并停止 WebSocket 日志消费者。"""
    global _ws_http_loop
    with _ws_http_loop_lock:
        if _ws_http_loop is loop:
            _ws_http_loop = None
        handler = _ws_handler
    if handler is not None and handler.loop is loop:
        await handler.stop()


def initialize_ws_handler(loop):
    """初始化 WebSocket handler 的事件循环

    Args:
        loop: asyncio 事件循环
    """
    handler = get_ws_handler()
    with _ws_http_loop_lock:
        http_loop = _ws_http_loop
    target_loop = http_loop if http_loop is not None and not http_loop.is_closed() else loop
    handler.set_loop(target_loop)

    # 添加到根日志记录器
    root_logger = logging.getLogger()
    if handler not in root_logger.handlers:
        root_logger.addHandler(handler)
        get_logger("logger").debug("WebSocket 日志推送已启用")


class TimestampedFileHandler(logging.Handler):
    """基于时间戳的文件处理器，简单的轮转份数限制"""

    def __init__(self, log_dir, max_bytes=5 * 1024 * 1024, backup_count=30, encoding="utf-8"):
        super().__init__()
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(exist_ok=True)
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.encoding = encoding
        self._lock = threading.Lock()

        # 当前活跃的日志文件
        self.current_file = None
        self.current_stream = None
        self._init_current_file()

    def _next_log_file_path(self) -> Path:
        """生成不与当前文件或同秒已存在文件冲突的日志文件路径。"""
        now = datetime.now()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        candidate = self.log_dir / f"app_{timestamp}.log.jsonl"
        if candidate != self.current_file and not candidate.exists():
            return candidate

        micro_timestamp = f"{timestamp}_{now.microsecond:06d}"
        seq = 0
        while True:
            suffix = "" if seq == 0 else f"_{seq:04d}"
            candidate = self.log_dir / f"app_{micro_timestamp}{suffix}.log.jsonl"
            if candidate != self.current_file and not candidate.exists():
                return candidate
            seq += 1

    def _init_current_file(self):
        """初始化当前日志文件"""
        self.current_file = self._next_log_file_path()
        self.current_stream = open(self.current_file, "a", encoding=self.encoding)
        # 追加模式下流位置就是文件已有字节数；后续由 emit 累加写入量，
        # 避免每条日志都去文件系统确认一次大小。
        self._written_bytes = self.current_stream.tell()

    def _should_rollover(self):
        """检查是否需要轮转"""
        return self._written_bytes >= self.max_bytes

    def _do_rollover(self):
        """执行轮转：关闭当前文件，创建新文件"""
        if self.current_stream:
            self.current_stream.close()
            self.current_stream = None

        # 清理旧文件
        self._cleanup_old_files()

        # 创建新文件
        self._init_current_file()

    def _cleanup_old_files(self):
        """清理旧的日志文件，保留指定数量"""
        try:
            # 获取所有日志文件
            log_files = list(self.log_dir.glob("app_*.log.jsonl"))

            # 按修改时间排序，同时间按文件名倒序确保同秒轮转文件稳定排序
            log_files.sort(key=lambda f: (f.stat().st_mtime_ns, f.name), reverse=True)

            # 删除超出数量限制的文件
            for old_file in log_files[self.backup_count :]:
                try:
                    old_file.unlink()
                    print(f"[日志清理] 删除旧文件: {old_file.name}")
                except Exception as e:
                    print(f"[日志清理] 删除失败 {old_file}: {e}")

        except Exception as e:
            print(f"[日志清理] 清理过程出错: {e}")

    def emit(self, record):
        """发出日志记录"""
        try:
            with self._lock:
                # 检查是否需要轮转
                if self._should_rollover():
                    self._do_rollover()

                # 写入日志。普通日志留在缓冲区，WARNING 及以上立即落盘。
                if self.current_stream:
                    msg = self.format(record)
                    payload = msg + "\n"
                    self.current_stream.write(payload)
                    self._written_bytes += len(payload.encode(self.encoding))
                    if record.levelno >= logging.WARNING:
                        self.current_stream.flush()

        except Exception:
            self.handleError(record)

    def close(self):
        """关闭处理器"""
        with self._lock:
            if self.current_stream:
                self.current_stream.close()
                self.current_stream = None
        super().close()


def _has_log_subscribers() -> bool:
    """日志 WebSocket 尚未加载或没有订阅者时，跳过推送。"""
    manager_module = sys.modules.get("src.webui.routers.websocket.manager")
    if manager_module is None:
        return False
    # 循环导入时 manager 模块已进 sys.modules 但模块级单例尚未创建，此时必然没有订阅者。
    websocket_manager = getattr(manager_module, "websocket_manager", None)
    return websocket_manager is not None and websocket_manager.has_log_subscribers()


async def stop_ws_broadcasts() -> None:
    """停止接收日志广播，取消并收齐已创建的任务，早于事件循环关闭。"""
    if _ws_handler is not None:
        await _ws_handler.stop()


class WebSocketLogHandler(logging.Handler):
    """WebSocket 日志处理器 - 通过有界队列向 HTTP 循环单消费者批量推送日志"""

    _log_counter = 0  # 类级别计数器,确保 ID 唯一性
    _MAX_QUEUE_SIZE = 2048
    _BATCH_SIZE = 64

    def __init__(self, loop=None):
        super().__init__()
        self.loop = loop
        self._initialized = False
        self._queue_lock = threading.Lock()
        self._pending_logs: Deque[Dict[str, Any]] = deque(maxlen=self._MAX_QUEUE_SIZE)
        self._flush_scheduled = False
        self._consumer_task: Optional[asyncio.Task[None]] = None

    def set_loop(self, loop):
        """设置用于单消费者批刷日志的事件循环。"""
        old_loop: Optional[asyncio.AbstractEventLoop] = None
        old_task: Optional[asyncio.Task[None]] = None
        should_wake = False
        with self._queue_lock:
            if self.loop is loop and self._initialized:
                return
            old_loop = self.loop
            old_task = self._consumer_task
            self._consumer_task = None
            self._flush_scheduled = False
            self.loop = loop
            self._initialized = True
            if self._pending_logs and loop is not None and not loop.is_closed() and loop.is_running():
                self._flush_scheduled = True
                should_wake = True

        if old_task is not None and not old_task.done() and old_loop is not None and not old_loop.is_closed():
            try:
                if old_loop.is_running():
                    old_loop.call_soon_threadsafe(old_task.cancel)
                else:
                    old_task.cancel()
            except RuntimeError:
                pass

        if should_wake and loop is not None:
            try:
                loop.call_soon_threadsafe(self._start_or_wake_consumer, loop)
            except Exception:
                with self._queue_lock:
                    if self.loop is loop and self._consumer_task is None:
                        self._flush_scheduled = False

    def _on_consumer_done(self, task: asyncio.Task[None]) -> None:
        """消费日志消费者任务结果，若仍有积压日志则按需续调。"""
        reschedule_loop: Optional[asyncio.AbstractEventLoop] = None
        with self._queue_lock:
            if self._consumer_task is task:
                self._consumer_task = None
                self._flush_scheduled = False
            if (
                self._consumer_task is None
                and self._pending_logs
                and self._initialized
                and self.loop is not None
                and not self.loop.is_closed()
                and self.loop.is_running()
                and not self._flush_scheduled
            ):
                self._flush_scheduled = True
                reschedule_loop = self.loop

        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

        if reschedule_loop is not None:
            try:
                reschedule_loop.call_soon_threadsafe(self._start_or_wake_consumer, reschedule_loop)
            except Exception:
                with self._queue_lock:
                    if self.loop is reschedule_loop and self._consumer_task is None:
                        self._flush_scheduled = False

    def _start_or_wake_consumer(self, target_loop: asyncio.AbstractEventLoop) -> None:
        """在目标事件循环内确保单消费者任务运行。"""
        with self._queue_lock:
            if (
                not self._initialized
                or self.loop is not target_loop
                or target_loop.is_closed()
                or not self._pending_logs
            ):
                self._flush_scheduled = False
                return
            if self._consumer_task is not None and not self._consumer_task.done():
                return

            coro = self._consume_logs(target_loop)
            try:
                task = target_loop.create_task(coro)
            except Exception:
                coro.close()
                self._flush_scheduled = False
                return
            self._consumer_task = task
            task.add_done_callback(self._on_consumer_done)

    async def _flush_batch(self, batch: List[Dict[str, Any]]) -> None:
        """在目标事件循环内批量广播一组日志。"""
        if not batch or not _has_log_subscribers():
            return
        from src.webui.logs_ws import broadcast_log

        for log_data in batch:
            if not _has_log_subscribers():
                break
            try:
                await broadcast_log(log_data)
            except Exception:
                pass

    async def _consume_logs(self, target_loop: asyncio.AbstractEventLoop) -> None:
        """单消费者按批从有界队列取日志并刷入 WebSocket。"""
        current_task = asyncio.current_task()
        try:
            while True:
                if not _has_log_subscribers():
                    with self._queue_lock:
                        self._pending_logs.clear()
                        self._flush_scheduled = False
                        if self._consumer_task is current_task:
                            self._consumer_task = None
                    return

                with self._queue_lock:
                    if not self._initialized or self.loop is not target_loop:
                        self._flush_scheduled = False
                        if self._consumer_task is current_task:
                            self._consumer_task = None
                        return
                    if not self._pending_logs:
                        self._flush_scheduled = False
                        if self._consumer_task is current_task:
                            self._consumer_task = None
                        return
                    batch: List[Dict[str, Any]] = []
                    for _ in range(self._BATCH_SIZE):
                        if not self._pending_logs:
                            break
                        batch.append(self._pending_logs.popleft())

                await self._flush_batch(batch)
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        finally:
            with self._queue_lock:
                if self._consumer_task is current_task:
                    self._consumer_task = None
                    self._flush_scheduled = False

    def emit(self, record):
        """发送日志到有界队列并唤醒 HTTP 循环单消费者"""
        try:
            if not _has_log_subscribers():
                return
            target_loop = self.loop
            if not self._initialized or target_loop is None:
                return
            if target_loop.is_closed() or not target_loop.is_running():
                return

            event_dict = record.msg if isinstance(record.msg, dict) else None
            if event_dict is not None:
                message = event_dict.get("event", "")
                module_name = (
                    event_dict.get("logger_name")
                    or event_dict.get("logger")
                    or event_dict.get("module")
                    or record.name
                )
                level_name = str(event_dict.get("level") or record.levelname).upper()
            else:
                message = record.getMessage()
                module_name = record.name
                level_name = record.levelname

            with self._queue_lock:
                if not self._initialized or self.loop is not target_loop:
                    return
                # 生成唯一 ID: 时间戳毫秒 + 自增计数器
                WebSocketLogHandler._log_counter += 1
                log_id = f"{int(record.created * 1000)}_{WebSocketLogHandler._log_counter}"

                # 直接使用结构化事件，避免 JSON 渲染后再解析回来。
                log_data = {
                    "id": log_id,
                    "timestamp": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                    "level": level_name,
                    "module": module_name,
                    "moduleDisplayName": MODULE_ALIASES.get(module_name, module_name),
                    "message": message,
                }
                self._pending_logs.append(log_data)
                should_schedule = not self._flush_scheduled
                if should_schedule:
                    self._flush_scheduled = True

            # 仅在空闲态切换为活跃态时唤醒目标循环一次，避免每条日志都投递回调
            if should_schedule:
                try:
                    target_loop.call_soon_threadsafe(self._start_or_wake_consumer, target_loop)
                except Exception:
                    with self._queue_lock:
                        if self.loop is target_loop and self._consumer_task is None:
                            self._flush_scheduled = False

        except Exception:
            # 不要让 WebSocket 错误影响日志系统
            self.handleError(record)

    async def stop(self) -> None:
        """在所属事件循环中关闭调度入口，并等待单消费者任务取消完成。"""
        with self._queue_lock:
            target_loop = self.loop
            task = self._consumer_task
            self._initialized = False
            self.loop = None
            self._flush_scheduled = False
            self._pending_logs.clear()
            if target_loop is None:
                self._consumer_task = None
        if task is None or task.done():
            return

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if target_loop is None or target_loop is current_loop:
            with self._queue_lock:
                if self._consumer_task is task:
                    self._consumer_task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            return

        if target_loop.is_closed() or not target_loop.is_running():
            return

        async def _cancel_and_wait() -> None:
            with self._queue_lock:
                if self._consumer_task is task:
                    self._consumer_task = None
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

        try:
            future = asyncio.run_coroutine_threadsafe(_cancel_and_wait(), target_loop)
            await asyncio.wrap_future(future)
        except (RuntimeError, asyncio.CancelledError):
            pass

    def close(self):
        """关闭 WebSocket 日志推送。"""
        with self._queue_lock:
            target_loop = self.loop
            task = self._consumer_task
            self._initialized = False
            self.loop = None
            self._consumer_task = None
            self._flush_scheduled = False
            self._pending_logs.clear()
        if task is not None and not task.done() and target_loop is not None and not target_loop.is_closed():
            try:
                if target_loop.is_running():
                    target_loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
            except RuntimeError:
                pass
        super().close()


# 旧的轮转文件处理器已移除，现在使用基于时间戳的处理器


def close_handlers():
    """安全关闭所有handler"""
    global _file_handler, _console_handler, _ws_handler

    if _file_handler:
        _file_handler.close()
        _file_handler = None

    if _console_handler:
        _console_handler.close()
        _console_handler = None

    if _ws_handler:
        _ws_handler.close()
        _ws_handler = None


# 读取日志配置
def load_log_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """从配置文件加载日志设置；仅在配置文件不存在时回退默认配置。"""
    resolved_path = LOG_CONFIG_PATH if config_path is None else config_path
    default_config: Dict[str, Any] = {
        "date_style": "m-d H:i:s",
        "log_level_style": "lite",
        "color_text": "full",
        "log_level": "INFO",  # 全局日志级别（向下兼容）
        "console_log_level": "INFO",  # 控制台日志级别
        "file_log_level": "DEBUG",  # 文件日志级别
        "log_file_max_bytes": 5 * 1024 * 1024,  # 单个日志文件最大大小
        "max_log_files": 30,  # 最多保留的日志文件数量
        "log_cleanup_days": 30,  # 日志保留天数
        "suppress_libraries": [
            "faiss",
            "httpx",
            "httpx2",
            "urllib3",
            "asyncio",
            "websockets",
            "httpcore",
            "httpcore2",
            "requests",
            "sqlalchemy",
            "openai",
            "uvicorn",
            "jieba",
        ],
        "library_log_levels": DEFAULT_LIBRARY_LOG_LEVELS.copy(),
    }

    try:
        with open(resolved_path, "r", encoding="utf-8") as f:
            config = tomlkit.load(f)
    except FileNotFoundError:
        return default_config

    from src.config.shared_settings import merge_retention

    return dict(merge_retention(config).get("log", default_config))


LOG_CONFIG = load_log_config()


def get_library_log_levels() -> dict[str, str]:
    """获取第三方库日志级别，并补齐内置噪声库的默认限制。"""
    library_log_levels = DEFAULT_LIBRARY_LOG_LEVELS.copy()
    configured_levels = LOG_CONFIG.get("library_log_levels", {})
    if hasattr(configured_levels, "items"):
        library_log_levels.update(dict(configured_levels.items()))
    return library_log_levels


def get_timestamp_format():
    """将配置中的日期格式转换为Python格式"""
    date_style = LOG_CONFIG.get("date_style", "Y-m-d H:i:s")
    # 转换PHP风格的日期格式到Python格式
    format_map = {
        "Y": "%Y",  # 4位年份
        "m": "%m",  # 月份（01-12）
        "d": "%d",  # 日期（01-31）
        "H": "%H",  # 小时（00-23）
        "i": "%M",  # 分钟（00-59）
        "s": "%S",  # 秒数（00-59）
    }

    python_format = date_style
    for php_char, python_char in format_map.items():
        python_format = python_format.replace(php_char, python_char)

    return python_format


def configure_third_party_loggers():
    """配置第三方库的日志级别"""
    # 设置根logger级别为所有handler中最低的级别，确保所有日志都能被捕获
    console_level = LOG_CONFIG.get("console_log_level", LOG_CONFIG.get("log_level", "INFO"))
    file_level = LOG_CONFIG.get("file_log_level", LOG_CONFIG.get("log_level", "INFO"))

    # 获取最低级别（DEBUG < INFO < WARNING < ERROR < CRITICAL）
    console_level_num = _resolve_log_level(console_level)
    file_level_num = _resolve_log_level(file_level)
    min_level = min(console_level_num, file_level_num)

    root_logger = logging.getLogger()
    root_logger.setLevel(min_level)

    # 完全屏蔽的库
    suppress_libraries = LOG_CONFIG.get("suppress_libraries", [])
    for lib_name in suppress_libraries:
        lib_logger = logging.getLogger(lib_name)
        lib_logger.setLevel(logging.CRITICAL + 1)  # 设置为比CRITICAL更高的级别，基本屏蔽所有日志
        lib_logger.propagate = False  # 阻止向上传播

    # 设置特定级别的库
    library_log_levels = get_library_log_levels()
    for lib_name, level_name in library_log_levels.items():
        lib_logger = logging.getLogger(lib_name)
        level = _resolve_log_level(level_name, logging.WARNING)
        lib_logger.setLevel(level)


def adopt_library_logger(logger_name: str, handler_names: Optional[set[str]] = None):
    """移除第三方库自带 handler，让日志统一走根 logger。"""
    logger_obj = logging.getLogger(logger_name)

    for handler in logger_obj.handlers[:]:
        handler_name = getattr(handler, "name", "")
        if handler_names is not None and handler_name not in handler_names:
            continue

        if hasattr(handler, "close"):
            handler.close()
        logger_obj.removeHandler(handler)

    logger_obj.propagate = True


def normalize_embedded_event_dict(logger, method_name, event_dict):
    """将嵌套在 event 字段中的结构化日志还原为可读文本。"""
    record = event_dict.get("_record")
    if record is not None and isinstance(getattr(record, "msg", None), dict):
        embedded_event = record.msg
    else:
        embedded_event = event_dict.get("event")

    if not isinstance(embedded_event, dict):
        return event_dict

    event_text = embedded_event.get("event")
    if event_text is not None:
        event_dict["event"] = event_text
    else:
        event_dict["event"] = str(embedded_event)

    for field_name in ("logger_name", "module", "lineno", "pathname"):
        if field_name not in event_dict and field_name in embedded_event:
            event_dict[field_name] = embedded_event[field_name]

    for key, value in embedded_event.items():
        if key in {"event", "level", "timestamp", "logger_name", "module", "lineno", "pathname"}:
            continue
        if key not in event_dict:
            event_dict[key] = value

    return event_dict


@lru_cache(maxsize=512)
def _cached_module_path(pathname: str) -> Optional[str]:
    """缓存 pathname 到模块路径的转换；无法相对项目根定位时返回 None。"""
    try:
        pathname_path = Path(pathname).resolve()
        rel_path = pathname_path.relative_to(PROJECT_ROOT)
        module_path = str(rel_path).replace("\\", ".").replace("/", ".")
        if module_path.endswith(".py"):
            module_path = module_path[:-3]
        return module_path
    except Exception:
        return None


def convert_pathname_to_module(logger, method_name, event_dict):
    # sourcery skip: extract-method, use-string-remove-affix
    """将 pathname 转换为模块风格的路径"""
    if "logger_name" in event_dict and event_dict["logger_name"] == "maim_message":
        if "pathname" in event_dict:
            del event_dict["pathname"]
            event_dict["module"] = "maim_message"
        return event_dict
    if "pathname" in event_dict:
        pathname = event_dict["pathname"]
        module_path = _cached_module_path(pathname)
        if module_path is not None:
            event_dict["module"] = module_path
            del event_dict["pathname"]
        else:
            # 如果转换失败，删除 pathname 但保留原始的 module（如果有的话）
            del event_dict["pathname"]
            # 如果没有 module 字段，使用文件名作为备选
            if "module" not in event_dict:
                event_dict["module"] = Path(pathname).stem

    return event_dict


class ModuleColoredConsoleRenderer:
    """自定义控制台渲染器，为不同模块提供不同颜色"""

    def __init__(self, colors: bool = True, config: Optional[Dict[str, Any]] = None):
        self._base_colors = colors
        # 日志级别颜色
        self._level_colors = {
            "debug": "\033[38;5;208m",  # 橙色
            "info": "\033[38;5;117m",  # 天蓝色
            "success": "\033[32m",  # 绿色
            "warning": "\033[33m",  # 黄色
            "error": "\033[31m",  # 红色
            "critical": "\033[35m",  # 紫色
        }
        self._config: Dict[str, Any] = {}
        self._colors = colors
        self._enable_module_colors = True
        self._enable_level_colors = False
        self._enable_full_content_colors = False
        self.apply_config(LOG_CONFIG if config is None else config)

    def apply_config(self, config: Dict[str, Any]) -> None:
        """同步更新渲染器的日志样式与着色策略。"""
        self._config = config
        color_text = self._config.get("color_text", "title")
        if color_text == "none":
            self._colors = False
            self._enable_module_colors = False
            self._enable_level_colors = False
            self._enable_full_content_colors = False
        elif color_text == "full":
            self._colors = self._base_colors
            self._enable_module_colors = True
            self._enable_level_colors = True
            self._enable_full_content_colors = True
        else:
            self._colors = self._base_colors
            self._enable_module_colors = True
            self._enable_level_colors = False
            self._enable_full_content_colors = False

    def __call__(self, logger, method_name, event_dict):
        # sourcery skip: merge-duplicate-blocks
        """渲染日志消息"""
        # 获取基本信息
        timestamp = event_dict.get("timestamp", "")
        level = event_dict.get("level", "info")
        logger_name = event_dict.get("logger_name") or event_dict.get("logger", "")
        event = event_dict.get("event", "")

        # 构建输出
        parts = []

        # 日志级别样式配置
        log_level_style = self._config.get("log_level_style", "lite")
        level_color = self._level_colors.get(level.lower(), "") if self._colors else ""

        # 时间戳（lite模式下按级别着色）
        if timestamp:
            if log_level_style == "lite" and level_color:
                timestamp_part = f"{level_color}{timestamp}{RESET_COLOR}"
            else:
                timestamp_part = timestamp
            parts.append(timestamp_part)

        # 日志级别显示（根据配置样式）
        if log_level_style == "full":
            # 显示完整级别名并着色
            level_text = level.upper()
            if level_color:
                level_part = f"{level_color}[{level_text:>8}]{RESET_COLOR}"
            else:
                level_part = f"[{level_text:>8}]"
            parts.append(level_part)

        elif log_level_style == "compact":
            # 只显示首字母并着色
            level_text = level.upper()[0]
            if level_color:
                level_part = f"{level_color}[{level_text:>8}]{RESET_COLOR}"
            else:
                level_part = f"[{level_text:>8}]"
            parts.append(level_part)

        # lite模式不显示级别，只给时间戳着色

        # 获取模块颜色，用于full模式下的整体着色
        module_color = ""
        if self._colors and self._enable_module_colors and logger_name:
            module_color = MODULE_COLORS.get(logger_name, "")

        # 模块名称（带颜色和别名支持）
        if logger_name:
            # 获取别名，如果没有别名则使用原名称
            display_name = MODULE_ALIASES.get(logger_name, logger_name)

            if self._colors and self._enable_module_colors:
                if module_color:
                    module_part = f"{module_color}[{display_name}]{RESET_COLOR}"
                else:
                    module_part = f"[{display_name}]"
            else:
                module_part = f"[{display_name}]"
            parts.append(module_part)

        # 消息内容（确保转换为字符串）
        event_content = ""
        if isinstance(event, str):
            event_content = event
        elif isinstance(event, dict):
            # 如果是字典，格式化为可读字符串
            try:
                event_content = json.dumps(event, ensure_ascii=False, indent=None)
            except (TypeError, ValueError):
                event_content = str(event)
        else:
            # 其他类型直接转换为字符串
            event_content = str(event)

        # 在full模式下为消息内容着色
        if self._colors and self._enable_full_content_colors and module_color:
            event_content = f"{module_color}{event_content}{RESET_COLOR}"

        parts.append(event_content)

        # 处理其他字段
        extras = []
        for key, value in event_dict.items():
            if key not in (
                "timestamp",
                "level",
                "logger_name",
                "logger",
                "event",
                "module",
                "lineno",
                "pathname",
                "exception",
            ):
                # 确保值也转换为字符串
                if isinstance(value, (dict, list)):
                    try:
                        value_str = json.dumps(value, ensure_ascii=False, indent=None)
                    except (TypeError, ValueError):
                        value_str = str(value)
                else:
                    value_str = str(value)

                # 在full模式下为额外字段着色
                extra_field = f"{key}={value_str}"
                if self._colors and self._enable_full_content_colors and module_color:
                    extra_field = f"{module_color}{extra_field}{RESET_COLOR}"

                extras.append(extra_field)

        if extras:
            parts.append(" ".join(extras))

        rendered_message = " ".join(parts)
        exception_text = event_dict.get("exception")
        if exception_text:
            return f"{rendered_message}\n{exception_text}"

        return rendered_message


def configure_structlog():
    """配置structlog"""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.add_log_level,
            structlog.processors.CallsiteParameterAdder(
                parameters=[
                    structlog.processors.CallsiteParameter.PATHNAME,
                    structlog.processors.CallsiteParameter.LINENO,
                ]
            ),
            convert_pathname_to_module,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.set_exc_info,
            structlog.processors.format_exc_info,
            structlog.processors.TimeStamper(fmt=get_timestamp_format(), utc=False),
            # 根据输出类型选择不同的渲染器
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


_console_renderer = ModuleColoredConsoleRenderer(colors=True)

# 为文件输出配置JSON格式
file_formatter = structlog.stdlib.ProcessorFormatter(
    processor=structlog.processors.JSONRenderer(ensure_ascii=False),
    foreign_pre_chain=[
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        normalize_embedded_event_dict,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.CallsiteParameterAdder(
            parameters=[structlog.processors.CallsiteParameter.PATHNAME, structlog.processors.CallsiteParameter.LINENO]
        ),
        convert_pathname_to_module,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ],
)


def _build_console_formatter() -> structlog.stdlib.ProcessorFormatter:
    """按当前配置构造控制台格式化器，共享同一个渲染器实例。"""
    return structlog.stdlib.ProcessorFormatter(
        processor=_console_renderer,
        foreign_pre_chain=[
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            normalize_embedded_event_dict,
            convert_pathname_to_module,
            structlog.processors.TimeStamper(fmt=get_timestamp_format(), utc=False),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
        ],
    )


console_formatter = _build_console_formatter()
file_handler = get_file_handler()
console_handler = get_console_handler()


def _apply_logging_config() -> None:
    """单次应用当前 LOG_CONFIG，刷新 structlog、已有 handler 级别与控制台渲染配置。"""
    global console_formatter, file_handler, console_handler

    _console_renderer.apply_config(LOG_CONFIG)
    console_formatter = _build_console_formatter()
    configure_structlog()

    file_handler = get_file_handler()
    console_handler = get_console_handler()

    file_level = LOG_CONFIG.get("file_log_level", LOG_CONFIG.get("log_level", "INFO"))
    console_level = LOG_CONFIG.get("console_log_level", LOG_CONFIG.get("log_level", "INFO"))
    file_handler.setLevel(_resolve_log_level(file_level))
    file_handler.setFormatter(file_formatter)
    with file_handler._lock:
        file_handler.max_bytes = max(1024, int(LOG_CONFIG.get("log_file_max_bytes", 5 * 1024 * 1024) or 5 * 1024 * 1024))
        file_handler.backup_count = max(1, int(LOG_CONFIG.get("max_log_files", 30) or 30))

    console_handler.setLevel(_resolve_log_level(console_level))
    console_handler.setFormatter(console_formatter)

    root_logger = logging.getLogger()
    if file_handler not in root_logger.handlers:
        root_logger.addHandler(file_handler)
    if console_handler not in root_logger.handlers:
        root_logger.addHandler(console_handler)

    # maim_message 导入时会给同名 stdlib logger 挂默认 handler，这里统一收口。
    adopt_library_logger("maim_message", handler_names={"maim_message_default_handler"})
    configure_third_party_loggers()


# 模块导入期单次完成基础日志配置，确保测试/脚本直接 get_logger() 即可输出
_apply_logging_config()

raw_logger: structlog.stdlib.BoundLogger = structlog.get_logger()

binds: dict[str, Callable] = {}


def get_logger(name: Optional[str]) -> structlog.stdlib.BoundLogger:
    """获取logger实例，支持按名称绑定"""
    if name is None:
        return raw_logger
    if name == "maim_message":
        adopt_library_logger(name, handler_names={"maim_message_default_handler"})
    logger = binds.get(name)  # type: ignore
    if logger is None:
        logger: structlog.stdlib.BoundLogger = structlog.get_logger(name).bind(logger_name=name)
        binds[name] = logger
    return logger


def initialize_logging(verbose: bool = True):
    """手动初始化日志系统，确保所有logger都使用正确的配置

    在应用程序的早期调用此函数，确保所有模块都使用统一的日志配置

    Args:
        verbose: 是否输出详细的初始化信息。默认为 True。
                 在 Runner 进程中可以设置为 False 以避免重复的初始化日志。
    """
    global _logging_initialized

    # 防止重复初始化（在同一进程内）
    if _logging_initialized:
        return

    _logging_initialized = True

    loaded_config = load_log_config()
    LOG_CONFIG.clear()
    LOG_CONFIG.update(loaded_config)
    _apply_logging_config()

    # 启动日志清理任务
    start_log_cleanup_task()

    # 只在 verbose=True 时输出详细的初始化信息
    if verbose:
        logger = get_logger("logger")
        console_level = LOG_CONFIG.get("console_log_level", LOG_CONFIG.get("log_level", "INFO"))
        file_level = LOG_CONFIG.get("file_log_level", LOG_CONFIG.get("log_level", "INFO"))
        max_log_files = max(1, int(LOG_CONFIG.get("max_log_files", 30) or 30))
        log_cleanup_days = max(1, int(LOG_CONFIG.get("log_cleanup_days", 30) or 30))
        logger.info(
            f"日志系统已初始化：控制台={console_level}，文件={file_level}，"
            f"轮转={max_log_files}个文件，清理={log_cleanup_days}天前"
        )


def apply_log_retention(policy: dict) -> None:
    """配置热加载时同步日志轮转参数，清理线程下一轮使用新保留天数。"""
    LOG_CONFIG.update(policy)
    if _file_handler is not None:
        with _file_handler._lock:
            _file_handler.max_bytes = policy["log_file_max_bytes"]
            _file_handler.backup_count = policy["max_log_files"]


def cleanup_old_logs():
    """清理过期的日志文件"""
    try:
        cleanup_days = max(1, int(LOG_CONFIG.get("log_cleanup_days", 30) or 30))
        cutoff_date = datetime.now() - timedelta(days=cleanup_days)
        deleted_count = 0
        deleted_size = 0

        # 遍历日志目录
        for log_file in LOG_DIR.glob("*.log*"):
            try:
                file_time = datetime.fromtimestamp(log_file.stat().st_mtime)
                if file_time < cutoff_date:
                    file_size = log_file.stat().st_size
                    log_file.unlink()
                    deleted_count += 1
                    deleted_size += file_size
            except Exception as e:
                logger = get_logger("logger")
                logger.warning(f"清理日志文件 {log_file} 时出错: {e}")

        if deleted_count > 0:
            logger = get_logger("logger")
            logger.info(f"清理了 {deleted_count} 个过期日志文件，释放空间 {deleted_size / 1024 / 1024:.2f} MB")

    except Exception as e:
        logger = get_logger("logger")
        logger.error(f"清理旧日志文件时出错: {e}")


def start_log_cleanup_task():
    """启动日志清理任务"""
    global _cleanup_task_started

    # 防止重复启动清理任务
    if _cleanup_task_started:
        return

    _cleanup_task_started = True

    def cleanup_task():
        while True:
            cleanup_old_logs()
            time.sleep(24 * 60 * 60)  # 每24小时执行一次

    cleanup_thread = threading.Thread(target=cleanup_task, daemon=True)
    cleanup_thread.start()


def shutdown_logging():
    """优雅关闭日志系统，释放所有文件句柄"""
    # 先输出到控制台，避免日志系统关闭后无法输出
    print("[logger] 正在关闭日志系统...")

    # 关闭所有handler
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        if hasattr(handler, "close"):
            handler.close()
        root_logger.removeHandler(handler)

    # 关闭全局handler
    close_handlers()

    # 关闭所有其他logger的handler
    logger_dict = logging.getLogger().manager.loggerDict
    for _name, logger_obj in logger_dict.items():
        if isinstance(logger_obj, logging.Logger):
            for handler in logger_obj.handlers[:]:
                if hasattr(handler, "close"):
                    handler.close()
                logger_obj.removeHandler(handler)

    # 使用 print 而不是 logger，因为 logger 已经关闭
    print("[logger] 日志系统已关闭")
