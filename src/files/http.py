"""文件二进制通道：仅凭 Host 签发的限时授权访问，不依赖 WebUI 登录。"""

from contextlib import ExitStack
from typing import AsyncIterator, BinaryIO, Dict
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from starlette.types import Receive, Scope, Send

import asyncio
import re

from .models import FileAsset
from .service import FileService, disk_call, get_file_service
from .store import FileBusyError, FileLimitError


class FileRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def wrapped(request: Request):
            try:
                get_file_service().require_enabled()
                return await handler(request)
            except FileNotFoundError as exc:
                raise HTTPException(404, str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from exc
            except (FileBusyError, FileLimitError) as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            except TimeoutError as exc:
                raise HTTPException(504, "文件传输超时") from exc
            except RuntimeError as exc:
                raise HTTPException(502, str(exc)) from exc
        return wrapped


router = APIRouter(prefix="/api/files", tags=["File transfers"], route_class=FileRoute)


async def receive_upload(request: Request, asset: FileAsset):
    service = get_file_service()
    transfer = asset.transfer_id
    try:
        async with asyncio.timeout(service.store.config.transfer_timeout):
            async for chunk in request.stream():
                service.require_enabled()
                await disk_call(service.store.append, asset.file_ref, transfer, chunk)
            return service.store.public(await disk_call(service.store.finish, asset.file_ref, transfer))
    except BaseException as exc:
        await disk_call(service.store.fail, asset.file_ref, transfer, f"上传失败: {type(exc).__name__}")
        raise


@router.put("/transfers/{token}")
async def upload_transfer(token: str, request: Request):
    service = get_file_service()
    claims = service.claims(token, "upload")
    scope = service.claims(claims["scope"], "plugin")
    if scope["plugin_id"] != claims["plugin_id"]:
        raise PermissionError("插件文件凭证不匹配")
    service.revoke(token)
    asset = await disk_call(service.store.get, claims["file_ref"], scope["session_id"])
    return await receive_upload(request, asset)


class _DownloadResponse(StreamingResponse):
    """实际发送时取得读名额和文件租约，响应结束或连接中断时归还。"""

    def __init__(
        self, service: FileService, file_ref: str, start: int, length: int, status_code: int, headers: Dict[str, str],
    ) -> None:
        self.service = service
        self.file_ref = file_ref
        self.start = start
        self.length = length
        self.handle: BinaryIO
        super().__init__(self._chunks(), status_code=status_code, media_type="application/octet-stream", headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # StreamingResponse 在迭代正文前就发出状态码，满额时必须在此之前返回 429。
        if not self.service.acquire_read():
            raise HTTPException(429, "文件读取并发数已满")
        stack = ExitStack()
        try:
            # 在线程内登记释放操作，打开文件期间协程被取消也能归还数据库读租约。
            try:
                self.handle = await disk_call(lambda: stack.enter_context(self.service.store.reader(self.file_ref)))
            except FileNotFoundError as exc:
                raise HTTPException(404, "附件内容不存在") from exc
            await disk_call(self.handle.seek, self.start)
            async with asyncio.timeout(self.service.store.config.transfer_timeout):
                await super().__call__(scope, receive, send)
        finally:
            try:
                await disk_call(stack.close)
            finally:
                self.service.release_read()

    async def _chunks(self) -> AsyncIterator[bytes]:
        remaining = self.length
        while remaining:
            self.service.require_enabled()
            chunk = await disk_call(self.handle.read, min(256 * 1024, remaining))
            if not chunk:
                raise OSError("附件长度与索引不一致")
            remaining -= len(chunk)
            yield chunk


@router.api_route("/transfers/{token}", methods=["GET", "HEAD"])
def download_transfer(token: str, request: Request):
    service = get_file_service()
    claims = service.claims(token, "download")
    # SDK 数据通道沿用仍有效的工具调用权限，发送给 QQ 的凭证则只授权这一个文件。
    if "scope" in claims:
        service.claims(claims["scope"], "plugin")
    asset = service.store.get(claims["file_ref"], None, admin=True)
    if asset.state != "ready":
        raise FileNotFoundError("附件尚未就绪")
    start, end = 0, asset.size - 1
    range_header = request.headers.get("range") if request.method == "GET" else None
    if range_header:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
        if match is None or not any(match.groups()) or asset.size == 0:
            raise HTTPException(416, "无效字节范围", headers={"Content-Range": f"bytes */{asset.size}"})
        left, right = match.groups()
        if left:
            start = int(left)
            end = min(int(right), end) if right else end
        elif int(right) > 0:
            start = max(0, asset.size - int(right))
        else:
            start = asset.size
        if start > end:
            raise HTTPException(416, "字节范围超出文件", headers={"Content-Range": f"bytes */{asset.size}"})
    length = end - start + 1
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(asset.name, safe='')}",
        "Content-Length": str(length), "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer", "Accept-Ranges": "bytes", "ETag": f'"{asset.sha256}"',
    }
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{asset.size}"
    if request.method == "HEAD":
        return Response(media_type="application/octet-stream", headers=headers)

    return _DownloadResponse(service, asset.file_ref, start, length, 206 if range_header else 200, headers)
