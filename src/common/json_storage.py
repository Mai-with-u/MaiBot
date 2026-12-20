"""运行状态的 JSON 原子提交与 Windows 文件共享语义。"""

from pathlib import Path
from typing import Any, Dict

import io
import json

from src.common.atomic_file import open_shared_reader as _open_json_reader
from src.common.atomic_file import write_private


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    write_private(path, json.dumps(payload, ensure_ascii=False))


def read_json(path: Path) -> Dict[str, Any]:
    with io.open(path, "r", encoding="utf-8-sig", opener=_open_json_reader) as handle:
        return json.load(handle)


