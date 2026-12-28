"""使用公共 GitSource 的异步 Git 操作与插件进度服务。"""

from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, TypeVar
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import HTTPException
import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess

from src.common.code_update import backup_code, git, replace_code, restore_code, update_conflict
from src.common.logger import get_logger
from src.common.network_security import validate_public_url

logger = get_logger("webui.git_mirror")
T = TypeVar("T")

# 导入进度更新函数（避免循环导入）
_update_progress = None


async def finish_plugin_update(operation: Coroutine[Any, Any, T]) -> T:
    """插件开始写入后，断开请求也要等待替换或恢复完成并返回实际结果。"""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        return await task


async def _run_git_process(cmd: List[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """在线程池等待 Git；取消或超时时终止进程树并等待退出。"""
    launch = asyncio.create_task(asyncio.to_thread(
        subprocess.Popen, cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=os.name != "nt",
    ))
    communicate = None
    try:
        process = await asyncio.shield(launch)
        communicate = asyncio.create_task(asyncio.to_thread(process.communicate))
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate), timeout=300)
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
    except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
        # 进程创建也可能与取消并发，先取得句柄，再终止所有 Git 子进程。
        process = await launch
        if process.poll() is None:
            if os.name == "nt":
                result = await asyncio.to_thread(
                    subprocess.run, ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                )
                if result.returncode and process.poll() is None:
                    raise RuntimeError(f"终止 Git 进程失败: {result.stderr!r}") from exc
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        if communicate is not None:
            await communicate
        else:
            await asyncio.to_thread(process.communicate)
        if isinstance(exc, asyncio.TimeoutError):
            raise subprocess.TimeoutExpired(cmd, 300) from exc
        raise


def set_update_progress_callback(callback):
    """设置进度更新回调函数"""
    global _update_progress
    _update_progress = callback


def check_git_installed() -> Dict[str, Any]:
    """检查本机是否安装了 Git。"""
    try:
        git_path = shutil.which("git")
        if not git_path:
            logger.warning("未找到 Git 可执行文件")
            return {"installed": False, "error": "系统中未找到 Git，请先安装 Git"}

        result = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            version = result.stdout.strip()
            logger.info(f"检测到 Git: {version} at {git_path}")
            return {"installed": True, "version": version, "path": git_path}

        logger.warning(f"Git 命令执行失败: {result.stderr}")
        return {"installed": False, "error": f"Git 命令执行失败: {result.stderr}"}
    except subprocess.TimeoutExpired:
        logger.error("Git 版本检测超时")
        return {"installed": False, "error": "Git 版本检测超时"}
    except Exception as e:
        logger.error(f"检测 Git 时发生错误: {e}")
        return {"installed": False, "error": f"检测 Git 时发生错误: {str(e)}"}


def _validate_git_repository(repository_path: Path) -> None:
    git_dir = repository_path / ".git"
    if not repository_path.exists() or not repository_path.is_dir():
        raise HTTPException(status_code=404, detail="插件目录不存在")
    if not git_dir.exists() or not git_dir.is_dir():
        raise HTTPException(status_code=400, detail="插件目录不是 Git 仓库，无法通过 Git 更新")


def validate_git_branch(branch: str) -> str:
    """校验 Git 分支名称，防止选项注入与非法引用名。"""
    normalized = branch.strip()
    if (
        not normalized
        or normalized.startswith("-")
        or normalized.startswith("/")
        or normalized.endswith(("/", ".", ".lock"))
        or ".." in normalized
        or "@{" in normalized
        or "//" in normalized
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch in "\\~^:?*[" for ch in normalized)
    ):
        raise HTTPException(status_code=400, detail="无效的分支名称")
    segments = normalized.split("/")
    if any(not seg or seg.startswith(".") or seg.endswith((".lock", ".")) for seg in segments):
        raise HTTPException(status_code=400, detail="无效的分支名称")
    return normalized


