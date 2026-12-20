from dataclasses import dataclass


@dataclass(frozen=True)
class KnowledgeRetrievalPolicy:
    """知识补全的请求级策略，不改写共享检索器的配置。"""

    key: str = "knowledge-v1"
    fusion_method: str = "weighted_rrf"
    always_use_sparse: bool = True


KNOWLEDGE_POLICY = KnowledgeRetrievalPolicy()
