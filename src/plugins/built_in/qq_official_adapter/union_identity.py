"""官方确认的 Union 身份、场景 OpenID 和历史 QQ 号；与消息指纹推断分开保存。"""

from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

import json
import time

from .atomic_io import atomic_write_text


UNION_IDENTITIES_FILE = "union_user_ids.json"
UNION_SAVE_DEBOUNCE_SEC = 1.0
MAX_UNION_BINDINGS = 100_000
_BindingKey = Tuple[str, str, str]
_ScopeKey = Tuple[str, str]


@dataclass
class UnionBinding:
    app_id: str
    group_openid: str
    openid: str
    union_openid: str
    qq_id: str = ""
    qq_source: str = ""
    observed_at: float = 0.0


@dataclass(frozen=True)
class AppUnionIndex:
    """不可变快照内按 app_id 懒构建的只读索引。"""

    bindings: Tuple[UnionBinding, ...]
    known_openids: FrozenSet[str]
    known_unions: FrozenSet[str]
    known_identities: FrozenSet[str]
    openid_unions: Mapping[str, FrozenSet[str]]
    union_openids: Mapping[str, Tuple[str, ...]]
    union_qq_ids: Mapping[str, Tuple[str, ...]]
    union_unique_qqs: Mapping[str, Tuple[str, ...]]
    multi_union_qqs: FrozenSet[str]
    latest_openid_by_identity: Mapping[str, str]
    conflicting_sources: FrozenSet[str]


