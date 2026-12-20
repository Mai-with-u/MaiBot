"""数据库服务模块。"""

from datetime import date, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type, cast

from sqlalchemy import delete, func, update
from sqlmodel import SQLModel, select

import asyncio
import json
import time

from src.common.database.database import get_db_session
from src.common.database.database_model import ToolRecord
from src.common.logger import get_logger

if TYPE_CHECKING:
    from src.chat.message_receive.chat_manager import BotChatSession

logger = get_logger("database_service")


def _to_msgpack_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {_to_msgpack_value(key): _to_msgpack_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_msgpack_value(item) for item in value]
    return value


def _to_dict(record: SQLModel) -> Dict[str, Any]:
    return _to_msgpack_value(record.model_dump())


def _get_model_field(model_class: Type[SQLModel], field_name: str) -> Any:
    if field_name not in model_class.model_fields:
        raise ValueError(f"{model_class.__name__} 不存在字段 {field_name}")
    return getattr(model_class, field_name)


def _build_filters(model_class: Type[SQLModel], filters: Optional[Dict[str, Any]] = None) -> List[Any]:
    if not filters:
        return []
    return [_get_model_field(model_class, field_name) == value for field_name, value in filters.items()]


def _apply_order_by(statement: Any, model_class: Type[SQLModel], order_by: Optional[str | List[str]] = None) -> Any:
    if not order_by:
        return statement

    order_fields = [order_by] if isinstance(order_by, str) else order_by
    clauses = []
    for item in order_fields:
        descending = item.startswith("-")
        field_name = item[1:] if descending else item
        field = _get_model_field(model_class, field_name)
        clauses.append(field.desc() if descending else field.asc())
    return statement.order_by(*clauses)


def _db_save_sync(
    model_class: Type[SQLModel],
    data: Dict[str, Any],
    key_field: Optional[str] = None,
    key_value: Optional[Any] = None,
) -> Dict[str, Any]:
    with get_db_session() as session:
        for field_name in data:
            _get_model_field(model_class, field_name)
        record = None
        if key_field and key_value is not None:
            key_column = _get_model_field(model_class, key_field)
            record = session.exec(cast(Any, select(model_class).where(key_column == key_value))).first()

        if record is None:
            record = model_class(**data)
        else:
            for field_name, value in data.items():
                setattr(record, field_name, value)

        session.add(record)
        session.flush()
        session.refresh(record)
        return _to_dict(record)


async def db_save(
    model_class: Type[SQLModel],
    data: Dict[str, Any],
    key_field: Optional[str] = None,
    key_value: Optional[Any] = None,
) -> Dict[str, Any]:
    return await asyncio.to_thread(_db_save_sync, model_class, data, key_field, key_value)


def _db_get_sync(
    model_class: Type[SQLModel],
    filters: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
    order_by: Optional[str | List[str]] = None,
    single_result: bool = False,
) -> Optional[Dict[str, Any]] | List[Dict[str, Any]]:
    with get_db_session(auto_commit=False) as session:
        statement = select(model_class)
        if conditions := _build_filters(model_class, filters):
            statement = statement.where(*conditions)
        statement = _apply_order_by(statement, model_class, order_by)
        if single_result:
            record = session.exec(cast(Any, statement.limit(1))).first()
            return _to_dict(record) if record is not None else None
        if limit:
            statement = statement.limit(limit)
        results = session.exec(cast(Any, statement)).all()
        return [_to_dict(item) for item in results]


async def db_get(
    model_class: Type[SQLModel],
    filters: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
    order_by: Optional[str | List[str]] = None,
    single_result: bool = False,
) -> Optional[Dict[str, Any]] | List[Dict[str, Any]]:
    return await asyncio.to_thread(_db_get_sync, model_class, filters, limit, order_by, single_result)


def _db_update_sync(model_class: Type[SQLModel], data: Dict[str, Any], filters: Optional[Dict[str, Any]] = None) -> int:
    with get_db_session() as session:
        for field_name in data:
            _get_model_field(model_class, field_name)
        statement = update(model_class)
        if conditions := _build_filters(model_class, filters):
            statement = statement.where(*conditions)
        if not data:
            return 0
        result = session.exec(statement.values(**data))
        return result.rowcount


async def db_update(model_class: Type[SQLModel], data: Dict[str, Any], filters: Optional[Dict[str, Any]] = None) -> int:
    return await asyncio.to_thread(_db_update_sync, model_class, data, filters)


def _db_delete_sync(model_class: Type[SQLModel], filters: Optional[Dict[str, Any]] = None) -> int:
    with get_db_session() as session:
        statement = delete(model_class)
        if conditions := _build_filters(model_class, filters):
            statement = statement.where(*conditions)
        result = session.exec(statement)
        return result.rowcount


async def db_delete(model_class: Type[SQLModel], filters: Optional[Dict[str, Any]] = None) -> int:
    return await asyncio.to_thread(_db_delete_sync, model_class, filters)


def _db_count_sync(model_class: Type[SQLModel], filters: Optional[Dict[str, Any]] = None) -> int:
    with get_db_session(auto_commit=False) as session:
        statement = select(func.count()).select_from(model_class)
        if conditions := _build_filters(model_class, filters):
            statement = statement.where(*conditions)
        result = session.exec(cast(Any, statement)).one()
        return int(result)


async def db_count(model_class: Type[SQLModel], filters: Optional[Dict[str, Any]] = None) -> int:
    return await asyncio.to_thread(_db_count_sync, model_class, filters)


async def store_tool_info(
    chat_stream: "BotChatSession",
    tool_id: str = "",
    tool_data: Optional[Dict[str, Any]] = None,
    tool_name: str = "",
    tool_reasoning: str = "",
) -> Dict[str, Any]:
    record_data = {
        "tool_id": tool_id or str(int(time.time() * 1000000)),
        "timestamp": datetime.now(),
        "session_id": chat_stream.session_id,
        "tool_name": tool_name,
        "tool_data": json.dumps(tool_data or {}, ensure_ascii=False),
        "tool_reasoning": tool_reasoning,
    }

    saved_record = await db_save(ToolRecord, data=record_data, key_field="tool_id", key_value=record_data["tool_id"])
    logger.debug(f"[DatabaseService] 成功存储工具信息: {tool_name} (ID: {record_data['tool_id']})")
    return saved_record
