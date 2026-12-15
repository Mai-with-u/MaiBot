from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Protocol, Sequence

import asyncio
import tomlkit

from src.common.logger import get_logger
from src.plugin_runtime.host.component_timeout import resolve_component_rpc_timeout_ms
from src.webui.utils.toml_utils import save_toml_with_format

logger = get_logger("plugin_runtime.integration")

if TYPE_CHECKING:
    from src.plugin_runtime.host.api_registry import APIEntry
    from src.plugin_runtime.host.component_registry import ComponentEntry
    from src.plugin_runtime.host.supervisor import PluginSupervisor


class _RuntimeComponentManagerProtocol(Protocol):
    @property
    def supervisors(self) -> List["PluginSupervisor"]: ...

    def _normalize_component_type(self, component_type: str) -> str: ...

    def _is_api_component_type(self, component_type: str) -> bool: ...

    def _serialize_api_entry(self, entry: "APIEntry") -> Dict[str, Any]: ...

    def _serialize_api_component_entry(self, entry: "APIEntry") -> Dict[str, Any]: ...

    def _is_api_visible_to_plugin(self, entry: "APIEntry", caller_plugin_id: str) -> bool: ...

    def _normalize_api_reference(self, api_name: str, version: str = "") -> tuple[str, str]: ...

    def _build_api_unavailable_error(self, entry: "APIEntry") -> str: ...

    def _collect_api_reference_matches(
        self,
        caller_plugin_id: str,
        normalized_api_name: str,
        normalized_version: str,
    ) -> tuple[List[tuple["PluginSupervisor", "APIEntry"]], List[tuple["PluginSupervisor", "APIEntry"]], bool]: ...

    def _collect_api_toggle_reference_matches(
        self,
        normalized_name: str,
        normalized_version: str,
    ) -> List[tuple["PluginSupervisor", "APIEntry"]]: ...

    def _get_supervisor_for_plugin(self, plugin_id: str) -> Optional["PluginSupervisor"]: ...

    def _resolve_api_target(
        self,
        caller_plugin_id: str,
        api_name: str,
        version: str = "",
    ) -> tuple[Optional["PluginSupervisor"], Optional["APIEntry"], Optional[str]]: ...

    def _resolve_api_toggle_target(
        self,
        name: str,
        version: str = "",
    ) -> tuple[Optional["PluginSupervisor"], Optional["APIEntry"], Optional[str]]: ...

    def _resolve_component_toggle_target(
        self, name: str, component_type: str
    ) -> tuple[Optional["PluginSupervisor"], Optional["ComponentEntry"], Optional[str]]: ...

    def get_all_plugins_info(self) -> Dict[str, Any]: ...

    def list_loaded_plugins(self) -> List[str]: ...

    def toggle_component_enabled(
        self,
        *,
        name: str,
        component_type: str,
        enabled: bool,
        scope: str = "global",
        version: str = "",
        stream_id: str = "",
    ) -> Dict[str, Any]: ...

    async def load_plugin(self, plugin_name: str) -> Dict[str, Any]: ...

    async def unload_plugin(self, plugin_name: str) -> Dict[str, Any]: ...

    async def reload_plugin(self, plugin_name: str) -> Dict[str, Any]: ...

    def _iter_plugin_dirs(self) -> Iterable[Path]: ...

    async def load_plugin_globally(self, plugin_id: str, reason: str = "manual") -> bool: ...

    async def reload_plugins_globally(self, plugin_ids: Sequence[str], reason: str = "manual") -> bool: ...

    def _get_plugin_path_for_supervisor(self, supervisor: Any, plugin_id: str) -> Optional[Path]: ...

    def _find_supervisor_by_plugin_directory(self, plugin_id: str) -> Optional["PluginSupervisor"]: ...

    def _resolve_plugin_config_path(self, plugin_id: str, plugin_path: Path) -> Path: ...

    def _load_component_plugin_config(self, config_path: Path) -> Dict[str, Any]: ...

    def _set_nested_plugin_config_value(self, config_data: Dict[str, Any], key: str, value: Any) -> None: ...

    async def validate_plugin_config(self, plugin_id: str, config_data: Dict[str, Any]) -> Dict[str, Any] | None: ...

    async def notify_plugin_config_updated(
        self,
        plugin_id: str,
        config_data: Optional[Dict[str, Any]] = None,
        config_version: str = "",
        config_scope: str = "self",
    ) -> bool: ...


