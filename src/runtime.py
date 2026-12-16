from pathlib import Path
from typing import TypeVar

import asyncio
import os
import platform
import signal
import sys
import time
import traceback

from src.common.runtime_context import RUNTIME_CONTEXT_ENV


# 1.3.19 在线更新后仍由旧 Runner 执行本入口，须在加载 Bot 组件前交给新宿主。
if (
    __name__ == "__main__"
    and RUNTIME_CONTEXT_ENV not in os.environ
    and os.environ.get("MAIBOT_RUNNER_SUPERVISED") == "1"
    and os.environ.get("MAIBOT_WORKER_PROCESS") != "1"
):
    from src.host.legacy_runner import main as handoff_legacy_runner

    raise SystemExit(handoff_legacy_runner())

from rich.traceback import install  # noqa: E402

# 在业务导入前接管 Worker 信号；此时只记录停止请求，不调用尚未初始化的组件。
_active_main_loop: asyncio.AbstractEventLoop | None = None
_active_main_task: asyncio.Task[None] | None = None
_shutdown_signal_count: int = 0
_shutdown_task: asyncio.Task[bool] | None = None
_RunResultT = TypeVar("_RunResultT")


def _print_interrupt_exit_notice() -> None:
    """在日志系统不可用或正在退出时，用最小输出提示 Ctrl+C 退出。"""

    print("\n收到 Ctrl+C，中断退出。")


def _mark_shutdown_and_interrupt(_signum: int, _frame: object) -> None:
    """收到中断信号时标记关停，并请求主任务取消。"""

    global _shutdown_signal_count
    _shutdown_signal_count += 1
    if _shutdown_signal_count > 1 or _shutdown_task is not None:
        return
    main_loop = _active_main_loop
    if main_loop is None or main_loop.is_closed():
        return

    request_shutdown("signal")
    try:
        main_loop.call_soon_threadsafe(_cancel_active_main_task_from_signal)
    except RuntimeError:
        return


def _cancel_active_main_task_from_signal() -> None:
    """在事件循环线程中取消当前主任务。"""

    if (
        _shutdown_task is not None
        or _active_main_task is None
        or _active_main_task.done()
        or _active_main_task.cancelling()
    ):
        return
    _active_main_task.cancel()


def _set_active_main_task(task: asyncio.Task[None]) -> None:
    """先发布任务，再消费停止标记；交接前的请求和交接后的回调都不会丢失。"""
    global _active_main_task
    _active_main_task = task
    if _shutdown_signal_count:
        request_shutdown("signal")
        _cancel_active_main_task_from_signal()


def _install_early_worker_signal_handlers() -> None:
    """允许慢速导入期间收到的停止请求在事件循环就绪后被消费。"""
    signals = [signal.SIGINT, signal.SIGTERM]
    sigbreak = getattr(signal, "SIGBREAK", None)
    if isinstance(sigbreak, signal.Signals):
        signals.append(sigbreak)
    for sig in signals:
        signal.signal(sig, _mark_shutdown_and_interrupt)


# Worker 只能由宿主启动；运行契约缺失时在任何业务导入前失败。
from src.common.runtime_context import RESTART_EXIT_CODE, report_phase, runtime_context  # noqa: E402

runtime_context()
if __name__ == "__main__":
    _install_early_worker_signal_handlers()


from src.common.i18n import set_locale, t  # noqa: E402
from src.common.logger import get_logger, initialize_logging, shutdown_logging  # noqa: E402
from src.common.paths import get_instance_root  # noqa: E402
from src.common.process_lease import ProcessLease, instance_lock_path  # noqa: E402
from src.common.runtime_loop import set_main_loop  # noqa: E402
from src.common.shutdown import application_signal_handlers, request_shutdown  # noqa: E402
from src.common.update_notice import emit_terminal_update_notice_if_needed  # noqa: E402
from src.config.legacy_upgrade_confirmation import require_legacy_upgrade_confirmation  # noqa: E402

# 设置工作目录为实例目录。
script_dir = str(get_instance_root())
os.chdir(script_dir)
set_locale(os.getenv("MAIBOT_LOCALE", "zh-CN"))

initialize_logging(verbose=True)
install(extra_lines=3)
logger = get_logger("main")

# 实例锁随进程存活：同一 Bot 目录不能被两个宿主同时运行，进程退出时由系统释放。
_instance_lease = ProcessLease(instance_lock_path(get_instance_root())).__enter__()
report_phase("starting")

