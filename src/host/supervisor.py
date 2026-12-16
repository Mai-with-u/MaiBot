"""Bot 生命周期：注册表记录期望状态，宿主让实际进程向它收敛。"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Literal, Optional, Set, Tuple

import asyncio
import logging
import sys
import time

from src.common.ipc import allocate_endpoint, release_endpoint
from src.common.process_lease import ProcessLease, instance_lock_path
from src.common.runtime_context import (
    RESTART_EXIT_CODE,
    RUNTIME_CONTEXT_ENV,
    WORKER_SHUTDOWN_TIMEOUT,
    RuntimeContext,
    read_phase,
)
from src.config.shared_models import CATALOG_FILENAME, SHARED_MODELS_ENV
from src.config.legacy_upgrade_confirmation import LEGACY_UPGRADE_CONFIRM_ENV, collect_legacy_upgrade_reasons

from .layout import Workspace, bot_environment
from .process import IDLE_POLL_SECONDS, ManagedProcess, file_signature
from .registry import BotRecord


# 宿主的硬截止比 Worker 自身的关闭预算多出余量，超时才强制回收进程树。
STOP_TIMEOUT = WORKER_SHUTDOWN_TIMEOUT + 15.0
RESTART_DELAY_MIN = 1.0
RESTART_DELAY_MAX = 300.0
CRASH_WINDOW = 600.0
CRASH_LIMIT = 5
_POLL_INTERVAL = 0.25
logger = logging.getLogger(__name__)


class BotShutdownError(RuntimeError):
    """有 Bot 未能正常停止，详细原因已写入宿主日志。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def worker_command(_bot: BotRecord) -> List[str]:
    return [sys.executable, "-m", "src.runtime"]


@dataclass
class _Runtime:
    bot: BotRecord
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    process: Optional[ManagedProcess] = None
    watcher: Optional["asyncio.Task[None]"] = None
    retry: Optional["asyncio.Task[None]"] = None
    endpoint: Optional[str] = None
    status: str = "stopped"
    detail: str = ""
    ready: bool = False
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    started_at: Optional[str] = None
    exited_at: Optional[str] = None
    exit_code: Optional[int] = None
    error: Optional[str] = None
    retry_at: Optional[float] = None
    crashes: Deque[float] = field(default_factory=deque)

    @property
    def log_path(self) -> Path:
        return self.bot.directory / "temp" / "worker-console.log"

    @property
    def status_path(self) -> Path:
        return self.bot.directory / "temp" / "host-status.json"

    def snapshot(self) -> Dict[str, Any]:
        return {
            "bot_id": self.bot.bot_id,
            "name": self.bot.name,
            "directory": str(self.bot.directory),
            "owned": self.bot.owned,
            "created_at": self.bot.created_at,
            "initialization": self.bot.initialization,
            "initialization_error": self.bot.error,
            "desired_state": self.bot.desired_state,
            "restart_policy": self.bot.restart_policy,
            "status": self.status,
            "detail": self.detail,
            "pid": self.process.pid if self.process is not None else None,
            "started_at": self.started_at,
            "exited_at": self.exited_at,
            "exit_code": self.exit_code,
            "error": self.error,
            "retry_at": self.retry_at,
            "log_path": str(self.log_path),
        }