class RuntimeComponentCapabilityMixin:
    async def _cap_runtime_set_status_badges(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """替换调用者的标记列表；空列表清除，expires_at 为可选的 Unix 秒时间戳。

        每项必须包含 id、label；监督器限制数量和长度，负责到期推送和实例清理。
        """
        supervisor = self._get_supervisor_for_plugin(plugin_id)
        if supervisor is None or supervisor.get_plugin_load_statuses().get(plugin_id) != "success":
            raise ValueError("只有已加载的插件可以上报运行标记")
        supervisor.runtime_status_badges.update(plugin_id, args.get("badges"))
        return {"success": True}

    def _collect_api_reference_matches(
        self: _RuntimeComponentManagerProtocol,
        caller_plugin_id: str,
        normalized_api_name: str,
        normalized_version: str,
    ) -> tuple[List[tuple["PluginSupervisor", "APIEntry"]], List[tuple["PluginSupervisor", "APIEntry"]], bool]:
        """按 API 完整名或短名精确收集匹配项。

        该辅助方法用于兼容名字中本身包含 ``.`` 的 API。对于这类 API，
        不能简单按最后一个点号拆成 ``plugin_id.api_name``。

        Args:
            caller_plugin_id: 调用方插件 ID。
            normalized_api_name: 已规范化的 API 名称。
            normalized_version: 已规范化的版本号。

        Returns:
            tuple[List[tuple[PluginSupervisor, APIEntry]], List[tuple[PluginSupervisor, APIEntry]], bool]:
                依次为可见且启用的匹配项、可见但已禁用的匹配项、是否存在不可见匹配项。
        """

        visible_enabled_matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        visible_disabled_matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        hidden_match_exists = False

        for supervisor in self.supervisors:
            for entry in supervisor.api_registry.get_apis(
                version=normalized_version,
                enabled_only=False,
            ):
                if entry.name != normalized_api_name and entry.full_name != normalized_api_name:
                    continue
                if self._is_api_visible_to_plugin(entry, caller_plugin_id):
                    if entry.enabled:
                        visible_enabled_matches.append((supervisor, entry))
                    else:
                        visible_disabled_matches.append((supervisor, entry))
                else:
                    hidden_match_exists = True

        return visible_enabled_matches, visible_disabled_matches, hidden_match_exists

    def _collect_api_toggle_reference_matches(
        self: _RuntimeComponentManagerProtocol,
        normalized_name: str,
        normalized_version: str,
    ) -> List[tuple["PluginSupervisor", "APIEntry"]]:
        """按 API 完整名或短名精确收集启停操作匹配项。

        Args:
            normalized_name: 已规范化的 API 名称。
            normalized_version: 已规范化的版本号。

        Returns:
            List[tuple[PluginSupervisor, APIEntry]]: 匹配到的 API 条目列表。
        """

        matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        for supervisor in self.supervisors:
            for entry in supervisor.api_registry.get_apis(
                version=normalized_version,
                enabled_only=False,
            ):
                if entry.name == normalized_name or entry.full_name == normalized_name:
                    matches.append((supervisor, entry))
        return matches

    @staticmethod
    def _normalize_component_type(component_type: str) -> str:
        """规范化组件类型名称。

        Args:
            component_type: 原始组件类型。

        Returns:
            str: 统一转为大写后的组件类型名。
        """

        normalized_type = str(component_type or "").strip().upper()
        return "TOOL" if normalized_type == "ACTION" else normalized_type

    @classmethod
    def _is_api_component_type(cls, component_type: str) -> bool:
        """判断组件类型是否为 API。

        Args:
            component_type: 原始组件类型。

        Returns:
            bool: 是否为 API 组件类型。
        """

        return cls._normalize_component_type(component_type) == "API"

    @staticmethod
    def _serialize_api_entry(entry: "APIEntry") -> Dict[str, Any]:
        """将 API 组件条目序列化为能力返回值。

        Args:
            entry: API 组件条目。

        Returns:
            Dict[str, Any]: 适合通过能力层返回给插件的 API 元信息。
        """

        return {
            "name": entry.name,
            "full_name": entry.full_name,
            "plugin_id": entry.plugin_id,
            "description": entry.description,
            "version": entry.version,
            "public": entry.public,
            "enabled": entry.enabled,
            "dynamic": entry.dynamic,
            "offline_reason": entry.offline_reason,
            "metadata": dict(entry.metadata),
        }

    @classmethod
    def _serialize_api_component_entry(cls, entry: "APIEntry") -> Dict[str, Any]:
        """将 API 条目序列化为通用组件视图。

        Args:
            entry: API 组件条目。

        Returns:
            Dict[str, Any]: 适合 ``component.get_all_plugins`` 返回的组件结构。
        """

        serialized_entry = cls._serialize_api_entry(entry)
        return {
            "name": serialized_entry["name"],
            "full_name": serialized_entry["full_name"],
            "type": "API",
            "enabled": serialized_entry["enabled"],
            "metadata": serialized_entry["metadata"],
        }

    @staticmethod
    def _is_api_visible_to_plugin(entry: "APIEntry", caller_plugin_id: str) -> bool:
        """判断某个 API 是否对调用方可见。

        Args:
            entry: 目标 API 组件条目。
            caller_plugin_id: 调用方插件 ID。

        Returns:
            bool: 是否允许当前插件可见并调用。
        """

        return entry.plugin_id == caller_plugin_id or entry.public

    @staticmethod
    def _normalize_api_reference(api_name: str, version: str = "") -> tuple[str, str]:
        """规范化 API 名称与版本参数。

        支持在 ``api_name`` 中直接携带 ``@version`` 后缀。
        """

        normalized_api_name = str(api_name or "").strip()
        normalized_version = str(version or "").strip()
        if normalized_api_name and not normalized_version and "@" in normalized_api_name:
            candidate_name, candidate_version = normalized_api_name.rsplit("@", 1)
            candidate_name = candidate_name.strip()
            candidate_version = candidate_version.strip()
            if candidate_name and candidate_version:
                normalized_api_name = candidate_name
                normalized_version = candidate_version
        return normalized_api_name, normalized_version

    @staticmethod
    def _build_api_unavailable_error(entry: "APIEntry") -> str:
        """构造 API 当前不可用时的错误信息。"""

        if entry.offline_reason:
            return entry.offline_reason
        return f"API {entry.registry_key} 当前不可用"

    def _resolve_api_target(
        self: _RuntimeComponentManagerProtocol,
        caller_plugin_id: str,
        api_name: str,
        version: str = "",
    ) -> tuple[Optional["PluginSupervisor"], Optional["APIEntry"], Optional[str]]:
        """解析 API 名称到唯一可调用的目标组件。

        Args:
            caller_plugin_id: 调用方插件 ID。
            api_name: API 名称，支持 ``plugin_id.api_name`` 或唯一短名。
            version: 可选的 API 版本。

        Returns:
            tuple[Optional[PluginSupervisor], Optional[APIEntry], Optional[str]]:
                解析成功时返回 ``(监督器, API 条目, None)``，失败时返回错误信息。
        """

        normalized_api_name, normalized_version = self._normalize_api_reference(api_name, version)
        if not normalized_api_name:
            return None, None, "缺少必要参数 api_name"

        exact_visible_enabled_matches, exact_visible_disabled_matches, exact_hidden_match_exists = (
            self._collect_api_reference_matches(caller_plugin_id, normalized_api_name, normalized_version)
        )
        if len(exact_visible_enabled_matches) == 1:
            return exact_visible_enabled_matches[0][0], exact_visible_enabled_matches[0][1], None
        if len(exact_visible_enabled_matches) > 1:
            return None, None, f"API 名称不唯一: {normalized_api_name}，请显式指定 version"
        if exact_visible_disabled_matches:
            if len(exact_visible_disabled_matches) == 1:
                return None, None, self._build_api_unavailable_error(exact_visible_disabled_matches[0][1])
            return None, None, f"API {normalized_api_name} 存在多个已下线版本，请显式指定 version"
        if exact_hidden_match_exists:
            return None, None, f"API {normalized_api_name} 未公开，禁止跨插件调用"

        if "." in normalized_api_name:
            target_plugin_id, target_api_name = normalized_api_name.rsplit(".", 1)
            try:
                supervisor = self._get_supervisor_for_plugin(target_plugin_id)
            except RuntimeError as exc:
                return None, None, str(exc)

            if supervisor is None:
                return None, None, f"未找到 API 提供方插件: {target_plugin_id}"

            entries = supervisor.api_registry.get_apis(
                plugin_id=target_plugin_id,
                name=target_api_name,
                version=normalized_version,
                enabled_only=False,
            )
            visible_enabled_entries = [
                entry for entry in entries if self._is_api_visible_to_plugin(entry, caller_plugin_id) and entry.enabled
            ]
            visible_disabled_entries = [
                entry
                for entry in entries
                if self._is_api_visible_to_plugin(entry, caller_plugin_id) and not entry.enabled
            ]
            if len(visible_enabled_entries) == 1:
                return supervisor, visible_enabled_entries[0], None
            if len(visible_enabled_entries) > 1:
                return None, None, f"API {normalized_api_name} 存在多个版本，请显式指定 version"
            if visible_disabled_entries:
                if len(visible_disabled_entries) == 1:
                    return None, None, self._build_api_unavailable_error(visible_disabled_entries[0])
                return None, None, f"API {normalized_api_name} 存在多个已下线版本，请显式指定 version"
            if any(not self._is_api_visible_to_plugin(entry, caller_plugin_id) for entry in entries):
                return None, None, f"API {normalized_api_name} 未公开，禁止跨插件调用"
            if normalized_version:
                return None, None, f"未找到版本为 {normalized_version} 的 API: {normalized_api_name}"
            return None, None, f"未找到 API: {normalized_api_name}"

        visible_enabled_matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        visible_disabled_matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        hidden_match_exists = False
        for supervisor in self.supervisors:
            for entry in supervisor.api_registry.get_apis(
                name=normalized_api_name,
                version=normalized_version,
                enabled_only=False,
            ):
                if self._is_api_visible_to_plugin(entry, caller_plugin_id):
                    if entry.enabled:
                        visible_enabled_matches.append((supervisor, entry))
                    else:
                        visible_disabled_matches.append((supervisor, entry))
                else:
                    hidden_match_exists = True

        if len(visible_enabled_matches) == 1:
            return visible_enabled_matches[0][0], visible_enabled_matches[0][1], None
        if len(visible_enabled_matches) > 1:
            return None, None, f"API 名称不唯一: {normalized_api_name}，请使用 plugin_id.api_name 或显式指定 version"
        if visible_disabled_matches:
            if len(visible_disabled_matches) == 1:
                return None, None, self._build_api_unavailable_error(visible_disabled_matches[0][1])
            return None, None, f"API {normalized_api_name} 存在多个已下线版本，请使用 plugin_id.api_name@version"
        if hidden_match_exists:
            return None, None, f"API {normalized_api_name} 未公开，禁止跨插件调用"
        if normalized_version:
            return None, None, f"未找到版本为 {normalized_version} 的 API: {normalized_api_name}"
        return None, None, f"未找到 API: {normalized_api_name}"

    def _resolve_api_toggle_target(
        self: _RuntimeComponentManagerProtocol,
        name: str,
        version: str = "",
    ) -> tuple[Optional["PluginSupervisor"], Optional["APIEntry"], Optional[str]]:
        """解析需要启用或禁用的 API 组件。

        Args:
            name: API 名称，支持 ``plugin_id.api_name`` 或唯一短名。
            version: 可选的 API 版本。

        Returns:
            tuple[Optional[PluginSupervisor], Optional[APIEntry], Optional[str]]:
                解析成功时返回 ``(监督器, API 条目, None)``，失败时返回错误信息。
        """

        normalized_name, normalized_version = self._normalize_api_reference(name, version)
        if not normalized_name:
            return None, None, "缺少必要参数 name"

        exact_matches = self._collect_api_toggle_reference_matches(normalized_name, normalized_version)
        if len(exact_matches) == 1:
            return exact_matches[0][0], exact_matches[0][1], None
        if len(exact_matches) > 1:
            return None, None, f"API 名称不唯一: {normalized_name}，请显式指定 version"

        if "." in normalized_name:
            plugin_id, api_name = normalized_name.rsplit(".", 1)
            try:
                supervisor = self._get_supervisor_for_plugin(plugin_id)
            except RuntimeError as exc:
                return None, None, str(exc)

            if supervisor is None:
                return None, None, f"未找到 API 提供方插件: {plugin_id}"

            entries = supervisor.api_registry.get_apis(
                plugin_id=plugin_id,
                name=api_name,
                version=normalized_version,
                enabled_only=False,
            )
            if len(entries) == 1:
                return supervisor, entries[0], None
            if entries:
                return None, None, f"API {normalized_name} 存在多个版本，请显式指定 version"
            return None, None, f"未找到 API: {normalized_name}"

        matches: List[tuple["PluginSupervisor", "APIEntry"]] = []
        for supervisor in self.supervisors:
            matches.extend(
                (supervisor, entry)
                for entry in supervisor.api_registry.get_apis(
                    name=normalized_name,
                    version=normalized_version,
                    enabled_only=False,
                )
            )

        if len(matches) == 1:
            return matches[0][0], matches[0][1], None
        if len(matches) > 1:
            return None, None, f"API 名称不唯一: {normalized_name}，请使用 plugin_id.api_name 或显式指定 version"
        return None, None, f"未找到 API: {normalized_name}"

    def get_all_plugins_info(self: _RuntimeComponentManagerProtocol) -> Dict[str, Any]:
        """获取所有已注册插件及其组件列表。"""
        result: Dict[str, Any] = {}
        for sv in self.supervisors:
            for pid, reg in sv._registered_plugins.items():
                if pid in result:
                    logger.error(f"检测到重复插件 ID {pid}，component.get_all_plugins 结果已拒绝聚合")
                    return {"success": False, "error": f"检测到重复插件 ID: {pid}"}
                comps = sv.component_registry.get_components_by_plugin(pid, enabled_only=False)
                components_list = [
                    {
                        "name": component.name,
                        "full_name": component.full_name,
                        "type": component.component_type,
                        "enabled": component.enabled,
                        "metadata": component.metadata,
                    }
                    for component in comps
                ]
                components_list.extend(
                    self._serialize_api_component_entry(entry)
                    for entry in sv.api_registry.get_apis(plugin_id=pid, enabled_only=False)
                )
                result[pid] = {
                    "name": pid,
                    "display_name": reg.display_name,
                    "version": reg.plugin_version,
                    "description": "",
                    "author": "",
                    "enabled": True,
                    "components": components_list,
                }
        return {"success": True, "plugins": result}

    async def _cap_component_get_all_plugins(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability, args
        return self.get_all_plugins_info()

    async def _cap_component_get_plugin_info(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        """获取指定插件的基础信息。

        Args:
            plugin_id: 当前调用方插件 ID。
            capability: 当前能力名称。
            args: 能力调用参数。

        Returns:
            Any: 插件基础信息响应。
        """

        plugin_name: str = args.get("plugin_name", plugin_id)
        try:
            sv = self._get_supervisor_for_plugin(plugin_name)
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if sv is not None and (reg := sv._registered_plugins.get(plugin_name)) is not None:
            return {
                "success": True,
                "plugin": {
                    "name": plugin_name,
                    "version": reg.plugin_version,
                    "description": "",
                    "author": "",
                    "enabled": True,
                    "default_config": reg.default_config,
                    "config_schema": reg.config_schema,
                },
            }
        return {"success": False, "error": f"未找到插件: {plugin_name}"}

    async def _cap_component_get_plugin_config_schema(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        """获取指定插件注册时上报的配置 Schema。

        Args:
            plugin_id: 当前调用方插件 ID。
            capability: 当前能力名称。
            args: 能力调用参数。

        Returns:
            Any: 包含配置 Schema 与默认配置的响应。
        """

        plugin_name: str = args.get("plugin_name", plugin_id)
        try:
            sv = self._get_supervisor_for_plugin(plugin_name)
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if sv is None:
            return {"success": False, "error": f"未找到插件: {plugin_name}"}

        registration = sv._registered_plugins.get(plugin_name)
        if registration is None:
            return {"success": False, "error": f"未找到插件: {plugin_name}"}

        return {
            "success": True,
            "plugin_id": plugin_name,
            "schema": registration.config_schema,
            "default_config": registration.default_config,
        }

    async def update_plugin_config_value(
        self: _RuntimeComponentManagerProtocol, target_plugin_id: str, key: str, value: Any
    ) -> Dict[str, Any]:
        """更新插件配置项并通知插件运行时。供本体命令在权限校验后调用。"""
        target_plugin_id = target_plugin_id.strip()
        key = key.strip()
        if not target_plugin_id or not key:
            return {"success": False, "error": "缺少必要参数 plugin_name 或 key"}

        supervisor = self._get_supervisor_for_plugin(target_plugin_id) or await asyncio.to_thread(
            self._find_supervisor_by_plugin_directory, target_plugin_id
        )
        if supervisor is None:
            return {"success": False, "error": f"未找到插件: {target_plugin_id}"}

        plugin_path = await asyncio.to_thread(self._get_plugin_path_for_supervisor, supervisor, target_plugin_id)
        if plugin_path is None:
            return {"success": False, "error": f"未找到插件目录: {target_plugin_id}"}

        config_path = self._resolve_plugin_config_path(target_plugin_id, plugin_path)
        config_data = await asyncio.to_thread(self._load_component_plugin_config, config_path)
        try:
            self._set_nested_plugin_config_value(config_data, key, value)
            validated_config = await self.validate_plugin_config(target_plugin_id, config_data)
            if isinstance(validated_config, dict):
                config_data = validated_config
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            logger.error(f"插件 {target_plugin_id} 配置更新失败: {exc}", exc_info=True)
            return {"success": False, "error": str(exc)}

        try:
            await asyncio.to_thread(config_path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(save_toml_with_format, config_data, str(config_path))
        except Exception as exc:
            logger.error(f"插件 {target_plugin_id} 配置写入失败: {exc}", exc_info=True)
            return {"success": False, "error": f"配置写入失败: {exc}"}

        delivered = await self.notify_plugin_config_updated(target_plugin_id, config_data=config_data)
        return {
            "success": True,
            "plugin_name": target_plugin_id,
            "key": key,
            "hot_updated": delivered,
        }

    @staticmethod
    def _load_component_plugin_config(config_path: Path) -> Dict[str, Any]:
        if not config_path.exists():
            return {}
        with open(config_path, "r", encoding="utf-8") as file_obj:
            loaded_config = tomlkit.load(file_obj).unwrap()
        return loaded_config if isinstance(loaded_config, dict) else {}

    @staticmethod
    def _set_nested_plugin_config_value(config_data: Dict[str, Any], key: str, value: Any) -> None:
        if key.startswith("aliases.shortcuts."):
            alias = key.removeprefix("aliases.shortcuts.").strip()
            if not alias:
                raise ValueError("指令别名不能为空")
            aliases_config = config_data.setdefault("aliases", {})
            if not isinstance(aliases_config, dict):
                raise ValueError("配置路径 aliases 已存在且不是配置节")
            shortcuts = aliases_config.setdefault("shortcuts", {})
            if not isinstance(shortcuts, dict):
                raise ValueError("配置路径 aliases.shortcuts 已存在且不是配置节")
            shortcuts[alias] = value
            return

        if key.startswith("aliases.command_aliases."):
            command_key = key.removeprefix("aliases.command_aliases.").strip()
            if not command_key:
                raise ValueError("别名目标命令不能为空")
            aliases_config = config_data.setdefault("aliases", {})
            if not isinstance(aliases_config, dict):
                raise ValueError("配置路径 aliases 已存在且不是配置节")
            command_aliases = aliases_config.setdefault("command_aliases", {})
            if not isinstance(command_aliases, dict):
                raise ValueError("配置路径 aliases.command_aliases 已存在且不是配置节")
            command_aliases[command_key] = value
            return

        parts = [part.strip() for part in key.split(".") if part.strip()]
        if not parts:
            raise ValueError("配置键不能为空")

        current = config_data
        for part in parts[:-1]:
            next_value = current.get(part)
            if next_value is None:
                next_value = {}
                current[part] = next_value
            if not isinstance(next_value, dict):
                raise ValueError(f"配置路径 {part} 已存在且不是配置节")
            current = next_value
        current[parts[-1]] = value

    def list_loaded_plugins(self: _RuntimeComponentManagerProtocol) -> List[str]:
        """列出当前所有已加载/已注册插件 ID。"""
        plugins: List[str] = []
        for sv in self.supervisors:
            plugins.extend(sv._registered_plugins.keys())
        return plugins

    list_registered_plugins = list_loaded_plugins

    async def _cap_component_list_loaded_plugins(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability, args
        return {"success": True, "plugins": self.list_loaded_plugins()}

    _cap_component_list_registered_plugins = _cap_component_list_loaded_plugins

    def _resolve_component_toggle_target(
        self: _RuntimeComponentManagerProtocol, name: str, component_type: str
    ) -> tuple[Optional["PluginSupervisor"], Optional["ComponentEntry"], Optional[str]]:
        normalized_component_type = self._normalize_component_type(component_type)
        short_name_matches: List[tuple["PluginSupervisor", "ComponentEntry"]] = []
        for sv in self.supervisors:
            comp = sv.component_registry.get_component(name)
            if comp is not None and comp.component_type == normalized_component_type:
                return sv, comp, None

            short_name_matches.extend(
                (sv, candidate)
                for candidate in sv.component_registry.get_components_by_type(
                    normalized_component_type,
                    enabled_only=False,
                )
                if candidate.name == name
            )

        if len(short_name_matches) == 1:
            matched_supervisor, matched_comp = short_name_matches[0]
            return matched_supervisor, matched_comp, None
        if len(short_name_matches) > 1:
            return None, None, f"组件名不唯一: {name} ({normalized_component_type})，请使用完整名 plugin_id.component_name"
        return None, None, f"未找到组件: {name} ({normalized_component_type})"

    def toggle_component_enabled(
        self: _RuntimeComponentManagerProtocol,
        *,
        name: str,
        component_type: str,
        enabled: bool,
        scope: str = "global",
        version: str = "",
        stream_id: str = "",
    ) -> Dict[str, Any]:
        """全局启用或禁用指定组件或 API。"""
        action_label = "启用" if enabled else "禁用"
        if not name or not component_type:
            return {"success": False, "error": "缺少必要参数 name 或 component_type"}
        if scope != "global" or stream_id:
            return {"success": False, "error": f"当前仅支持全局组件{action_label}，不支持 scope/stream_id 定位"}

        if self._is_api_component_type(component_type):
            supervisor, api_entry, error = self._resolve_api_toggle_target(name, version)
            if supervisor is None or api_entry is None:
                return {"success": False, "error": error or f"未找到 API: {name}"}
            supervisor.api_registry.toggle_api_status(api_entry.registry_key, enabled)
            return {"success": True}

        supervisor, comp, error = self._resolve_component_toggle_target(name, component_type)
        if supervisor is None or comp is None:
            return {"success": False, "error": error or f"未找到组件: {name} ({component_type})"}

        if not supervisor.component_registry.toggle_component_status(comp.full_name, enabled):
            return {"success": False, "error": f"未找到组件: {name} ({component_type})"}
        return {"success": True}

    async def _cap_component_enable(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability
        return self.toggle_component_enabled(
            name=args.get("name", ""),
            component_type=args.get("component_type", ""),
            enabled=True,
            scope=args.get("scope", "global"),
            version=args.get("version", ""),
            stream_id=args.get("stream_id", ""),
        )

    async def _cap_component_disable(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability
        return self.toggle_component_enabled(
            name=args.get("name", ""),
            component_type=args.get("component_type", ""),
            enabled=False,
            scope=args.get("scope", "global"),
            version=args.get("version", ""),
            stream_id=args.get("stream_id", ""),
        )

    async def load_plugin(self: _RuntimeComponentManagerProtocol, plugin_name: str) -> Dict[str, Any]:
        """按插件 ID 加载指定插件。"""
        if not plugin_name:
            return {"success": False, "error": "缺少必要参数 plugin_name"}

        try:
            loaded = await self.load_plugin_globally(plugin_name, reason=f"load {plugin_name}")
        except Exception as e:
            logger.error(f"[cap.component.load_plugin] 热重载失败: {e}")
            return {"success": False, "error": str(e)}

        if loaded:
            return {"success": True, "count": 1}
        return {"success": False, "error": f"插件 {plugin_name} 热重载失败"}

    async def unload_plugin(self: _RuntimeComponentManagerProtocol, plugin_name: str) -> Dict[str, Any]:
        """卸载指定插件（当前运行时仅支持重载）。"""
        del plugin_name
        return {"success": False, "error": "新运行时不支持单独卸载插件，请使用 reload"}

    async def reload_plugin(self: _RuntimeComponentManagerProtocol, plugin_name: str) -> Dict[str, Any]:
        """按插件 ID 重载指定插件。"""
        if not plugin_name:
            return {"success": False, "error": "缺少必要参数 plugin_name"}

        try:
            reloaded = await self.reload_plugins_globally([plugin_name], reason=f"reload {plugin_name}")
        except Exception as e:
            logger.error(f"[cap.component.reload_plugin] 热重载失败: {e}")
            return {"success": False, "error": str(e)}

        if reloaded:
            return {"success": True}
        return {"success": False, "error": f"插件 {plugin_name} 热重载失败"}

    async def _cap_component_load_plugin(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability
        return await self.load_plugin(args.get("plugin_name", ""))

    async def _cap_component_unload_plugin(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability
        return await self.unload_plugin(args.get("plugin_name", ""))

    async def _cap_component_reload_plugin(
        self: _RuntimeComponentManagerProtocol, plugin_id: str, capability: str, args: Dict[str, Any]
    ) -> Any:
        del plugin_id, capability
        return await self.reload_plugin(args.get("plugin_name", ""))

    async def _cap_api_call(
        self: _RuntimeComponentManagerProtocol,
        plugin_id: str,
        capability: str,
        args: Dict[str, Any],
    ) -> Any:
        """调用其他插件公开的 API。

        Args:
            plugin_id: 当前调用方插件 ID。
            capability: 能力名称。
            args: 能力参数。

        Returns:
            Any: API 调用结果。
        """

        del capability
        api_name = str(args.get("api_name", "") or "").strip()
        version = str(args.get("version", "") or "").strip()
        api_args = args.get("args", {})
        if not isinstance(api_args, dict):
            return {"success": False, "error": "参数 args 必须为字典"}

        supervisor, entry, error = self._resolve_api_target(plugin_id, api_name, version)
        if supervisor is None or entry is None:
            return {"success": False, "error": error or "API 解析失败"}

        invoke_args = dict(api_args)
        if entry.dynamic:
            invoke_args.setdefault("__maibot_api_name__", entry.name)
            invoke_args.setdefault("__maibot_api_full_name__", entry.full_name)
            invoke_args.setdefault("__maibot_api_version__", entry.version)

        try:
            response = await supervisor.invoke_api(
                plugin_id=entry.plugin_id,
                component_name=entry.handler_name,
                args=invoke_args,
                timeout_ms=resolve_component_rpc_timeout_ms(entry.timeout_ms),
            )
        except Exception as exc:
            logger.error(f"[cap.api.call] 调用 API {entry.full_name} 失败: {exc}", exc_info=True)
            return {"success": False, "error": str(exc)}

        if response.error:
            return {"success": False, "error": response.error.get("message", "API 调用失败")}

        payload = response.payload if isinstance(response.payload, dict) else {}
        if not bool(payload.get("success", False)):
            result = payload.get("result")
            return {"success": False, "error": "" if result is None else str(result)}
        return {"success": True, "result": payload.get("result")}

    async def _cap_api_get(
        self: _RuntimeComponentManagerProtocol,
        plugin_id: str,
        capability: str,
        args: Dict[str, Any],
    ) -> Any:
        """获取当前插件可见的单个 API 元信息。

        Args:
            plugin_id: 当前调用方插件 ID。
            capability: 能力名称。
            args: 能力参数。

        Returns:
            Any: API 元信息或 ``None``。
        """

        del capability
        api_name = str(args.get("api_name", "") or "").strip()
        version = str(args.get("version", "") or "").strip()
        if not api_name:
            return {"success": False, "error": "缺少必要参数 api_name"}

        supervisor, entry, _error = self._resolve_api_target(plugin_id, api_name, version)
        if supervisor is None or entry is None:
            return {"success": True, "api": None}
        return {"success": True, "api": self._serialize_api_entry(entry)}

    async def _cap_api_list(
        self: _RuntimeComponentManagerProtocol,
        plugin_id: str,
        capability: str,
        args: Dict[str, Any],
    ) -> Any:
        """列出当前插件可见的 API 列表。

        Args:
            plugin_id: 当前调用方插件 ID。
            capability: 能力名称。
            args: 能力参数。

        Returns:
            Any: API 元信息列表。
        """

        del capability
        target_plugin_id = str(args.get("plugin_id", "") or "").strip()
        api_name, version = self._normalize_api_reference(
            str(args.get("api_name", args.get("name", "")) or ""),
            str(args.get("version", "") or ""),
        )
        apis: List[Dict[str, Any]] = []
        for supervisor in self.supervisors:
            apis.extend(
                self._serialize_api_entry(entry)
                for entry in supervisor.api_registry.get_apis(
                    plugin_id=target_plugin_id or None,
                    name=api_name,
                    version=version,
                    enabled_only=True,
                )
                if self._is_api_visible_to_plugin(entry, plugin_id)
            )

        apis.sort(key=lambda item: (str(item["plugin_id"]), str(item["name"]), str(item["version"])))
        return {"success": True, "apis": apis}

    async def _cap_api_replace_dynamic(
        self: _RuntimeComponentManagerProtocol,
        plugin_id: str,
        capability: str,
        args: Dict[str, Any],
    ) -> Any:
        """替换插件自行维护的动态 API 列表。"""

        del capability
        raw_apis = args.get("apis", [])
        offline_reason = str(args.get("offline_reason", "") or "").strip() or "动态 API 已下线"
        if not isinstance(raw_apis, list):
            return {"success": False, "error": "参数 apis 必须为列表"}

        try:
            supervisor = self._get_supervisor_for_plugin(plugin_id)
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if supervisor is None:
            return {"success": False, "error": f"未找到插件: {plugin_id}"}

        normalized_components: List[Dict[str, Any]] = []
        seen_registry_keys: set[str] = set()
        for index, raw_api in enumerate(raw_apis):
            if not isinstance(raw_api, dict):
                return {"success": False, "error": f"apis[{index}] 必须为字典"}

            api_name = str(raw_api.get("name", "") or "").strip()
            component_type = str(raw_api.get("component_type", raw_api.get("type", "API")) or "").strip()
            if not api_name:
                return {"success": False, "error": f"apis[{index}] 缺少 name"}
            if not self._is_api_component_type(component_type):
                return {"success": False, "error": f"apis[{index}] 不是 API 组件"}

            metadata = raw_api.get("metadata", {}) if isinstance(raw_api.get("metadata"), dict) else {}
            normalized_metadata = dict(metadata)
            normalized_metadata["dynamic"] = True
            version = str(normalized_metadata.get("version", "1") or "1").strip() or "1"
            registry_key = supervisor.api_registry.build_registry_key(plugin_id, api_name, version)
            if registry_key in seen_registry_keys:
                return {"success": False, "error": f"动态 API 重复声明: {registry_key}"}
            seen_registry_keys.add(registry_key)

            existing_entry = supervisor.api_registry.get_api(
                plugin_id,
                api_name,
                version=version,
                enabled_only=False,
            )
            if existing_entry is not None and not existing_entry.dynamic:
                return {"success": False, "error": f"动态 API 不能覆盖静态 API: {registry_key}"}

            normalized_components.append(
                {
                    "name": api_name,
                    "component_type": "API",
                    "metadata": normalized_metadata,
                }
            )

        registered_count, offlined_count = supervisor.api_registry.replace_plugin_dynamic_apis(
            plugin_id,
            normalized_components,
            offline_reason=offline_reason,
        )
        return {
            "success": True,
            "count": registered_count,
            "offlined": offlined_count,
        }
