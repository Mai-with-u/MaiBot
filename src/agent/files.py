"""外部 Agent 回传文件：把工作目录文件、data URI 或公开 HTTP(S) 文件登记到目标聊天。

登记完成后文件不会自动发送到群里，由群聊 Planner 通过 files_send 决定是否交付。

工作目录路径会由宿主代表 Agent 读取，因此要求能按句柄确认归属：需要可用的
`/proc/self/fd`（Linux）。无法确认时一律拒绝，Agent 可改用 data URI 或公开
HTTP(S) 链接回传。
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

import anyio
import asyncio
import base64
import mimetypes
import os
import re
import stat
import sys

from src.files.network import download_chunks
from src.files.service import get_file_service

if TYPE_CHECKING:
    from .service import AgentService

MAX_INBOUND_FILES = 8
MAX_FILENAME_LENGTH = 120
# data URI 单独设小上限：MCP 请求体通常有 4 MiB 硬限制，base64 膨胀约 4/3，
# 超过 2 MiB 的 data URI 在到达本函数前就会被网关/SDK 拦截，这里提前给出明确报错。
MAX_DATA_URI_BYTES = 2 * 1024 * 1024
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MIME_TYPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$")


def sanitize_filename(raw: Optional[str], fallback: str = "attachment.bin") -> str:
    """只保留文件名本身：去掉目录层级、控制字符与超长内容。"""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = _CONTROL_CHARS.sub("", name)
    if not name or name in {".", ".."}:
        return fallback
    return name[:MAX_FILENAME_LENGTH]


def _normalize_mime_type(raw: str) -> str:
    candidate = (raw or "").strip()
    return candidate if _MIME_TYPE.fullmatch(candidate) else "application/octet-stream"


def _decode_data_uri(reference: str, max_bytes: int) -> Tuple[bytes, str, str]:
    """解析 data:<mime>;name=<文件名>;base64,<载荷>，只接受 base64 编码并限制大小。

    上限取 min(max_bytes, MAX_DATA_URI_BYTES)：MCP 请求体通常有 4 MiB 硬限制，
    base64 膨胀约 4/3，超过 2 MiB 的 data URI 在到达本函数前就会被拦截。
    """
    effective_max = min(max_bytes, MAX_DATA_URI_BYTES)
    header, separator, payload = reference.partition(",")
    if not separator or not header[:5].lower() == "data:":
        raise ValueError("data URI 格式无效")
    parts = header[5:].split(";")
    mime_type = _normalize_mime_type(parts[0])
    name = ""
    base64_encoded = False
    for part in parts[1:]:
        key, _, value = part.partition("=")
        key = key.strip().lower()
        if key == "base64":
            base64_encoded = True
        elif key == "name":
            name = unquote(value.strip())
    if not base64_encoded:
        raise ValueError("data URI 只支持 base64 编码")
    compact = "".join(payload.split())
    # base64 膨胀约 4/3，载荷本身就超限时无需解码即可拒绝。
    if len(compact) > (effective_max // 3 + 1) * 4 + 4:
        raise ValueError(
            f"data URI 超过上限（{MAX_DATA_URI_BYTES // 1024 // 1024} MiB），请改用工作目录路径或 HTTP(S) 链接"
        )
    try:
        data = base64.b64decode(compact, validate=True)
    except ValueError as exc:
        raise ValueError("data URI 的 base64 载荷无效") from exc
    if not data:
        raise ValueError("data URI 的内容为空")
    if len(data) > effective_max:
        raise ValueError(
            f"data URI 超过上限（{MAX_DATA_URI_BYTES // 1024 // 1024} MiB），请改用工作目录路径或 HTTP(S) 链接"
        )
    return data, sanitize_filename(name), mime_type


def _opened_path(fd: int) -> Optional[Path]:
    """返回已打开句柄实际指向的规范化路径；无法按句柄身份确认时返回 None。

    必须基于句柄而不是路径名复核：路径先按名字校验、再按同一路径读取存在 TOCTOU
    竞态，并发写入者可以在两次操作之间把父目录换成指向工作区外的符号链接。

    归属判定按文件描述符身份进行：读到的路径字符串必须仍指向同一个对象
    （st_dev/st_ino 与 fstat 一致）。不能仅凭字符串是否以 " (deleted)" 结尾就裁剪
    文件名——工作区内可能存在同名的合法文件；已删除或不可访问的对象一律视为
    无法确认，由调用方拒绝。
    """
    try:
        target = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None
    try:
        opened = os.stat(target)
    except OSError:
        # 已被删除或当前不可访问：无法确认归属。
        return None
    info = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
        return None
    try:
        return Path(target).resolve()
    except OSError:
        return None


def _no_block_opener(path: str, flags: int) -> int:
    """以非阻塞方式打开：FIFO 等特殊文件不会挂住线程，随后由 fstat 判定并拒绝。

    Windows 没有 os.O_NONBLOCK，调用方应在进入本函数前拒绝（见 _resolve_workspace_file）。
    """
    return os.open(path, flags | os.O_NONBLOCK)


def _resolve_workspace_file(service: "AgentService", reference: str, max_bytes: int) -> Tuple[bytes, str, str]:
    """读取 Agent 工作目录内的文件；校验与读取绑定在同一个已打开句柄上。

    先按路径名做一次包含性预检（保留明确报错与工作区内符号链接的可用性），
    随后非阻塞打开句柄并对**该句柄**复核归属、文件类型与大小，最后有界读取，
    避免校验后路径被并发替换。无法按句柄确认归属时拒绝读取。

    Windows 没有 os.O_NONBLOCK，且 /proc/self/fd 不可用，直接返回预期 ValueError。
    """
    if sys.platform == "win32":
        raise ValueError("Windows 不支持按句柄确认工作目录文件归属，请改用 data URI 或公开 HTTP(S) 链接。")
    workspace = service.workspace.resolve()
    path = (workspace / Path(reference).expanduser()).resolve()
    if not path.is_relative_to(workspace):
        raise ValueError("回传文件必须位于当前 Agent 工作目录内。")
    with open(path, "rb", opener=_no_block_opener) as handle:
        fd = handle.fileno()
        opened = _opened_path(fd)
        if opened is None:
            raise ValueError(
                "无法按句柄确认回传文件归属（需要可用的 /proc/self/fd）；请改用 data URI 或公开 HTTP(S) 链接。"
            )
        if not opened.is_relative_to(workspace):
            raise ValueError("回传文件必须位于当前 Agent 工作目录内。")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("回传目标不是普通文件。")
        if info.st_size > max_bytes:
            raise ValueError("文件超过单文件上限")
        # 有界读取：文件在打开后继续增长时也不会无上限占用内存。
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("文件超过单文件上限")
    mime_type = _normalize_mime_type(mimetypes.guess_type(path.name)[0] or "")
    return data, sanitize_filename(path.name), mime_type


async def _fetch_http_file(
    reference: str,
    max_bytes: int,
    *,
    timeout: int,
    trusted_origins: List[str],
) -> Tuple[bytes, str, str]:
    """复用文件服务的下载通道（逐跳校验来源、实际连接时校验 DNS）拉取公开 HTTP(S) 文件。"""
    parsed = urlsplit(reference)
    name = sanitize_filename(unquote(parsed.path.rsplit("/", 1)[-1]))
    mime_type = _normalize_mime_type(mimetypes.guess_type(parsed.path)[0] or "")
    chunks: List[bytes] = []
    total = 0
    # 统一总超时：download_chunks 只约束单次请求，重定向叠加后仍需整体上限。
    async with asyncio.timeout(timeout):
        async for chunk in download_chunks(reference, trusted_origins, timeout):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("文件超过单文件上限")
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise ValueError("下载到的文件内容为空")
    return data, name, mime_type


async def discard_registered_files(file_refs: Sequence[str]) -> None:
    """清理本次调用登记、但确认尚未交接给聊天的附件（尽力而为）。

    仅用于确认未交接的路径：整批中途失败，或传话入队失败。清理失败不会掩盖
    原始错误，残留附件也不会被自动发送。

    用 anyio.CancelScope(shield=True) 保护：即使外层被取消，也要把已登记的附件删完。
    """
    if not file_refs:
        return
    file_service = get_file_service()
    with anyio.CancelScope(shield=True):
        for file_ref in file_refs:
            try:
                await asyncio.to_thread(file_service.store.remove, file_ref)
            except Exception:  # noqa: BLE001
                continue


async def resolve_inbound_files(
    service: "AgentService",
    session_id: str,
    references: Sequence[str],
) -> List[Dict[str, Any]]:
    """把外部 Agent 回传的文件登记到目标聊天，返回已登记附件的公开信息。

    登记后文件不会自动发送到群里；由群聊 Planner 调用 files_send 决定是否交付。
    """
    if not isinstance(references, (list, tuple)) or not all(isinstance(ref, str) and ref.strip() for ref in references):
        raise ValueError("files 必须是非空文件引用组成的列表")
    if not references:
        return []
    if len(references) > MAX_INBOUND_FILES:
        raise ValueError(f"单次传话最多登记 {MAX_INBOUND_FILES} 个文件")

    file_service = get_file_service()
    file_service.require_enabled()
    config = file_service.store.config
    max_bytes = int(config.max_file_mib) * 1024**2
    registered: List[Dict[str, Any]] = []
    created: List[str] = []
    try:
        for reference in references:
            ref = reference.strip()
            scheme = urlsplit(ref).scheme.lower()
            if scheme == "data":
                data, name, mime_type = _decode_data_uri(ref, max_bytes)
            elif scheme in {"http", "https"}:
                # 与现有文件传输共用并发名额：下载开始前取得，成功、失败与取消路径都释放，
                # 避免绕过 max_concurrent_transfers 造成额外网络传输与内存占用。
                if not file_service.acquire_read():
                    raise RuntimeError("文件传输并发数已满，请稍后重试")
                try:
                    data, name, mime_type = await _fetch_http_file(
                        ref,
                        max_bytes,
                        timeout=int(config.transfer_timeout),
                        trusted_origins=list(config.trusted_download_origins),
                    )
                finally:
                    file_service.release_read()
            else:
                data, name, mime_type = await asyncio.to_thread(_resolve_workspace_file, service, ref, max_bytes)
            asset = await file_service.create(session_id, name, data, mime_type)
            created.append(asset.file_ref)
            registered.append(
                {
                    "file_ref": asset.file_ref,
                    "name": asset.name,
                    "mime_type": asset.mime_type,
                    "size": asset.size,
                }
            )
    except BaseException:
        # 整批未完成、传话尚未交接：清理本次已登记的附件，避免目标会话留下孤儿原件。
        try:
            await discard_registered_files(created)
        except Exception:  # noqa: BLE001
            pass
        raise
    return registered
