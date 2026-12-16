from datetime import datetime, timedelta, timezone
from typing import Any
from weakref import WeakKeyDictionary

import aiohttp
import asyncio
import os
import platform
import threading

from src.common.http_client import get_shared_ssl_context_async
from src.common.logger import get_logger
from src.config.config import global_config, MMC_VERSION
from src.manager.local_store_manager import local_storage
from src.services.telemetry_platform_service import collect_telemetry_adapters
from src.services.telemetry_stats_service import build_telemetry_stats_payload, clamp_period_start

logger = get_logger("remote")

TELEMETRY_SERVER_URL = "http://hyybuth.xyz:10058"
"""遥测服务地址"""

_uuid_storage_lock = threading.Lock()
_uuid_async_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _get_uuid_async_lock() -> asyncio.Lock:
    """按事件循环获取用于串行化 UUID 注册的异步锁。"""
    loop = asyncio.get_running_loop()
    with _uuid_storage_lock:
        lock = _uuid_async_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _uuid_async_locks[loop] = lock
        return lock


def _get_stored_uuid() -> str | None:
    """以 local_storage['mmc_uuid'] 作为唯一事实源读取客户端 UUID。"""
    with _uuid_storage_lock:
        raw_uuid = local_storage["mmc_uuid"] if "mmc_uuid" in local_storage else None
        if isinstance(raw_uuid, str):
            normalized = raw_uuid.strip()
            if normalized:
                return normalized
        return None


def _store_uuid_if_absent(client_uuid: str) -> str:
    """仅在 local_storage['mmc_uuid'] 尚未存在时写入新 UUID（CAS）。"""
    normalized_new = str(client_uuid).strip()
    with _uuid_storage_lock:
        current = local_storage["mmc_uuid"] if "mmc_uuid" in local_storage else None
        if isinstance(current, str):
            normalized_current = current.strip()
            if normalized_current:
                return normalized_current
        local_storage["mmc_uuid"] = normalized_new
        return normalized_new


def _invalidate_uuid_if_matches(expected_uuid: str) -> bool:
    """仅当存储中的 UUID 仍等于失效值时才清理（CAS），避免误删新注册的 UUID。"""
    with _uuid_storage_lock:
        current = local_storage["mmc_uuid"] if "mmc_uuid" in local_storage else None
        if current != expected_uuid:
            return False
        if "mmc_uuid" in local_storage:
            del local_storage["mmc_uuid"]
        return True


async def get_tcp_connector() -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(ssl=await get_shared_ssl_context_async())


async def _req_uuid(server_url: str = TELEMETRY_SERVER_URL) -> str | None:
    """向服务端请求 UUID，并以 CAS 方式写入 local_storage['mmc_uuid']。"""
    if "deploy_time" not in local_storage:
        logger.error("本地存储中缺少部署时间，无法请求UUID")
        return None

    try_count: int = 0
    while True:
        # 如果不存在，则向服务端请求一个新的UUID（注册客户端）
        logger.info("正在向遥测服务端请求UUID...")

        try:
            async with aiohttp.ClientSession(connector=await get_tcp_connector()) as session:
                async with session.post(
                    f"{server_url}/stat/reg_client",
                    json={"deploy_time": local_storage["deploy_time"]},
                    timeout=aiohttp.ClientTimeout(total=5),  # 设置超时时间为5秒
                ) as response:
                    logger.debug(f"{server_url}/stat/reg_client")
                    logger.debug(local_storage["deploy_time"])  # type: ignore
                    logger.debug(f"Response status: {response.status}")

                    if response.status == 200:
                        data = await response.json()
                        if client_id := data.get("mmc_uuid"):
                            stored_uuid = _store_uuid_if_absent(str(client_id))
                            logger.info(f"成功获取UUID: {stored_uuid}")
                            return stored_uuid
                        else:
                            logger.error("无效的服务端响应")
                    else:
                        response_text = await response.text()
                        logger.error(
                            f"请求UUID失败，不过你还是可以正常使用麦麦，状态码: {response.status}, 响应内容: {response_text}"
                        )
        except Exception as e:
            import traceback

            error_msg = str(e) or "未知错误"
            logger.warning(
                f"请求UUID出错，不过你还是可以正常使用麦麦: {type(e).__name__}: {error_msg}"
            )  # 可能是网络问题
            logger.debug(f"完整错误信息: {traceback.format_exc()}")

        # 请求失败，重试次数+1
        try_count += 1
        if try_count > 3:
            # 如果超过3次仍然失败，则退出
            logger.error("获取UUID失败，请检查网络连接或服务端状态")
            return None
        # 如果可以重试，等待后继续（指数退避）
        logger.info(f"获取UUID失败，将于 {4**try_count} 秒后重试...")
        await asyncio.sleep(4**try_count)


