"""服务层与日志热路径的性能回归。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

import asyncio
import logging

import pytest
from sqlalchemy.sql.dml import Delete

from src.common.logger import WebSocketLogHandler
from src.config.config_base import AttrDocBase, ConfigBase
from src.services import model_task_usage_service, recent_chat_memory
from src.services.recent_chat_memory import RecentChatMemorySearch


class _RunningLoop:
    def is_closed(self) -> bool:
        return False

    def is_running(self) -> bool:
        return True

    def __init__(self) -> None:
        self.scheduled: list[tuple[Any, ...]] = []

    def call_soon_threadsafe(self, *args: Any) -> None:
        self.scheduled.append(args)


class _DocsProbe(ConfigBase):
    nickname: str = "mai"
    """机器人昵称"""


def test_recent_chat_memory_reuses_retriever_and_trims_window() -> None:
    """不同 window_size 复用同一个检索器，并且只把最近的非空消息送进去。"""

    created: list[Any] = []
    seen: list[list[str]] = []

    class _Retriever:
        def __init__(self, **kwargs: Any) -> None:
            self.config = kwargs["config"]
            self.paragraph_vector_store = kwargs["paragraph_vector_store"]
            self.graph_vector_store = kwargs["graph_vector_store"]
            self.graph_store = kwargs["graph_store"]
            self.metadata_store = kwargs["metadata_store"]
            self.embedding_manager = kwargs["embedding_manager"]
            self.sparse_index = kwargs["sparse_index"]
            created.append(self)

        async def retrieve_from_messages(self, messages: Any, top_k: int, scope: Any) -> list[Any]:
            del top_k, scope
            seen.append(list(messages))
            return []

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(recent_chat_memory, "TopicGraphRetriever", _Retriever)
    paragraphs = object()
    graph_vectors = object()
    metadata_store = SimpleNamespace(get_paragraphs_by_hashes=lambda hashes: {})

    def _resolve_scope(chat_id: str, shared_chat_ids: Any, *, paragraphs_only: bool) -> SimpleNamespace:
        assert paragraphs_only
        del chat_id, shared_chat_ids
        return SimpleNamespace(paragraph_ids={"paragraph-1"})

    kernel = SimpleNamespace(
        _is_chat_filtered=lambda **kwargs: False,
        _runtime_capability_status=lambda: {
            "available_channels": {"embedding", "vector_read", "graph", "metadata"}
        },
        _get_search_hit_service=lambda: SimpleNamespace(_resolve_retrieval_scope=_resolve_scope),
        _cfg=lambda key, default: default,
        _dual_vector_pools_enabled=lambda: True,
        paragraph_vector_store=paragraphs,
        graph_vector_store=graph_vectors,
        vector_store=object(),
        graph_store=object(),
        metadata_store=metadata_store,
        embedding_manager=object(),
        sparse_index=object(),
        _relation_graph_projection_lock=object(),
        _filter_user_visible_hits=lambda hits: hits,
        _filter_hits_by_retrieval_type_scope=lambda hits, **kwargs: hits,
    )
    messages = ["", "   ", "m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8", "m9", "m10", "m11", "m12", "m13"]
    non_empty = [item for item in messages if item and item.strip()]
    searcher = RecentChatMemorySearch()

    async def _run() -> None:
        from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

        kernel_for_search = cast(SDKMemoryKernel, kernel)
        await searcher.search(
            kernel_for_search,
            messages=messages,
            chat_id="chat",
            group_id="group",
            shared_chat_ids=(),
            window_size=6,
            limit=3,
        )
        await searcher.search(
            kernel_for_search,
            messages=messages,
            chat_id="chat",
            group_id="group",
            shared_chat_ids=(),
            window_size=12,
            limit=3,
        )

    try:
        asyncio.run(_run())
    finally:
        monkeypatch.undo()

    assert len(created) == 1
    assert searcher.retriever is created[0]
    assert seen == [non_empty[-6:], non_empty[-12:]]


def test_model_task_usage_prunes_once_per_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """连续写入只构造并执行一次过期删除。"""

    deletes = 0

    class _Session:
        def __enter__(self) -> "_Session":
            return self

        def __exit__(self, *args: Any) -> bool:
            del args
            return False

        def exec(self, statement: Any) -> None:
            nonlocal deletes
            if isinstance(statement, Delete):
                deletes += 1

    monkeypatch.setattr(model_task_usage_service, "get_db_session", lambda: _Session())
    monkeypatch.setattr(model_task_usage_service, "_last_prune_at", float("-inf"))
    for _ in range(10):
        model_task_usage_service.record_model_task_usage(
            "planner",
            "model",
            "identifier",
            "provider",
            0.1,
            True,
            datetime(2026, 12, 6, 12, 0, 0),
        )
    assert deletes == 1


def test_websocket_log_handler_without_subscribers_does_not_schedule() -> None:
    """没有日志订阅者时不格式化、也不向事件循环投递任务。"""

    handler = WebSocketLogHandler()
    loop = _RunningLoop()
    handler.set_loop(loop)
    record = logging.LogRecord(
        name="perf",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    handler.emit(record)
    assert loop.scheduled == []


def test_config_base_does_not_cache_ast_module() -> None:
    """实例化配置只保留字段说明，不再把源码和 ast.Module 放进无界缓存。"""

    probe = _DocsProbe()
    assert probe.field_docs["nickname"] == "机器人昵称"
    parser = AttrDocBase._parse_class_source
    assert not hasattr(parser, "cache_info")