require_legacy_upgrade_confirmation(Path(script_dir))
asyncio.run(emit_terminal_update_notice_if_needed())

logger.info(t("startup.worker_dir_set", script_dir=script_dir))

from src.main import MainSystem  # noqa: E402


def print_opensource_notice() -> None:
    """打印开源项目提示，防止倒卖"""
    from colorama import Fore, Style

    # Worker 的 stdout 是宿主转发文件；保留 ANSI，由宿主终端呈现，不能按非 TTY 剥离颜色。

    notice_lines = [
        "",
        f"{Fore.CYAN}{'═' * 70}{Style.RESET_ALL}",
        f"{Fore.GREEN}{t('startup.opensource_title')}{Style.RESET_ALL}",
        f"{Fore.CYAN}{'─' * 70}{Style.RESET_ALL}",
        f"{Fore.YELLOW}{t('startup.opensource_free_notice')}{Style.RESET_ALL}",
        "",
        f"{Fore.WHITE}{t('startup.opensource_repo')}{Fore.BLUE}{t('startup.opensource_repo_value')} {Style.RESET_ALL}",
        f"{Fore.WHITE}{t('startup.opensource_docs')}{Fore.BLUE}{t('startup.opensource_docs_value')} {Style.RESET_ALL}",
        f"{Fore.WHITE}{t('startup.opensource_group')}{Fore.BLUE}{t('startup.opensource_group_value')} {Style.RESET_ALL}",
        f"{Fore.CYAN}{'─' * 70}{Style.RESET_ALL}",
        f"{Fore.RED}{t('startup.opensource_resale_warning')}{Style.RESET_ALL}",
        f"{Fore.CYAN}{'═' * 70}{Style.RESET_ALL}",
        "",
    ]

    for line in notice_lines:
        print(line)


def easter_egg() -> None:
    # 彩蛋
    from colorama import Fore, Style

    text = t("startup.easter_egg")
    rainbow_colors = [Fore.RED, Fore.YELLOW, Fore.GREEN, Fore.CYAN, Fore.BLUE, Fore.MAGENTA]
    rainbow_text = ""
    for i, char in enumerate(text):
        rainbow_text += rainbow_colors[i % len(rainbow_colors)] + char
    print(rainbow_text + Style.RESET_ALL)


async def graceful_shutdown(main_system: MainSystem | None = None) -> bool:
    """委托统一的 MainSystem.shutdown() 完成优雅停机。"""
    system = main_system or MainSystem()
    return await system.shutdown(reason="graceful_shutdown")


def _cancel_main_task(main_loop: asyncio.AbstractEventLoop | None, main_task: asyncio.Task[None] | None) -> None:
    """取消主调度任务，并等待取消结果落地。"""
    if main_loop is None or main_task is None or main_task.done() or main_loop.is_closed():
        return

    main_task.cancel()
    try:
        _run_until_complete(main_loop, main_task)
    except asyncio.CancelledError:
        pass


def _is_windows_proactor_cancel_race(error: BaseException) -> bool:
    """判断是否为 Windows Proactor 在连接取消时产生的事件循环内部竞态。"""
    if sys.platform != "win32" or not isinstance(error, asyncio.InvalidStateError):
        return False

    return any(
        frame.f_code.co_filename.replace("\\", "/").lower().endswith("/asyncio/windows_events.py")
        for frame, _ in traceback.walk_tb(error.__traceback__)
    )


def _run_until_complete(
    main_loop: asyncio.AbstractEventLoop,
    future: asyncio.Future[_RunResultT],
) -> _RunResultT:
    """运行 Future；在 Windows Proactor 瞬时状态竞争时继续驱动事件循环。"""
    while not future.done():
        try:
            main_loop.run_until_complete(future)
        except asyncio.InvalidStateError as e:
            if not _is_windows_proactor_cancel_race(e):
                raise
            logger.debug("忽略 Windows Proactor 瞬时 InvalidStateError，继续运行事件循环。", exc_info=True)
    return future.result()


