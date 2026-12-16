"""插件加载器

在 Runner 进程中负责发现和加载插件。
插件通过 SDK 编写，不再 import src.*。
支持：manifest 校验、依赖解析（拓扑排序）、生命周期钩子。
兼容旧版 src.plugin_system 插件（通过导入钩子 + LegacyPluginAdapter）。
"""

from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import contextlib
import importlib
import importlib.util
import json
import os
import re
import sys

from src.common.logger import get_logger
from src.common.startup_diagnostics import diagnostic_stage
from src.plugin_runtime.runner.manifest_validator import ManifestValidator, PluginManifest, is_reserved_plugin_directory

from .plugin_enabled import is_plugin_disabled

logger = get_logger("plugin_runtime.runner.plugin_loader")

PluginCandidate = Tuple[Path, PluginManifest, Path]


class PluginMeta:
    """加载后的插件元数据"""

    def __init__(
        self,
        plugin_id: str,
        plugin_dir: str,
        module_name: str,
        plugin_instance: Any,
        manifest: PluginManifest,
        *,
        explicitly_disabled: bool = False,
    ) -> None:
        """初始化插件元数据。

        Args:
            plugin_id: 插件 ID。
            plugin_dir: 插件目录绝对路径。
            module_name: 插件入口模块名。
            plugin_instance: 插件实例对象。
            manifest: 解析后的强类型 Manifest。
            explicitly_disabled: 是否为跳过代码加载的禁用插件元数据。
        """
        self.plugin_id = plugin_id
        self.plugin_dir = plugin_dir
        self.module_name = module_name
        self.instance = plugin_instance
        self.explicitly_disabled = explicitly_disabled
        self.manifest = manifest
        self.version = manifest.version
        self.plugin_type = manifest.plugin_type
        self.capabilities_required = list(manifest.capabilities)
        self.dependencies: List[str] = list(manifest.plugin_dependency_ids)
        self.component_handlers: Dict[str, str] = {}
        self.config_error: str = ""
        self.load_error: str = ""
        self.llm_provider_handlers: Dict[str, str] = {}