class UnionIdentities:
    def __init__(self, bindings: Optional[List[UnionBinding]] = None) -> None:
        self.bindings: Dict[_BindingKey, UnionBinding] = {}
        self._user_maps: Dict[_ScopeKey, Dict[str, str]] = {}
        self._reverse_maps: Dict[_ScopeKey, Dict[str, str]] = {}
        self._app_indices: Dict[str, AppUnionIndex] = {}
        self._conflict_cache: Optional[
            Tuple[Dict[str, Set[str]], Dict[str, Set[str]], Dict[str, List[UnionBinding]]]
        ] = None
        for binding in sorted(bindings or [], key=lambda row: row.observed_at):
            self._validate_binding(binding)
            key = (binding.app_id, binding.group_openid, binding.openid)
            if key in self.bindings:
                raise ValueError("Union 身份记录重复")
            self._put(binding, copy_scope=False)

    @staticmethod
    def _validate_binding(binding: UnionBinding) -> None:
        if not binding.app_id or not binding.openid or not binding.union_openid:
            raise ValueError("Union 身份缺少应用、OpenID 或 union_openid")
        if binding.qq_id and (not binding.qq_id.isascii() or not binding.qq_id.isdecimal()):
            raise ValueError("Union 身份的历史 QQ 号必须为数字")
        if binding.qq_source not in {"", "manual", "silent"}:
            raise ValueError("未知 QQ 号关联来源")
        if bool(binding.qq_id) != bool(binding.qq_source):
            raise ValueError("QQ 号与关联来源必须同时提供")

    def _clone(self) -> "UnionIdentities":
        clone = UnionIdentities.__new__(UnionIdentities)
        clone.bindings = dict(self.bindings)
        clone._user_maps = dict(self._user_maps)
        clone._reverse_maps = dict(self._reverse_maps)
        clone._app_indices = {}
        clone._conflict_cache = None
        return clone

    def _scope_map(
        self, maps: Dict[_ScopeKey, Dict[str, str]], scope: _ScopeKey, *, copy_scope: bool,
    ) -> Dict[str, str]:
        current = maps.get(scope)
        if current is None:
            copied: Dict[str, str] = {}
            maps[scope] = copied
            return copied
        if not copy_scope:
            return current
        copied = dict(current)
        maps[scope] = copied
        return copied

    def _put(self, binding: UnionBinding, *, copy_scope: bool) -> None:
        key = (binding.app_id, binding.group_openid, binding.openid)
        scope = (binding.app_id, binding.group_openid)
        self.bindings.pop(key, None)
        self.bindings[key] = binding
        user_map = self._scope_map(self._user_maps, scope, copy_scope=copy_scope)
        user_map[binding.openid] = binding.union_openid
        reverse = self._scope_map(self._reverse_maps, scope, copy_scope=copy_scope)
        current_openid = reverse.get(binding.union_openid)
        if current_openid is None or current_openid == binding.openid:
            reverse[binding.union_openid] = binding.openid
        else:
            current = self.bindings.get((binding.app_id, binding.group_openid, current_openid))
            if current is None or binding.observed_at >= current.observed_at:
                reverse[binding.union_openid] = binding.openid
        self._evict(copy_scope=copy_scope)

    def _remove(self, key: _BindingKey, *, copy_scope: bool) -> None:
        binding = self.bindings.pop(key)
        scope = (binding.app_id, binding.group_openid)
        user_map = self._scope_map(self._user_maps, scope, copy_scope=copy_scope)
        if user_map.get(binding.openid) == binding.union_openid:
            user_map.pop(binding.openid, None)
        reverse = self._scope_map(self._reverse_maps, scope, copy_scope=copy_scope)
        if reverse.get(binding.union_openid) != binding.openid:
            return
        reverse.pop(binding.union_openid, None)
        replacement: Optional[UnionBinding] = None
        for row in self.bindings.values():
            if (row.app_id, row.group_openid) == scope and row.union_openid == binding.union_openid:
                if replacement is None or row.observed_at >= replacement.observed_at:
                    replacement = row
        if replacement is not None:
            reverse[binding.union_openid] = replacement.openid

    def _evict(self, *, copy_scope: bool) -> None:
        while len(self.bindings) > MAX_UNION_BINDINGS:
            oldest_key = next(iter(self.bindings))
            self._remove(oldest_key, copy_scope=copy_scope)

    def _get_conflict_cache(
        self,
    ) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]], Dict[str, List[UnionBinding]]]:
        if self._conflict_cache is not None:
            return self._conflict_cache
        targets: Dict[str, Set[str]] = {}
        qq_owners: Dict[str, Set[str]] = {}
        by_app: Dict[str, List[UnionBinding]] = {}
        for row in self.bindings.values():
            by_app.setdefault(row.app_id, []).append(row)
            if row.qq_id:
                qq_owners.setdefault(row.union_openid, set()).add(row.qq_id)
            for source in (row.openid, row.qq_id):
                if source and source != row.union_openid:
                    targets.setdefault(source, set()).add(row.union_openid)
        self._conflict_cache = (targets, qq_owners, by_app)
        return self._conflict_cache

    def app_index(self, app_id: str) -> AppUnionIndex:
        cached = self._app_indices.get(app_id)
        if cached is not None:
            return cached
        targets, qq_owners, by_app = self._get_conflict_cache()
        app_rows = tuple(by_app.get(app_id, ()))
        known_openids: Set[str] = set()
        known_unions: Set[str] = set()
        openid_unions_mut: Dict[str, Set[str]] = {}
        union_openids_mut: Dict[str, Dict[str, None]] = {}
        union_qq_ids_mut: Dict[str, Set[str]] = {}
        qq_unions_app: Dict[str, Set[str]] = {}
        latest_obs: Dict[str, Tuple[float, str]] = {}
        conflicting_sources: Set[str] = set()

        for row in app_rows:
            known_openids.add(row.openid)
            known_unions.add(row.union_openid)
            openid_unions_mut.setdefault(row.openid, set()).add(row.union_openid)
            union_openids_mut.setdefault(row.union_openid, {})[row.openid] = None
            if row.qq_id:
                union_qq_ids_mut.setdefault(row.union_openid, set()).add(row.qq_id)
                qq_unions_app.setdefault(row.qq_id, set()).add(row.union_openid)
            for identity in (row.openid, row.union_openid):
                prev = latest_obs.get(identity)
                if prev is None or row.observed_at > prev[0]:
                    latest_obs[identity] = (row.observed_at, row.openid)
            for source, evidence in ((row.openid, "official_openid"), (row.qq_id, row.qq_source)):
                if not source or source == row.union_openid:
                    continue
                if len(targets[source]) != 1 or (
                    evidence in {"manual", "silent"} and len(qq_owners[row.union_openid]) > 1
                ):
                    conflicting_sources.add(source)

        union_unique_qqs_mut: Dict[str, List[str]] = {}
        multi_union_qqs: Set[str] = set()
        for qq_id, unions in qq_unions_app.items():
            if len(unions) == 1:
                union_unique_qqs_mut.setdefault(next(iter(unions)), []).append(qq_id)
            elif len(unions) > 1:
                multi_union_qqs.add(qq_id)

        index = AppUnionIndex(
            bindings=app_rows,
            known_openids=frozenset(known_openids),
            known_unions=frozenset(known_unions),
            known_identities=frozenset(known_openids | known_unions),
            openid_unions=MappingProxyType({k: frozenset(v) for k, v in openid_unions_mut.items()}),
            union_openids=MappingProxyType({k: tuple(v) for k, v in union_openids_mut.items()}),
            union_qq_ids=MappingProxyType({k: tuple(sorted(v)) for k, v in union_qq_ids_mut.items()}),
            union_unique_qqs=MappingProxyType({k: tuple(v) for k, v in union_unique_qqs_mut.items()}),
            multi_union_qqs=frozenset(multi_union_qqs),
            latest_openid_by_identity=MappingProxyType({k: v[1] for k, v in latest_obs.items()}),
            conflicting_sources=frozenset(conflicting_sources),
        )
        self._app_indices[app_id] = index
        return index

    def is_known_identity(self, app_id: str, identity: str) -> bool:
        return identity in self.app_index(app_id).known_identities

    def known_unions(self, app_id: str) -> FrozenSet[str]:
        return self.app_index(app_id).known_unions

    def latest_openid(self, app_id: str, identity: str) -> str:
        return self.app_index(app_id).latest_openid_by_identity.get(identity, "")

    def user_map_view(self, app_id: str, group_openid: str = "") -> Mapping[str, str]:
        return self._user_maps.get((app_id, group_openid), {})

    def reverse_map_view(self, app_id: str, group_openid: str = "") -> Mapping[str, str]:
        return self._reverse_maps.get((app_id, group_openid), {})

    @classmethod
    def load(cls, path: Path) -> "UnionIdentities":
        if not path.exists():
            return cls()
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != 1 or not isinstance(payload.get("bindings"), list):
            raise ValueError("不支持的 Union 身份文件格式")
        return cls([UnionBinding(**{key: value for key, value in row.items() if key != "converted"})
                    for row in payload["bindings"]])

    def save(self, path: Path) -> None:
        atomic_write_text(
            path,
            json.dumps(
                {"version": 1, "bindings": [asdict(row) for row in self.bindings.values()]},
                ensure_ascii=False,
                indent=2,
            ),
        )

    def updated(self, app_id: str, group_openid: str, openid: str, union_openid: str,
                *, qq_id: Optional[str] = None, qq_source: str = "") -> "UnionIdentities":
        """新快照先持久化再发布；同一场景 OpenID 改指其它 Union 时拒绝覆盖。"""
        existing = self.bindings.get((app_id, group_openid, openid))
        if existing is not None and existing.union_openid != union_openid:
            raise ValueError(f"官方 OpenID 的 Union 身份发生冲突: {openid}")
        if existing is not None and (qq_id is None or (existing.qq_id, existing.qq_source) == (qq_id, qq_source)):
            return self
        binding = UnionBinding(app_id, group_openid, openid, union_openid, qq_id or "", qq_source if qq_id else "",
                               existing.observed_at if existing is not None else time.time())
        if existing is not None and qq_id is None:
            binding = replace(binding, qq_id=existing.qq_id, qq_source=existing.qq_source)
        self._validate_binding(binding)
        clone = self._clone()
        clone._put(binding, copy_scope=True)
        return clone

    def user_map(self, app_id: str, group_openid: str = "") -> Dict[str, str]:
        return dict(self._user_maps.get((app_id, group_openid), {}))

    def reverse_map(self, app_id: str, group_openid: str = "") -> Dict[str, str]:
        # 同一身份存在历史 OpenID 时，使用最近确认的场景路由。
        return dict(self._reverse_maps.get((app_id, group_openid), {}))

    def legacy_qq_ids(self, app_id: str, union_openid: str) -> List[str]:
        return list(self.app_index(app_id).union_qq_ids.get(union_openid, ()))

    def relations(self, app_id: str = "") -> List[Dict[str, Any]]:
        """同一个旧 ID 指向多个 Union 时只报告冲突，不猜测合并方向。"""
        targets, qq_owners, by_app = self._get_conflict_cache()
        rows: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        source_rows = by_app.get(app_id, ()) if app_id else self.bindings.values()
        for row in source_rows:
            for source, evidence in ((row.openid, "official_openid"), (row.qq_id, row.qq_source)):
                if not source or source == row.union_openid:
                    continue
                rows.setdefault((source, row.union_openid), []).append({
                    "app_id": row.app_id, "group_openid": row.group_openid, "evidence": evidence,
                })
        return [{"source": source, "target": target, "evidence": evidence,
                 "conflict": len(targets[source]) != 1 or (
                     any(item["evidence"] in {"manual", "silent"} for item in evidence) and len(qq_owners[target]) > 1
                 ), "targets": sorted(targets[source]),
                 "reason": ("同一个旧 ID 对应多个 Union" if len(targets[source]) > 1 else
                            "同一个 Union 对应不同 QQ 号" if any(item["evidence"] in {"manual", "silent"} for item in evidence)
                            and len(qq_owners[target]) > 1 else "")}
                for (source, target), evidence in sorted(rows.items())]