def validate_direct_git_url(raw_url: str) -> str:
    """校验自定义 Git 仓库地址：必须显式使用 http/https，且禁止 query/fragment/内嵌认证信息。"""
    normalized = raw_url.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="仓库 URL 不能为空")
    if "://" not in normalized:
        raise HTTPException(status_code=400, detail="仓库 URL 仅支持 http:// 或 https:// 协议，不支持本地路径或 SSH")
    parsed = urlparse(normalized)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="仓库 URL 仅支持 http:// 或 https:// 协议，不支持本地路径或 SSH")
    if parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="仓库 URL 不允许包含查询参数或片段")
    try:
        return validate_public_url(normalized, allowed_schemes=("http", "https"), require_public_network=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def fetch_repository_updates(
    repository_path: Path,
    branch: Optional[str] = None,
    remote_url: Optional[str] = None,
    direct: bool = False,
) -> str:
    """在插件保持在线且未持文件更新锁时执行远端 Git fetch，并返回待应用的本地引用。"""
    await asyncio.to_thread(_validate_git_repository, repository_path)
    normalized_branch = branch.strip() or None if isinstance(branch, str) else None

    if direct:
        return await _fetch_direct_repository(repository_path, normalized_branch, remote_url)

    if not remote_url:
        try:
            origin = await _run_git_process(["git", "remote", "get-url", "origin"], cwd=repository_path)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if origin.returncode == 0:
            candidate = origin.stdout.strip()
            if urlparse(candidate).netloc.lower() == "github.com":
                remote_url = candidate

    # GitHub 分支更新使用与安装相同的单个下载源；网络或本地操作失败均直接暴露。
    if remote_url:
        parsed = urlparse(remote_url)
        if parsed.query or parsed.fragment:
            raise HTTPException(status_code=400, detail="仓库 URL 不允许包含查询参数或片段")
        parts = parsed.path.strip("/").removesuffix(".git").split("/")
        if parsed.scheme == "https" and parsed.netloc.lower() == "github.com" and len(parts) == 2:
            return await _fetch_github_repository(repository_path, normalized_branch, parts[0], parts[1])

    commands: List[List[str]] = []
    if remote_url:
        remote_url = validate_direct_git_url(remote_url)
        commands.append(["git", "remote", "set-url", "origin", remote_url])

    commands.append(["git", "fetch", "origin", "--prune"])

    for cmd in commands:
        try:
            process = await _run_git_process(cmd, cwd=repository_path)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail=f"Git 命令超时: {' '.join(cmd)}") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=500, detail="Git 未安装或不在 PATH 中") from exc

        if process.returncode != 0:
            error_output = process.stderr.strip() or process.stdout.strip()
            raise HTTPException(status_code=500, detail=f"Git 更新失败: {error_output}")

    return f"origin/{normalized_branch}" if normalized_branch else "@{upstream}"


async def _resolve_branch_for_fetch(repository_path: Path, branch: Optional[str]) -> str:
    """解析并校验待拉取分支名称。"""
    if branch is None:
        current = await _run_git_process(["git", "symbolic-ref", "--short", "HEAD"], cwd=repository_path)
        if current.returncode:
            raise HTTPException(status_code=409, detail="当前处于 detached HEAD，请明确选择更新分支")
        resolved_branch = current.stdout.strip()
    else:
        resolved_branch = branch
    resolved_branch = validate_git_branch(resolved_branch)
    checked = await _run_git_process(
        ["git", "check-ref-format", f"refs/heads/{resolved_branch}"], cwd=repository_path
    )
    if checked.returncode:
        raise HTTPException(status_code=400, detail="无效的更新分支")
    return resolved_branch