async def _ensure_uuid(server_url: str = TELEMETRY_SERVER_URL) -> str | None:
    """并发安全地确保 local_storage['mmc_uuid'] 已初始化并返回唯一 UUID。"""
    existing = _get_stored_uuid()
    if existing is not None:
        return existing
    async with _get_uuid_async_lock():
        existing = _get_stored_uuid()
        if existing is not None:
            return existing
        return await _req_uuid(server_url)


class TelemetryHeartBeatTask:
    HEARTBEAT_INTERVAL = 600

    def __init__(self):
        self.task_name = "Telemetry Heart Beat Task"
        self.run_interval = self.HEARTBEAT_INTERVAL
        self.server_url = TELEMETRY_SERVER_URL
        """遥测服务地址"""

        self.info_dict = self._get_sys_info()
        """系统信息字典"""

    @property
    def client_uuid(self) -> str | None:
        """从本地存储唯一事实源读取客户端 UUID。"""
        return _get_stored_uuid()

    @staticmethod
    def _get_sys_info() -> dict[str, str]:
        """获取系统信息"""
        info_dict = {
            "os_type": "Unknown",
            "py_version": platform.python_version(),
            "mmc_version": MMC_VERSION,
        }

        system_name = platform.system()
        # Android 上的 Termux 或 proot 容器（如 MaiDroid）运行的是普通 Linux 版 Python，
        # platform.system() 只会返回 "Linux"；这些进程都继承了 Android 系统设置的
        # ANDROID_ROOT 和 ANDROID_DATA，两者同时存在时按 Android 上报。
        if system_name == "Linux" and os.getenv("ANDROID_ROOT") == "/system" and os.getenv("ANDROID_DATA") == "/data":
            system_name = "Android"

        match system_name:
            case "Windows":
                info_dict["os_type"] = "Windows"
            case "Linux":
                info_dict["os_type"] = "Linux"
            case "Darwin":
                info_dict["os_type"] = "macOS"
            case "Android":
                # Python 3.13 起，官方 Android 构建的 platform.system() 会直接返回 "Android"
                info_dict["os_type"] = "Android"
            case _:
                info_dict["os_type"] = "Unknown"

        return info_dict

    async def _req_uuid(self) -> bool:
        """向服务端请求UUID，统一经 _ensure_uuid 加锁写入本地存储。"""
        return (await _ensure_uuid(self.server_url)) is not None

    async def _send_heartbeat(self, client_uuid: str | None = None):
        """向服务器发送心跳"""
        target_uuid = client_uuid if client_uuid is not None else _get_stored_uuid()
        if not target_uuid:
            return
        headers = {
            "Client-UUID": target_uuid,
            "User-Agent": f"HeartbeatClient/{target_uuid[:8]}",
        }

        logger.debug(f"正在发送心跳到服务器: {self.server_url}")
        logger.debug(str(headers))

        try:
            async with aiohttp.ClientSession(connector=await get_tcp_connector()) as session:
                async with session.post(
                    f"{self.server_url}/stat/client_heartbeat",
                    headers=headers,
                    json={**self.info_dict, "adapters": collect_telemetry_adapters()},
                    timeout=aiohttp.ClientTimeout(total=5),  # 设置超时时间为5秒
                ) as response:
                    logger.debug(f"Response status: {response.status}")

                    # 处理响应
                    if 200 <= response.status < 300:
                        # 成功
                        logger.debug(f"心跳发送成功，状态码: {response.status}")
                    elif response.status == 403:
                        # 403 Forbidden
                        logger.warning(
                            "（此消息不会影响正常使用）心跳发送失败，403 Forbidden: 可能是UUID无效或未注册。"
                            "处理措施：重置UUID，下次发送心跳时将尝试重新注册。"
                        )
                        _invalidate_uuid_if_matches(target_uuid)
                    else:
                        # 其他错误
                        response_text = await response.text()
                        logger.warning(
                            f"（此消息不会影响正常使用）状态未发送，状态码: {response.status}, 响应内容: {response_text}"
                        )
        except Exception as e:
            import traceback

            error_msg = str(e) or "未知错误"
            logger.warning(f"（此消息不会影响正常使用）状态未发生: {type(e).__name__}: {error_msg}")
            logger.debug(f"完整错误信息: {traceback.format_exc()}")

    async def run(self):
        # 发送心跳
        if global_config.telemetry.enable:
            client_uuid = _get_stored_uuid()
            if client_uuid is None:
                if not await self._req_uuid():
                    logger.warning("获取UUID失败，跳过此次心跳")
                    return
                client_uuid = _get_stored_uuid()
                if client_uuid is None:
                    logger.warning("获取UUID失败，跳过此次心跳")
                    return

            await self._send_heartbeat(client_uuid)


