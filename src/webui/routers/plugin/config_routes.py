"""插件配置相关 WebUI 路由。"""

from pathlib import Path
from typing import Any, Dict, Optional

import asyncio

from fastapi import APIRouter, HTTPException, Response
import tomlkit

from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.plugin_runtime.protocol.envelope import InspectPluginConfigResultPayload
from src.webui.services.plugin_config_service import (
    build_config_apply_note,
    get_plugin_config_bundle_data,
    inspect_plugin_config_via_runtime,
    set_plugin_enabled_on_disk,
    update_plugin_config_data,
    validate_plugin_config_via_runtime,
)

from .schemas import UpdatePluginConfigRequest, UpdatePluginRawConfigRequest
from .support import backup_file, find_plugin_path_by_id, get_plugin_config_path

logger = get_logger("webui.plugin_routes")

router = APIRouter()


async def _inspect_plugin_config_via_runtime(
    plugin_id: str,
    config_data: Optional[Dict[str, Any]] = None,
    *,
    use_provided_config: bool = False,
) -> InspectPluginConfigResultPayload:
    """通过插件运行时解析配置元数据。"""

    return await inspect_plugin_config_via_runtime(
        plugin_id,
        config_data,
        use_provided_config=use_provided_config,
        run_main_loop=run_on_main_loop,
    )


