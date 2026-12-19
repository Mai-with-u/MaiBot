"""按原值保存模型输入指纹。只在重建时查询，日常写入使用独立的增量字典。"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from heapq import merge
from io import BytesIO
from itertools import islice
from pathlib import Path
from typing import Dict, Iterator, Mapping, Optional, TextIO, Tuple, Union

import json
import re


_PREFIXES = ("entity:", "paragraph:", "relation:")
_TAGS = {prefix: bytes([i]) for i, prefix in enumerate(_PREFIXES)}
_HEX = re.compile("[0-9a-f]{64}")
_BLOCK = 512 * 1024


def _encode_key(key: str) -> Optional[bytes]:
    tag = _TAGS.get(key[:-64])
    return tag + bytes.fromhex(key[-64:]) if tag is not None and _HEX.fullmatch(key[-64:]) else None


@dataclass(frozen=True)
class _Records:
    """每行由类型字节、32 字节标识和可选的 32 字节输入指纹组成。"""

    data: bytes
    width: int

    def __len__(self) -> int:
        return len(self.data) // self.width

    def __getitem__(self, index: int) -> bytes:
        start = index * self.width
        if start < 0 or start >= len(self.data):
            raise IndexError(index)
        return self.data[start : start + 33]

    def lookup(self, key: bytes) -> Optional[str]:
        row = bisect_left(self, key)
        if row == len(self) or self[row] != key:
            return None
        end = (row + 1) * self.width
        return self.data[end - 32 : end].hex()

    def items(self) -> Iterator[Tuple[str, str]]:
        for offset in range(0, len(self.data), self.width):
            name = self.data[offset + 1 : offset + 33].hex()
            value = name if self.width == 33 else self.data[offset + 33 : offset + 65].hex()
            yield _PREFIXES[self.data[offset]] + name, value


def _read_pairs(stream: TextIO) -> Iterator[Tuple[str, str]]:
    """按保存器的字段分隔符切块，JSON 解码器负责处理字符串中的转义和标点。"""
    if stream.read(1) != "{":
        raise ValueError("非标准输入指纹布局")
    pending = ""
    while chunk := stream.read(_BLOCK):
        pending += chunk
        if len(chunk) < _BLOCK:
            break
        cut = pending.rfind('", "')
        if cut < 0:
            raise ValueError("未找到输入指纹分隔符")
        yield from json.loads("{" + pending[: cut + 1] + "}", object_pairs_hook=list)
        pending = pending[cut + 3 :]
    yield from json.loads("{" + pending, object_pairs_hook=list)


class InputFingerprints(Mapping[str, str]):
    """磁盘格式与普通字典相同。快照共享不可变基表，增量覆盖同名旧记录。"""

    def __init__(self, same: bytes = b"", different: bytes = b"", updates: Optional[Dict[str, str]] = None) -> None:
        self._same = _Records(same, 33)
        self._different = _Records(different, 65)
        self._updates = updates if updates is not None else {}

    @classmethod
    def read(cls, path: Path) -> Union[InputFingerprints, Dict[str, str]]:
        same = BytesIO()
        different = BytesIO()
        others: Dict[str, str] = {}
        previous = None
        with path.open(encoding="utf-8") as stream:
            try:
                for key, value in _read_pairs(stream):
                    if not isinstance(value, str) or (previous is not None and key <= previous):
                        raise ValueError("非有序字符串映射")
                    previous = key
                    raw = _encode_key(key)
                    if raw is None or not _HEX.fullmatch(value):
                        others[key] = value
                    elif key[-64:] == value:
                        same.write(raw)
                    else:
                        different.write(raw + bytes.fromhex(value))
            except ValueError:
                # 手工编辑或旧版文件可能未排序、含重复键，按标准 JSON 字典语义重新读取。
                stream.seek(0)
                return json.load(stream)
        return cls(same.getvalue(), different.getvalue(), others)

    def copy(self) -> InputFingerprints:
        return InputFingerprints(self._same.data, self._different.data, self._updates.copy())

    def __getitem__(self, key: str) -> str:
        if key in self._updates:
            return self._updates[key]
        raw = _encode_key(key)
        if raw is not None:
            value = self._same.lookup(raw)
            if value is None:
                value = self._different.lookup(raw)
            if value is not None:
                return value
        raise KeyError(key)

    def __setitem__(self, key: str, value: str) -> None:
        self._updates[key] = value

    def _ordered_items(self) -> Iterator[Tuple[str, str]]:
        base = merge(self._same.items(), self._different.items())
        unchanged = ((k, v) for k, v in base if k not in self._updates)
        return merge(unchanged, sorted(self._updates.items()))

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self._ordered_items())

    def __len__(self) -> int:
        count = len(self._same) + len(self._different)
        for key in self._updates:
            raw = _encode_key(key)
            if raw is None or (self._same.lookup(raw) is None and self._different.lookup(raw) is None):
                count += 1
        return count

    def write(self, path: Path) -> None:
        pairs = self._ordered_items()
        with path.open("w", encoding="utf-8") as stream:
            stream.write("{")
            first = True
            while batch := dict(islice(pairs, 2048)):
                if not first:
                    stream.write(", ")
                stream.write(json.dumps(batch, ensure_ascii=False)[1:-1])
                first = False
            stream.write("}")
