"""宿主维护：修改所有 Bot 共用的 Python 环境前先停止全部 Bot，完成后按期望状态恢复。"""

from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

import asyncio
import json
import sys

from src.common.paths import PACKAGED_INSTALL, RESOURCE_ROOT, SOURCE_ROOT
from src.config.shared_models import CATALOG_FILENAME
from src.plugin_runtime.dependency_pipeline import CombinedPackageRequirement, PluginDependencyPipeline

from .layout import run_in_bot
from .layout import create_bot as create_workspace_bot
from .registry import BotRecord
from .supervisor import BotShutdownError, BotSupervisor
from .update_locks import update_environment


_ANALYSIS_TIMEOUT = 120.0


class _DependencyPlanError(RuntimeError):
    """依赖不兼容或联合解析失败，宿主尚未停止 Bot 或修改环境。"""


def _analyze_bot(directory: Path, shared_catalog: Optional[Path] = None) -> List[Dict[str, Any]]:
    """在 Bot 自己的实例目录中读取完整插件依赖声明；只读，Bot 运行时也可以执行。"""
    with TemporaryDirectory(prefix="maibot-plugin-report-") as report_dir:
        output = Path(report_dir) / "requirements.json"
        run_in_bot(
            directory, ["src.plugin_runtime.requirements_report", "--output", str(output)],
            timeout=_ANALYSIS_TIMEOUT, purpose="插件依赖分析", shared_catalog=shared_catalog,
        )
        return json.loads(output.read_text(encoding="utf-8"))