async def _validate_plugin_config_via_runtime(plugin_id: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
    """通过插件运行时对配置进行校验。"""

    return await validate_plugin_config_via_runtime(
        plugin_id,
        config_data,
        run_main_loop=run_on_main_loop,
    )


@router.get("/config/{plugin_id}/bundle")
async def get_plugin_config_bundle(plugin_id: str) -> Dict[str, Any]:
    """一次性返回插件配置页初始化所需的数据，避免重复运行时解析。"""

    logger.info(f"获取插件配置初始化数据: {plugin_id}")
    return await get_plugin_config_bundle_data(
        plugin_id,
        find_plugin_path=find_plugin_path_by_id,
        inspect_runtime=_inspect_plugin_config_via_runtime,
    )


@router.get("/config/{plugin_id}/schema")
async def get_plugin_config_schema(plugin_id: str) -> Dict[str, Any]:
    """按插件 ID 返回配置 Schema。

    Args:
        plugin_id: 插件 ID。

    Returns:
        Dict[str, Any]: 包含 Schema 的响应字典。
    """

    logger.info(f"获取插件配置 Schema: {plugin_id}")

    plugin_path = await asyncio.to_thread(find_plugin_path_by_id, plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    runtime_snapshot = await _inspect_plugin_config_via_runtime(plugin_id)
    if runtime_snapshot.config_error:
        raise HTTPException(status_code=400, detail=runtime_snapshot.config_error)
    if not runtime_snapshot.config_schema:
        raise HTTPException(status_code=500, detail="插件未提供配置定义")
    return {"success": True, "schema": dict(runtime_snapshot.config_schema)}


@router.get("/config/{plugin_id}/raw")
def get_plugin_config_raw(plugin_id: str) -> Dict[str, Any]:
    """获取插件原始 TOML 配置内容。

    Args:
        plugin_id: 插件 ID。

    Returns:
        Dict[str, Any]: 包含原始配置文本的响应字典。
    """

    logger.info(f"获取插件原始配置: {plugin_id}")

    plugin_path = find_plugin_path_by_id(plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    config_path = get_plugin_config_path(plugin_id, plugin_path)
    if not config_path.exists():
        return {"success": True, "config": "", "message": "配置文件不存在"}

    with open(config_path, "r", encoding="utf-8") as file_obj:
        return {"success": True, "config": file_obj.read()}


@router.put("/config/{plugin_id}/raw")
async def update_plugin_config_raw(
    plugin_id: str,
    request: UpdatePluginRawConfigRequest,
) -> Dict[str, Any]:
    """更新插件原始 TOML 配置内容。

    Args:
        plugin_id: 插件 ID。
        request: 原始配置更新请求。

    Returns:
        Dict[str, Any]: 更新结果。
    """

    logger.info(f"更新插件原始配置: {plugin_id}")

    plugin_path = await asyncio.to_thread(find_plugin_path_by_id, plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    config_path = get_plugin_config_path(plugin_id, plugin_path)
    try:
        await asyncio.to_thread(tomlkit.loads, request.config)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"TOML 格式错误: {str(e)}") from e

    def save() -> None:
        backup_path = backup_file(config_path, "backup")
        if backup_path is not None:
            logger.info(f"已备份配置文件: {backup_path}")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(request.config, encoding="utf-8")

    async def write_config() -> None:
        await asyncio.to_thread(save)

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    runtime_status = await run_on_main_loop(
        get_plugin_runtime_manager().apply_plugin_config(plugin_id, write_config)
    )

    logger.info(f"已更新插件原始配置: {plugin_id}")
    return {
        "success": True,
        "message": "配置已保存",
        "runtime_status": runtime_status,
        "note": build_config_apply_note(runtime_status),
    }


@router.get("/config/{plugin_id}")
async def get_plugin_config(plugin_id: str) -> Dict[str, Any]:
    """获取插件配置字典。

    Args:
        plugin_id: 插件 ID。

    Returns:
        Dict[str, Any]: 当前配置响应。
    """

    logger.info(f"获取插件配置: {plugin_id}")

    plugin_path = await asyncio.to_thread(find_plugin_path_by_id, plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    runtime_snapshot = await _inspect_plugin_config_via_runtime(plugin_id)
    if runtime_snapshot.config_error:
        raise HTTPException(status_code=400, detail=runtime_snapshot.config_error)
    return {"success": True, "config": dict(runtime_snapshot.normalized_config)}


@router.put("/config/{plugin_id}")
async def update_plugin_config(
    plugin_id: str,
    request: UpdatePluginConfigRequest,
) -> Dict[str, Any]:
    """更新插件结构化配置。

    Args:
        plugin_id: 插件 ID。
        request: 结构化配置更新请求。

    Returns:
        Dict[str, Any]: 更新结果。
    """

    logger.info(f"更新插件配置: {plugin_id}")
    return await update_plugin_config_data(
        plugin_id,
        config=request.config,
        enabled=request.enabled,
        find_plugin_path=find_plugin_path_by_id,
        inspect_runtime=_inspect_plugin_config_via_runtime,
        validate_runtime=_validate_plugin_config_via_runtime,
        run_main_loop=run_on_main_loop,
    )


@router.post("/config/{plugin_id}/reset")
async def reset_plugin_config(plugin_id: str) -> Dict[str, Any]:
    """重置插件配置文件。

    Args:
        plugin_id: 插件 ID。

    Returns:
        Dict[str, Any]: 重置结果。
    """

    logger.info(f"重置插件配置: {plugin_id}")

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    plugin_path = await asyncio.to_thread(find_plugin_path_by_id, plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    config_path = get_plugin_config_path(plugin_id, plugin_path)
    if not await asyncio.to_thread(config_path.exists):
        return {"success": True, "message": "配置文件不存在，无需重置"}

    backup_path: Optional[Path] = None

    async def reset_config_file() -> None:
        nonlocal backup_path
        backup_path = await asyncio.to_thread(backup_file, config_path, "reset", True)

    try:
        runtime_status = await run_on_main_loop(
            get_plugin_runtime_manager().apply_plugin_config(plugin_id, reset_config_file)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=f"插件状态同步失败：{exc}") from exc

    logger.info(f"已重置插件配置: {plugin_id}，备份: {backup_path}")
    return {
        "success": True,
        "message": "配置已重置",
        "runtime_status": runtime_status,
        "note": build_config_apply_note(runtime_status),
        "backup": str(backup_path) if backup_path is not None else "",
    }


@router.post("/config/{plugin_id}/toggle")
async def toggle_plugin(plugin_id: str) -> Dict[str, Any]:
    """切换插件启用状态。

    Args:
        plugin_id: 插件 ID。

    Returns:
        Dict[str, Any]: 切换结果。
    """

    logger.info(f"切换插件状态: {plugin_id}")

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    try:
        new_enabled = False

        async def write_config() -> None:
            nonlocal new_enabled
            plugin_path = await asyncio.to_thread(find_plugin_path_by_id, plugin_id)
            if plugin_path is None:
                raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")
            config_path = get_plugin_config_path(plugin_id, plugin_path)
            # 开关是宿主保留配置，直接读写磁盘，避免启用缺包插件前先冷导入其代码。
            new_enabled, _ = await set_plugin_enabled_on_disk(plugin_id, plugin_path, config_path)

        runtime_status = await run_on_main_loop(
            get_plugin_runtime_manager().apply_plugin_config(plugin_id, write_config)
        )
        status = "启用" if new_enabled else "禁用"
        logger.info(f"插件 {plugin_id} 配置已{status}，运行时状态：{runtime_status}")
        message, note = {
            "success": ("插件已启用", "状态更改已同步到插件运行时"),
            "inactive": ("插件已禁用", "状态更改已同步到插件运行时"),
            "pending_dependencies": ("已启用，正在准备依赖", "宿主正在准备插件依赖，完成后自动恢复"),
            "config_error": ("配置错误，插件业务暂停", "请在插件设置中修正配置"),
            "stopped": (f"插件{status}配置已保存", "运行时尚未启动"),
        }[runtime_status]
        return {
            "success": True, "enabled": new_enabled, "runtime_status": runtime_status,
            "message": message, "note": note,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=f"插件状态同步失败：{exc}") from exc


async def _request_config_widgets(plugin_id: str, action_id: Optional[str] = None) -> Dict[str, Any]:
    from src.plugin_runtime.config_widgets import ConfigWidgetSnapshot
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    try:
        data = await run_on_main_loop(get_plugin_runtime_manager().config_widgets(plugin_id, action_id))
        return ConfigWidgetSnapshot.model_validate(data).model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/config/{plugin_id}/widgets")
async def get_config_widgets(
    plugin_id: str, response: Response) -> Dict[str, Any]:
    """获取运行时快照；二维码不允许 HTTP 缓存。"""
    response.headers["Cache-Control"] = "no-store"
    return await _request_config_widgets(plugin_id)


@router.post("/config/{plugin_id}/widgets/{action_id}")
async def invoke_config_widget(
    plugin_id: str, action_id: str, response: Response) -> Dict[str, Any]:
    """执行当前插件声明的按钮，不接受配置补丁或任意方法名。"""
    response.headers["Cache-Control"] = "no-store"
    return await _request_config_widgets(plugin_id, action_id)
