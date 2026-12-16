from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Optional

from rich.traceback import install

import asyncio
import time

from src.common.i18n import t, tn
from src.common.logger import get_logger
from src.common.runtime_context import report_phase
from src.common.runtime_loop import set_main_loop
from src.common.shutdown import request_shutdown
from src.common.startup_diagnostics import diagnostic_stage, monitor_startup_loop
from src.config.config import config_manager, global_config
from src.prompt.prompt_manager import prompt_manager

install(extra_lines=3)

logger = get_logger("main")

SHUTDOWN_TIMEOUT = 50.0  # 为宿主 60 秒的 Worker 关闭预算保留余量。
IMAGE_SYNC_TIMEOUT = 5.0
MEMORY_WRITER_TIMEOUT = 5.0
MEMORY_KERNEL_TIMEOUT = 30.0
FINAL_CLEANUP_TIMEOUT = 5.0

if TYPE_CHECKING:
    from maim_message import MessageServer

    from src.common.http_service.server import ThreadedHTTPServer

_active_main_system: Optional["MainSystem"] = None


def get_active_main_system() -> Optional["MainSystem"]:
    """返回当前活跃的 MainSystem 实例。"""

    return _active_main_system


async def run_periodic(
    name: str,
    interval: float,
    fn: Callable[[], Awaitable[Any]],
    *,
    wait_first: bool = False,
) -> None:
    """按固定周期执行后台协程，隔离单轮异常并在取消时退出。"""

    if wait_first:
        await asyncio.sleep(interval)
    while True:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"后台任务 '{name}' 执行异常")
        await asyncio.sleep(interval)


async def run_isolated_task(name: str, awaitable: Awaitable[Any]) -> None:
    """执行后台维护协程，隔离单协程非取消异常并记录完整日志。"""

    try:
        await awaitable
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(f"后台任务 '{name}' 执行异常")


