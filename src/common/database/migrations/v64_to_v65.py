"""v64 schema 升级到 v65：清理已被复合或表达式索引覆盖的冗余 B-tree 索引。"""

from .models import MigrationExecutionContext
from .schema import SQLiteSchemaInspector

_REDUNDANT_INDEXES = (
    "ix_mai_messages_session_id",
    "ix_tool_records_session_id",
    "ix_tool_records_tool_name",
    "ix_jargons_content",
)


def migrate_v64_to_v65(context: MigrationExecutionContext) -> None:
    """补齐覆盖复合索引并删除不再需要的冗余单列索引。"""

    connection = context.connection
    schema_inspector = SQLiteSchemaInspector()
    if schema_inspector.table_exists(connection, "mai_messages"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mai_messages_session_id_timestamp "
            "ON mai_messages (session_id, timestamp)"
        )
    if schema_inspector.table_exists(connection, "tool_records"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_tool_records_session_timestamp "
            "ON tool_records (session_id, timestamp)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_tool_records_tool_name_timestamp "
            "ON tool_records (tool_name, timestamp)"
        )
    for index_name in _REDUNDANT_INDEXES:
        connection.exec_driver_sql(f"DROP INDEX IF EXISTS {index_name}")