async def _fetch_direct_repository(
    repository_path: Path,
    branch: Optional[str],
    remote_url: Optional[str],
) -> str:
    """直接从指定（或 origin）HTTP/HTTPS 仓库拉取分支，不经过插件市场镜像改写。"""
    try:
        candidate_url = remote_url.strip() if isinstance(remote_url, str) else ""
        if not candidate_url:
            origin = await _run_git_process(["git", "remote", "get-url", "origin"], cwd=repository_path)
            if origin.returncode != 0 or not origin.stdout.strip():
                raise HTTPException(status_code=400, detail="未能读取仓库 origin 地址，请提供仓库 URL")
            candidate_url = origin.stdout.strip()
        validated_url = validate_direct_git_url(candidate_url)
        resolved_branch = await _resolve_branch_for_fetch(repository_path, branch)
        cmd = ["git", "fetch", "--no-tags", "--", validated_url, f"refs/heads/{resolved_branch}"]
        fetched = await _run_git_process(cmd, cwd=repository_path)
        if fetched.returncode:
            raise HTTPException(
                status_code=502,
                detail=f"Git fetch 失败: {fetched.stderr.strip() or fetched.stdout.strip()}",
            )
        return "FETCH_HEAD"
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


async def apply_fetched_plugin_update(
    repository_path: Path,
    target: str,
    force: bool = False,
    expected_commit: Optional[str] = None,
) -> Dict[str, Any]:
    """在已获取本地对象后执行快速工作树备份、校验与切换。"""
    return await _apply_plugin_code(repository_path, target, force, expected_commit)


async def pull_repository(
    repository_path: Path,
    branch: Optional[str] = None,
    remote_url: Optional[str] = None,
    force: bool = False,
    expected_commit: Optional[str] = None,
) -> Dict[str, Any]:
    """在已安装插件目录内执行 Git 更新，保留配置文件、数据文件和未跟踪文件。"""
    target = await fetch_repository_updates(repository_path, branch=branch, remote_url=remote_url)
    return await _apply_plugin_code(repository_path, target, force, expected_commit)


async def _apply_plugin_code(
    repository_path: Path,
    target: str,
    force: bool,
    expected_commit: Optional[str] = None,
) -> Dict[str, Any]:
    def apply() -> Dict[str, Any]:
        commit = git(repository_path, "rev-parse", target).strip()
        if force and commit != expected_commit:
            raise HTTPException(status_code=409, detail="目标版本已变化，请重新发起更新并确认")
        # 后续始终使用固定提交，其他 fetch 不能改变本次目标。
        selected = commit
        installed = json.loads((repository_path / "_manifest.json").read_text(encoding="utf-8"))
        manifest = json.loads(git(repository_path, "show", f"{selected}:_manifest.json"))
        if manifest["id"] != installed["id"]:
            raise HTTPException(status_code=400, detail="新版本插件 ID 与已安装插件不一致")
        conflict = update_conflict(repository_path, repository_path, selected)
        if conflict and not force:
            raise HTTPException(status_code=409, detail=conflict)
        backup = repository_path.parent / ".update_backups" / f"{repository_path.name}.{uuid4().hex}"
        backup_code(repository_path, backup, selected)
        try:
            replace_code(repository_path, selected)
        except Exception:
            restore_code(repository_path, backup)
            raise
        return {"success": True, "path": str(repository_path), "backup_path": str(backup), "manifest": manifest}

    return await finish_plugin_update(asyncio.to_thread(apply))


async def _fetch_github_repository(
    repository_path: Path,
    branch: Optional[str],
    owner: str,
    repo: str,
) -> str:
    try:
        resolved_branch = await _resolve_branch_for_fetch(repository_path, branch)
        from src.plugin_market.sources import download_source

        source = await asyncio.to_thread(download_source)
        url = source.clone_url(owner, repo)
        cmd = ["git", "fetch", "--no-tags", "--", url, f"refs/heads/{resolved_branch}"]
        fetched = await _run_git_process(cmd, cwd=repository_path)
        if fetched.returncode:
            raise HTTPException(
                status_code=502,
                detail=f"Git fetch 失败: {fetched.stderr.strip() or fetched.stdout.strip()}",
            )
        # FETCH_HEAD 是本次实际下载的分支；不改变 origin 身份或触碰用户配置文件。
        return "FETCH_HEAD"
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


