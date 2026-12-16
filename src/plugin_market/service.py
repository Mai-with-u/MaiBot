"""插件市场只读查询；不依赖 WebUI 服务启动或登录状态。"""

from collections import OrderedDict
from threading import RLock
from typing import Any, Dict, FrozenSet, List, Literal, Optional, Tuple
from urllib.parse import unquote, urlsplit
import asyncio
import hashlib
import json

from packaging.version import Version
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.common.git_source import GitSource
from src.common.logger import get_logger
from src.plugin_runtime.runner.manifest_validator import ManifestValidator

from . import statistics
from .catalog import _filter_plugins, _normalize_plugin_catalog_item, _sort_stat_plugins
from .documents import get_document
from .errors import MarketError
from .releases import (
    PluginRelease,
    PluginReleaseEntry,
    PluginReleaseIndex,
    build_manifest_validator,
    describe_entry,
    manifest_compatibility,
    parse_release_index,
    release_compatibility,
)
from .sources import download_source, fetch_information_file, load_source_settings

logger = get_logger("plugin_market")
_PARSED_CATALOG_LIMIT = 8
_parsed_catalog_lock = RLock()
_parsed_catalogs: "OrderedDict[Tuple[str, str], Tuple[str, str, List[Dict[str, Any]], FrozenSet[str]]]" = OrderedDict()


def _payload_token(cache_meta: Dict[str, Any], payload: str) -> str:
    """优先使用缓存写入时的 etag；没有 etag 时用内容哈希区分不同快照。"""

    etag = str(cache_meta.get("etag") or "")
    if etag:
        return etag
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _download_source_token() -> str:
    source = download_source()
    return f"{source.id}:{source.clone_prefix}"


def _load_parsed_catalog(
    source_key: Tuple[str, str],
    details_token: str,
    versions_token: str,
) -> Optional[Tuple[List[Dict[str, Any]], FrozenSet[str]]]:
    with _parsed_catalog_lock:
        entry = _parsed_catalogs.get(source_key)
        if entry is None:
            return None
        cached_details_token, cached_versions_token, plugins, indexed_ids = entry
        if cached_details_token != details_token or cached_versions_token != versions_token:
            return None
        _parsed_catalogs.move_to_end(source_key)
        return plugins, indexed_ids


def _store_parsed_catalog(
    source_key: Tuple[str, str],
    details_token: str,
    versions_token: str,
    plugins: List[Dict[str, Any]],
    indexed_ids: FrozenSet[str],
) -> None:
    with _parsed_catalog_lock:
        _parsed_catalogs[source_key] = (details_token, versions_token, plugins, indexed_ids)
        _parsed_catalogs.move_to_end(source_key)
        while len(_parsed_catalogs) > _PARSED_CATALOG_LIMIT:
            _parsed_catalogs.popitem(last=False)

MarketSort = Literal[
    "name", "downloads", "likes", "rating", "downloads_growth_7d", "likes_growth_7d",
    "downloads_growth_30d", "likes_growth_30d",
]


class MarketSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(default="", max_length=500)
    category: str = Field(default="", max_length=100)
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=50)
    sort_by: MarketSort = "name"
    compatible_only: bool = False
    include_manifest: bool = False
    include_stats: bool = False
    force_refresh: bool = False


def _release_description(
    entry: PluginReleaseEntry,
    manifest: Dict[str, Any],
    *,
    description: Optional[Dict[str, Any]] = None,
    validator: Optional[ManifestValidator] = None,
) -> Dict[str, Any]:
    resolved = dict(description) if description is not None else describe_entry(entry, validator=validator)
    if entry.mode == "branch":
        reasons = manifest_compatibility(manifest, validator=validator)
        if entry.sync_error:
            reasons.append(f"版本同步失败：{entry.sync_error}")
        resolved.update(branch_compatible=not reasons, branch_reasons=reasons)
    return resolved