class BotSupervisor:
    """status 表示进程的实际状态；running 仅在 Worker 报告就绪后成立。"""

    def __init__(
        self, workspace: Workspace, *, public_base_url: str,
        command_factory: Callable[[BotRecord], List[str]] = worker_command,
        stop_timeout: float = STOP_TIMEOUT,
        host_only: bool = False,
    ) -> None:
        self.workspace = workspace
        self.public_base_url = public_base_url
        self.upgrade_confirmed: Set[str] = set()
        self._command_factory = command_factory
        self._stop_timeout = stop_timeout
        self._runtimes: Dict[str, _Runtime] = {}
        self._manual_bots: Optional[Set[str]] = set() if host_only else None
        self._closing = False
        self._maintenance = False
        self._start_desired_lock = asyncio.Lock()
        self._resume_task: Optional["asyncio.Task[List[str]]"] = None
        self._resume_tasks: Set["asyncio.Task[List[str]]"] = set()
        self._state_changed = asyncio.Event()
        self._state_version = 0
        self._endpoint_release_listeners: List[Callable[[str], Awaitable[None]]] = []
        self.prepare_dependencies: Optional[Callable[..., Awaitable[Dict[str, str]]]] = None
        self.control_endpoint: Optional[str] = None

    def begin_closing(self) -> None:
        """进入关停阶段，立即阻止新 Bot 启动与维护结束后的自动恢复。"""
        self._closing = True
        self._notify_state_changed()

    def _notify_state_changed(self) -> None:
        self._state_version += 1
        self._state_changed.set()
        self._state_changed = asyncio.Event()

    def state_version(self) -> int:
        return self._state_version

    async def wait_state_changed(self, seen_version: int) -> int:
        if self._state_version == seen_version:
            await self._state_changed.wait()
        return self._state_version

    def running_snapshots(self) -> List[Dict[str, Any]]:
        """直接读取内存中的运行态快照，避免轮询触发 SQLite 与路径解析。"""
        return [
            runtime.snapshot() for runtime in self._runtimes.values()
            if runtime.status == "running"
        ]

    def add_endpoint_release_listener(self, listener: Callable[[str], Awaitable[None]]) -> None:
        self._endpoint_release_listeners.append(listener)

    async def _notify_endpoint_released(self, bot_id: str) -> None:
        for listener in self._endpoint_release_listeners:
            await listener(bot_id)

    def _start_blocker(self) -> Optional[str]:
        """关闭或维护期间不能启动 Bot，崩溃后的自动重启与 Worker 的重启请求也一并暂停。"""
        if self._closing:
            return "宿主正在关闭，不能启动 Bot"
        if self._maintenance:
            return "宿主正在维护，完成后会按期望状态恢复 Bot"
        return None

    def should_resume(self, bot: BotRecord) -> bool:
        """仅宿主模式下只恢复本次会话中明确启动过的 Bot。"""
        return bot.desired_state == "running" and (self._manual_bots is None or bot.bot_id in self._manual_bots)

    async def operation_blocker(
        self, bot: BotRecord, *, retry: Optional[Literal["archive", "import"]] = None,
    ) -> Optional[str]:
        blocker = await asyncio.to_thread(self.workspace.operation_blocker, bot, retry=retry)
        return blocker or self._start_blocker()

    async def _runtime(self, bot_id: str) -> _Runtime:
        bot = await asyncio.to_thread(self.workspace.registry.get_bot, bot_id)
        runtime = self._runtimes.setdefault(bot_id, _Runtime(bot))
        runtime.bot = bot
        return runtime

    async def statuses(self) -> List[Dict[str, Any]]:
        bots = await asyncio.to_thread(self.workspace.registry.list_bots)
        result = []
        for bot in bots:
            runtime = self._runtimes.setdefault(bot.bot_id, _Runtime(bot))
            runtime.bot = bot
            result.append(runtime.snapshot())
        return result

    async def status(self, bot_id: str) -> Dict[str, Any]:
        return (await self._runtime(bot_id)).snapshot()

    def proxy_endpoint(self, bot_id: str) -> str:
        """只读内存状态；检查与读取之间没有 await，端点必然属于当前这次运行。"""
        runtime = self._runtimes.get(bot_id)
        if runtime is None or runtime.status != "running" or runtime.endpoint is None:
            raise RuntimeError("此 Bot 未运行或尚未就绪")
        return runtime.endpoint

    # ── 进程 ────────────────────────────────────────────────

    def _environment(self, runtime: _Runtime, endpoint: str) -> Dict[str, str]:
        env = bot_environment(runtime.bot.directory)
        if self.control_endpoint is not None:
            env["MAIBOT_HOST_CONTROL_ENDPOINT"] = self.control_endpoint
        env[SHARED_MODELS_ENV] = str(self.workspace.host_directory / CATALOG_FILENAME)
        context = RuntimeContext(
            bot_id=runtime.bot.bot_id, http_endpoint=endpoint,
            public_base_url=self.public_base_url, status_path=runtime.status_path,
        )
        env[RUNTIME_CONTEXT_ENV] = context.to_env()
        if runtime.bot.bot_id in self.upgrade_confirmed:
            env[LEGACY_UPGRADE_CONFIRM_ENV] = "1"
        return env

    async def _spawn(self, runtime: _Runtime) -> None:
        """启动一次 Worker；任何失败都记录到 status 与 error 后再抛出。"""
        bot = runtime.bot
        runtime.status, runtime.detail, runtime.ready = "starting", "", False
        runtime.error = runtime.exit_code = runtime.exited_at = runtime.retry_at = None
        runtime.settled.clear()
        self._notify_state_changed()
        endpoint: Optional[str] = None
        try:
            if bot.initialization != "initialized":
                raise ValueError(f"Bot 尚未完成配置初始化: {bot.name}")
            reasons = await asyncio.to_thread(collect_legacy_upgrade_reasons, bot.directory)
            if reasons and bot.bot_id not in self.upgrade_confirmed:
                raise RuntimeError(f"Bot {bot.name} 需要确认 0.x 升级，请在终端重新启动宿主并确认：" + "；".join(reasons))
            await asyncio.to_thread(runtime.status_path.unlink, missing_ok=True)
            endpoint = allocate_endpoint("bot")
            runtime.process = await ManagedProcess.start(
                self._command_factory(bot), cwd=bot.directory, env=self._environment(runtime, endpoint),
                log_path=runtime.log_path, console_prefix=f"[{bot.name}] ",
            )
        except BaseException as exc:
            if endpoint is not None:
                release_endpoint(endpoint)
            runtime.status, runtime.error, runtime.exited_at = "failed", f"{type(exc).__name__}: {exc}", _now()
            runtime.settled.set()
            self._notify_state_changed()
            raise
        runtime.endpoint = endpoint
        runtime.started_at = _now()
        runtime.watcher = asyncio.create_task(self._watch(runtime, runtime.process))

    def _release(self, runtime: _Runtime, process: ManagedProcess, code: int, *, stop_requested: bool) -> bool:
        """持实例锁回收本轮进程；宿主要求停机时只有退出码 0 表示正常关闭。"""
        runtime.process = None
        runtime.exit_code = code
        runtime.exited_at = _now()
        if runtime.endpoint is not None:
            release_endpoint(runtime.endpoint)
            runtime.endpoint = None
        runtime.error = process.stop_error
        if process.forced and not runtime.error:
            runtime.error = "进程树已强制终止；未确认优雅关闭"
        if not runtime.error and code != 0 and (stop_requested or code != RESTART_EXIT_CODE):
            runtime.error = f"Worker 退出码 {code}；请查看 {runtime.log_path}"
        if runtime.error:
            logger.error("Bot %s 关闭异常: PID=%s 退出码=%s; %s", runtime.bot.name, process.pid, code, runtime.error)
        runtime.settled.set()
        return not runtime.error

    async def _watch(self, runtime: _Runtime, process: ManagedProcess) -> None:
        wait = asyncio.ensure_future(process.wait())
        previous_signature: Optional[Tuple[int, int]] = None
        signature_seen = False
        interval = _POLL_INTERVAL
        while not wait.done():
            await asyncio.wait({wait}, timeout=interval)
            current_signature = await asyncio.to_thread(file_signature, runtime.status_path)
            if signature_seen and current_signature == previous_signature:
                interval = IDLE_POLL_SECONDS
                continue
            signature_seen = True
            previous_signature = current_signature
            interval = _POLL_INTERVAL
            try:
                phase = await asyncio.to_thread(read_phase, runtime.status_path)
            except ValueError as exc:
                phase = None
                runtime.detail = str(exc)
            async with runtime.lock:
                if runtime.process is not process or phase is None or runtime.status == "stopping":
                    continue
                runtime.detail = phase["detail"]
                if phase["phase"] == "ready":
                    runtime.status, runtime.ready = "running", True
                    runtime.settled.set()
                    self._notify_state_changed()
                elif phase["phase"] == "migrating":
                    runtime.status = "migrating"
                    self._notify_state_changed()
                elif phase["phase"] == "stopping":
                    runtime.status = "stopping"
                    self._notify_state_changed()
        try:
            code = wait.result()
        except Exception as exc:
            async with runtime.lock:
                if runtime.process is process:
                    # 无法确认进程树已退出：保留句柄，不能把它当成已停止。
                    runtime.status, runtime.error = "failed", f"无法确认进程树已退出: {exc}"
                    logger.exception("Bot %s 进程树回收失败: PID=%s", runtime.bot.name, process.pid)
                    runtime.settled.set()
                    self._notify_state_changed()
            return
        async with runtime.lock:
            # Worker 自行退出也会上报 stopping。宿主主动停机时会在同一把锁内先回收进程。
            if runtime.process is not process:
                return
            was_ready = runtime.ready
            clean = self._release(runtime, process, code, stop_requested=False)
            runtime.status = "exited" if clean else "failed"
            self._notify_state_changed()
            await self._notify_endpoint_released(runtime.bot.bot_id)
            if clean:
                if code == RESTART_EXIT_CODE and self.should_resume(runtime.bot) and self._start_blocker() is None:
                    # Worker 主动请求重启（如配置或插件变更），立即用同一登记重新拉起。
                    await self._spawn_reported(runtime)
                return
            if was_ready and self._start_blocker() is None:
                self._schedule_restart(runtime)

    async def _spawn_reported(self, runtime: _Runtime) -> None:
        """后台重启没有调用方可以接收异常；_spawn 已把原因记录到 status 与 error。"""
        if blocker := await self.operation_blocker(runtime.bot):
            runtime.status, runtime.error = "failed", blocker
            self._notify_state_changed()
            logger.error("Bot %s 无法自动启动：%s", runtime.bot.name, blocker)
            return
        try:
            await self._spawn(runtime)
        except Exception:
            logger.exception("Bot %s 自动启动失败", runtime.bot.name)

    def _schedule_restart(self, runtime: _Runtime) -> None:
        """就绪后的崩溃按指数退避重启；启动阶段的失败不重试，避免反复执行失败的迁移。"""
        if runtime.bot.desired_state != "running" or runtime.bot.restart_policy != "on-failure":
            return
        now = time.monotonic()
        runtime.crashes.append(now)
        while runtime.crashes and runtime.crashes[0] < now - CRASH_WINDOW:
            runtime.crashes.popleft()
        if len(runtime.crashes) >= CRASH_LIMIT:
            runtime.status = "crash_loop"
            runtime.error = f"{CRASH_WINDOW / 60:g} 分钟内崩溃 {len(runtime.crashes)} 次，已停止自动重启：{runtime.error}"
            self._notify_state_changed()
            return
        delay = min(RESTART_DELAY_MIN * 2 ** (len(runtime.crashes) - 1), RESTART_DELAY_MAX)
        runtime.retry_at = time.time() + delay

        async def restart_later() -> None:
            await asyncio.sleep(delay)
            async with runtime.lock:
                runtime.retry = None
                if self._start_blocker() or runtime.process is not None or runtime.bot.desired_state != "running":
                    return
                await self._spawn_reported(runtime)

        runtime.retry = asyncio.create_task(restart_later())

    def _cancel_retry(self, runtime: _Runtime) -> None:
        if runtime.retry is not None:
            runtime.retry.cancel()
            runtime.retry = None
        runtime.retry_at = None

    async def _stop_locked(self, runtime: _Runtime) -> bool:
        """返回本次停止是否干净完成；没有运行中的进程视为完成。"""
        self._cancel_retry(runtime)
        process = runtime.process
        if process is None:
            if runtime.status not in {"failed", "crash_loop", "exited"}:
                runtime.status = "stopped"
                self._notify_state_changed()
            return True
        runtime.status = "stopping"
        self._notify_state_changed()
        code = await process.stop(timeout=self._stop_timeout)
        clean = self._release(runtime, process, code, stop_requested=True)
        runtime.status = "stopped" if clean else "failed"
        self._notify_state_changed()
        await self._notify_endpoint_released(runtime.bot.bot_id)
        return clean

    # ── 对外操作 ────────────────────────────────────────────

    async def manage(self, bot_id: str, action: str, name: str = "") -> Dict[str, Any]:
        from .bot_operations import archive_bot, clone_bot

        runtime = await self._runtime(bot_id)
        async with runtime.lock:
            blocker = await self.operation_blocker(runtime.bot, retry="archive" if action == "archive" else None)
            if blocker:
                raise RuntimeError(blocker)
            if action == "rename":
                runtime.bot = await asyncio.to_thread(self.workspace.registry.rename_bot, bot_id, name)
                return runtime.snapshot()
            if action not in {"archive", "clone"}:
                raise ValueError("未知管理操作")
            if not await self._stop_locked(runtime):
                raise RuntimeError(f"停止 Bot 未完成，已取消操作：{runtime.error}")
            if action == "archive":
                runtime.bot = await asyncio.to_thread(self.workspace.registry.set_desired_state, bot_id, "stopped")
                result = await asyncio.to_thread(archive_bot, self.workspace, runtime.bot)
                self._runtimes.pop(bot_id, None)
                if self._manual_bots is not None:
                    self._manual_bots.discard(bot_id)
                self._notify_state_changed()
                await self._notify_endpoint_released(bot_id)
                return result
            try:
                bot = await asyncio.to_thread(clone_bot, self.workspace, runtime.bot, name)
                return {"bot_id": bot.bot_id, "name": bot.name, "status": "stopped"}
            finally:
                if self.should_resume(runtime.bot) and self._start_blocker() is None:
                    await self._spawn_reported(runtime)

    async def run_file_operation(self, bot_id: str, operation: Any, *args: Any, importing: bool = False) -> None:
        """保持期望状态，锁住目标实例并等待磁盘事务结束，期间禁止再次拉起。"""
        runtime = await self._runtime(bot_id)
        async with runtime.lock:
            if blocker := await self.operation_blocker(runtime.bot, retry="import" if importing else None):
                raise RuntimeError(blocker)
            try:
                stopped = await self._stop_locked(runtime)
            except Exception as exc:
                raise BotShutdownError(f"停止 {runtime.bot.name} 失败，已取消数据传输：{exc}") from exc
            if not stopped:
                raise BotShutdownError(f"Bot 未干净停止，已取消数据传输：{runtime.error}")

            def run_locked() -> None:
                with ProcessLease(instance_lock_path(runtime.bot.directory)):
                    operation(*args)

            task = asyncio.create_task(asyncio.to_thread(run_locked))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def _prepare_start(self, bot_id: str) -> _Runtime:
        runtime = await self._runtime(bot_id)
        if blocker := await self.operation_blocker(runtime.bot):
            raise RuntimeError(blocker)
        if self.prepare_dependencies is not None:
            blocked = await self.prepare_dependencies((bot_id,))
            if bot_id in blocked:
                raise RuntimeError(blocked[bot_id])
        return runtime

    async def start(self, bot_id: str) -> Dict[str, Any]:
        """把期望状态设为运行并启动；不等待就绪。"""
        runtime = await self._prepare_start(bot_id)
        async with runtime.lock:
            if blocker := await self.operation_blocker(runtime.bot):
                raise RuntimeError(blocker)
            runtime.bot = await asyncio.to_thread(self.workspace.registry.set_desired_state, bot_id, "running")
            if self._manual_bots is not None:
                self._manual_bots.add(bot_id)
            runtime.crashes.clear()
            self._cancel_retry(runtime)
            if runtime.process is None:
                await self._spawn(runtime)
            return runtime.snapshot()

    async def stop(self, bot_id: str) -> Dict[str, Any]:
        runtime = await self._runtime(bot_id)
        async with runtime.lock:
            runtime.bot = await asyncio.to_thread(self.workspace.registry.set_desired_state, bot_id, "stopped")
            if self._manual_bots is not None:
                self._manual_bots.discard(bot_id)
            if not await self._stop_locked(runtime):
                raise BotShutdownError(f"停止 {runtime.bot.name} 失败：{runtime.error}")
            return runtime.snapshot()

    async def restart(self, bot_id: str) -> Dict[str, Any]:
        runtime = await self._prepare_start(bot_id)
        async with runtime.lock:
            if blocker := await self.operation_blocker(runtime.bot):
                raise RuntimeError(blocker)
            runtime.bot = await asyncio.to_thread(self.workspace.registry.set_desired_state, bot_id, "running")
            if self._manual_bots is not None:
                self._manual_bots.add(bot_id)
            if not await self._stop_locked(runtime):
                raise RuntimeError(f"停止过程异常，未启动新的 Bot: {runtime.error}")
            runtime.crashes.clear()
            await self._spawn(runtime)
            return runtime.snapshot()

    async def start_desired(self, *, exclude: Optional[Set[str]] = None) -> List[str]:
        """按登记顺序逐个启动：前一个就绪或失败后再启动下一个，避免多个大数据迁移同时争抢磁盘。"""
        async with self._start_desired_lock:
            if self._start_blocker():
                return []
            bots = await asyncio.to_thread(self.workspace.registry.list_bots)
            candidates = []
            for bot in bots:
                if exclude is not None and bot.bot_id in exclude:
                    continue
                if not self.should_resume(bot) or bot.initialization != "initialized":
                    continue
                if blocker := await self.operation_blocker(bot):
                    logger.warning("跳过自动启动 Bot %s：%s", bot.name, blocker)
                    continue
                candidates.append(bot)
            if not candidates:
                print("没有待自动启动的 Bot，宿主正在等待启动操作。请在 WebUI 机器人管理页启动 Bot。", flush=True)
                for bot in bots:
                    print(
                        f"  {bot.name}: 期望状态={bot.desired_state}，初始化状态={bot.initialization}；"
                        f"启动命令：uv run maibot host start --bot-id {bot.bot_id}",
                        flush=True,
                    )
                return []
            if self._start_blocker():
                return []
            blocked: Dict[str, str] = {}
            preparation_error: Optional[str] = None
            if self.prepare_dependencies is not None:
                print("正在检查并准备插件依赖，完成后启动 Bot…", flush=True)
                try:
                    blocked = await self.prepare_dependencies(
                        [bot.bot_id for bot in candidates],
                        resume_after_install=False,
                    )
                except Exception as exc:
                    preparation_error = f"插件依赖准备失败: {exc}"
                    blocked = {bot.bot_id: str(exc) for bot in candidates}
            failures: List[str] = []
            for bot in candidates:
                if self._start_blocker():
                    break
                runtime = self._runtimes.setdefault(bot.bot_id, _Runtime(bot))
                async with runtime.lock:
                    # 等待依赖和实例锁期间，实例可能已被停止、归档或移除登记。
                    try:
                        runtime.bot = await asyncio.to_thread(self.workspace.registry.get_bot, bot.bot_id)
                    except KeyError:
                        continue
                    if (
                        runtime.process is not None or not self.should_resume(runtime.bot)
                        or runtime.bot.initialization != "initialized" or await self.operation_blocker(runtime.bot)
                    ):
                        continue
                    if bot.bot_id in blocked:
                        runtime.status, runtime.error = "failed", f"插件依赖准备失败: {blocked[bot.bot_id]}"
                        runtime.settled.set()
                        self._notify_state_changed()
                        failures.append(f"{bot.name}: {runtime.error}")
                        continue
                    try:
                        await self._spawn(runtime)
                    except Exception as exc:
                        failures.append(f"{bot.name}: {exc}")
                        continue
                await runtime.settled.wait()
                if runtime.status != "running":
                    failures.append(f"{bot.name}: {runtime.error}")
            return [preparation_error] if preparation_error is not None else failures

    async def enter_maintenance(self) -> None:
        """停止全部 Bot 但不改变期望状态；之后不再启动 Bot，直到 leave_maintenance。"""
        if self._maintenance:
            raise RuntimeError("宿主已在维护中")
        self._maintenance = True

        async def stop_runtime(runtime: _Runtime) -> None:
            async with runtime.lock:
                if not await self._stop_locked(runtime):
                    raise RuntimeError(f"{runtime.bot.name}: {runtime.error}")

        runtimes = list(self._runtimes.values())
        results = await asyncio.gather(*(stop_runtime(item) for item in runtimes), return_exceptions=True)
        failures = {
            item.bot.bot_id: str(result) for item, result in zip(runtimes, results, strict=True)
            if isinstance(result, BaseException)
        }
        if failures:
            # 停机失败时不能修改共享环境；保留失败实例的状态，其余 Bot 按期望状态恢复。
            self.leave_maintenance(exclude=set(failures))
            raise RuntimeError("停止 Bot 未完成，已取消维护: " + "; ".join(failures.values()))

    def leave_maintenance(
        self, *, exclude: Optional[Set[str]] = None, resume: bool = True,
    ) -> Optional["asyncio.Task[List[str]]"]:
        """结束维护；需要后台恢复时按期望状态逐个启动 Bot。"""
        self._maintenance = False
        if not resume:
            return None
        task = asyncio.create_task(self.start_desired(exclude=exclude))
        self._resume_task = task
        self._resume_tasks.add(task)
        task.add_done_callback(self._resume_tasks.discard)
        return task

    async def shutdown(self) -> None:
        """停止全部 Bot 但不改变期望状态，下次启动宿主时恢复。"""
        self.begin_closing()

        async def stop_runtime(runtime: _Runtime) -> Optional[str]:
            async with runtime.lock:
                if not await self._stop_locked(runtime):
                    return runtime.bot.name
                return None

        results = await asyncio.gather(*(stop_runtime(item) for item in self._runtimes.values()), return_exceptions=True)
        watchers: List[asyncio.Task[Any]] = [
            item.watcher for item in self._runtimes.values() if item.watcher is not None
        ]
        watchers.extend(self._resume_tasks)
        await asyncio.gather(*watchers, return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        failed_bots = [result for result in results if isinstance(result, str)]
        if failed_bots:
            error = BotShutdownError(f"以下 Bot 未能正常停止：{'、'.join(failed_bots)}（详见上方日志）")
            if not failures:
                raise error
            failures.append(error)
        if failures:
            raise BaseExceptionGroup("停止 Bot 时发生异常", failures)