def _run_graceful_shutdown(
    main_loop: asyncio.AbstractEventLoop | None,
    main_system: MainSystem | None,
) -> bool:
    """在同步入口中执行异步优雅关闭。"""
    global _shutdown_task
    if main_loop is None or main_loop.is_closed():
        return False

    try:
        if _shutdown_task is None:
            _shutdown_task = main_loop.create_task(graceful_shutdown(main_system))
        return _run_until_complete(main_loop, _shutdown_task)
    except KeyboardInterrupt:
        _print_interrupt_exit_notice()
    except asyncio.CancelledError:
        logger.error("应用优雅关闭任务被取消；关闭未完成")
    except Exception as ge:
        logger.error(t("startup.graceful_shutdown_error", error=ge))
    return False


def raw_main() -> MainSystem:
    # 利用 TZ 环境变量设定程序工作的时区
    if platform.system().lower() != "windows":
        time.tzset()  # type: ignore

    # 打印开源提示（防止倒卖）
    print_opensource_notice()

    logger.info(t("startup.usage_notice"))

    easter_egg()

    # 返回MainSystem实例
    return MainSystem()


if __name__ == "__main__":
    exit_code = 0  # 用于记录程序最终的退出状态
    main_system: MainSystem | None = None
    loop: asyncio.AbstractEventLoop | None = None
    worker_signals = None
    try:
        # 获取MainSystem实例
        main_system = raw_main()

        # 创建事件循环
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        set_main_loop(loop)
        _active_main_loop = loop
        worker_signals = application_signal_handlers(_mark_shutdown_and_interrupt)
        worker_signals.__enter__()

        # 初始化 WebSocket 日志推送
        from src.common.logger import initialize_ws_handler

        initialize_ws_handler(loop)

        try:
            # 执行初始化和任务调度
            initialize_task = loop.create_task(main_system.initialize())
            _set_active_main_task(initialize_task)
            _run_until_complete(loop, initialize_task)
            main_tasks = loop.create_task(main_system.schedule_tasks())
            _set_active_main_task(main_tasks)
            _run_until_complete(loop, main_tasks)
        except KeyboardInterrupt:
            request_shutdown("keyboard_interrupt")
            try:
                logger.warning(t("startup.interrupt_received"))
            except KeyboardInterrupt:
                _print_interrupt_exit_notice()
        except asyncio.CancelledError:
            request_shutdown("task_cancelled")
            try:
                logger.warning(t("startup.interrupt_received"))
            except KeyboardInterrupt:
                pass

    except SystemExit as e:
        # 捕获 SystemExit (例如 sys.exit()) 并保留退出代码
        if isinstance(e.code, int):
            exit_code = e.code
        else:
            exit_code = 1 if e.code else 0
        if exit_code == RESTART_EXIT_CODE:
            logger.info(t("startup.restart_signal_received"))

    except KeyboardInterrupt:
        request_shutdown("keyboard_interrupt")
        _print_interrupt_exit_notice()
    except Exception as e:
        try:
            logger.error(t("startup.main_error", error=f"{str(e)} {str(traceback.format_exc())}"))
        except KeyboardInterrupt:
            _print_interrupt_exit_notice()
        exit_code = 1  # 标记发生错误
    finally:
        # 覆盖初始化异常、正常任务返回、中断及 restart=42；统一在此执行一次清理。
        if loop is not None and not loop.is_closed():
            _cancel_main_task(loop, _active_main_task)
            shutdown_completed = _run_graceful_shutdown(loop, main_system)
            if main_system is not None and main_system.requested_exit_code is not None:
                exit_code = main_system.requested_exit_code
            elif not shutdown_completed:
                exit_code = 1
        try:
            # 确保 loop 在任何情况下都尝试关闭（如果存在且未关闭）
            if loop is not None and not loop.is_closed():
                _active_main_task = None
                _active_main_loop = None
                set_main_loop(None)
                loop.close()
                print(t("startup.event_loop_closed"))

            # 刷盘本地存储并关闭日志系统，释放文件句柄
            try:
                from src.common.memory_diagnostics import stop_memory_diagnostics
                from src.manager.local_store_manager import local_storage

                local_storage.flush()
                stop_memory_diagnostics()
                shutdown_logging()
            except Exception as e:
                print(t("startup.logging_shutdown_error", error=e))

            print(t("startup.prepare_exit"))
        except KeyboardInterrupt:
            _print_interrupt_exit_notice()

        if worker_signals is not None:
            worker_signals.__exit__(None, None, None)

        # 使用 os._exit() 强制退出，避免被残留线程阻塞；
        # 此时 local_storage.flush() 与 shutdown_logging() 均已完成。
        os._exit(exit_code)
