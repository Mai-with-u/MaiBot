"""v45 到 v46：文件记录、聊天归属和文本解析状态。"""

from typing import cast

from sqlalchemy import Table, inspect

from src.files.models import FileAsset, FileBinding, FileParse

from .models import MigrationExecutionContext


def migrate_v45_to_v46(context: MigrationExecutionContext) -> None:
    for model in (FileAsset, FileBinding, FileParse):
        cast(Table, inspect(model).local_table).create(context.connection, checkfirst=True)
