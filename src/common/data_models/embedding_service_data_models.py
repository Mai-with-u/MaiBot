"""Embedding 服务层共享数据模型。"""

from dataclasses import dataclass, field

from src.common.data_models.llm_service_data_models import LLMEmbeddingResult

EmbeddingResult = LLMEmbeddingResult


@dataclass(slots=True)
class ImageEmbeddingResult(LLMEmbeddingResult):
    """图片嵌入结果及其预处理协议。"""

    mime_type: str = field(default_factory=str)
    preprocess_version: str = field(default_factory=str)


__all__ = [
    "EmbeddingResult",
    "ImageEmbeddingResult",
]
