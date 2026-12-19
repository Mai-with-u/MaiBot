"""在仓库根目录运行 python -m scripts.a_memorix_topic_snapshot。"""

from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import json
import os
import sys


def main() -> None:
    parser = argparse.ArgumentParser(description="在已停机的 A_Memorix 数据副本上预构建或校验话题快照")
    parser.add_argument("action", choices=("build", "verify"), help="build 构建并回读，verify 仅校验，未命中时失败")
    parser.add_argument("--data-dir", type=Path, required=True, help="包含 metadata、graph 和 vectors 的目录")
    parser.add_argument("--pools", choices=("dual", "single"), default="dual", help="与部署使用的向量池模式一致")
    parser.add_argument("--window-size", type=int, default=20, help="校验旧版快照时使用的消息窗口")
    parser.add_argument("--max-matrix-mib", type=int, help="构建前检查段落 FP32 矩阵大小，不限制整进程内存")
    parser.add_argument(
        "--scratch-dir", type=Path, help="构建时将段落、实体和关系向量矩阵映射到临时文件，建议使用本地高速盘"
    )
    args = parser.parse_args()
    # 导入宿主模块时会初始化实例配置，离线任务不能触碰正在使用的机器人实例。
    with TemporaryDirectory(prefix="maibot-topic-") as instance, redirect_stdout(sys.stderr):
        os.environ["MAIBOT_INSTANCE_DIR"] = instance
        from src.common.logger import shutdown_logging
        from src.common.database.database import engine

        try:
            from src.A_memorix.scripts.topic_snapshot import run_snapshot

            result = run_snapshot(
                args.data_dir.resolve(),
                build=args.action == "build",
                dual=args.pools == "dual",
                window_size=args.window_size,
                max_matrix_mib=args.max_matrix_mib,
                scratch_dir=args.scratch_dir,
            )
        finally:
            # Windows 需要在删除临时实例之前释放 SQLite 连接池中的句柄。
            try:
                engine.dispose()
            finally:
                shutdown_logging()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
