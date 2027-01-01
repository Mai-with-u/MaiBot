from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
import httpx
import mimetypes

from src.common.http_client import get_shared_ssl_context_async

from .support import find_plugin_path_by_id, load_manifest_json, resolve_plugin_file_path

router = APIRouter()

_LOCAL_ICON_SUFFIXES = {".jpg", ".jpeg", ".png", ".svg", ".webp"}
_MAX_ICON_BYTES = 512 * 1024
_ALLOWED_REMOTE_ICON_MEDIA_TYPES = {"image/png", "image/jpeg", "image/webp", "image/svg+xml"}
_CNB_ICON_HOST = "cnb.cool"
_CNB_ICON_PATH_PREFIX = "/Mai-with-u/plugin-repo/-/git/raw/"


@router.get("/market-icon")
async def get_market_icon(
    url: str = Query(max_length=2048),
) -> Response:
    """CNB Raw 禁止浏览器跨站嵌图，经同源端点读取固定市场仓库的图标。"""
    parsed = urlsplit(url)
    normalized_path = unquote(parsed.path).replace("\\", "/")
    if (
        parsed.scheme != "https"
        or parsed.netloc != _CNB_ICON_HOST
        or not parsed.path.startswith(_CNB_ICON_PATH_PREFIX)
        or parsed.query
        or parsed.fragment
        or not normalized_path.startswith(_CNB_ICON_PATH_PREFIX)
        or ".." in normalized_path.split("/")
    ):
        raise HTTPException(status_code=400, detail="只能读取 CNB 插件市场仓库图标")
    canonical_url = f"https://{_CNB_ICON_HOST}{parsed.path}"

    try:
        ssl_context = await get_shared_ssl_context_async()
        async with httpx.AsyncClient(verify=ssl_context, follow_redirects=False, timeout=8.0) as client:
            async with client.stream(
                "GET",
                canonical_url,
                headers={"User-Agent": "MaiBot", "Accept": "image/*"},
            ) as response:
                response.raise_for_status()
                raw_content_type = response.headers.get("content-type", "")
                media_type = raw_content_type.split(";", 1)[0].strip().lower()
                if media_type not in _ALLOWED_REMOTE_ICON_MEDIA_TYPES:
                    raise ValueError(f"图标响应类型无效：{media_type}")
                content_length = response.headers.get("content-length")
                if content_length is not None and content_length.isdigit() and int(content_length) > _MAX_ICON_BYTES:
                    raise ValueError("插件图标文件过大")
                chunks = []
                total_bytes = 0
                async for chunk in response.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > _MAX_ICON_BYTES:
                        raise ValueError("插件图标文件过大")
                    chunks.append(chunk)
                content = b"".join(chunks)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"获取 CNB 插件图标失败：{exc}") from exc
    return Response(
        content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _get_local_icon_path(manifest: Dict[str, Any]) -> Optional[str]:
    display = manifest.get("display")
    if not isinstance(display, dict):
        return None

    icon = display.get("icon")
    if not isinstance(icon, dict):
        return None

    if str(icon.get("type", "")).strip() != "local":
        return None

    icon_path = str(icon.get("value", "")).strip()
    return icon_path or None


def _validate_local_icon_path(icon_path: str) -> None:
    path = Path(icon_path)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise HTTPException(status_code=400, detail="图标路径必须是插件目录内的相对路径")
    if "\x00" in icon_path or icon_path.startswith(("/", "\\")):
        raise HTTPException(status_code=400, detail="图标路径包含非法字符")
    if path.suffix.lower() not in _LOCAL_ICON_SUFFIXES:
        raise HTTPException(status_code=400, detail="不支持的图标文件类型")


@router.get("/icon/{plugin_id}")
def get_plugin_icon(plugin_id: str) -> FileResponse:
    """读取已安装插件在 manifest 中声明的本地图标。"""

    plugin_path = find_plugin_path_by_id(plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail="插件未安装")

    manifest = load_manifest_json(resolve_plugin_file_path(plugin_path, "_manifest.json"))
    if manifest is None:
        raise HTTPException(status_code=404, detail="插件 manifest 不存在或无法读取")

    icon_path = _get_local_icon_path(manifest)
    if icon_path is None:
        raise HTTPException(status_code=404, detail="插件未声明本地图标")

    _validate_local_icon_path(icon_path)
    resolved_icon_path = resolve_plugin_file_path(plugin_path, icon_path, allow_missing=False)
    if not resolved_icon_path.is_file():
        raise HTTPException(status_code=404, detail="插件图标不存在")
    if resolved_icon_path.stat().st_size > _MAX_ICON_BYTES:
        raise HTTPException(status_code=400, detail="插件图标文件过大")

    media_type, _encoding = mimetypes.guess_type(resolved_icon_path.name)
    return FileResponse(
        resolved_icon_path,
        media_type=media_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=3600"},
    )
