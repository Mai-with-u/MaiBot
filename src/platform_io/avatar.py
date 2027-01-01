"""独立于消息载荷的头像服务：适配器查询、图片缓存和过期刷新。"""

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlsplit
from uuid import uuid4

import asyncio
import json
import threading
import time

from httpx import AsyncClient

from src.common.http_client import get_shared_ssl_context_async
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.utils.safe_image import open_safe_image

logger = get_logger("platform_io.avatar")

AvatarTargetType = Literal["user", "group"]
AvatarStatus = Literal["available", "unsupported", "missing"]
AVATAR_CACHE_ROOT = get_instance_root() / "data" / "avatar"
MAX_AVATAR_BYTES = 5 * 1024 * 1024
AVATAR_CACHE_TTL = 86400
AVATAR_NEGATIVE_TTL = 300
_METADATA_LIMIT = 512
_REMOTE_FILE_LIMIT = 1024
_REMOTE_CLEANUP_SECONDS = 600
SUPPORTED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp"}


@dataclass(frozen=True)
class AvatarResult:
    """头像状态；图片路径只供 Host 使用，不进入 SDK 或消息载荷。"""

    status: AvatarStatus
    expires_at: float
    url: Optional[str] = None
    path: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "url": self.url, "expires_at": self.expires_at}


def validate_avatar_target(platform: str, target_id: str, target_type: str) -> Tuple[str, str]:
    platform = platform.strip().lower()
    target_id = target_id.strip()
    if not platform or not target_id or len(platform) > 128 or len(target_id) > 512:
        raise ValueError("头像平台和目标 ID 必须非空，且不能超过长度限制")
    if target_type not in {"user", "group"}:
        raise ValueError("头像 target_type 必须为 user 或 group")
    return platform, target_id


