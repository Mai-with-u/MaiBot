"""外部 Agent 回传文件：把工作目录文件、data URI 或公开 HTTP(S) 文件登记到目标聊天。

登记完成后文件不会自动发送到目标聊天，由聊天 Planner 通过 files_send 决定是否交付。

工作目录路径会由宿主代表 Agent 读取，因此要求能按句柄确认归属：需要可用的
`/proc/self/fd`（Linux）。无法确认时一律拒绝，Agent 可改用 data URI 或公开
HTTP(S) 链接回传。
"""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Dict, IO, List, Optional, Sequence, Tuple, TypeVar
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError

import asyncio
import base64
import contextlib
import mimetypes
import os
import re
import stat
import sys
import threading
import time
import unicodedata

from src.common.logger import get_logger
from src.files.network import download_chunks, validate_url
from src.files.service import FileService, disk_call, get_file_service
from src.files.store import FileBusyError, FileStore

if TYPE_CHECKING:
    from .service import AgentService

logger = get_logger("agent.files")

_T = TypeVar("_T")

MAX_INBOUND_FILES = 8
MAX_FILENAME_LENGTH = 120
MAX_URL_LENGTH = 8192
MAX_DATA_URI_HEADER_CHARS = 1024
_MAX_PREFIX_SCAN = 128
_CHUNK_SIZE = 256 * 1024
# data URI 单条与单次调用累计上限：MCP Streamable HTTP 请求体存在 4 MiB 硬上限，
# base64 膨胀约 4/3，把单条与单次调用合计均控制在 2 MiB（编码后约 2.67 MiB），
# 可避免单文件或多文件组合撞上 4 MiB 传输墙。
MAX_DATA_URI_BYTES = 2 * 1024 * 1024
MAX_TOTAL_DATA_URI_BYTES = 2 * 1024 * 1024
_INLINE_BUSY_RETRY_DELAYS = (0.05, 0.1)
_DEFERRED_REMOVE_INITIAL_DELAY = 0.2
_DEFERRED_REMOVE_MAX_DELAY = 5.0
_ASCII_WHITESPACE_DELETE = str.maketrans("", "", " \t\r\n\v\f")
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_MIME_TYPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$")


@dataclass
class _DeferredRemoval:
    store: Optional[FileStore]
    transfer_id: str = ""
    reason: str = ""
    delay: float = _DEFERRED_REMOVE_INITIAL_DELAY
    next_retry_at: float = 0.0


# 记录因并发读租约或暂时性错误未能立即删除的未交接附件，由与事件循环解耦的守护线程按条目退避重试。
_deferred_lock = threading.Lock()
_deferred_cond = threading.Condition(_deferred_lock)
_deferred_removals: Dict[str, _DeferredRemoval] = {}
_deferred_thread: Optional[threading.Thread] = None


def _format_size_limit(limit_bytes: int) -> str:
    if limit_bytes > 0 and limit_bytes % (1024 * 1024) == 0:
        return f"{limit_bytes // (1024 * 1024)} MiB"
    return f"{limit_bytes} B"


def _strip_forbidden_filename_chars(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) not in _FORBIDDEN_NAME_CATEGORIES)


def sanitize_filename(raw: Optional[str], fallback: str = "attachment.bin") -> str:
    """只保留安全的文件名本身：去目录层级、控制/双向格式字符，保留扩展名截断。"""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _strip_forbidden_filename_chars(name).strip()
    if not name or name in {".", ".."}:
        return fallback
    if len(name) > MAX_FILENAME_LENGTH:
        suffix = Path(name).suffix
        if 1 < len(suffix) <= 16 and len(suffix) < MAX_FILENAME_LENGTH:
            stem_budget = MAX_FILENAME_LENGTH - len(suffix)
            stem = name[: -len(suffix)][:stem_budget].rstrip()
            name = f"{stem}{suffix}" if stem else name[:MAX_FILENAME_LENGTH].strip()
        else:
            name = name[:MAX_FILENAME_LENGTH].strip()
    name = name.strip()
    if not name or name in {".", ".."}:
        return fallback
    return name


def _normalize_mime_type(raw: str) -> str:
    candidate = raw.strip()
    return candidate if _MIME_TYPE.fullmatch(candidate) else "application/octet-stream"


