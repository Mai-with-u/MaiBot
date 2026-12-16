"""QQ 官方适配器共享原子文件写入。"""

from pathlib import Path
from typing import Optional

import os
import tempfile


def atomic_write_text(
    path: Path,
    content: str,
    *,
    prefix: str = ".tmp-",
    newline: Optional[str] = None,
) -> None:
    """使用同目录临时文件、fsync 与 os.replace 原子写入 UTF-8 文本，失败时清理临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
