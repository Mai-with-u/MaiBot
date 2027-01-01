from dataclasses import replace
from datetime import datetime
import base64
import io

from PIL import Image

from src.common.database.database import get_db_session
from src.common.database.database_model import ModelUsage
from src.common.logger import get_logger
from src.common.utils.safe_image import open_safe_image
from src.config.model_configs import ModelInfo, ModelPricePeriod
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextImagePart,
    ContextItem,
    SystemMessageItem,
    UserMessageItem,
)

from .model_client.base_client import UsageRecord

logger = get_logger("消息压缩工具")


def compress_messages(items: list[ContextItem], img_target_size: int = 1 * 1024 * 1024) -> list[ContextItem]:
    """
    压缩消息列表中的图片
    :param messages: 消息列表
    :param img_target_size: 图片目标大小，默认1MB
    :return: 压缩后的消息列表
    """

    def is_animated_image(image: Image.Image) -> bool:
        """安全判断 Pillow 图像是否为动图（JPEG/BMP 等子类不定义 is_animated 属性）。"""
        return bool(getattr(image, "is_animated", False))

    def reformat_static_image(image_data: bytes) -> tuple[bytes, str | None]:
        """
        将静态图片转换为JPEG格式
        :param image_data: 图片数据
        :return: 转换后的图片数据，以及成功转成 JPEG 时的格式名
        """
        try:
            with open_safe_image(image_data) as image:
                # 仅在非动图时进行格式转换
                if (
                    not is_animated_image(image)
                    and image.format
                    and (image.format.upper() in ["JPEG", "JPG", "PNG", "WEBP", "BMP"])
                ):
                    reformated_image_data = io.BytesIO()
                    img_to_save = image
                    if img_to_save.mode in ("RGBA", "LA", "P"):
                        img_to_save = img_to_save.convert("RGB")
                    img_to_save.save(reformated_image_data, format="JPEG", quality=95, optimize=True)
                    return reformated_image_data.getvalue(), "jpeg"

            return image_data, None
        except Exception as e:
            logger.error(f"图片转换格式失败: {str(e)}")
            return image_data, None

    def rescale_image(
        image_data: bytes,
        scale: float,
    ) -> tuple[bytes, tuple[int, int] | None, tuple[int, int] | None, str | None]:
        """
        缩放图片
        :param image_data: 图片数据
        :param scale: 缩放比例
        :return: 缩放后的图片数据、原始尺寸、新尺寸和输出格式
        """
        try:
            with open_safe_image(image_data) as image:
                # 原始尺寸
                original_size = (image.width, image.height)

                # 计算新的尺寸，防止为0
                new_w = max(1, int(original_size[0] * scale))
                new_h = max(1, int(original_size[1] * scale))
                new_size = (new_w, new_h)

                output_buffer = io.BytesIO()

                if is_animated_image(image):
                    # GIF 只取首帧静态图，避免逐帧缩放占住调用线程。
                    image.seek(0)
                    resized_image = image.copy().convert("RGB")
                    resized_image = resized_image.resize(new_size, Image.Resampling.LANCZOS)
                else:
                    # 静态图片，直接缩放保存
                    resized_image = image.resize(new_size, Image.Resampling.LANCZOS)
                    if resized_image.mode in ("RGBA", "LA", "P"):
                        resized_image = resized_image.convert("RGB")
                resized_image.save(output_buffer, format="JPEG", quality=95, optimize=True)

            return output_buffer.getvalue(), original_size, new_size, "jpeg"

        except Exception as e:
            logger.error(f"图片缩放失败: {str(e)}")
            import traceback

            logger.error(traceback.format_exc())
            return image_data, None, None, None

    def compress_base64_image(
        base64_data: str,
        image_format: str,
        target_size: int = 1 * 1024 * 1024,
    ) -> tuple[str, str]:
        if len(base64_data) <= target_size:
            return image_format, base64_data

        original_b64_data_size = len(base64_data)  # 计算原始数据大小

        image_data = base64.b64decode(base64_data)

        # 先尝试转换格式为JPEG
        image_data, reformatted_format = reformat_static_image(image_data)
        base64_data = base64.b64encode(image_data).decode("utf-8")
        active_format = reformatted_format or image_format
        if len(base64_data) <= target_size:
            # 如果转换后小于目标大小，直接返回
            logger.info(f"成功将图片转为JPEG格式，编码后大小: {len(base64_data) / 1024:.1f}KB")
            return active_format, base64_data

        # 如果转换后仍然大于目标大小，进行尺寸压缩
        scale = target_size / len(base64_data)
        image_data, original_size, new_size, scaled_format = rescale_image(image_data, scale)
        base64_data = base64.b64encode(image_data).decode("utf-8")
        if scaled_format:
            active_format = scaled_format

        if original_size and new_size:
            logger.info(
                f"压缩图片: {original_size[0]}x{original_size[1]} -> {new_size[0]}x{new_size[1]}\n"
                f"压缩前大小: {original_b64_data_size / 1024:.1f}KB, 压缩后大小: {len(base64_data) / 1024:.1f}KB"
            )

        return active_format, base64_data

    def rebuild_item_with_compressed_images(item: ContextItem) -> ContextItem:
        """重建含图片的消息 Item，并只清除被修改 Item 自身的 replay fragment。"""

        if not isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem)):
            return item
        if not any(isinstance(part, ContextImagePart) for part in item.parts):
            return item

        compressed_parts = []
        changed = False
        for part in item.parts:
            if not isinstance(part, ContextImagePart):
                compressed_parts.append(part)
                continue
            image_format, image_base64 = compress_base64_image(
                part.image_base64,
                part.image_format,
                target_size=img_target_size,
            )
            # 重新编码可能让图片变大，只有确实缩小的图片才能用于请求体重试。
            if len(image_base64) >= len(part.image_base64):
                compressed_parts.append(part)
                continue
            compressed_parts.append(ContextImagePart(image_format=image_format, image_base64=image_base64))
            changed = True
        if not changed:
            return item
        if isinstance(item, AssistantMessageItem):
            return replace(item, parts=tuple(compressed_parts), replay=None)
        return replace(item, parts=tuple(compressed_parts))

    return [rebuild_item_with_compressed_images(item) for item in items]


