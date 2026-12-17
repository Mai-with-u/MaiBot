"""
WebUI TOML 工具兼容重导出壳。

纯 TOML 合并与格式化已下沉至 ``src.common.utils.toml_utils``，此处仅保留依赖 FastAPI 的
配置版本校验与带锁编辑辅助，并重导出公共 TOML 工具以兼容现有调用方。
"""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterator

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from tomlkit import TOMLDocument

import json
import tomlkit

from src.common.atomic_file import write_private
from src.common.utils.toml_utils import (
    BOT_CONFIG_SKIP_PATHS,
    _create_inline_table,
    _create_toml_item,
    _format_toml_value,
    _update_toml_doc,
    save_toml_with_format,
)
from src.config.config_utils import BOT_CONFIG_WRITE_LOCK

__all__ = [
    "BOT_CONFIG_SKIP_PATHS",
    "_create_inline_table",
    "_create_toml_item",
    "_format_toml_value",
    "_update_toml_doc",
    "config_revision",
    "edit_bot_config",
    "save_toml_with_format",
    "write_private",
]


def config_revision(value: Any) -> str:
    """按客户端读取的配置内容比较版本，分节保存时只校验编辑的部分。"""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=jsonable_encoder)
    return sha256(payload.encode("utf-8")).hexdigest()


@contextmanager
def edit_bot_config(path: Path) -> Iterator[TOMLDocument]:
    """在同一次加锁期间读取、修改并保存配置。调用方验证失败时不写盘。"""
    with BOT_CONFIG_WRITE_LOCK:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="配置文件不存在") from exc
        # 向文件末尾的数组表追加条目时，tomlkit 需要已有行以换行结束。
        document = tomlkit.loads(raw if raw.endswith("\n") else raw + "\n")
        yield document
        output = tomlkit.dumps(document)
        tomlkit.loads(output)
        write_private(path, output)
