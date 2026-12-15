"""插件运行时的浏览器渲染能力。"""

from typing import TYPE_CHECKING, Any, Dict

from src.common.logger import get_logger

if TYPE_CHECKING:
    from src.services.html_render_service import HtmlRenderRequest

logger = get_logger("plugin_runtime.integration")


def _coerce_int(value: Any, default: int) -> int:
    """将任意值尽量转换为整数。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    """将任意值尽量转换为浮点数。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: Any, default: bool = False) -> bool:
    """将任意值转换为布尔值。"""
    if value is None:
        return default
    if isinstance(value, str):
        normalized_value = value.strip().lower()
        if normalized_value in {"0", "false", "no", "off"}:
            return False
        if normalized_value in {"1", "true", "yes", "on"}:
            return True
    return bool(value)


def _build_html_render_request(args: Dict[str, Any]) -> "HtmlRenderRequest":
    """根据 capability 调用参数构造渲染请求。"""
    from src.services.html_render_service import HtmlRenderRequest

    viewport = args.get("viewport", {})
    viewport_width = 900
    viewport_height = 500
    if isinstance(viewport, dict):
        viewport_width = _coerce_int(viewport.get("width"), viewport_width)
        viewport_height = _coerce_int(viewport.get("height"), viewport_height)

    render_timeout_ms = args.get("render_timeout_ms")
    if render_timeout_ms is None:
        render_timeout_ms = args.get("timeout_ms")

    return HtmlRenderRequest(
        html=str(args.get("html", "") or ""),
        selector=str(args.get("selector", "body") or "body"),
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        device_scale_factor=_coerce_float(args.get("device_scale_factor"), 2.0),
        full_page=_coerce_bool(args.get("full_page"), False),
        omit_background=_coerce_bool(args.get("omit_background"), False),
        wait_until=str(args.get("wait_until", "load") or "load"),
        wait_for_selector=str(args.get("wait_for_selector", "") or ""),
        wait_for_timeout_ms=_coerce_int(args.get("wait_for_timeout_ms"), 0),
        timeout_ms=_coerce_int(render_timeout_ms, 0),
        allow_network=_coerce_bool(args.get("allow_network"), False),
    )


async def html2png(plugin_id: str, capability: str, args: Dict[str, Any]) -> Any:
    """将 HTML 内容渲染为 PNG 图片。"""
    del plugin_id, capability
    try:
        from src.services.html_render_service import get_html_render_service

        request = _build_html_render_request(args)
        result = await get_html_render_service().render_html_to_png(request)
        return {"success": True, "result": result.to_payload()}
    except Exception as exc:
        logger.error(f"[cap.render.html2png] 执行失败: {exc}", exc_info=True)
        return {"success": False, "error": str(exc)}
