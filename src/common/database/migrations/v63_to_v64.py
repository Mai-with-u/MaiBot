from sqlalchemy import inspect

from .models import MigrationExecutionContext


def migrate_v63_to_v64(context: MigrationExecutionContext) -> None:
    """旧记录没有原件删除时间，清理任务首次确认文件缺失时开始计时。"""
    columns = inspect(context.connection).get_columns("images")
    if not any(column["name"] == "file_missing_since" for column in columns):
        context.connection.exec_driver_sql("ALTER TABLE images ADD COLUMN file_missing_since DATETIME")