def _data_uri_limit_error(max_bytes: int, *, total_exceeded: bool = False) -> ValueError:
    if total_exceeded:
        return ValueError(
            f"单次传话的 data URI 总大小超过上限（{_format_size_limit(MAX_TOTAL_DATA_URI_BYTES)}），"
            "请改用工作目录路径或公开 HTTP(S) 链接"
        )
    if max_bytes < MAX_DATA_URI_BYTES:
        return ValueError(f"文件超过单文件上限（{_format_size_limit(max_bytes)}）")
    return ValueError(
        f"data URI 超过上限（{_format_size_limit(MAX_DATA_URI_BYTES)}），请改用工作目录路径或公开 HTTP(S) 链接"
    )


def _max_raw_data_uri_payload_chars(effective_max: int) -> int:
    max_b64_chars = ((effective_max + 2) // 3) * 4
    # 允许标准 76 列换行（CRLF 约 +3%）及少量首尾空白，拒绝巨型空白填充载荷。
    return max_b64_chars + max_b64_chars // 16 + 1024


def _find_non_whitespace_start(text: str) -> Optional[int]:
    """在固定前缀预算内定位首个非空白字符，避免对巨型空白串整段 strip()。"""
    limit = min(len(text), _MAX_PREFIX_SCAN)
    for idx in range(limit):
        if not text[idx].isspace():
            return idx
    if len(text) <= MAX_URL_LENGTH:
        for idx in range(limit, len(text)):
            if not text[idx].isspace():
                return idx
    return None


def _unquote_data_uri_name(raw_value: str) -> str:
    cleaned = raw_value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        cleaned = cleaned[1:-1]
    return unquote(cleaned)


def _decode_data_uri(
    reference: str,
    max_bytes: int,
    remaining_total_bytes: int,
) -> Tuple[bytes, str, str]:
    """解析 data:<mime>;name=<文件名>;base64,<载荷>，只接受 base64 编码并限制单条与累计大小。"""
    per_item_limit = min(max_bytes, MAX_DATA_URI_BYTES)
    effective_max = min(per_item_limit, remaining_total_bytes)
    if effective_max <= 0:
        raise _data_uri_limit_error(max_bytes, total_exceeded=True)

    start = _find_non_whitespace_start(reference)
    if start is None:
        raise ValueError("data URI 格式无效")

    max_b64_chars = ((effective_max + 2) // 3) * 4
    max_raw_payload_chars = _max_raw_data_uri_payload_chars(effective_max)
    # 在任何 strip/partition/split 之前先以 O(1) 拦截超长原始引用，避免内存放大。
    if len(reference) - start > MAX_DATA_URI_HEADER_CHARS + max_raw_payload_chars:
        raise _data_uri_limit_error(max_bytes, total_exceeded=remaining_total_bytes < per_item_limit)

    comma = reference.find(",", start, start + MAX_DATA_URI_HEADER_CHARS + 1)
    if comma == -1:
        raise ValueError("data URI 格式无效")
    header = reference[start:comma]
    if header[:5].lower() != "data:":
        raise ValueError("data URI 格式无效")
    if len(reference) - comma - 1 > max_raw_payload_chars:
        raise _data_uri_limit_error(max_bytes, total_exceeded=remaining_total_bytes < per_item_limit)

    parts = header[5:].split(";")
    mime_type = _normalize_mime_type(parts[0])
    name = ""
    base64_encoded = False
    for part in parts[1:]:
        token = part.strip()
        if not token:
            continue
        key, has_eq, value = token.partition("=")
        key_lower = key.strip().lower()
        if not has_eq:
            if key_lower == "base64":
                base64_encoded = True
            continue
        if key_lower == "base64":
            raise ValueError("data URI 只支持 base64 编码")
        if key_lower == "name":
            name = _unquote_data_uri_name(value)
    if not base64_encoded:
        raise ValueError("data URI 只支持 base64 编码")

    # 原始长度已确认有界，此时在线程中安全剥离首尾 Unicode 空白（含全角空格等）与内部 ASCII 空白。
    payload = reference[comma + 1 :].strip()
    compact = payload.translate(_ASCII_WHITESPACE_DELETE)
    if len(compact) > max_b64_chars:
        raise _data_uri_limit_error(max_bytes, total_exceeded=remaining_total_bytes < per_item_limit)
    if not compact:
        raise ValueError("data URI 的内容为空")
    try:
        data = base64.b64decode(compact, validate=True)
    except ValueError as exc:
        raise ValueError("data URI 的 base64 载荷无效") from exc
    if not data:
        raise ValueError("data URI 的内容为空")
    if len(data) > per_item_limit:
        raise _data_uri_limit_error(max_bytes, total_exceeded=False)
    if len(data) > remaining_total_bytes:
        raise _data_uri_limit_error(max_bytes, total_exceeded=True)
    return data, sanitize_filename(name), mime_type


def _opened_path(fd: int) -> Optional[Path]:
    """返回已打开句柄实际指向的内核规范路径；无法按句柄身份确认时返回 None。

    必须基于句柄而不是路径名复核，且身份校验后不再对路径字符串二次调用 resolve()，
    避免两次名称解析之间的 TOCTOU 竞态。
    """
    try:
        target = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None
    target_path = Path(target)
    if not target_path.is_absolute() or ".." in target_path.parts:
        return None
    try:
        opened = os.lstat(target)
    except OSError:
        # 已被删除或当前不可访问：无法确认归属。
        return None
    info = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
        return None
    return target_path


def _open_verified_workspace_file(
    service: "AgentService",
    reference: str,
    max_bytes: int,
) -> Tuple[IO[bytes], str, str]:
    """校验并以流式只读句柄打开工作目录内文件；校验与后续分块读取绑定在同一句柄上。

    先按路径名做一次工作区包含性预检（各平台一致拒绝明显越界路径，同时保留工作区内
    符号链接可用性）；随后在支持的 POSIX 平台上以非阻塞、不获取控制终端方式打开，
    先校验普通文件类型再按句柄确认真实归属与大小。
    """
    workspace = service.workspace.resolve()
    path = (workspace / Path(reference)).resolve()
    if not path.is_relative_to(workspace):
        raise ValueError("回传文件必须位于当前 Agent 工作目录内。")
    if sys.platform == "win32":
        raise ValueError(
            "无法按句柄确认回传文件归属（需要可用的 /proc/self/fd）；请改用 data URI 或公开 HTTP(S) 链接。"
        )

    def _safe_opener(file_path: str, flags: int) -> int:
        return os.open(file_path, flags | os.O_NONBLOCK | os.O_NOCTTY)

    handle = open(path, "rb", opener=_safe_opener)
    try:
        fd = handle.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("回传目标不是普通文件。")
        os.set_blocking(fd, True)
        opened = _opened_path(fd)
        if opened is None:
            raise ValueError(
                "无法按句柄确认回传文件归属（需要可用的 /proc/self/fd）；请改用 data URI 或公开 HTTP(S) 链接。"
            )
        if not opened.is_relative_to(workspace):
            raise ValueError("回传文件必须位于当前 Agent 工作目录内。")
        if info.st_size <= 0:
            raise ValueError("回传文件的内容为空")
        if info.st_size > max_bytes:
            raise ValueError(f"文件超过单文件上限（{_format_size_limit(max_bytes)}）")
        mime_type = _normalize_mime_type(mimetypes.guess_type(opened.name)[0] or "")
        return handle, sanitize_filename(opened.name), mime_type
    except BaseException:
        handle.close()
        raise


def _anyio_cancel_scope_factory() -> Optional[Any]:
    """若当前进程已加载 anyio，则取其 CancelScope 避免取消期间高频重派；不引入直接依赖。"""
    anyio_mod = sys.modules.get("anyio")
    cancel_scope = anyio_mod.__dict__.get("CancelScope") if anyio_mod is not None else None
    return cancel_scope if callable(cancel_scope) else None


async def _run_shielded(coro: Coroutine[Any, Any, _T]) -> _T:
    """在独立 Task 中执行收尾协程，屏蔽 anyio 与原生 asyncio 取消直到完成后再传播取消。"""
    work = asyncio.create_task(coro)
    cancel_scope = _anyio_cancel_scope_factory()
    shield_cm: contextlib.AbstractContextManager[Any] = (
        cancel_scope(shield=True) if cancel_scope is not None else contextlib.nullcontext()
    )
    cancelled = False
    try:
        with shield_cm:
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                cancelled = True
                while not work.done():
                    try:
                        await asyncio.shield(work)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if not work.cancelled():
                    work.exception()
                raise
    finally:
        if cancel_scope is not None and not cancelled:
            # 退出 anyio shield 后无论正常返回还是抛普通异常，都让出一次检查点以传播外部取消。
            await asyncio.sleep(0)


async def _sync_call(function: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """通过 disk_call 在线程池执行同步步骤；已取消时不启动新工作，途中取消时零自旋等待收尾。"""
    if _anyio_cancel_scope_factory() is not None:
        await asyncio.sleep(0)
    return await _run_shielded(disk_call(function, *args, **kwargs))


def _deferred_cleanup_worker() -> None:
    """独立守护线程消费者：按条目独立退避重试未交接附件的 fail/remove，与事件循环解耦。"""
    global _deferred_thread
    while True:
        with _deferred_cond:
            if not _deferred_removals:
                _deferred_thread = None
                _deferred_cond.notify_all()
                return
            now = time.monotonic()
            due: List[Tuple[str, Optional[FileStore], str, str]] = [
                (file_ref, entry.store, entry.transfer_id, entry.reason)
                for file_ref, entry in _deferred_removals.items()
                if entry.next_retry_at <= now
            ]
            if not due:
                next_due = min(entry.next_retry_at for entry in _deferred_removals.values())
                _deferred_cond.wait(timeout=max(0.0, next_due - now))
                continue

        for file_ref, store, transfer_id, reason in due:
            resolved_store = store
            remaining_transfer = transfer_id
            succeeded = False
            try:
                if resolved_store is None:
                    resolved_store = get_file_service().store
                if remaining_transfer:
                    resolved_store.fail(file_ref, remaining_transfer, reason)
                    remaining_transfer = ""
                try:
                    resolved_store.remove(file_ref)
                except FileNotFoundError:
                    # 仅 FileStore.remove 在记录不存在或已删除时抛 FileNotFoundError；
                    # get_file_service / store.fail 的 FileNotFoundError 按 OSError 继续退避重试。
                    pass
                succeeded = True
            except (FileBusyError, OSError):
                pass
            except Exception:  # noqa: BLE001
                logger.warning("延迟清理未交接附件遇到异常，将继续退避重试: file_ref=%s", file_ref, exc_info=True)

            with _deferred_cond:
                entry = _deferred_removals.get(file_ref)
                if entry is None:
                    continue
                if succeeded:
                    _deferred_removals.pop(file_ref, None)
                    continue
                if resolved_store is not None:
                    entry.store = resolved_store
                if not remaining_transfer:
                    entry.transfer_id = ""
                entry.delay = min(entry.delay * 2, _DEFERRED_REMOVE_MAX_DELAY)
                entry.next_retry_at = time.monotonic() + entry.delay


def _schedule_deferred_removal(
    store: Optional[FileStore],
    file_ref: str,
    *,
    transfer_id: str = "",
    reason: str = "",
) -> None:
    """线程安全地登记待清理附件；按条目独立调度，不打断已有条目的退避计时。"""
    global _deferred_thread
    now = time.monotonic()
    with _deferred_cond:
        existing = _deferred_removals.get(file_ref)
        if existing is not None:
            if store is not None and existing.store is None:
                existing.store = store
            if transfer_id and not existing.transfer_id:
                existing.transfer_id = transfer_id
                existing.reason = reason
        else:
            _deferred_removals[file_ref] = _DeferredRemoval(
                store=store,
                transfer_id=transfer_id,
                reason=reason,
                delay=_DEFERRED_REMOVE_INITIAL_DELAY,
                next_retry_at=now + _DEFERRED_REMOVE_INITIAL_DELAY,
            )
        if _deferred_thread is None or not _deferred_thread.is_alive():
            thread = threading.Thread(
                target=_deferred_cleanup_worker,
                name="agent-file-deferred-cleanup",
                daemon=True,
            )
            _deferred_thread = thread
            thread.start()
        else:
            _deferred_cond.notify_all()


def _wait_deferred_removals(timeout: float = 5.0) -> bool:
    """等待后台延迟清理队列清空（主要供测试验证与优雅收尾使用）。"""
    deadline = time.monotonic() + timeout
    with _deferred_cond:
        while _deferred_removals:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _deferred_cond.wait(timeout=remaining)
        return True


def _clear_deferred_removals(timeout: float = 2.0) -> None:
    """清空延迟清理队列并等待守护线程退出（供测试夹具在释放数据库连接前调用）。"""
    with _deferred_cond:
        _deferred_removals.clear()
        _deferred_cond.notify_all()
        thread = _deferred_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


async def _cleanup_file_with_retry(
    store: FileStore,
    file_ref: str,
    *,
    transfer_id: str = "",
    reason: str = "",
) -> None:
    """中止并删除未交接附件；fail 或 remove 遇繁忙/暂时性错误时短重试并转入后台按条目退避。"""
    pending_transfer = transfer_id
    for attempt in range(len(_INLINE_BUSY_RETRY_DELAYS) + 1):
        try:
            if pending_transfer:
                await disk_call(store.fail, file_ref, pending_transfer, reason)
                pending_transfer = ""
            try:
                await disk_call(store.remove, file_ref)
            except FileNotFoundError:
                return
            return
        except (FileBusyError, OSError):
            if attempt < len(_INLINE_BUSY_RETRY_DELAYS):
                await asyncio.sleep(_INLINE_BUSY_RETRY_DELAYS[attempt])
                continue
            logger.warning("未交接附件暂时无法清理，已转入后台持续退避重试: file_ref=%s", file_ref)
            _schedule_deferred_removal(store, file_ref, transfer_id=pending_transfer, reason=reason)
            return
        except Exception:  # noqa: BLE001
            logger.warning("清理未交接附件遇到异常，已转入后台持续退避重试: file_ref=%s", file_ref, exc_info=True)
            _schedule_deferred_removal(store, file_ref, transfer_id=pending_transfer, reason=reason)
            return


async def _abort_upload(store: FileStore, file_ref: str, transfer_id: str, reason: str) -> None:
    """清理未完成或取消瞬间刚提交的本次上传，确保不残留永久 local 孤儿或占用并发槽位。"""
    await _run_shielded(_cleanup_file_with_retry(store, file_ref, transfer_id=transfer_id, reason=reason))


async def discard_registered_files(
    file_refs: Sequence[str],
    *,
    store: Optional[FileStore] = None,
) -> None:
    """清理本次调用登记、但确认尚未交接给聊天的附件（尽力而为）。

    仅用于确认未交接的路径：整批中途失败，或传话入队失败。优先沿用登记时持有的 FileStore；
    清理完成前会屏蔽取消，清理结束后若期间收到取消则如实传播 CancelledError。
    """
    if not file_refs:
        return
    refs = list(file_refs)

    async def _do_discard() -> None:
        target_store = store
        if target_store is None:
            try:
                target_store = (await disk_call(get_file_service)).store
            except Exception:  # noqa: BLE001
                logger.warning("回滚清理时获取文件服务失败，已转入后台持续退避重试", exc_info=True)
                for file_ref in refs:
                    _schedule_deferred_removal(None, file_ref)
                return
        for file_ref in refs:
            await _cleanup_file_with_retry(target_store, file_ref)

    await _run_shielded(_do_discard())


async def _begin_tracked_upload(
    store: FileStore,
    session_id: str,
    name: str,
    mime_type: str,
    started: List[Tuple[str, str]],
) -> Tuple[str, str]:
    """启动 FileStore 流式上传并记录 (file_ref, transfer_id)，即使在取消瞬间也能追踪回滚。"""

    def _start() -> Tuple[str, str]:
        asset = store.begin_upload(session_id, name, mime_type)
        pair = (asset.file_ref, asset.transfer_id)
        started.append(pair)
        return pair

    return await _sync_call(_start)


async def _register_bytes_stream(
    file_service: FileService,
    session_id: str,
    name: str,
    mime_type: str,
    data: bytes,
) -> Dict[str, Any]:
    store: FileStore = file_service.store
    started: List[Tuple[str, str]] = []
    try:
        file_ref, transfer_id = await _begin_tracked_upload(store, session_id, name, mime_type, started)
        for offset in range(0, len(data), _CHUNK_SIZE):
            file_service.require_enabled()
            await _sync_call(store.append, file_ref, transfer_id, data[offset : offset + _CHUNK_SIZE])
        file_service.require_enabled()
        finished = await _sync_call(store.finish, file_ref, transfer_id)
        return {
            "file_ref": finished.file_ref,
            "name": finished.name,
            "mime_type": finished.mime_type,
            "size": finished.size,
        }
    except BaseException as exc:
        if started:
            file_ref, transfer_id = started[0]
            await _abort_upload(store, file_ref, transfer_id, f"回传失败: {type(exc).__name__}")
        raise


async def _register_workspace_file(
    service: "AgentService",
    file_service: FileService,
    session_id: str,
    reference: str,
    max_bytes: int,
) -> Dict[str, Any]:
    opened_box: List[IO[bytes]] = []

    def _open_tracked() -> Tuple[IO[bytes], str, str]:
        opened_handle, opened_name, opened_mime = _open_verified_workspace_file(service, reference, max_bytes)
        opened_box.append(opened_handle)
        return opened_handle, opened_name, opened_mime

    handle: Optional[IO[bytes]] = None
    store: FileStore = file_service.store
    started: List[Tuple[str, str]] = []
    try:
        handle, name, mime_type = await _sync_call(_open_tracked)
        file_ref, transfer_id = await _begin_tracked_upload(store, session_id, name, mime_type, started)
        total = 0
        while True:
            chunk = await _sync_call(handle.read, _CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"文件超过单文件上限（{_format_size_limit(max_bytes)}）")
            file_service.require_enabled()
            await _sync_call(store.append, file_ref, transfer_id, chunk)
        if total <= 0:
            raise ValueError("回传文件的内容为空")
        file_service.require_enabled()
        finished = await _sync_call(store.finish, file_ref, transfer_id)
        return {
            "file_ref": finished.file_ref,
            "name": finished.name,
            "mime_type": finished.mime_type,
            "size": finished.size,
        }
    except BaseException as exc:
        if started:
            file_ref, transfer_id = started[0]
            await _abort_upload(store, file_ref, transfer_id, f"回传失败: {type(exc).__name__}")
        raise
    finally:
        if handle is not None:
            handle.close()
        elif opened_box:
            opened_box[0].close()


async def _register_http_file(
    file_service: FileService,
    session_id: str,
    reference: str,
    max_bytes: int,
    *,
    timeout: int,
) -> Dict[str, Any]:
    """复用文件服务的公开 HTTP(S) 下载与流式落盘通道，不透传内网适配器白名单。"""
    if len(reference) > MAX_URL_LENGTH:
        raise ValueError("外部附件 URL 过长")
    # 外部 Agent URL 只允许公开地址，严禁透传管理员为内网适配器配置的 trusted_download_origins。
    validate_url(reference, [])
    parsed = urlsplit(reference)
    name = sanitize_filename(unquote(parsed.path.rsplit("/", 1)[-1]))
    # 冷启动下 mimetypes.guess_type 会读取系统 MIME 表文件，放入线程池避免阻塞事件循环。
    guessed_mime, _ = await asyncio.to_thread(mimetypes.guess_type, parsed.path)
    mime_type = _normalize_mime_type(guessed_mime or "")
    store: FileStore = file_service.store
    started: List[Tuple[str, str]] = []
    try:
        file_ref, transfer_id = await _begin_tracked_upload(store, session_id, name, mime_type, started)
        total = 0
        # 统一总超时：download_chunks 只约束单次请求，重定向叠加后仍需整体上限。
        raw_chunks = download_chunks(reference, [], timeout)
        chunks_cm = (
            contextlib.aclosing(raw_chunks)
            if isinstance(raw_chunks, AsyncGenerator)
            else contextlib.nullcontext(raw_chunks)
        )
        async with asyncio.timeout(timeout):
            async with chunks_cm as chunks:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"文件超过单文件上限（{_format_size_limit(max_bytes)}）")
                    file_service.require_enabled()
                    await _sync_call(store.append, file_ref, transfer_id, chunk)
        if total <= 0:
            raise ValueError("下载到的文件内容为空")
        file_service.require_enabled()
        finished = await _sync_call(store.finish, file_ref, transfer_id)
        return {
            "file_ref": finished.file_ref,
            "name": finished.name,
            "mime_type": finished.mime_type,
            "size": finished.size,
        }
    except BaseException as exc:
        if started:
            file_ref, transfer_id = started[0]
            await _abort_upload(store, file_ref, transfer_id, f"下载失败: {type(exc).__name__}")
        if isinstance(exc, ClientError):
            # 切断异常链，避免 traceback 把带查询参数的原始下载地址暴露回工具回执。
            raise RuntimeError(f"外部附件下载失败：{type(exc).__name__}") from None
        if isinstance(exc, TimeoutError):
            raise RuntimeError("外部附件下载超时") from None
        raise


async def resolve_inbound_files(
    service: "AgentService",
    session_id: str,
    references: Sequence[str],
) -> List[Dict[str, Any]]:
    """把外部 Agent 回传的文件流式登记到目标聊天，返回已登记附件的公开信息。

    登记后文件不会自动发送到目标聊天；由聊天 Planner 调用 files_send 决定是否交付。
    """
    if not isinstance(references, (list, tuple)):
        raise ValueError("files 必须是非空文件引用组成的列表")
    if not references:
        return []
    if len(references) > MAX_INBOUND_FILES:
        raise ValueError(f"单次传话最多登记 {MAX_INBOUND_FILES} 个文件")
    starts: List[int] = []
    for reference in references:
        if not isinstance(reference, str) or not reference:
            raise ValueError("files 必须是非空文件引用组成的列表")
        start = _find_non_whitespace_start(reference)
        if start is None:
            raise ValueError("files 必须是非空文件引用组成的列表")
        starts.append(start)

    file_service = await _sync_call(get_file_service)
    file_service.require_enabled()
    file_service.require_session(session_id)
    config = file_service.store.config
    max_bytes = int(config.max_file_mib) * 1024**2
    registered: List[Dict[str, Any]] = []
    created: List[str] = []
    total_data_uri_bytes = 0
    try:
        for reference, start in zip(references, starts, strict=True):
            # 在固定非空白起点后探测 scheme，避免把大体积 data URI 塞进 urllib.parse.urlsplit 的全局 LRU。
            scheme_probe = reference[start : start + 8].lower()
            if scheme_probe.startswith("data:"):
                remaining_total = MAX_TOTAL_DATA_URI_BYTES - total_data_uri_bytes
                per_item_limit = min(max_bytes, MAX_DATA_URI_BYTES)
                effective_max = min(per_item_limit, remaining_total)
                if effective_max <= 0:
                    raise _data_uri_limit_error(max_bytes, total_exceeded=True)
                max_raw_uri_chars = MAX_DATA_URI_HEADER_CHARS + _max_raw_data_uri_payload_chars(effective_max)
                if len(reference) - start > max_raw_uri_chars:
                    raise _data_uri_limit_error(max_bytes, total_exceeded=remaining_total < per_item_limit)
                data, name, mime_type = await asyncio.to_thread(
                    _decode_data_uri,
                    reference,
                    max_bytes,
                    remaining_total,
                )
                total_data_uri_bytes += len(data)
                item = await _register_bytes_stream(file_service, session_id, name, mime_type, data)
            elif scheme_probe.startswith(("http://", "https://")):
                if len(reference) - start > MAX_URL_LENGTH + _MAX_PREFIX_SCAN:
                    raise ValueError("外部附件 URL 过长")
                item = await _register_http_file(
                    file_service,
                    session_id,
                    reference[start:].strip(),
                    max_bytes,
                    timeout=int(config.transfer_timeout),
                )
            else:
                if len(reference) - start > MAX_URL_LENGTH:
                    raise ValueError("回传文件路径过长")
                item = await _register_workspace_file(
                    service,
                    file_service,
                    session_id,
                    reference[start:].strip(),
                    max_bytes,
                )
            created.append(item["file_ref"])
            registered.append(item)
    except BaseException:
        # 整批未完成、传话尚未交接：沿用登记时持有的 FileStore 清理本次已登记附件，避免留下孤儿原件。
        try:
            await discard_registered_files(created, store=file_service.store)
        except Exception:  # noqa: BLE001
            pass
        raise
    return registered
