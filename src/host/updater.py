"""宿主完全退出后的更新阶段；只加载标准库及标准库实现的更新器。"""

from pathlib import Path
from typing import Any, Dict

import logging
import os
import signal
import sys

from src.common.package_update import FileLock, ensure_other_instances_stopped
from src.common.paths import INSTANCE_DIRECTORY_ENV, PACKAGED_INSTALL, SOURCE_ROOT
from src.common.process_lease import ProcessLease

from .update_locks import register_host_instance, update_environment


def main(root: Path) -> int:
    root = root.resolve()
    os.environ[INSTANCE_DIRECTORY_ENV] = str(root)
    os.environ["MAIBOT_PACKAGE_RUNNER"] = "1"
    from src.common.self_update import apply_pending_update

    logging.basicConfig(level=logging.INFO)
    environment = update_environment()
    interrupted = False

    def mark_interrupted(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True

    signals = [signal.SIGINT, signal.SIGTERM]
    if os.name == "nt":
        signals.append(signal.SIGBREAK)
    previous: Dict[int, Any] = {sig: signal.signal(sig, mark_interrupted) for sig in signals}
    try:
        with register_host_instance(root), ProcessLease(root / "host" / "run.lock"):
            if PACKAGED_INSTALL:
                # 包更新器会在环境外启动 Python，并自行持有 update.guard。
                result = apply_pending_update(logging.getLogger("host.update"), root)
            else:
                with FileLock(environment.locks / "update.guard"):
                    ensure_other_instances_stopped(environment, root)
                    result = apply_pending_update(logging.getLogger("host.update"), SOURCE_ROOT)
            if result is None:
                raise RuntimeError("没有待执行的宿主更新请求")
            if result.rollback_error:
                raise RuntimeError(f"更新回滚未完成，未启动 Bot：{result.rollback_error}")
            if not result.success and result.stage in {"merge", "dependencies"} and not result.rolled_back:
                raise RuntimeError(f"更新失败且未确认回滚，未启动 Bot：{result.error}")
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    # 收到停止信号时先完成当前更新或回滚收尾，再返回非零码阻止启动器重进 bootstrap。
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