# 供应商在响应中上报过 Prompt 缓存用量的模型，按 (api_provider, model_identifier) 记住。
# 部分供应商（如 StepFun）只在命中时返回缓存字段，首次命中前该模型的用量不计入缓存统计；
# 进程重启后集合清空，出现命中后自动恢复，无需任何配置。
_CACHE_REPORTING_MODELS: set[tuple[str, str]] = set()


class LLMUsageRecorder:
    """
    LLM使用情况记录器
    """

    def __init__(self):
        pass

    @staticmethod
    def _resolve_prices(model_info: ModelInfo, request_started_at: datetime) -> ModelInfo | ModelPricePeriod:
        """按请求开始的服务器本地日期与时间选择一整组单价。"""

        local_dt = request_started_at.astimezone()
        if model_info.price_excluded_dates and local_dt.strftime("%Y-%m-%d") in model_info.price_excluded_dates:
            return model_info

        local_time = local_dt.strftime("%H:%M")
        is_weekday = local_dt.weekday() < 5
        for period in model_info.price_periods:
            if period.weekdays_only and not is_weekday:
                continue
            if period.start_time < period.end_time:
                matches = period.start_time <= local_time < period.end_time
            else:
                matches = local_time >= period.start_time or local_time < period.end_time
            if matches:
                return period
        return model_info

    @staticmethod
    def _calculate_input_cost(
        model_info: ModelInfo,
        model_usage: UsageRecord,
        prices: ModelInfo | ModelPricePeriod | None = None,
    ) -> float:
        """计算输入 token 费用，区分缓存命中与未命中部分。

        缓存命中部分按当前档位的 cache_price_in 计费，该值为 0 即命中免费；
        未命中部分按 price_in 计费。供应商未返回缓存用量时全部按 price_in 计费。
        """

        if prices is None:
            prices = model_info
        prompt_tokens = model_usage.prompt_tokens or 0

        cache_hit_tokens = model_usage.prompt_cache_hit_tokens or 0
        cache_miss_tokens = model_usage.prompt_cache_miss_tokens or 0
        if cache_miss_tokens == 0 and cache_hit_tokens > 0:
            cache_miss_tokens = max(prompt_tokens - cache_hit_tokens, 0)
        if cache_hit_tokens + cache_miss_tokens == 0:
            cache_miss_tokens = prompt_tokens

        cached_cost = (cache_hit_tokens / 1000000) * prices.cache_price_in
        uncached_cost = (cache_miss_tokens / 1000000) * prices.price_in
        return cached_cost + uncached_cost

    def record_usage_to_database(
        self,
        model_info: ModelInfo,
        model_usage: UsageRecord,
        user_id: str,
        request_type: str,
        task_name: str | None = None,
        session_id: str = "",
        time_cost: float = 0.0,
        *,
        request_started_at: datetime,
    ):
        recorded_at = datetime.now()
        prices = self._resolve_prices(model_info, request_started_at)
        input_cost = self._calculate_input_cost(model_info, model_usage, prices)
        output_cost = (model_usage.completion_tokens / 1000000) * prices.price_out
        total_cost = round(input_cost + output_cost, 6)
        cache_model_key = (model_info.api_provider, model_info.model_identifier)
        if model_usage.prompt_cache_reported:
            _CACHE_REPORTING_MODELS.add(cache_model_key)
        try:
            with get_db_session() as session:
                record = ModelUsage(
                    model_name=model_info.model_identifier,
                    model_assign_name=model_info.name,
                    model_api_provider_name=model_info.api_provider,
                    session_id=session_id.strip(),
                    task_name=task_name,
                    request_type=request_type,
                    time_cost=round(time_cost or 0.0, 3),
                    timestamp=recorded_at,
                    prompt_tokens=model_usage.prompt_tokens or 0,
                    completion_tokens=model_usage.completion_tokens or 0,
                    total_tokens=model_usage.total_tokens or 0,
                    # 是否展示缓存统计由服务商行为自动探测，与价格配置无关：
                    # 本次响应上报了缓存字段，或该模型此前上报过（零命中时部分供应商不返回字段，
                    # 记住之后这些调用按全部未命中计入统计）。
                    prompt_cache_enabled=(
                        model_usage.prompt_cache_reported or cache_model_key in _CACHE_REPORTING_MODELS
                    ),
                    prompt_cache_hit_tokens=model_usage.prompt_cache_hit_tokens or 0,
                    prompt_cache_miss_tokens=model_usage.prompt_cache_miss_tokens or 0,
                    cost=total_cost or 0.0,
                )
                session.add(record)
            logger.debug(
                f"Token使用情况 - 模型: {model_usage.model_name}, "
                f"用户: {user_id}, 类型: {request_type}, "
                f"提示词: {model_usage.prompt_tokens}, 完成: {model_usage.completion_tokens}, "
                f"总计: {model_usage.total_tokens}"
            )
        except Exception:
            logger.exception(
                f"保存模型用量失败，模型={model_info.name}，类型={request_type}，"
                f"session={session_id}，总 token={model_usage.total_tokens}"
            )


llm_usage_recorder = LLMUsageRecorder()
