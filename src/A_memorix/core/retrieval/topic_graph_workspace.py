"""在线重建和离线预构建共用的文件映射矩阵。"""

from mmap import mmap
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryFile
from typing import Tuple

import numpy as np
import os


def scratch_matrix(directory: Path, shape: Tuple[int, int]) -> np.ndarray:
    """保持完整的 C 连续 FP32 布局，由数组及其视图持有临时文件映射。"""
    size = shape[0] * shape[1] * np.dtype(np.float32).itemsize
    if disk_usage(directory).free < size:
        raise OSError(f"话题临时矩阵需要 {size / 1024**2:.2f} MiB，目录可用空间不足，位置为 {directory}")
    with TemporaryFile(dir=directory) as file:
        # 在分配阶段预留磁盘，避免向稀疏文件的映射写入时因磁盘已满而中断进程。
        if hasattr(os, "posix_fallocate"):
            os.posix_fallocate(file.fileno(), 0, size)
        elif os.name == "nt":
            file.truncate(size)
        else:
            zeros = bytes(min(size, 1024**2))
            for start in range(0, size, len(zeros)):
                file.write(zeros[: size - start])
            file.flush()
        return np.ndarray(shape, dtype=np.float32, buffer=mmap(file.fileno(), size))