class MainSystem:
    def __init__(self) -> None:
        global _active_main_system
        # 使用消息API替代直接的FastAPI实例
        self.app: MessageServer | None = None
        self.http_server: ThreadedHTTPServer | None = None  # 独立线程中的公共 HTTP 服务器
        self.watchdog_task: Optional[asyncio.Task[None]] = None
        self.requested_exit_code: int | None = None
        self._shutdown_future: Optional[asyncio.Future[bool]] = None
        _active_main_system = self

    def _init_message_server(self) -> "MessageServer":
        """初始化消息 API 并注册主消息处理器。"""

        from src.chat.message_receive.bot import chat_bot
        from src.common.message_server import get_global_api

        app = get_global_api()
        app.register_message_handler(chat_bot.message_process)
        app.register_custom_message_handler("message_id_echo", chat_bot.echo_message_process)
        self.app = app
        return app

    def _start_http_server(self) -> None:
        """启动公共 HTTP 线程；WebUI 开关只决定是否挂载管理子应用。"""
        from src.common.http_service.server import get_threaded_http_server

        self.http_server = get_threaded_http_server()
        self.http_server.start()

    async def initialize(self) -> None:
        """初始化系统组件"""
        logger.info(t("startup.waking_up", nickname=global_config.bot.nickname))

        # 主循环看门狗提前覆盖启动阶段；独立采样线程补充阻塞当时的调用栈。
        # HTTP 循环另有一份看门狗，挂在公共 HTTP 服务器启动处。
        from src.common.event_loop_watchdog import start_watchdog

        self.watchdog_task = start_watchdog("main")
        from src.common.memory_diagnostics import start_memory_diagnostics

        start_memory_diagnostics()

        from src.services.sharing_group_service import initialize as initialize_sharing_groups

        await asyncio.to_thread(initialize_sharing_groups)
        from src.services.chat_migration_service import initialize_migrations

        await initialize_migrations()

        try:
            # 启动现场采样默认开启，完成初始化后关闭；常驻看门狗仍由原配置控制。
            with monitor_startup_loop():
                from src.services.tool_record_cleanup_service import run_startup_tool_record_vacuum_if_needed

                with diagnostic_stage("startup.database_maintenance"):
                    await asyncio.to_thread(run_startup_tool_record_vacuum_if_needed)
                    from src.files.service import get_file_service

                    await asyncio.to_thread(lambda: get_file_service().store.cleanup(startup=True))
                await self._init_components()
                # HTTP 在线程中并行启动；初始化成功前确认监听就绪，避免文件传输不可用却报启动成功。
                if self.http_server is not None:
                    await self.http_server.wait_started()
        except Exception:
            if self.http_server is not None:
                await self.http_server.shutdown()
            raise

        logger.info(t("startup.initialization_completed_banner", nickname=global_config.bot.nickname))
        if global_config.maim_message.enabled:
            await self._init_message_server().run()
        # 消息协议与 HTTP 均已就绪，宿主才能开始转发。
        report_phase("ready")

    async def _init_components(self) -> None:
        """初始化其他组件"""
        init_start_time = time.time()

        await config_manager.start_file_watcher()

        # 插件 Runner 启动最重，尽早发起以便和后续初始化并行。
        with diagnostic_stage("startup.import_plugin_runtime"):
            from src.plugin_runtime.integration import get_plugin_runtime_manager

        plugin_runtime_manager = get_plugin_runtime_manager()
        plugin_runtime_task = asyncio.create_task(plugin_runtime_manager.start(), name="plugin_runtime_start")
        with diagnostic_stage("startup.wait_runner_spawn"):
            await plugin_runtime_manager.wait_for_runners_spawned(plugin_runtime_task)

        # 数据库启动维护已完成；让 HTTP 服务及可选 WebUI 在线程中加载，与后续组件初始化并行，
        # 无需等待全部插件就绪后才开放管理页面。
        with diagnostic_stage("startup.http"):
            self._start_http_server()

        with diagnostic_stage("startup.import_memory_host"):
            from src.A_memorix.host_service import a_memorix_host_service
        with diagnostic_stage("startup.import_mcp"):
            from src.mcp_module.service import get_mcp_service
        with diagnostic_stage("startup.import_expression_vector"):
            from src.services.expression_vector_service import expression_vector_service

        a_memorix_host_service.register_config_reload_callback()
        get_mcp_service().register_config_reload_callback()
        with diagnostic_stage("startup.expression_vector_schedule"):
            expression_vector_service.start()
        a_memorix_task = asyncio.create_task(a_memorix_host_service.start(), name="a_memorix_start")

        with diagnostic_stage("startup.first_background_dispatch"):
            await asyncio.sleep(0)
        # 模板扫描、路径解析和文件读取在线程中完成，避免占住主循环导致 Runner 握手超时。
        with diagnostic_stage("startup.load_prompts"):
            await asyncio.to_thread(prompt_manager.load_prompts)

        from src.emoji_system.emoji_manager import emoji_manager

        emoji_load_task = asyncio.create_task(
            asyncio.to_thread(emoji_manager.load_emojis_from_db),
            name="emoji_load_from_db",
        )

        try:
            with diagnostic_stage("startup.wait_components"):
                await asyncio.gather(plugin_runtime_task, a_memorix_task)
                await emoji_load_task
        except Exception:
            for task in (plugin_runtime_task, a_memorix_task, emoji_load_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                plugin_runtime_task,
                a_memorix_task,
                emoji_load_task,
                return_exceptions=True,
            )
            raise

        # 初始化表情管理器
        logger.info(t("startup.emoji_manager_initialized"))

        # 初始化聊天管理器
        from src.chat.message_receive.chat_manager import chat_manager
        from src.services.memory_flow_service import memory_automation_service

        await chat_manager.initialize()

        logger.info(t("startup.chat_manager_initialized"))
        await memory_automation_service.start()

        from src.agent.service import agent_service
        from src.desktop_pet.service import desktop_pet_service
        from src.services.schedules.service import schedule_service

        await agent_service.start()
        await schedule_service.start()

        await desktop_pet_service.start()

        # 触发 on_start 事件，直接桥接到 IPC 插件运行时。
        await plugin_runtime_manager.bridge_event("on_start")

        init_time = int(1000 * (time.time() - init_start_time))
        logger.info(t("startup.initialization_completed_cycles", init_time=init_time))

    async def schedule_tasks(self) -> None:
        """调度定时任务"""
        try:
            from src.chat.image_system.image_cache_cleanup import periodic_image_cache_cleanup
            from src.chat.message_receive.chat_manager import chat_manager
            from src.chat.utils.statistic import OnlineTimeRecordTask, StatisticOutputTask
            from src.common.remote import TelemetryHeartBeatTask, TelemetryStatsUploadTask
            from src.emoji_system.emoji_cache_cleanup import periodic_emoji_cache_cleanup
            from src.emoji_system.emoji_manager import emoji_manager
            from src.files.service import periodic_file_cleanup
            from src.learners.jargon_miner import periodically_replay_deferred_learning
            from src.maisaka.display.prompt_preview_logger import PromptPreviewLogger
            from src.services.image_path_maintenance_service import (
                run_image_path_maintenance_background,
                should_schedule_image_path_maintenance_background,
            )

            # 在独立线程中巡检推理图片，空闲时也能清理旧版本遗留的孤立缓存。
            PromptPreviewLogger.start()

            online_time_task = OnlineTimeRecordTask()
            statistic_output_task = StatisticOutputTask()
            telemetry_heartbeat_task = TelemetryHeartBeatTask()
            telemetry_stats_task = TelemetryStatsUploadTask()

            async def _run_image_path_maintenance_if_needed() -> None:
                if await asyncio.to_thread(should_schedule_image_path_maintenance_background):
                    await run_image_path_maintenance_background()

            tasks = [
                run_periodic(
                    "Chat Session Save Task",
                    300,
                    lambda: asyncio.to_thread(chat_manager.save_all_sessions),
                    wait_first=True,
                ),
                run_periodic(online_time_task.task_name, online_time_task.run_interval, online_time_task.run),
                run_periodic(
                    statistic_output_task.task_name,
                    statistic_output_task.run_interval,
                    statistic_output_task.run,
                ),
                run_periodic(
                    telemetry_heartbeat_task.task_name,
                    telemetry_heartbeat_task.run_interval,
                    telemetry_heartbeat_task.run,
                ),
                run_periodic(
                    telemetry_stats_task.task_name,
                    telemetry_stats_task.run_interval,
                    telemetry_stats_task.run,
                    wait_first=True,
                ),
                run_isolated_task("Emoji Maintenance", emoji_manager.periodic_emoji_maintenance()),
                run_isolated_task("Emoji Cache Cleanup", periodic_emoji_cache_cleanup()),
                run_isolated_task("Image Cache Cleanup", periodic_image_cache_cleanup()),
                run_isolated_task("File Cleanup", periodic_file_cleanup()),
                run_isolated_task("Deferred Jargon Replay", periodically_replay_deferred_learning()),
                run_isolated_task("Image Path Maintenance", _run_image_path_maintenance_if_needed()),
            ]
            if global_config.debug.enable_console_input:
                # Worker 不读取 stdin，宿主通过专用 IPC 接口投递本地操作员消息。
                logger.info("终端输入已启用：请在宿主终端使用 /use 选择此 Bot")

            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            logger.info(t("startup.schedule_cancelled"))
            raise

    async def shutdown(self, *, reason: str = "shutdown", cancel_remaining_tasks: bool = True) -> bool:
        """统一优雅关停入口，确保多次/并发调用只执行一次完整停机。"""

        if self._shutdown_future is not None:
            return await asyncio.shield(self._shutdown_future)

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        self._shutdown_future = future
        try:
            result = await self._shutdown_impl(reason=reason, cancel_remaining_tasks=cancel_remaining_tasks)
            if not future.done():
                future.set_result(result)
            return result
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise

    async def _shutdown_impl(self, *, reason: str, cancel_remaining_tasks: bool) -> bool:
        shutdown_deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        # 前置关闭（含图片同步）共享 10 秒，不能挤占写入者、内核和最终任务清理的预算。
        phase_deadline = shutdown_deadline - MEMORY_WRITER_TIMEOUT - MEMORY_KERNEL_TIMEOUT - FINAL_CLEANUP_TIMEOUT

        def time_left(step_timeout: float) -> float:
            return min(step_timeout, max(0.0, phase_deadline - time.monotonic()))

        async def run_step(awaitable: Awaitable[Any], *, timeout: float, step_name: str) -> bool:
            try:
                from src.common.shutdown_diagnostics import shutdown_step

                with shutdown_step(step_name):
                    await asyncio.wait_for(awaitable, timeout=time_left(timeout))
                return True
            except asyncio.TimeoutError:
                logger.warning(f"{step_name} 超时，继续执行后续关停步骤")
                return False
            except asyncio.CancelledError:
                # 当前关闭任务收到 cancel() 时仍向上传播；子步骤的取消不能跳过后续清理。
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
                logger.warning(f"{step_name} 内部任务被取消，继续执行后续关停步骤")
                return False
            except Exception as exc:
                logger.warning(f"{step_name} 失败，继续执行后续关停步骤: {exc}", exc_info=True)
                return False

        try:
            request_shutdown(reason)
            report_phase("stopping")
            logger.info(t("startup.shutdown_started"))
            success = True

            from src.agent.service import agent_service
            from src.chat.heart_flow.heartflow_manager import heartflow_manager
            from src.common.logger import stop_ws_broadcasts
            from src.common.shutdown_diagnostics import shutdown_step
            from src.desktop_pet.service import desktop_pet_service
            from src.services.expression_vector_service import expression_vector_service
            from src.services.schedules.service import schedule_service

            # 先关闭广播入口，后续关停日志只写文件/终端，不再派生 WebSocket 任务。
            success = await run_step(stop_ws_broadcasts(), timeout=2.0, step_name="停止日志广播") and success

            # 在收发和聊天仍可用时停止领取到期日程，并等待在途文件提交。
            success = await run_step(schedule_service.stop(), timeout=5.0, step_name="停止日程调度") and success
            if self.app is not None:
                success = await run_step(self.app.stop(), timeout=5.0, step_name="停止消息入口") and success
            # 先停止桌宠轮询和主动唤醒，窗口退出时仍可调用插件关闭钩子。
            success = await run_step(desktop_pet_service.stop(), timeout=6.0, step_name="停止桌宠") and success
            # 消息生产者先于插件、电脑及存储关闭，避免在依赖销毁后继续调用工具。
            success = await run_step(heartflow_manager.shutdown(), timeout=5.0, step_name="停止聊天循环") and success
            success = await run_step(agent_service.stop(), timeout=8.0, step_name="停止外接 Agent") and success
            success = (
                await run_step(config_manager.stop_file_watcher(), timeout=5.0, step_name="停止配置监听") and success
            )
            success = (
                await run_step(expression_vector_service.stop(), timeout=5.0, step_name="停止表达向量回填") and success
            )

            # 直接向插件运行时桥接 on_stop 事件，带超时且单插件异常不阻塞关机。
            from src.plugin_runtime.integration import get_plugin_runtime_manager

            plugin_runtime_manager = get_plugin_runtime_manager()
            success = (
                await run_step(
                    plugin_runtime_manager.bridge_event("on_stop"),
                    timeout=5.0,
                    step_name="触发 ON_STOP 事件",
                )
                and success
            )
            success = await run_step(plugin_runtime_manager.stop(), timeout=8.0, step_name="停止插件运行时") and success

            # 先等待图片描述写回，再停止记忆写入者及内核。
            from src.chat.image_system.image_manager import image_manager

            success = (
                await run_step(image_manager.shutdown(), timeout=IMAGE_SYNC_TIMEOUT, step_name="等待图片描述同步")
                and success
            )

            # 先停止记忆写入者，再等待内核持久化、关闭存储和释放 writer lock。
            # 必须早于 remaining_tasks 的粗粒度取消。
            from src.A_memorix.host_service import a_memorix_host_service
            from src.emoji_system.emoji_manager import emoji_manager
            from src.mcp_module.service import get_mcp_service
            from src.services.memory_flow_service import memory_automation_service

            # 分阶段推进截止时间；前一阶段超时后，关键协程仍有非零执行窗口。
            phase_deadline += MEMORY_WRITER_TIMEOUT
            success = (
                await run_step(
                    memory_automation_service.shutdown(),
                    timeout=MEMORY_WRITER_TIMEOUT,
                    step_name="停止记忆自动写入",
                )
                and success
            )
            phase_deadline += MEMORY_KERNEL_TIMEOUT
            success = (
                await run_step(
                    a_memorix_host_service.stop(),
                    timeout=MEMORY_KERNEL_TIMEOUT,
                    step_name="关闭 A_Memorix 并持久化",
                )
                and success
            )
            phase_deadline = shutdown_deadline
            try:
                with shutdown_step("关闭 Emoji"):
                    emoji_manager.shutdown()
            except Exception:
                logger.exception("Emoji 清理失败，继续后续关闭步骤")
                success = False
            success = await run_step(get_mcp_service().close(), timeout=5.0, step_name="关闭 MCP") and success

            if self.watchdog_task is not None:
                self.watchdog_task.cancel()
                self.watchdog_task = None

            if cancel_remaining_tasks:
                current_task = asyncio.current_task()
                remaining_tasks = [task for task in asyncio.all_tasks() if task is not current_task]
                if remaining_tasks:
                    logger.info(tn("startup.remaining_tasks_cancelling", len(remaining_tasks)))
                    for task in remaining_tasks:
                        if not task.done():
                            task.cancel()
                    try:
                        with shutdown_step("取消剩余任务"):
                            await asyncio.wait_for(
                                asyncio.gather(*remaining_tasks, return_exceptions=True),
                                timeout=time_left(5.0),
                            )
                        logger.info(t("startup.remaining_tasks_cancelled"))
                    except asyncio.TimeoutError:
                        logger.warning(t("startup.remaining_tasks_cancel_timeout"))
                        success = False
                    except Exception as exc:
                        logger.error(t("startup.remaining_tasks_cancel_error", error=exc))
                        success = False

            from src.common.http_service.console import close_console
            from src.manager.local_store_manager import local_storage
            from src.services.html_render_service import get_html_render_service
            from src.web_search.adapters.http import aclose_shared_clients

            success = (
                await run_step(aclose_shared_clients(), timeout=5.0, step_name="关闭共享 HTTP 客户端") and success
            )
            success = (
                await run_step(
                    get_html_render_service().reset_browser(restart_playwright=False),
                    timeout=5.0,
                    step_name="关闭 HTML 渲染浏览器",
                )
                and success
            )
            success = await run_step(close_console(), timeout=5.0, step_name="关闭本地终端") and success
            if self.http_server is not None:
                success = (
                    await run_step(self.http_server.shutdown(), timeout=5.0, step_name="关闭 HTTP 服务") and success
                )
            try:
                with shutdown_step("刷新本地存储"):
                    local_storage.flush()
            except Exception:
                logger.exception("刷新本地存储失败，继续关闭流程")
                success = False

            if success:
                logger.info(t("startup.shutdown_completed"))
            else:
                logger.error("应用优雅关闭未完成；退出状态为失败")
            return success
        except Exception as exc:
            logger.error(t("startup.shutdown_failed", error=exc), exc_info=True)
            return False


async def main() -> None:
    """主函数"""
    set_main_loop(asyncio.get_running_loop())
    system = MainSystem()
    try:
        await system.initialize()
        await system.schedule_tasks()
    finally:
        try:
            await system.shutdown(reason="main_finally")
        finally:
            set_main_loop(None)


if __name__ == "__main__":
    asyncio.run(main())