class HostMaintenance:
    def __init__(self, supervisor: BotSupervisor) -> None:
        self.supervisor = supervisor
        self._lock = asyncio.Lock()
        self.update_requested = False
        self.dependency_error = ""
        self._failed_dependency_snapshot: Optional[str] = None
        self._failed_during_planning = False
        self._dependency_task: Optional[asyncio.Task[None]] = None
        supervisor.prepare_dependencies = self.prepare_start_dependencies

    @property
    def update_root(self) -> Path:
        return self.supervisor.workspace.root if PACKAGED_INSTALL else SOURCE_ROOT

    async def check_update(self) -> Dict[str, Any]:
        from src.common import self_update

        check = await asyncio.to_thread(self_update.check_for_update, self.update_root)
        return {
            **asdict(check),
            "update_available": check.update_available,
            "can_apply": check.can_apply,
            "blocker_messages": [check.local.get_blocker_message(code) for code in check.blockers],
        }

    @asynccontextmanager
    async def exclusive_operation(self) -> AsyncIterator[None]:
        """获取宿主维护独占锁，防止与更新或其他维护操作并发。"""
        if self.busy:
            raise RuntimeError("宿主正在执行其他维护操作")
        async with self._lock:
            yield

    async def manage_bot(self, bot_id: str, action: str, name: str = "") -> Dict[str, Any]:
        async with self.exclusive_operation():
            return await self.supervisor.manage(bot_id, action, name)

    async def create_bot(self, name: str) -> BotRecord:
        async with self.exclusive_operation():
            return await asyncio.to_thread(create_workspace_bot, self.supervisor.workspace, name)

    async def transfer_data(self, bot_id: str, operation: Any, *args: Any, importing: bool = False) -> None:
        if self.busy:
            raise RuntimeError("宿主正在执行其他维护操作")
        shutdown_failed = False
        try:
            async with self._lock:
                await self.supervisor.run_file_operation(bot_id, operation, *args, importing=importing)
        except BotShutdownError:
            shutdown_failed = True
            raise
        finally:
            # 导出失败或导入已完整回滚时仍按期望恢复，异常停机和未完成的事务保留现场。
            if not shutdown_failed:
                bot = await asyncio.to_thread(self.supervisor.workspace.registry.get_bot, bot_id)
                if self.supervisor.should_resume(bot) and not await self.supervisor.operation_blocker(bot):
                    await self.supervisor.start(bot_id)

    async def prepare_update(self, target: str) -> Dict[str, Any]:
        from src.common import self_update
        from src.common.package_update import ensure_other_instances_stopped

        if self.busy:
            raise RuntimeError("宿主正在执行其他维护操作")
        async with self._lock:
            environment = update_environment()
            await asyncio.to_thread(ensure_other_instances_stopped, environment, self.supervisor.workspace.root)
            # 登记阶段先完成来源、快进和本地改动检查，不通过时不打断运行中的 Bot。
            await asyncio.to_thread(self_update.request_update, target, self.update_root)
            try:
                await self.supervisor.enter_maintenance()
            except BaseException:
                await asyncio.to_thread(self_update.clear_pending_update, self.update_root)
                raise
            self.update_requested = True
            return {"status": "restarting", "target": target}

    @property
    def busy(self) -> bool:
        return self._lock.locked() or self.update_requested

    async def analyze_plugin_dependencies(self) -> Dict[str, Any]:
        """汇总各 Bot 完整声明，分别显示缺失依赖和与当前环境不兼容的声明。"""
        def available_bots() -> List[BotRecord]:
            return [
                bot for bot in self.supervisor.workspace.registry.list_bots()
                if bot.initialization == "initialized" and not self.supervisor.workspace.operation_blocker(bot)
            ]

        bots = await asyncio.to_thread(available_bots)
        analyze = partial(_analyze_bot, shared_catalog=self.supervisor.workspace.host_directory / CATALOG_FILENAME)
        reports = await asyncio.gather(*(asyncio.to_thread(analyze, bot.directory) for bot in bots))
        requirements: Dict[str, Dict[str, Any]] = {}
        conflicts: List[str] = []
        per_bot = []
        for bot, items in zip(bots, reports, strict=True):
            per_bot.append({"bot_id": bot.bot_id, "name": bot.name, "requirements": [item["requirement"] for item in items]})
            for item in items:
                origins = [f"{bot.name} ({bot.bot_id}) / {plugin}" for plugin in item["plugin_ids"]]
                merged = requirements.setdefault(item["requirement"], {**item, "plugin_ids": []})
                merged["plugin_ids"] = sorted({*merged["plugin_ids"], *origins})
                if item.get("installed_version") is not None and not item["satisfied"]:
                    conflicts.append(f"{', '.join(origins)} 要求 {item['requirement']}，当前安装 {item['installed_version']}")
        complete = list(requirements.values())
        return {"bots": per_bot, "requirements": [item for item in complete if item.get("installed_version") is None],
                "all_requirements": complete, "conflicts": conflicts}

    async def prepare_plugin_dependencies(self) -> Dict[str, Any]:
        return await self.install_plugin_dependencies(automatic=True)

    async def prepare_start_dependencies(
        self, bot_ids: Sequence[str], *, resume_after_install: bool = True,
    ) -> Dict[str, str]:
        """一次检查本轮启动目标；仅需补包或有版本冲突的实例受联合解析结果影响。"""
        async with self._lock:
            if self.update_requested:
                raise RuntimeError("宿主正在更新")
            report = await self.analyze_plugin_dependencies()
            unsatisfied = {item["requirement"] for item in report["all_requirements"] if not item["satisfied"]}
            targets = set(bot_ids)
            affected = [
                bot["bot_id"] for bot in report["bots"]
                if bot["bot_id"] in targets and not unsatisfied.isdisjoint(bot["requirements"])
            ]
            try:
                await self._apply_dependency_report(
                    report,
                    automatic=True,
                    allow_install=bool(affected),
                    resume_after_install=resume_after_install,
                )
            except _DependencyPlanError as exc:
                return {bot_id: str(exc) for bot_id in affected}
            return {}

    def queue_plugin_dependencies(self) -> None:
        """控制通道回执之后执行；维护不能依赖即将停止的 Worker 等待结果。"""
        if self._dependency_task is not None and not self._dependency_task.done():
            return

        async def run() -> None:
            try:
                await self.prepare_plugin_dependencies()
            except Exception as exc:
                self.dependency_error = str(exc)
                print(f"插件依赖准备失败: {exc}", file=sys.stderr, flush=True)

        self._dependency_task = asyncio.create_task(run())

    async def finish(self) -> None:
        """退出前等待环境操作结束，不能在包安装中途终止宿主。"""
        if self._dependency_task is not None:
            await self._dependency_task
        async with self._lock:
            pass

    async def install_plugin_dependencies(self, *, automatic: bool = False) -> Dict[str, Any]:
        """串行准备共享环境；同一失败声明只自动执行一次，显式重试会重新解析。"""
        async with self._lock:
            if self.update_requested:
                raise RuntimeError("宿主正在更新")
            report = await self.analyze_plugin_dependencies()
            return await self._apply_dependency_report(report, automatic=automatic)

    async def _apply_dependency_report(
        self, report: Dict[str, Any], *, automatic: bool, allow_install: bool = True,
        resume_after_install: bool = True,
    ) -> Dict[str, Any]:
        snapshot = json.dumps((report["bots"], report["all_requirements"]), sort_keys=True)
        pending = report["requirements"] or report["conflicts"]
        if pending and not allow_install:
            return {**report, "installed": False}
        if automatic and snapshot == self._failed_dependency_snapshot and pending:
            if self._failed_during_planning:
                raise _DependencyPlanError(self.dependency_error)
            raise RuntimeError(self.dependency_error)
        try:
            result = await self._install_plugin_dependencies(report, resume_after_install=resume_after_install)
        except Exception as exc:
            self._failed_dependency_snapshot = snapshot
            self._failed_during_planning = isinstance(exc, _DependencyPlanError)
            self.dependency_error = str(exc)
            raise
        self._failed_dependency_snapshot = None
        self._failed_during_planning = False
        self.dependency_error = ""
        return result

    async def _install_plugin_dependencies(
        self, report: Dict[str, Any], *, resume_after_install: bool = True,
    ) -> Dict[str, Any]:
        if report["conflicts"]:
            raise _DependencyPlanError("插件依赖与共享环境冲突，未修改环境：\n" + "\n".join(report["conflicts"]))
        if not report["requirements"]:
            return {**report, "installed": False}
        requirements = [
            CombinedPackageRequirement(
                package_name=item["package"], plugin_ids=tuple(item["plugin_ids"]),
                requirement_text=item["requirement"], version_spec="",
            )
            for item in report["all_requirements"]
        ]
        pipeline = PluginDependencyPipeline(project_root=RESOURCE_ROOT, force_plugin_compatibility=False)
        succeeded, error = await pipeline.resolve_requirements(requirements)
        if not succeeded:
            origins = "\n".join(f"{item['requirement']}: {', '.join(item['plugin_ids'])}" for item in report["all_requirements"])
            raise _DependencyPlanError(f"依赖联合解析失败，Bot 未停止、环境未修改：{error}\n声明来源：\n{origins}")
        if self.supervisor._closing:
            raise RuntimeError("宿主正在关闭，已取消插件依赖安装")
        await self.supervisor.enter_maintenance()
        try:
            # 解析期间 Bot 仍可修改插件。停止后重读完整声明，避免按过期快照安装。
            current = await self.analyze_plugin_dependencies()
            if current["all_requirements"] != report["all_requirements"] or current["bots"] != report["bots"]:
                raise RuntimeError("解析期间插件依赖发生变化，已取消安装，请重新检查")
            succeeded, error = await pipeline.install_requirements(requirements)
            if not succeeded:
                raise RuntimeError(f"安装插件依赖失败: {error}")
            verified = await self.analyze_plugin_dependencies()
            if verified["requirements"] or verified["conflicts"]:
                raise RuntimeError("安装后依赖检查未通过: " + json.dumps(verified, ensure_ascii=False))
        finally:
            if resume_after_install:
                self.supervisor.leave_maintenance()
            else:
                self.supervisor.leave_maintenance(resume=False)
        return {**report, "installed": True}