async def _pull_github_repository(
    repository_path: Path,
    branch: Optional[str],
    owner: str,
    repo: str,
    force: bool = False,
    expected_commit: Optional[str] = None,
) -> Dict[str, Any]:
    target = await _fetch_github_repository(repository_path, branch, owner, repo)
    return await _apply_plugin_code(repository_path, target, force, expected_commit)


async def clone_repository(
    owner: str,
    repo: str,
    target_path: Path,
    branch: Optional[str] = None,
    custom_url: Optional[str] = None,
    depth: Optional[int] = None,
    operation: str = "install",
    plugin_id: Optional[str] = None,
) -> Dict[str, Any]:
    """克隆 GitHub 或自定义 Git 仓库，失败时直接抛出带状态码的 HTTPException。"""
    logger.info(f"开始克隆仓库: {owner}/{repo} 到 {target_path}")

    if custom_url:
        mirror_type, mirror_name = "custom", "自定义源"
        url = validate_direct_git_url(custom_url)
    else:
        from src.plugin_market.sources import download_source

        source = await asyncio.to_thread(download_source)
        mirror_type, mirror_name = source.id, source.name
        url = source.clone_url(owner, repo)

    async def report(progress: int, message: str) -> None:
        if _update_progress:
            await _update_progress(
                stage="loading", progress=progress, message=message, operation=operation,
                plugin_id=plugin_id, mirror_id=mirror_type, mirror_name=mirror_name,
            )

    cmd = ["git", "clone"]
    normalized_branch = branch.strip() or None if isinstance(branch, str) else None
    if normalized_branch:
        cmd.extend(["-b", validate_git_branch(normalized_branch)])
    if depth:
        cmd.extend(["--depth", str(depth)])
    cmd.extend(["--", url, str(target_path)])

    # Git 可克隆到空目录，用排他创建确定本次操作的清理范围。
    create = asyncio.create_task(asyncio.to_thread(target_path.mkdir, parents=True))
    try:
        await asyncio.shield(create)
    except FileExistsError as exc:
        logger.warning(f"克隆目标已存在: {target_path}")
        raise HTTPException(status_code=409, detail="克隆目标已存在") from exc
    except asyncio.CancelledError:
        await create
        await asyncio.to_thread(target_path.rmdir)
        raise

    completed = False
    try:
        await report(20, f"正在从 {mirror_name} 克隆仓库...")
        try:
            process = await _run_git_process(cmd)
        except subprocess.TimeoutExpired as exc:
            logger.error(f"克隆 {owner}/{repo} 失败: 克隆超时（超过 5 分钟）")
            raise HTTPException(status_code=504, detail="克隆超时（超过 5 分钟）") from exc
        except FileNotFoundError as exc:
            logger.error(f"克隆 {owner}/{repo} 失败: Git 未安装或不在 PATH 中")
            raise HTTPException(status_code=500, detail="Git 未安装或不在 PATH 中") from exc

        if process.returncode == 0:
            await report(82, f"已从 {mirror_name} 克隆完成，正在校验插件文件...")
            logger.info(f"成功克隆仓库: {owner}/{repo} -> {target_path}")
            completed = True
            return {
                "success": True,
                "path": str(target_path),
                "mirror_used": mirror_type,
                "attempts": 1,
                "url": url,
                "branch": branch or "default",
            }

        error = f"Git 克隆失败: {process.stderr.strip() or process.stdout.strip()}"
        logger.error(f"克隆 {owner}/{repo} 失败: {error}")
        raise HTTPException(status_code=502, detail=error)
    finally:
        if not completed:
            from .plugin_config_service import remove_tree

            # _run_git_process 在取消和超时时也会先终止 Git 进程树。
            await asyncio.to_thread(remove_tree, target_path)