def _icon_url(icon: str, target: GitSource) -> str:
    """市场仓库图标跟随下载源；CNB 使用镜像的 main 分支。"""
    parsed = urlsplit(icon)
    if not parsed.scheme and not parsed.netloc:
        return target.raw_url("Mai-with-u", "plugin-repo", "main", icon)

    # 索引可能直接写固定提交的 GitHub URL；CNB 索引也可能包含完整镜像地址。
    prefixes = {
        "raw.githubusercontent.com": "/Mai-with-u/plugin-repo/",
        "cnb.cool": "/Mai-with-u/plugin-repo/-/git/raw/",
    }
    hostname = parsed.hostname
    if hostname is None:
        return icon
    prefix = prefixes.get(hostname)
    if prefix is None or not parsed.path.lower().startswith(prefix.lower()):
        return icon
    ref, separator, path = parsed.path[len(prefix):].partition("/")
    if not ref or not separator or not path:
        raise ValueError(f"插件市场图标 URL 缺少版本或文件路径：{icon}")
    # GitHub 的提交不一定存在于 CNB 镜像，镜像图标统一读取 main。
    resolved_ref = "main" if target.id == "cnb" else unquote(ref)
    resolved = target.raw_url("Mai-with-u", "plugin-repo", resolved_ref, unquote(path))
    return urlsplit(resolved)._replace(query=parsed.query, fragment=parsed.fragment).geturl()


def _catalog(items: List[Dict[str, Any]], index: Optional[PluginReleaseIndex] = None) -> List[Dict[str, Any]]:
    """所有消费者共用清单合并、ID、图标和版本兼容性处理。"""
    icon_source = download_source()
    validator = build_manifest_validator()
    records = {item["id"]: item for item in items}
    entries = {entry.id: entry for entry in index.plugins} if index is not None else {}
    described_entries: Dict[str, Dict[str, Any]] = {}

    def get_description(release_entry: PluginReleaseEntry) -> Dict[str, Any]:
        cached = described_entries.get(release_entry.id)
        if cached is None:
            cached = describe_entry(release_entry, validator=validator)
            described_entries[release_entry.id] = cached
        return cached

    # Tag 中的有效清单也必须保留，不能因分支清单失效而丢失发布版本入口。
    if index is not None:
        for entry in index.plugins:
            record = records.get(entry.id)
            if record is None or not record.get("manifest") or record["manifest"].get("manifest_version", 1) < 2:
                description = get_description(entry)
                release = next((r for r in entry.versions if r.version == description["recommended_version"]), None)
                if release is None and entry.versions:
                    release = max(entry.versions, key=lambda r: Version(r.version))
                if release is not None:
                    records[entry.id] = {**(record if record is not None else {}),
                                         "id": entry.id, "manifest": release.manifest}
        items = list(records.values())
    plugins = []
    for item in items:
        entry = entries.get(item["id"])
        raw = item
        entry_description: Optional[Dict[str, Any]] = None
        if entry is not None:
            entry_description = get_description(entry)
            recommended = next(
                (r for r in entry.versions if r.version == entry_description["recommended_version"]), None
            )
            if recommended is not None:
                raw = {**raw, "manifest": recommended.manifest}
        plugin = _normalize_plugin_catalog_item(raw, include_manifest=True)
        if plugin is None:
            continue
        plugin["stats"] = None  # 统计由官方统计服务单独读取，见 search()
        if entry is None:
            try:
                entry = PluginReleaseEntry(
                    id=plugin["marketplace_id"], manifest_id=plugin["id"], repositoryUrl=plugin["repository_url"],
                    mode="releases", versions=[], sync_error="插件尚未收录到版本索引，请先同步插件中心",
                )
            except ValidationError as exc:
                logger.warning(f"跳过无法构造发布信息的插件市场条目 {plugin['id']}：{exc}")
                continue
        plugin["releases"] = _release_description(
            entry, plugin["manifest"], description=entry_description, validator=validator
        )
        icon = (item.get("assets") or {}).get("icon_64")
        plugin["assets"] = {"icon_64": _icon_url(icon, icon_source)} if icon else None
        for field in ("changelog", "published_at", "updated_at"):
            plugin[field] = item.get(field)
        plugins.append(plugin)
    return plugins