class PluginLoader:
    """插件加载器

    扫描插件目录，加载符合 SDK 规范的插件。
    每个插件目录须包含：
    - _manifest.json: 插件元数据
    - plugin.py: 插件入口模块（导出 create_plugin 工厂函数）
    """

    def __init__(
        self,
        host_version: str = "",
        plugin_type_filter: str = "",
        trusted_plugin_dirs: Optional[List[str]] = None,
        force_plugin_compatibility: bool = False,
    ) -> None:
        """初始化插件加载器。

        Args:
            host_version: Host 版本号，用于 manifest 兼容性校验。
            plugin_type_filter: manifest plugin_type 过滤模式。
            trusted_plugin_dirs: 在过滤模式下始终允许加载的插件根目录。
            force_plugin_compatibility: 是否跳过插件的 Host / SDK 版本范围校验。
        """
        self._loaded_plugins: Dict[str, PluginMeta] = {}
        self._failed_plugins: Dict[str, str] = {}
        self._host_version = host_version
        self._force_plugin_compatibility = force_plugin_compatibility
        self._manifest_validator = ManifestValidator(
            host_version=host_version,
            force_plugin_compatibility=force_plugin_compatibility,
        )
        self._compat_hook_installed = False
        self._blocked_plugin_reasons: Dict[str, str] = {}
        self._plugin_type_filter = str(plugin_type_filter or "").strip().lower()
        self._trusted_plugin_dirs = [Path(path).resolve() for path in trusted_plugin_dirs or []]

    def set_blocked_plugin_reasons(self, blocked_plugin_reasons: Optional[Dict[str, str]] = None) -> None:
        """更新当前加载器持有的拒绝加载插件列表。

        Args:
            blocked_plugin_reasons: 需要拒绝加载的插件及原因映射。
        """

        self._blocked_plugin_reasons = {
            str(plugin_id or "").strip(): str(reason or "").strip()
            for plugin_id, reason in (blocked_plugin_reasons or {}).items()
            if str(plugin_id or "").strip() and str(reason or "").strip()
        }

    def get_blocked_plugin_reason(self, plugin_id: str) -> Optional[str]:
        """返回指定插件当前的拒绝加载原因。

        Args:
            plugin_id: 目标插件 ID。

        Returns:
            Optional[str]: 若插件被阻止加载则返回原因，否则返回 ``None``。
        """

        normalized_plugin_id = str(plugin_id or "").strip()
        if not normalized_plugin_id:
            return None
        return self._blocked_plugin_reasons.get(normalized_plugin_id)

    def discover_and_load(
        self,
        plugin_dirs: List[str],
        extra_available: Optional[Dict[str, str]] = None,
    ) -> List[PluginMeta]:
        """扫描多个目录并加载所有插件。

        Args:
            plugin_dirs: 插件目录列表。
            extra_available: 额外视为已满足的外部依赖插件版本映射。

        Returns:
            List[PluginMeta]: 成功加载的插件元数据列表，按依赖顺序排列。
        """
        with diagnostic_stage("runner.plugin_discovery"):
            candidates, duplicate_candidates = self._discover_candidates(plugin_dirs)
        self._record_duplicate_candidates(duplicate_candidates)

        # 第二阶段：依赖解析（拓扑排序）
        with diagnostic_stage("runner.plugin_dependencies"):
            load_order, failed_deps = self._resolve_dependencies(candidates, extra_available=extra_available)
        self._record_failed_dependencies(failed_deps)

        # 第三阶段：按依赖顺序加载
        return self._load_plugins_in_order(load_order, candidates)

    def discover_candidates(self, plugin_dirs: List[str]) -> Tuple[Dict[str, PluginCandidate], Dict[str, List[Path]]]:
        """扫描插件目录并返回候选插件。

        Args:
            plugin_dirs: 需要扫描的插件根目录列表。

        Returns:
            Tuple[Dict[str, PluginCandidate], Dict[str, List[Path]]]:
                候选插件映射和重复插件 ID 冲突映射。
        """
        return self._discover_candidates(plugin_dirs)

    def _discover_candidates(self, plugin_dirs: List[str]) -> Tuple[Dict[str, PluginCandidate], Dict[str, List[Path]]]:
        """扫描插件目录并收集候选插件。"""
        candidates: Dict[str, PluginCandidate] = {}
        duplicate_candidates: Dict[str, List[Path]] = {}

        for base_dir_str in plugin_dirs:
            base_dir = Path(base_dir_str)
            if not base_dir.is_dir():
                logger.warning(f"插件目录不存在: {base_dir}")
                continue

            for plugin_dir in sorted(
                entry for entry in base_dir.iterdir() if entry.is_dir() and not is_reserved_plugin_directory(entry)
            ):
                discovered = self._discover_single_candidate(plugin_dir)
                if discovered is None:
                    continue

                plugin_id, candidate = discovered
                if plugin_id in duplicate_candidates:
                    duplicate_candidates[plugin_id].append(candidate[0])
                    continue

                previous = candidates.get(plugin_id)
                if previous is not None:
                    duplicate_candidates[plugin_id] = [previous[0], candidate[0]]
                    candidates.pop(plugin_id, None)
                    continue

                candidates[plugin_id] = candidate

        return candidates, duplicate_candidates

    def discover_candidate_for_plugin(
        self,
        plugin_dirs: List[str],
        plugin_id: str,
    ) -> Tuple[Optional[PluginCandidate], Optional[str]]:
        """按目标插件 ID 定向定位候选插件目录，跳过无关插件目录与全量校验。"""
        target_plugin_id = str(plugin_id or "").strip()
        if not target_plugin_id:
            return None, "插件 ID 不能为空"

        validator = ManifestValidator(
            host_version=self._host_version,
            force_plugin_compatibility=self._force_plugin_compatibility,
        )
        matched_dirs: List[Path] = []
        matched_candidate: Optional[PluginCandidate] = None
        last_error: Optional[str] = None

        for base_dir_str in plugin_dirs:
            base_dir = Path(base_dir_str)
            if not base_dir.is_dir():
                continue

            for plugin_dir in sorted(
                entry for entry in base_dir.iterdir() if entry.is_dir() and not is_reserved_plugin_directory(entry)
            ):
                plugin_path = plugin_dir / "plugin.py"
                if not plugin_path.is_file():
                    continue

                manifest_data, _read_error = self._read_raw_manifest(plugin_dir)
                if manifest_data is None:
                    continue
                raw_plugin_id = str(manifest_data.get("id") or "").strip()
                if raw_plugin_id != target_plugin_id:
                    continue

                raw_plugin_type = self._extract_raw_plugin_type(manifest_data)
                if not self._raw_plugin_type_matches_filter(plugin_dir, raw_plugin_type):
                    continue

                matched_dirs.append(plugin_dir)
                manifest = validator.parse_manifest(
                    manifest_data,
                    source=target_plugin_id,
                    skip_runtime_validation=is_plugin_disabled(plugin_dir),
                )
                if manifest is None:
                    errors = "; ".join(validator.errors)
                    last_error = f"manifest 校验失败: {errors}" if errors else "manifest 校验失败"
                    continue

                if not self._plugin_type_matches_filter(plugin_dir, manifest):
                    matched_dirs.pop()
                    continue

                matched_candidate = (plugin_dir, manifest, plugin_path)

        if len(matched_dirs) > 1:
            conflict_paths = ", ".join(str(path) for path in matched_dirs)
            return None, f"检测到重复插件 ID: {conflict_paths}"
        if matched_candidate is not None:
            return matched_candidate, None
        if last_error is not None:
            return None, last_error
        return None, f"未找到插件: {target_plugin_id}"

    def _discover_single_candidate(self, plugin_dir: Path) -> Optional[Tuple[str, PluginCandidate]]:
        """发现并校验单个插件目录，单次读取 ``_manifest.json`` 复用原始字典。"""
        plugin_path = plugin_dir / "plugin.py"
        if not plugin_path.is_file():
            return None

        manifest_data, read_error = self._read_raw_manifest(plugin_dir)
        raw_plugin_type = self._extract_raw_plugin_type(manifest_data)

        # 两个 Runner 会扫描同一个第三方插件目录。完整校验前先按原始类型分流，
        # 避免不属于当前 Runner 的插件因 Manifest 错误而被重复记录和输出。
        if not self._raw_plugin_type_matches_filter(plugin_dir, raw_plugin_type):
            return None

        if manifest_data is None:
            logger.error(f"插件 {plugin_dir.name} manifest 校验失败，但 manifest 未声明 id，无法按插件 ID 上报: {read_error}")
            return None

        raw_plugin_id = str(manifest_data.get("id") or "").strip() or None
        manifest = self._manifest_validator.parse_manifest(
            manifest_data,
            source=raw_plugin_id or str(plugin_dir),
            skip_runtime_validation=is_plugin_disabled(plugin_dir),
        )
        if manifest is None:
            errors = "; ".join(self._manifest_validator.errors)
            if raw_plugin_id is not None:
                self._failed_plugins[raw_plugin_id] = f"manifest 校验失败: {errors}"
            else:
                logger.error(f"插件 {plugin_dir.name} manifest 校验失败，但 manifest 未声明 id，无法按插件 ID 上报: {errors}")
            return None

        plugin_id = manifest.id
        if not self._plugin_type_matches_filter(plugin_dir, manifest):
            return None
        if blocked_reason := self.get_blocked_plugin_reason(plugin_id):
            self._failed_plugins[plugin_id] = blocked_reason
            logger.warning(f"插件 {plugin_id} 已被 Host 依赖流水线阻止加载: {blocked_reason}")
            return None

        return plugin_id, (plugin_dir, manifest, plugin_path)

    def _raw_plugin_type_matches_filter(self, plugin_dir: Path, raw_plugin_type: str) -> bool:
        """在完整 Manifest 校验前，使用原始类型字段判断插件是否属于当前 Runner。"""
        if not self._plugin_type_filter:
            return True

        if self._plugin_type_filter == "trusted_or_adapter":
            resolved_plugin_dir = plugin_dir.resolve()
            if any(resolved_plugin_dir.is_relative_to(trusted_dir) for trusted_dir in self._trusted_plugin_dirs):
                return True
            return raw_plugin_type == "adapter"

        if self._plugin_type_filter == "not_adapter":
            return raw_plugin_type != "adapter"
        return raw_plugin_type == self._plugin_type_filter

    @staticmethod
    def _read_raw_manifest(plugin_dir: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """单次读取并解析插件 ``_manifest.json`` 原始字典。"""
        manifest_path = plugin_dir / "_manifest.json"
        if not manifest_path.is_file():
            return None, "缺少 _manifest.json"
        try:
            with manifest_path.open("r", encoding="utf-8") as file_obj:
                manifest_data = json.load(file_obj)
        except Exception as exc:
            return None, f"manifest 解析失败: {exc}"

        if not isinstance(manifest_data, dict):
            return None, "manifest 顶层必须为 JSON 对象"
        return manifest_data, None

    @staticmethod
    def _extract_raw_plugin_type(manifest_data: Optional[Dict[str, Any]]) -> str:
        """从原始 Manifest 字典中提取插件类型；缺省或不可解析时按 extension 分流。"""
        if not isinstance(manifest_data, dict):
            return "extension"
        raw_plugin_type = manifest_data.get("plugin_type", manifest_data.get("type", "extension"))
        return str(raw_plugin_type or "extension").strip().lower() or "extension"

    def _plugin_type_matches_filter(self, plugin_dir: Path, manifest: PluginManifest) -> bool:
        """判断候选插件是否符合当前 Runner 的类型过滤模式。"""

        plugin_type = str(manifest.plugin_type or "extension").strip().lower() or "extension"
        if not self._plugin_type_filter:
            return True

        if self._plugin_type_filter == "not_adapter":
            return plugin_type != "adapter"

        if self._plugin_type_filter == "trusted_or_adapter":
            resolved_plugin_dir = plugin_dir.resolve()
            if any(resolved_plugin_dir.is_relative_to(trusted_dir) for trusted_dir in self._trusted_plugin_dirs):
                return True
            return plugin_type == "adapter"

        return plugin_type == self._plugin_type_filter

    def _record_duplicate_candidates(self, duplicate_candidates: Dict[str, List[Path]]) -> None:
        """记录重复插件 ID 错误。"""
        for plugin_id, conflict_dirs in duplicate_candidates.items():
            unique_dirs = sorted({str(path) for path in conflict_dirs})
            reason = f"检测到重复插件 ID: {plugin_id} -> {', '.join(unique_dirs)}"
            self._failed_plugins[plugin_id] = reason
            logger.error(reason)

    def _record_failed_dependencies(self, failed_deps: Dict[str, str]) -> None:
        """记录依赖解析失败信息。"""
        for plugin_id, reason in failed_deps.items():
            self._failed_plugins[plugin_id] = reason
            logger.error(f"插件 {plugin_id} 依赖解析失败: {reason}")

    def _load_plugins_in_order(
        self,
        load_order: List[str],
        candidates: Dict[str, PluginCandidate],
    ) -> List[PluginMeta]:
        """按依赖顺序加载插件。"""
        results: List[PluginMeta] = []
        for plugin_id in load_order:
            plugin_dir, manifest, plugin_path = candidates[plugin_id]
            try:
                if meta := self._load_single_plugin(plugin_id, plugin_dir, manifest, plugin_path):
                    results.append(meta)
            except Exception as e:
                self._failed_plugins[plugin_id] = str(e)
                logger.error(f"加载插件失败 [{plugin_id}]: {e}", exc_info=True)

        return results

    def get_plugin(self, plugin_id: str) -> Optional[PluginMeta]:
        """获取已加载的插件"""
        return self._loaded_plugins.get(plugin_id)

    def set_loaded_plugin(self, meta: PluginMeta) -> None:
        """登记一个已经完成初始化的插件。

        Args:
            meta: 待登记的插件元数据。
        """
        self._loaded_plugins[meta.plugin_id] = meta

    def remove_loaded_plugin(self, plugin_id: str) -> Optional[PluginMeta]:
        """移除一个已加载插件的元数据。

        Args:
            plugin_id: 待移除的插件 ID。

        Returns:
            Optional[PluginMeta]: 被移除的插件元数据；不存在时返回 ``None``。
        """
        return self._loaded_plugins.pop(plugin_id, None)

    def purge_plugin_modules(self, plugin_id: str, plugin_dir: str) -> List[str]:
        """清理指定插件目录下的模块缓存。

        Args:
            plugin_id: 插件 ID。
            plugin_dir: 插件目录绝对路径。

        Returns:
            List[str]: 已从 ``sys.modules`` 中移除的模块名列表。
        """
        removed_modules: List[str] = []
        plugin_path = Path(plugin_dir).resolve()
        synthetic_module_name = self._build_safe_module_name(plugin_id)

        for module_name, module in list(sys.modules.items()):
            if module_name == synthetic_module_name or module_name.startswith(f"{synthetic_module_name}."):
                removed_modules.append(module_name)
                sys.modules.pop(module_name, None)
                continue

            module_file = getattr(module, "__file__", None)
            if module_file is not None:
                try:
                    module_path = Path(module_file).resolve()
                except Exception:
                    continue
                if module_path.is_relative_to(plugin_path):
                    removed_modules.append(module_name)
                    sys.modules.pop(module_name, None)
                continue

            # PEP 420 命名空间子包的 __file__ 为 None，通过 __path__ 检查是否位于插件目录内
            module_paths = getattr(module, "__path__", None)
            if module_paths is None:
                continue
            for entry in list(module_paths):
                try:
                    resolved_entry = Path(entry).resolve()
                except Exception:
                    continue
                if resolved_entry.is_relative_to(plugin_path):
                    removed_modules.append(module_name)
                    sys.modules.pop(module_name, None)
                    break

        importlib.invalidate_caches()
        return removed_modules

    @staticmethod
    def _build_safe_module_name(plugin_id: str) -> str:
        """将插件 ID 转换为可用于动态导入的安全模块名。

        Args:
            plugin_id: 原始插件 ID。

        Returns:
            str: 仅包含字母、数字和下划线的合成模块名。
        """
        normalized_plugin_id = re.sub(r"[^0-9A-Za-z_]", "_", str(plugin_id or "").strip())
        if normalized_plugin_id and normalized_plugin_id[0].isdigit():
            normalized_plugin_id = f"_{normalized_plugin_id}"
        return f"_maibot_plugin_{normalized_plugin_id or 'plugin'}"

    def list_plugins(self) -> List[str]:
        """列出所有已加载的插件 ID"""
        return list(self._loaded_plugins.keys())

    @property
    def failed_plugins(self) -> Dict[str, str]:
        """返回当前记录的失败插件原因映射。"""
        return dict(self._failed_plugins)

    @property
    def manifest_validator(self) -> ManifestValidator:
        """返回当前加载器持有的 Manifest 校验器。

        Returns:
            ManifestValidator: 当前使用的 Manifest 校验器实例。
        """
        return self._manifest_validator

    # ──── 依赖解析 ────────────────────────────────────────────

    def resolve_dependencies(
        self,
        candidates: Dict[str, PluginCandidate],
        extra_available: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[str], Dict[str, str]]:
        """解析候选插件的依赖顺序。

        Args:
            candidates: 待加载的候选插件集合。
            extra_available: 视为已满足的外部依赖插件版本映射。

        Returns:
            Tuple[List[str], Dict[str, str]]: 可加载顺序和失败原因映射。
        """
        return self._resolve_dependencies(candidates, extra_available=extra_available)

    def load_candidate(
        self, plugin_id: str, candidate: PluginCandidate, *, for_config_request: bool = False
    ) -> Optional[PluginMeta]:
        """加载单个候选插件模块。

        Args:
            plugin_id: 插件 ID。
            candidate: 候选插件三元组。
            for_config_request: 显式配置管理请求允许冷加载禁用插件，以读取其配置模型。

        Returns:
            Optional[PluginMeta]: 加载成功的插件元数据；失败时返回 ``None``。
        """
        plugin_dir, manifest, plugin_path = candidate
        return self._load_single_plugin(
            plugin_id, plugin_dir, manifest, plugin_path, for_config_request=for_config_request
        )

    def _resolve_dependencies(
        self,
        candidates: Dict[str, PluginCandidate],
        extra_available: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[str], Dict[str, str]]:
        """拓扑排序解析加载顺序，返回 (有序列表, 失败项 {id: reason})。"""
        available = set(candidates.keys())
        satisfied_dependencies = {
            str(plugin_id or "").strip(): str(plugin_version or "").strip()
            for plugin_id, plugin_version in (extra_available or {}).items()
            if str(plugin_id or "").strip() and str(plugin_version or "").strip()
        }
        dep_graph: Dict[str, Set[str]] = {}
        failed: Dict[str, str] = {}

        for pid, (plugin_dir, manifest, _) in candidates.items():
            # 禁用插件不解析自身依赖，仍保留节点供 Runner 报告禁用状态和依赖方未激活状态。
            if is_plugin_disabled(plugin_dir):
                dep_graph[pid] = set()
                continue
            resolved: Set[str] = set()
            missing_or_incompatible: List[str] = []

            for dependency in manifest.plugin_dependencies:
                dependency_id = dependency.id
                if dependency_id in available:
                    dependency_manifest = candidates[dependency_id][1]
                    if not self._manifest_validator.is_plugin_dependency_satisfied(
                        dependency,
                        dependency_manifest.version,
                    ):
                        missing_or_incompatible.append(
                            f"{dependency_id} (需要 {dependency.version_spec}，当前 {dependency_manifest.version})"
                        )
                        continue
                    resolved.add(dependency_id)
                    continue

                external_dependency_version = satisfied_dependencies.get(dependency_id)
                if external_dependency_version is None:
                    missing_or_incompatible.append(f"{dependency_id} (未找到依赖插件)")
                    continue

                if not self._manifest_validator.is_plugin_dependency_satisfied(
                    dependency,
                    external_dependency_version,
                ):
                    missing_or_incompatible.append(
                        f"{dependency_id} (需要 {dependency.version_spec}，当前 {external_dependency_version})"
                    )

            if missing_or_incompatible:
                failed[pid] = f"依赖未满足: {', '.join(missing_or_incompatible)}"
            dep_graph[pid] = resolved

        # 迭代传播“依赖自身加载失败”到上游依赖方，避免误报为循环依赖
        changed = True
        while changed:
            changed = False
            failed_plugin_ids = set(failed)
            for pid, dependencies in list(dep_graph.items()):
                if pid in failed:
                    dep_graph.pop(pid, None)
                    continue

                failed_dependencies = sorted(dependency for dependency in dependencies if dependency in failed_plugin_ids)
                if not failed_dependencies:
                    continue

                failed[pid] = f"依赖未满足: {', '.join(f'{dependency} (依赖插件加载失败)' for dependency in failed_dependencies)}"
                dep_graph.pop(pid, None)
                changed = True

        # Kahn 拓扑排序
        indegree = {pid: len(deps) for pid, deps in dep_graph.items()}
        reverse: Dict[str, Set[str]] = {pid: set() for pid in dep_graph}
        for pid, deps in dep_graph.items():
            for d in deps:
                if d in reverse:
                    reverse[d].add(pid)

        queue = deque(sorted(pid for pid, deg in indegree.items() if deg == 0))
        sorted_order: List[str] = []

        while queue:
            current = queue.popleft()
            sorted_order.append(current)
            for dependent in sorted(reverse.get(current, [])):
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    queue.append(dependent)

        cycle_plugins = {pid for pid, deg in indegree.items() if deg > 0}
        for pid in cycle_plugins:
            failed[pid] = "检测到循环依赖"

        return sorted_order, failed

    # ──── 单个插件加载 ────────────────────────────────────────

    def _load_single_plugin(
        self,
        plugin_id: str,
        plugin_dir: Path,
        manifest: PluginManifest,
        plugin_path: Path,
        *,
        for_config_request: bool = False,
    ) -> Optional[PluginMeta]:
        """加载单个插件"""
        if not for_config_request and is_plugin_disabled(plugin_dir):
            # 只交付禁用状态所需元数据，不执行入口、工厂函数或配置迁移。
            return PluginMeta(plugin_id, str(plugin_dir), "", None, manifest, explicitly_disabled=True)

        # 确保兼容层导入钩子已安装（旧版插件可能 import src.plugin_system）
        self._ensure_compat_hook()

        # 动态导入插件模块
        module_name = self._build_safe_module_name(plugin_id)
        spec = importlib.util.spec_from_file_location(
            module_name,
            str(plugin_path),
            submodule_search_locations=[str(plugin_dir)],
        )
        if spec is None or spec.loader is None:
            logger.error(f"无法创建模块 spec: {plugin_path}")
            return None

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module

        plugin_parent_dir = plugin_dir.parent
        src_root = Path("src").resolve()
        try:
            with self._temporary_sys_path_entry(src_root):
                with self._temporary_sys_path_entry(plugin_parent_dir):
                    with diagnostic_stage(f"runner.plugin_import:{plugin_id}"):
                        spec.loader.exec_module(module)

                    # 优先使用新版 create_plugin 工厂函数
                    create_plugin = getattr(module, "create_plugin", None)
                    if create_plugin is not None:
                        with diagnostic_stage(f"runner.plugin_create:{plugin_id}"):
                            instance = create_plugin()
                        self._validate_sdk_plugin_contract(plugin_id, instance)
                        logger.debug(f"插件 {plugin_id} v{manifest.version} 加载成功")
                        return PluginMeta(
                            plugin_id=plugin_id,
                            plugin_dir=str(plugin_dir),
                            module_name=module_name,
                            plugin_instance=instance,
                            manifest=manifest,
                        )

                    # 回退：检测旧版 @register_plugin 标记的 BasePlugin 子类
                    instance = self._try_load_legacy_plugin(module, plugin_id)
                    if instance is not None:
                        logger.info(
                            f"插件 {plugin_id} v{manifest.version} 通过旧版兼容层加载成功（请尽快迁移到 maibot_sdk）"
                        )
                        return PluginMeta(
                            plugin_id=plugin_id,
                            plugin_dir=str(plugin_dir),
                            module_name=module_name,
                            plugin_instance=instance,
                            manifest=manifest,
                        )
        except Exception:
            self.purge_plugin_modules(plugin_id, str(plugin_dir))
            raise

        logger.error(f"插件 {plugin_id} 缺少 create_plugin 工厂函数且未检测到旧版 BasePlugin")
        self.purge_plugin_modules(plugin_id, str(plugin_dir))
        return None

    @staticmethod
    def _validate_sdk_plugin_contract(plugin_id: str, instance: Any) -> None:
        """校验 SDK 插件的基础契约。

        Args:
            plugin_id: 当前插件 ID。
            instance: ``create_plugin()`` 返回的插件实例。

        Raises:
            TypeError: 当插件未覆盖必需生命周期方法或订阅声明不合法时抛出。
        """

        try:
            from maibot_sdk.plugin import MaiBotPlugin
        except ImportError:
            return

        if not isinstance(instance, MaiBotPlugin):
            return

        if type(instance).on_load is MaiBotPlugin.on_load:
            raise TypeError(f"插件 {plugin_id} 必须实现 on_load()")
        if type(instance).on_unload is MaiBotPlugin.on_unload:
            raise TypeError(f"插件 {plugin_id} 必须实现 on_unload()")
        if type(instance).on_config_update is MaiBotPlugin.on_config_update:
            raise TypeError(f"插件 {plugin_id} 必须实现 on_config_update()")

        instance.get_config_reload_subscriptions()

    @staticmethod
    @contextlib.contextmanager
    def _temporary_sys_path_entry(path: Path) -> Iterator[None]:
        """临时将路径放入 sys.path 头部，并在离开作用域后恢复。"""
        normalized_path = os.path.normpath(str(path))
        existing_paths = {os.path.normpath(entry) for entry in sys.path}
        inserted = normalized_path not in existing_paths
        if inserted:
            sys.path.insert(0, normalized_path)

        try:
            yield
        finally:
            if inserted:
                with contextlib.suppress(ValueError):
                    sys.path.remove(normalized_path)

    # ──── 旧版插件兼容 ────────────────────────────────────────

    def _ensure_compat_hook(self) -> None:
        """安装旧版 src.plugin_system 导入钩子（幂等）"""
        if self._compat_hook_installed:
            return
        try:
            from maibot_sdk.compat._import_hook import install_hook

            install_hook()
            self._compat_hook_installed = True
        except ImportError:
            logger.debug("maibot_sdk.compat 不可用，跳过导入钩子安装")

    @staticmethod
    def _try_load_legacy_plugin(module: Any, plugin_id: str) -> Optional[Any]:
        """尝试从模块中发现旧版 BasePlugin 子类并包装为 LegacyPluginAdapter"""
        # 方式 1: @register_plugin 装饰器设置的标记
        legacy_cls = getattr(module, "_legacy_plugin_class", None)

        # 方式 2: 扫描模块中所有 BasePlugin 子类
        if legacy_cls is None:
            try:
                from maibot_sdk.compat.base.base_plugin import BasePlugin as LegacyBasePlugin
            except ImportError:
                return None

            for attr_name in dir(module):
                obj = getattr(module, attr_name, None)
                if isinstance(obj, type) and issubclass(obj, LegacyBasePlugin) and obj is not LegacyBasePlugin:
                    legacy_cls = obj
                    break

        if legacy_cls is None:
            return None

        try:
            from maibot_sdk.compat.legacy_adapter import LegacyPluginAdapter

            legacy_instance = legacy_cls()
            return LegacyPluginAdapter(legacy_instance)
        except Exception as e:
            logger.error(f"旧版插件 {plugin_id} 适配失败: {e}", exc_info=True)
            return None
