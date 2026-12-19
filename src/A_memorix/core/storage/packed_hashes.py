"""窗口索引按原值保存十六进制标识，向量反查和话题行号可以共享只读的二进制数据。"""

from __future__ import annotations

from array import array
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from heapq import merge
from io import BytesIO
from itertools import chain
from typing import Collection, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union, overload
import re


_HEX_KEY = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True, eq=False)
class PackedHashRows(Sequence[str]):
    """固定宽度的 SHA-256 原值。哈希槽只保存行号，命中时仍比较完整的键。"""

    data: bytes
    slots: array

    def __len__(self) -> int:
        return len(self.data) // 32

    @overload
    def __getitem__(self, row: int) -> str: ...

    @overload
    def __getitem__(self, row: slice) -> List[str]: ...

    def __getitem__(self, row: Union[int, slice]) -> Union[str, List[str]]:
        if isinstance(row, slice):
            return [self[i] for i in range(*row.indices(len(self)))]
        if row < 0:
            row += len(self)
        offset = int(row) * 32
        if offset < 0 or offset >= len(self.data):
            raise IndexError(row)
        return self.data[offset : offset + 32].hex()

    def __iter__(self) -> Iterator[str]:
        data = self.data
        for start in range(0, len(data), 32):
            yield data[start : start + 32].hex()

    def find(self, key: str) -> int:
        slots = self.slots
        mask = len(slots) - 1
        slot = hash(key) & mask
        while (row := slots[slot]) != -1:
            start = row * 32
            if self.data[start : start + 32].hex() == key:
                return row
            slot = (slot + 1) & mask
        return -1


@dataclass(frozen=True, eq=False)
class HashRowView(Sequence[str]):
    """保留 SQL 的行序。负行号引用缺少向量的标识，增量追加只复制尾部。"""

    base: PackedHashRows
    rows: Optional[array] = None
    extra: Tuple[str, ...] = ()
    tail: Tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.base if self.rows is None else self.rows) + len(self.tail)

    @overload
    def __getitem__(self, row: int) -> str: ...

    @overload
    def __getitem__(self, row: slice) -> List[str]: ...

    def __getitem__(self, row: Union[int, slice]) -> Union[str, List[str]]:
        if isinstance(row, slice):
            return [self[i] for i in range(*row.indices(len(self)))]
        if row < 0:
            row += len(self)
        if not 0 <= row < len(self):
            raise IndexError(row)
        count = len(self.base if self.rows is None else self.rows)
        if row >= count:
            return self.tail[row - count]
        if self.rows is None:
            return self.base[row]
        source = self.rows[row]
        return self.base[source] if source >= 0 else self.extra[~source]

    def __iter__(self) -> Iterator[str]:
        if self.rows is None:
            yield from self.base
        else:
            for row in self.rows:
                yield self.base[row] if row >= 0 else self.extra[~row]
        yield from self.tail

    def extend(self, keys: Sequence[str]) -> HashRowView:
        return HashRowView(self.base, self.rows, self.extra, self.tail + tuple(keys))


class PackedHashSet(AbstractSet[str]):
    """已有 SHA-256 使用有序只读基表，非标准 ID 和新增记录使用普通集合。"""

    def __init__(self, base: PackedHashRows, extra: Set[str]) -> None:
        self.base = base
        self.extra = extra

    @classmethod
    def build(cls, keys: Collection[str]) -> Union[PackedHashSet, Set[str]]:
        if isinstance(keys, cls):
            return keys
        if len(keys) < 4096 or len(keys) > 2**31 - 1:
            return keys if isinstance(keys, set) else set(keys)
        packed = [key for key in keys if type(key) is str and _HEX_KEY.fullmatch(key)]
        if len(packed) < len(keys) // 2:
            return keys if isinstance(keys, set) else set(keys)
        extra = (
            {key for key in keys if type(key) is not str or not _HEX_KEY.fullmatch(key)}
            if len(packed) != len(keys)
            else set()
        )
        packed.sort()
        return cls._from_sorted(packed, len(packed), extra)

    @classmethod
    def _from_sorted(cls, keys: Iterable[str], capacity: int, extra: Set[str]) -> PackedHashSet:
        size = 1 << max(0, (capacity * 3 - 1) // 2).bit_length()
        slots = array("i", [-1]) * size
        mask = size - 1
        count = 0
        previous = None
        data = BytesIO()
        batch = []
        for key in keys:
            if previous == key:
                continue
            previous = key
            slot = hash(key) & mask
            while slots[slot] != -1:
                slot = (slot + 1) & mask
            slots[slot] = count
            batch.append(key)
            count += 1
            # 分段解码，压缩时不必把旧基表全部还原成字符串。
            if len(batch) == 4096:
                data.write(bytes.fromhex("".join(batch)))
                batch.clear()
        data.write(bytes.fromhex("".join(batch)))
        return cls(PackedHashRows(data.getvalue(), slots), extra)

    def merged(self, removed: AbstractSet[str]) -> PackedHashSet:
        """按完整键合并新增记录，旧基表继续供已有话题索引和正在进行的回读使用。"""
        remaining = self.extra.difference(removed)
        added = {key for key in remaining if type(key) is str and _HEX_KEY.fullmatch(key)}
        keys = (key for key in merge(self.base, sorted(added)) if key not in removed)
        return self._from_sorted(keys, len(self.base) + len(added), remaining - added)

    def __len__(self) -> int:
        return len(self.base) + len(self.extra)

    def __contains__(self, key: object) -> bool:
        return key in self.extra or (isinstance(key, str) and self.base.find(key) >= 0)

    def __iter__(self) -> Iterator[str]:
        return chain(self.base, self.extra)

    def ordered(self) -> Iterator[str]:
        """供跨进程摘要使用。基表已排序，只在锁内复制可变部分。"""
        return merge(self.base, sorted(self.extra))

    def update(self, keys: Iterable[str]) -> None:
        self.extra.update(key for key in keys if self.base.find(key) < 0)

    def clear(self) -> None:
        self.base = PackedHashRows(b"", array("i", [-1]))
        self.extra.clear()