async def _snapshot_with_index(
    force_refresh: bool,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], FrozenSet[str]]:
    source = (await asyncio.to_thread(load_source_settings)).information_source
    details, versions = await asyncio.gather(
        fetch_information_file("plugin_details.json", source, force_refresh),
        fetch_information_file("plugin_versions.json", source, force_refresh),
    )
    details_token = _payload_token(details["cache"], details["data"])
    versions_token = _payload_token(versions["cache"], versions["data"])
    source_key = (source, await asyncio.to_thread(_download_source_token))
    cached = _load_parsed_catalog(source_key, details_token, versions_token)
    if cached is None:
        def parse() -> Tuple[List[Dict[str, Any]], FrozenSet[str]]:
            index = parse_release_index(versions["data"])
            items = json.loads(details["data"])
            if not isinstance(items, list):
                raise ValueError("插件市场列表响应格式不是列表")
            return _catalog(items, index), frozenset(entry.id for entry in index.plugins)

        plugins, indexed_ids = await asyncio.to_thread(parse)
        _store_parsed_catalog(source_key, details_token, versions_token, plugins, indexed_ids)
    else:
        plugins, indexed_ids = cached
    return plugins, {
        "source": source, "source_url": details["url"], "cache": details["cache"],
        "features": {"stats": True, "releases": True},
    }, indexed_ids


async def _snapshot(force_refresh: bool) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    plugins, metadata, _indexed_ids = await _snapshot_with_index(force_refresh)
    return plugins, metadata


def _is_compatible(plugin: Dict[str, Any]) -> bool:
    releases = plugin["releases"]
    return bool(releases["branch_compatible"] if releases["mode"] == "branch" else releases["recommended_version"])


async def get_catalog(compatible_only: bool = False, force_refresh: bool = False) -> Dict[str, Any]:
    plugins, metadata = await _snapshot(force_refresh)
    if compatible_only:
        plugins = await asyncio.to_thread(lambda: [plugin for plugin in plugins if _is_compatible(plugin)])
    return {"success": True, **metadata, "plugins": plugins}


def _resolve(reference: str, plugins: List[Dict[str, Any]]) -> Dict[str, Any]:
    reference = reference.strip()
    if not reference:
        raise ValueError("plugin_id 不能为空")
    matches = [plugin for plugin in plugins if any(
        plugin[field].casefold() == reference.casefold()
        for field in ("id", "marketplace_id", "name", "repository_url")
    )]
    if not matches:
        matches = _filter_plugins(plugins, reference, "")
    # 名称或仓库模糊匹配必须唯一，不能把第一个候选误当成目标插件。
    if len(matches) != 1:
        candidates = ", ".join(plugin["id"] for plugin in matches[:5])
        raise MarketError(409 if matches else 404, f"未找到插件或匹配多个插件，请指定准确 ID。候选：{candidates}")
    return matches[0]


async def _git_releases(source: str, force_refresh: bool) -> PluginReleaseIndex:
    response = await fetch_information_file("plugin_versions.json", source, force_refresh)
    return await asyncio.to_thread(parse_release_index, response["data"])


async def search(request: MarketSearch) -> Dict[str, Any]:
    plugins, metadata = await _snapshot(request.force_refresh)
    if request.include_stats or request.sort_by != "name":
        summary = await statistics.get_summary(request.force_refresh)
        # 统计只按规范化后的 manifest.id 对应；没有记录时保留空值。
        plugins = [{**plugin, "stats": summary["stats"].get(plugin["id"])} for plugin in plugins]

    def select() -> Dict[str, Any]:
        candidates = plugins
        if request.compatible_only:
            candidates = [plugin for plugin in candidates if _is_compatible(plugin)]
        if request.sort_by != "name":
            candidates = _sort_stat_plugins(candidates, request.sort_by)
        else:
            candidates = sorted(candidates, key=lambda plugin: (plugin["name"].casefold(), plugin["id"]))
        filtered = _filter_plugins(candidates, request.query, request.category)
        start = (request.page - 1) * request.limit
        pages = (len(filtered) + request.limit - 1) // request.limit
        fields = {"releases"}
        if not request.include_manifest:
            fields.add("manifest")
        if not request.include_stats and request.sort_by == "name":
            fields.add("stats")
        return {
            "success": True, **metadata, "query": request.query, "category": request.category,
            "sort_by": request.sort_by, "total": len(plugins), "matched": len(filtered),
            "page": request.page, "limit": request.limit,
            "pagination": {
                "total_pages": pages, "has_next": request.page < pages,
                "has_previous": request.page > 1 and pages > 0,
            },
            "available_categories": sorted({category for plugin in plugins for category in plugin["categories"]}),
            "plugins": [{key: value for key, value in plugin.items() if key not in fields}
                        for plugin in filtered[start:start + request.limit]],
        }

    return await asyncio.to_thread(select)


