"""分块读取 V2 段落标识。磁盘上仍使用完整的 JSON 数组。"""

from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

import json
import numpy as np
import re

from .packed_hashes import PackedHashSet


_BLOCK = 512 * 1024
_HASH_ARRAY = re.compile(rb'"known_hashes"[ \t\r\n]*:[ \t\r\n]*\[')
_HEX = re.compile("[0-9a-f]{64}")


def _unique_fields(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复字段由完整 JSON 解码器处理")
    return obj


def _read_sha_metadata(stream: BinaryIO, *, header_only: bool) -> Optional[Dict[str, Any]]:
    """只对顶层纯 SHA-256 数组分段。每段都交给标准库检查 JSON 语法和转义。"""
    block = stream.read(_BLOCK)
    match = _HASH_ARRAY.search(block)
    if len(block) < _BLOCK:
        return None
    # deleted_ids 排在 known_hashes 前，长删除列表可能跨过多个读取块。
    prefix_parts = []
    while not match:
        chunk = stream.read(_BLOCK)
        if not chunk:
            return None
        prefix_parts.append(block[:-64])
        block = block[-64:] + chunk
        match = _HASH_ARRAY.search(block)
    prefix = b"".join(prefix_parts) + block[: match.start()]
    # 只有位于根对象的键才能在此处直接闭合对象。
    json.loads(prefix.decode("utf-8") + '"known_hashes":[]}')
    block = block[match.end() :]
    if len(block) < _BLOCK:
        block += stream.read(_BLOCK - len(block))
    data = bytearray()
    while True:
        end = block.find(b"]")
        stop = end if end >= 0 else block.rfind(b",")
        if stop < 0:
            return None
        keys = json.loads("[" + block[:stop].decode("utf-8") + "]")
        if not keys or not all(isinstance(key, str) and _HEX.fullmatch(key) for key in keys):
            return None
        if not header_only:
            data.extend(bytes.fromhex("".join(keys)))
        if end >= 0:
            break
        block = block[stop + 1 :] + stream.read(_BLOCK)

    tail = block[end + 1 :] + stream.read(_BLOCK)
    if len(tail) >= _BLOCK:
        return None
    raw = prefix + b'"known_hashes":[]' + tail
    meta = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    if meta.get("schema_version") != 2 or meta.get("vector_norm") != "l2":
        return None
    if not header_only:
        # 原有 JSON 不保证有序。按完整的 32 字节原值排序，保留首尾的零字节。
        rows = np.frombuffer(data, dtype="V32")
        rows.sort()
        ordered = (data[i : i + 32].hex() for i in range(0, len(data), 32))
        meta["known_hashes"] = PackedHashSet._from_sorted(ordered, len(rows), set())
    return meta


def read_vector_metadata(path: Path, *, header_only: bool = False) -> Dict[str, Any]:
    """读取窗口索引元数据。仅校验头部时仍检查完整数组，返回值不提供标识内容。"""
    with path.open("rb") as stream:
        try:
            meta = _read_sha_metadata(stream, header_only=header_only)
        except (UnicodeDecodeError, ValueError):
            # 非标准布局可能在字符串内部出现逗号，必须用原文件重新解析并报告实际错误位置。
            meta = None
        if meta is None:
            stream.seek(0)
            meta = json.loads(stream.read().decode("utf-8"))
    if not isinstance(meta, dict):
        raise TypeError(f"JSON 元数据必须是对象: {path}")
    return meta