class AvatarService:
    """同一个目标的并发请求合并；所有入口在主事件循环调用本服务。"""

    def __init__(self) -> None:
        self._pending: Dict[str, asyncio.Task[AvatarResult]] = {}
        self._metadata: OrderedDict[str, AvatarResult] = OrderedDict()
        self._client: Optional[AsyncClient] = None
        self._client_lock = asyncio.Lock()
        self._cleanup_lock = threading.Lock()
        self._remote_cleanup_at: Optional[float] = None

    async def get_avatar(
        self,
        platform: str,
        target_id: str,
        target_type: AvatarTargetType = "user",
        *,
        account_id: str = "",
        scope: str = "",
        force_refresh: bool = False,
    ) -> AvatarResult:
        platform, target_id = validate_avatar_target(platform, target_id, target_type)
        account_id = account_id.strip()
        scope = scope.strip()
        # 使用完整路由和目标类型作键，避免多账号、群/用户以及特殊字符互相污染缓存。
        key = sha256(json.dumps([platform, account_id, scope, target_type, target_id]).encode()).hexdigest()
        if not force_refresh:
            cached = self._remembered(key)
            if cached is not None:
                return cached
            cached = await asyncio.to_thread(self._read_cache, key)
            if cached is not None:
                self._remember(key, cached)
                return cached
        pending = self._pending.get(key)
        if pending is None:
            pending = asyncio.create_task(self._resolve(key, platform, target_id, target_type, account_id, scope))
            self._pending[key] = pending
            pending.add_done_callback(lambda task: self._finish(key, task))
        return await asyncio.shield(pending)

    def _finish(self, key: str, task: asyncio.Task[AvatarResult]) -> None:
        if self._pending.get(key) is task:
            self._pending.pop(key, None)
        # 请求取消后后台刷新仍会完成，取出异常以免产生未处理任务警告。
        if not task.cancelled():
            task.exception()

    @staticmethod
    def _read_cache(key: str) -> Optional[AvatarResult]:
        metadata_path = AVATAR_CACHE_ROOT / "remote" / f"{key}.json"
        try:
            raw_text = metadata_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw_text)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning(f"读取头像缓存元数据失败，已删除损坏条目: path={metadata_path} error={exc}")
            AvatarService._unlink_cached_avatar(metadata_path)
            return None
        if not isinstance(data, dict):
            logger.warning(f"头像缓存元数据格式非法，已删除损坏条目: path={metadata_path}")
            AvatarService._unlink_cached_avatar(metadata_path)
            return None
        if data["expires_at"] <= time.time():
            return None
        status = data["status"]
        if status not in {"available", "unsupported", "missing"}:
            raise ValueError("头像缓存状态不合法")
        path = None
        if status == "available":
            suffix = data["suffix"]
            if suffix not in SUPPORTED_FORMATS.values():
                raise ValueError("头像缓存图片格式不合法")
            path = metadata_path.with_suffix(suffix)
            if not path.is_file():
                return None
        return AvatarResult(status=status, url=data["url"], expires_at=data["expires_at"], path=path)

    @staticmethod
    def _write_cache(key: str, result: AvatarResult, image_bytes: Optional[bytes]) -> None:
        cache_dir = AVATAR_CACHE_ROOT / "remote"
        cache_dir.mkdir(parents=True, exist_ok=True)
        if result.path is not None and image_bytes is not None:
            temporary_path = cache_dir / f"{key}.{uuid4().hex}.tmp"
            try:
                temporary_path.write_bytes(image_bytes)
                temporary_path.replace(result.path)
            finally:
                temporary_path.unlink(missing_ok=True)
        metadata_path = cache_dir / f"{key}.json"
        temporary_path = cache_dir / f"{key}.{uuid4().hex}.tmp"
        try:
            data = result.to_dict()
            data["suffix"] = result.path.suffix if result.path is not None else None
            temporary_path.write_text(json.dumps(data), encoding="utf-8")
            temporary_path.replace(metadata_path)
        finally:
            temporary_path.unlink(missing_ok=True)
        # 格式变化或头像消失时，删除上一版图片，避免残留文件被误用。
        for suffix in SUPPORTED_FORMATS.values():
            old_path = metadata_path.with_suffix(suffix)
            if old_path != result.path:
                old_path.unlink(missing_ok=True)

    def _remember(self, key: str, result: AvatarResult) -> None:
        if result.expires_at <= time.time():
            self._metadata.pop(key, None)
            return
        self._metadata[key] = result
        self._metadata.move_to_end(key)
        while len(self._metadata) > _METADATA_LIMIT:
            self._metadata.popitem(last=False)

    def _remembered(self, key: str) -> Optional[AvatarResult]:
        result = self._metadata.get(key)
        if result is None:
            return None
        if result.expires_at <= time.time():
            self._metadata.pop(key, None)
            return None
        self._metadata.move_to_end(key)
        return result

    async def _ensure_client(self) -> AsyncClient:
        client = self._client
        if client is not None and not client.is_closed:
            return client
        async with self._client_lock:
            client = self._client
            if client is None or client.is_closed:
                # 当前环境没有 h2，不能打开 HTTP/2；长连接客户端仍然复用。
                client = AsyncClient(
                    verify=await get_shared_ssl_context_async(),
                    timeout=10,
                    follow_redirects=False,
                )
                self._client = client
            return client

    async def aclose(self) -> None:
        while self._pending:
            pending_tasks = list(self._pending.values())
            for task in pending_tasks:
                task.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        async with self._client_lock:
            client = self._client
            self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _download(self, url: str) -> bytes:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("适配器头像 URL 必须为不含凭据的 HTTP(S) 地址")
        client = await self._ensure_client()
        image_bytes = bytearray()
        async with client.stream("GET", url, headers={"User-Agent": "MaiBot-Avatar/1.0"}) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                image_bytes.extend(chunk)
                if len(image_bytes) > MAX_AVATAR_BYTES:
                    raise ValueError("头像图片不能超过 5 MB")
        if not image_bytes:
            raise ValueError("头像图片为空")
        return bytes(image_bytes)

    def _cleanup_remote_cache(self) -> List[str]:
        last_cleanup_at = self._remote_cleanup_at
        if last_cleanup_at is not None and time.monotonic() - last_cleanup_at < _REMOTE_CLEANUP_SECONDS:
            return []
        if not self._cleanup_lock.acquire(blocking=False):
            return []
        try:
            last_cleanup_at = self._remote_cleanup_at
            if last_cleanup_at is not None and time.monotonic() - last_cleanup_at < _REMOTE_CLEANUP_SECONDS:
                return []
            cache_dir = AVATAR_CACHE_ROOT / "remote"
            if not cache_dir.is_dir():
                self._remote_cleanup_at = time.monotonic()
                return []
            now = time.time()
            expired: List[Path] = []
            fresh: List[Tuple[float, Path]] = []
            for metadata_path in cache_dir.glob("*.json"):
                try:
                    raw_text = metadata_path.read_text(encoding="utf-8")
                    stat_mtime = metadata_path.stat().st_mtime
                except FileNotFoundError:
                    continue
                except UnicodeDecodeError as exc:
                    logger.warning(f"头像缓存元数据编码损坏，将淘汰清理: path={metadata_path} error={exc}")
                    expired.append(metadata_path)
                    continue
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    logger.warning(f"头像缓存元数据 JSON 损坏，将淘汰清理: path={metadata_path} error={exc}")
                    expired.append(metadata_path)
                    continue
                if not isinstance(data, dict):
                    logger.warning(f"头像缓存元数据不是 JSON 对象，将淘汰清理: path={metadata_path}")
                    expired.append(metadata_path)
                    continue
                expires_at = data.get("expires_at")
                if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or expires_at <= now:
                    expired.append(metadata_path)
                    continue
                fresh.append((stat_mtime, metadata_path))
            evicted_keys: List[str] = []
            for metadata_path in expired:
                self._unlink_cached_avatar(metadata_path)
                evicted_keys.append(metadata_path.stem)
            if len(fresh) > _REMOTE_FILE_LIMIT:
                fresh.sort()
                overflow = fresh[: len(fresh) - _REMOTE_FILE_LIMIT]
                for _mtime, metadata_path in overflow:
                    self._unlink_cached_avatar(metadata_path)
                    evicted_keys.append(metadata_path.stem)
            self._remote_cleanup_at = time.monotonic()
            return evicted_keys
        finally:
            self._cleanup_lock.release()

    @staticmethod
    def _unlink_cached_avatar(metadata_path: Path) -> None:
        metadata_path.unlink(missing_ok=True)
        for suffix in SUPPORTED_FORMATS.values():
            metadata_path.with_suffix(suffix).unlink(missing_ok=True)

    @staticmethod
    def _image_suffix(image_bytes: bytes) -> str:
        with open_safe_image(image_bytes) as image:
            image_format = image.format
            suffix = SUPPORTED_FORMATS.get(image_format) if isinstance(image_format, str) else None
            if suffix is None:
                raise ValueError("头像仅支持 JPG、PNG、WebP、GIF 或 BMP")
            image.verify()
        return suffix

    async def _resolve(
        self,
        key: str,
        platform: str,
        target_id: str,
        target_type: AvatarTargetType,
        account_id: str,
        scope: str,
    ) -> AvatarResult:
        from src.plugin_runtime.avatar_provider import query_adapter_avatar

        source = await query_adapter_avatar(platform, target_id, target_type, account_id=account_id, scope=scope)
        status = source.get("status")
        if status not in {"available", "unsupported", "missing"}:
            raise ValueError("适配器必须返回 available、unsupported 或 missing 头像状态")
        image_bytes = None
        path = None
        url = None
        ttl = AVATAR_NEGATIVE_TTL
        if status == "available":
            url = source.get("url")
            if not isinstance(url, str) or not url:
                raise ValueError("可用头像必须提供 URL")
            source_ttl = source.get("expires_in", AVATAR_CACHE_TTL)
            if isinstance(source_ttl, bool) or not isinstance(source_ttl, (int, float)) or not source_ttl > 0:
                raise ValueError("头像 expires_in 必须大于 0")
            ttl = min(source_ttl, AVATAR_CACHE_TTL)
            image_bytes = await self._download(url)
            suffix = await asyncio.to_thread(self._image_suffix, image_bytes)
            path = AVATAR_CACHE_ROOT / "remote" / f"{key}{suffix}"
        result = AvatarResult(status=status, url=url, path=path, expires_at=time.time() + ttl)
        evicted_keys = await asyncio.to_thread(self._store_cache, key, result, image_bytes)
        for evicted_key in evicted_keys:
            self._metadata.pop(evicted_key, None)
        self._remember(key, result)
        return result

    def _store_cache(self, key: str, result: AvatarResult, image_bytes: Optional[bytes]) -> List[str]:
        self._write_cache(key, result, image_bytes)
        return self._cleanup_remote_cache()


avatar_service = AvatarService()