async def get_detail(plugin_id: str, force_refresh: bool = False) -> Dict[str, Any]:
    plugins, metadata, indexed_ids = await _snapshot_with_index(force_refresh)
    plugin = dict(await asyncio.to_thread(_resolve, plugin_id, plugins))
    if plugin["marketplace_id"] not in indexed_ids:
        raise ValueError(f"版本索引中没有插件 {plugin['marketplace_id']}")
    releases = plugin.pop("releases")
    return {"success": True, **metadata, "plugin": plugin, "releases": releases}


async def _document_plugin(plugin_id: str, force_refresh: bool) -> Tuple[Dict[str, Any], str]:
    plugins, metadata = await _snapshot(force_refresh)
    return await asyncio.to_thread(_resolve, plugin_id, plugins), metadata["source"]


async def get_readme(
    plugin_id: str, max_chars: int = 8000, prefer_local: bool = True,
    branch: str = "main", force_refresh: bool = False,
) -> Dict[str, Any]:
    return await get_document(plugin_id, "readme", _document_plugin, max_chars, prefer_local, branch, force_refresh)


async def get_changelog(
    plugin_id: str, max_chars: int = 200000, prefer_local: bool = True,
    branch: str = "main", force_refresh: bool = False,
) -> Dict[str, Any]:
    return await get_document(plugin_id, "changelog", _document_plugin, max_chars, prefer_local, branch, force_refresh)


async def get_stats(plugin_id: str, force_refresh: bool = False) -> Dict[str, Any]:
    return await statistics.get_plugin(plugin_id, force_refresh)


async def load_release_index(force_refresh: bool = False) -> PluginReleaseIndex:
    source = (await asyncio.to_thread(load_source_settings)).information_source
    return await _git_releases(source, force_refresh)


async def load_plugin_release_entry(plugin_id: str, force_refresh: bool = False) -> Optional[PluginReleaseEntry]:
    index = await load_release_index(force_refresh)
    return next(
        (item for item in index.plugins if plugin_id.casefold() in {item.id.casefold(), (item.manifest_id or "").casefold()}),
        None,
    )


async def resolve_release(plugin_id: str, version: str) -> Tuple[PluginReleaseEntry, Optional[PluginRelease]]:
    # 安装前重新校验远端发布状态，不能使用仍在 TTL 内的旧撤回/兼容信息。
    entry = await load_plugin_release_entry(plugin_id, force_refresh=True)
    if entry is None:
        raise MarketError(404, "插件尚未收录到版本索引，请先同步插件中心")
    if entry.sync_error:
        raise MarketError(409, f"插件版本同步失败：{entry.sync_error}")
    if entry.mode == "branch":
        if version != "latest":
            raise MarketError(400, "该插件尚未发布 Release，只支持分支安装")
        return entry, None
    if not entry.versions:
        raise MarketError(400, "暂无可安装版本")

    def _select_release() -> Optional[Tuple[PluginRelease, List[str]]]:
        validator = build_manifest_validator()
        if version != "latest":
            target_release = next((item for item in entry.versions if item.version == version), None)
            if target_release is None:
                return None
            return target_release, release_compatibility(target_release, validator=validator)
        for candidate in sorted(entry.versions, key=lambda item: Version(item.version), reverse=True):
            if candidate.prerelease:
                continue
            if not release_compatibility(candidate, validator=validator):
                return candidate, []
        return None

    resolved = await asyncio.to_thread(_select_release)
    if resolved is None:
        raise MarketError(400, "没有可安装的兼容稳定版本" if version == "latest" else "发布版本不存在")
    release, reasons = resolved
    if reasons:
        raise MarketError(400, "；".join(reasons))
    return entry, release


