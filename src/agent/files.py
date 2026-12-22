"""外部 Agent 回传文件：把工作目录文件、data URI 或公开 HTTP(S) 文件登记到目标聊天。

登记完成后文件不会自动发送到群里，由群聊 Planner 通过 files_send 决定是否交付。
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

import asyncio
import base64
import mimetypes
import re

from src.files.network import download_chunks
from src.files.service import get_file_service

if TYPE_CHECKING:
    from .service import AgentService

MAX_INBOUND_FILES = 8
MAX_FILENAME_LENGTH = 120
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
    """解析 data:<mime>;name=<文件名>;base64,<载荷>，只接受 base64 编码并限制大小。"""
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
    if len(compact) > (max_bytes // 3 + 1) * 4 + 4:
        raise ValueError("文件超过单文件上限")
    try:
        data = base64.b64decode(compact, validate=True)
    except ValueError as exc:
        raise ValueError("data URI 的 base64 载荷无效") from exc
    if not data:
        raise ValueError("data URI 的内容为空")
    if len(data) > max_bytes:
        raise ValueError("文件超过单文件上限")
    return data, sanitize_filename(name), mime_type


def _resolve_workspace_file(service: "AgentService", reference: str, max_bytes: int) -> Tuple[bytes, str, str]:
    """读取 Agent 工作目录内的文件；越界路径、符号链接逃逸与非普通文件一律拒绝。"""
    workspace = service.workspace.resolve()
    path = (workspace / Path(reference).expanduser()).resolve()
    if not path.is_relative_to(workspace):
        raise ValueError("回传文件必须位于当前 Agent 工作目录内。")
    if not path.is_file():
        raise FileNotFoundError(f"工作目录中没有该文件：{reference}")
    if path.stat().st_size > max_bytes:
        raise ValueError("文件超过单文件上限")
    data = path.read_bytes()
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
    async for chunk in download_chunks(reference, trusted_origins, timeout):
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("文件超过单文件上限")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise ValueError("下载到的文件内容为空")
    return data, name, mime_type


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
    for reference in references:
        ref = reference.strip()
        scheme = urlsplit(ref).scheme.lower()
        if scheme == "data":
            data, name, mime_type = _decode_data_uri(ref, max_bytes)
        elif scheme in {"http", "https"}:
            data, name, mime_type = await _fetch_http_file(
                ref,
                max_bytes,
                timeout=int(config.transfer_timeout),
                trusted_origins=list(config.trusted_download_origins),
            )
        else:
            data, name, mime_type = await asyncio.to_thread(_resolve_workspace_file, service, ref, max_bytes)
        asset = await file_service.create(session_id, name, data, mime_type)
        registered.append(
            {
                "file_ref": asset.file_ref,
                "name": asset.name,
                "mime_type": asset.mime_type,
                "size": asset.size,
            }
        )
    return registered