class TelemetryStatsUploadTask:
    STATS_UPLOAD_INTERVAL = 11451
    MAX_LOOKBACK_SECONDS = 14 * 24 * 60 * 60
    RETRY_DELAYS = (5, 15, 45)
    CURSOR_KEY = "telemetry_stats_cursor"

    def __init__(self):
        self.task_name = "Telemetry Stats Upload Task"
        self.wait_before_start = self.STATS_UPLOAD_INTERVAL
        self.run_interval = self.STATS_UPLOAD_INTERVAL
        self.server_url = TELEMETRY_SERVER_URL
        self.info_dict = TelemetryHeartBeatTask._get_sys_info()
        self.process_start_at = datetime.now().astimezone()

    @property
    def client_uuid(self) -> str | None:
        """从本地存储唯一事实源读取客户端 UUID。"""
        return _get_stored_uuid()

    async def _req_uuid(self) -> bool:
        return (await _ensure_uuid(self.server_url)) is not None

    def _resolve_period(self) -> tuple[datetime, datetime, bool]:
        period_end = datetime.now().astimezone()
        cursor = local_storage[self.CURSOR_KEY] if self.CURSOR_KEY in local_storage else None
        period_start = self.process_start_at
        if isinstance(cursor, dict):
            raw_last_success_end_at = str(cursor.get("last_success_end_at") or "").strip()
            if raw_last_success_end_at:
                try:
                    period_start = datetime.fromisoformat(raw_last_success_end_at)
                    if period_start.tzinfo is None:
                        period_start = period_start.replace(tzinfo=timezone.utc).astimezone()
                except ValueError:
                    period_start = self.process_start_at

        period_start, truncated = clamp_period_start(
            requested_start=period_start,
            period_end=period_end,
            max_lookback=timedelta(seconds=self.MAX_LOOKBACK_SECONDS),
        )
        return period_start, period_end, truncated

    def _save_cursor(self, period_end: datetime) -> None:
        local_storage[self.CURSOR_KEY] = {
            "schema_version": 1,
            "last_success_end_at": period_end.isoformat(),
            "updated_at": datetime.now().astimezone().isoformat(),
        }

    async def _send_stats_payload(self, payload: dict[str, Any], client_uuid: str | None = None) -> bool:
        target_uuid = client_uuid if client_uuid is not None else _get_stored_uuid()
        if not target_uuid:
            return False
        headers = {
            "Client-UUID": target_uuid,
            "User-Agent": f"TelemetryStatsClient/{target_uuid[:8]}",
        }

        for attempt_index, delay_seconds in enumerate((0, *self.RETRY_DELAYS), start=1):
            if delay_seconds:
                await asyncio.sleep(delay_seconds)
            try:
                async with aiohttp.ClientSession(connector=await get_tcp_connector()) as session:
                    async with session.post(
                        f"{self.server_url}/stat/client_statistics",
                        headers=headers,
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as response:
                        if 200 <= response.status < 300:
                            logger.debug(f"遥测统计上传成功，状态码: {response.status}")
                            return True
                        if response.status == 403:
                            logger.warning("遥测统计上传失败，UUID 可能无效，将在下次重新注册")
                            _invalidate_uuid_if_matches(target_uuid)
                            return False
                        response_text = await response.text()
                        logger.warning(
                            f"遥测统计上传失败: attempt={attempt_index}, status={response.status}, "
                            f"response={response_text}"
                        )
            except Exception as exc:
                logger.warning(f"遥测统计上传异常: attempt={attempt_index}, error={type(exc).__name__}: {exc}")
        return False

    async def run(self):
        if not global_config.telemetry.enable:
            return
        client_uuid = _get_stored_uuid()
        if client_uuid is None:
            if not await self._req_uuid():
                logger.warning("获取UUID失败，跳过此次遥测统计上传")
                return
            client_uuid = _get_stored_uuid()
            if client_uuid is None:
                raise RuntimeError("遥测 UUID 获取成功后仍为空")

        period_start, period_end, truncated = self._resolve_period()
        if period_end <= period_start:
            return

        # 驱动快照在主循环采集，数据库聚合在线程池执行，避免阻塞心跳和消息处理。
        adapters = collect_telemetry_adapters()
        payload = await asyncio.to_thread(
            build_telemetry_stats_payload,
            client_uuid=client_uuid,
            period_start=period_start,
            period_end=period_end,
            truncated=truncated,
            client_info=self.info_dict,
        )
        payload["adapters"] = adapters
        if await self._send_stats_payload(payload, client_uuid=client_uuid):
            self._save_cursor(period_end)
