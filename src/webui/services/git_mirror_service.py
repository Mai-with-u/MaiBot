"""使用公共 GitSource 的异步 Git 操作与插件进度服务。"""

from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, TypeVar
from urllib.parse import urlparse
from uuid import uuid4

import asyncio
import json
import os
import shutil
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
                import signal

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


class GitMirrorService:
    """WebUI 的异步 Git 执行与进度；源解析及 HTTP 统一委托 GitSource。"""

    @staticmethod
    def check_git_installed() -> Dict[str, Any]:
        """
        检查本机是否安装了 Git

        Returns:
            Dict 包含:
                - installed: bool - 是否已安装 Git
                - version: str - Git 版本号（如果已安装）
                - path: str - Git 可执行文件路径（如果已安装）
                - error: str - 错误信息（如果未安装或检测失败）
        """
        import shutil
        import subprocess

        try:
            # 查找 git 可执行文件路径
            git_path = shutil.which("git")

            if not git_path:
                logger.warning("未找到 Git 可执行文件")
                return {"installed": False, "error": "系统中未找到 Git，请先安装 Git"}

            # 获取 Git 版本
            result = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)

            if result.returncode == 0:
                version = result.stdout.strip()
                logger.info(f"检测到 Git: {version} at {git_path}")
                return {"installed": True, "version": version, "path": git_path}
            else:
                logger.warning(f"Git 命令执行失败: {result.stderr}")
                return {"installed": False, "error": f"Git 命令执行失败: {result.stderr}"}

        except subprocess.TimeoutExpired:
            logger.error("Git 版本检测超时")
            return {"installed": False, "error": "Git 版本检测超时"}
        except Exception as e:
            logger.error(f"检测 Git 时发生错误: {e}")
            return {"installed": False, "error": f"检测 Git 时发生错误: {str(e)}"}

    async def pull_repository(
        self,
        repository_path: Path,
        branch: Optional[str] = None,
        remote_url: Optional[str] = None,
        mirror_id: Optional[str] = None,
        force: bool = False,
        expected_commit: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        在已安装插件目录内执行 Git 更新。

        与重新克隆不同，该方法保留插件目录中的配置文件、数据文件和未跟踪文件。
        """
        git_dir = repository_path / ".git"
        if not repository_path.exists() or not repository_path.is_dir():
            return {"success": False, "error": "插件目录不存在", "status_code": 404}
        if not git_dir.exists() or not git_dir.is_dir():
            return {"success": False, "error": "插件目录不是 Git 仓库，无法通过 Git 更新", "status_code": 400}

        if not remote_url:
            try:
                origin = await _run_git_process(["git", "remote", "get-url", "origin"], cwd=repository_path)
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                return {"success": False, "error": str(exc)}
            if origin.returncode == 0:
                candidate = origin.stdout.strip()
                if urlparse(candidate).netloc.lower() == "github.com":
                    remote_url = candidate

        # GitHub 分支更新使用与安装相同的单个下载源；网络或本地操作失败均直接暴露。
        if remote_url:
            parsed = urlparse(remote_url)
            if parsed.query or parsed.fragment:
                return {"success": False, "error": "仓库 URL 不允许包含查询参数或片段", "status_code": 400}
            parts = parsed.path.strip("/").removesuffix(".git").split("/")
            if parsed.scheme == "https" and parsed.netloc.lower() == "github.com" and len(parts) == 2:
                return await self._pull_github_repository(repository_path, branch, parts[0], parts[1], mirror_id, force, expected_commit)

        commands: List[List[str]] = []
        if remote_url:
            try:
                remote_url = validate_public_url(remote_url, require_public_network=False)
            except ValueError as e:
                return {"success": False, "error": str(e), "status_code": 400}
            commands.append(["git", "remote", "set-url", "origin", remote_url])

        commands.append(["git", "fetch", "origin", "--prune"])

        executed: List[str] = []

        for cmd in commands:
            executed.append(" ".join(cmd))

            try:
                process = await _run_git_process(cmd, cwd=repository_path)
            except subprocess.TimeoutExpired:
                return {"success": False, "error": f"Git 命令超时: {' '.join(cmd)}", "commands": executed}
            except FileNotFoundError:
                return {"success": False, "error": "Git 未安装或不在 PATH 中", "commands": executed}

            if process.returncode != 0:
                error_output = process.stderr.strip() or process.stdout.strip()
                return {
                    "success": False,
                    "error": f"Git 更新失败: {error_output}",
                    "commands": executed,
                    "status_code": 500,
                }

        target = f"origin/{branch}" if branch else "@{upstream}"
        return await self._apply_plugin_code(repository_path, target, force, expected_commit)

    async def _apply_plugin_code(
        self, repository_path: Path, target: str, force: bool, expected_commit: Optional[str] = None,
    ) -> Dict[str, Any]:
        def apply() -> Dict[str, Any]:
            commit = git(repository_path, "rev-parse", target).strip()
            if force and commit != expected_commit:
                return {"success": False, "status_code": 409, "error": "目标版本已变化，请重新发起更新并确认"}
            # 后续始终使用固定提交，其他 fetch 不能改变本次目标。
            selected = commit
            installed = json.loads((repository_path / "_manifest.json").read_text(encoding="utf-8"))
            manifest = json.loads(git(repository_path, "show", f"{selected}:_manifest.json"))
            if manifest["id"] != installed["id"]:
                return {"success": False, "status_code": 400, "error": "新版本插件 ID 与已安装插件不一致"}
            conflict = update_conflict(repository_path, repository_path, selected)
            if conflict and not force:
                return {"success": False, "status_code": 409, "error": conflict["message"], "conflict": conflict}
            backup = repository_path.parent / ".update_backups" / f"{repository_path.name}.{uuid4().hex}"
            backup_code(repository_path, backup, selected)
            try:
                replace_code(repository_path, selected)
            except Exception:
                restore_code(repository_path, backup)
                raise
            return {"success": True, "path": str(repository_path), "backup_path": str(backup), "manifest": manifest}

        return await finish_plugin_update(asyncio.to_thread(apply))

    async def _pull_github_repository(
        self, repository_path: Path, branch: Optional[str], owner: str, repo: str, mirror_id: Optional[str],
        force: bool = False,
        expected_commit: Optional[str] = None,
    ) -> Dict[str, Any]:
        executed: List[str] = []
        try:
            if branch is None:
                current = await _run_git_process(["git", "symbolic-ref", "--short", "HEAD"], cwd=repository_path)
                if current.returncode:
                    return {"success": False, "error": "当前处于 detached HEAD，请明确选择更新分支", "status_code": 409}
                resolved_branch = current.stdout.strip()
            else:
                resolved_branch = branch
            if not isinstance(resolved_branch, str):
                return {"success": False, "error": "无效的更新分支", "status_code": 400}
            # 不允许以选项或 refspec 注入 Git 参数。
            checked = await _run_git_process(
                ["git", "check-ref-format", f"refs/heads/{resolved_branch}"], cwd=repository_path
            )
            if checked.returncode or resolved_branch.startswith("-"):
                return {"success": False, "error": "无效的更新分支", "status_code": 400}
            from src.plugin_market.sources import download_source

            source = await asyncio.to_thread(download_source)
            url = source.clone_url(owner, repo)
            cmd = ["git", "fetch", "--no-tags", url, f"refs/heads/{resolved_branch}"]
            executed.append(" ".join(cmd))
            fetched = await _run_git_process(cmd, cwd=repository_path)
            if fetched.returncode:
                return {"success": False, "error": f"Git fetch 失败: {fetched.stderr.strip() or fetched.stdout.strip()}",
                        "commands": executed, "mirror_used": source.id, "status_code": 502}
            # FETCH_HEAD 是本次实际下载的分支；不改变 origin 身份或触碰用户配置文件。
            return await self._apply_plugin_code(repository_path, "FETCH_HEAD", force, expected_commit)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return {"success": False, "error": str(exc), "commands": executed}

    async def clone_repository(
        self,
        owner: str,
        repo: str,
        target_path: Path,
        branch: Optional[str] = None,
        mirror_id: Optional[str] = None,
        custom_url: Optional[str] = None,
        depth: Optional[int] = None,
        operation: str = "install",
        plugin_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        克隆 GitHub 仓库

        Args:
            owner: 仓库所有者
            repo: 仓库名称
            target_path: 尚未创建的目标路径
            branch: 分支名称（可选）
            mirror_id: 旧请求参数，下载源由插件市场设置指定
            custom_url: 自定义克隆 URL
            depth: 克隆深度（浅克隆）
            operation: 进度推送的操作类型
            plugin_id: 当前安装或更新的插件 ID，用于前端定位进度卡片

        Returns:
            Dict 包含:
                - success: bool - 是否成功
                - path: str - 克隆路径（成功时）
                - error: str - 错误信息（失败时）
                - mirror_used: str - 使用的镜像源
                - attempts: int - 尝试次数
        """
        logger.info(f"开始克隆仓库: {owner}/{repo} 到 {target_path}")

        if custom_url:
            mirror_type, mirror_name = "custom", "自定义源"
            try:
                url = validate_public_url(custom_url, require_public_network=False)
            except ValueError as exc:
                return {
                    "success": False, "error": str(exc), "mirror_used": mirror_type,
                    "attempts": 0, "url": custom_url, "status_code": 400,
                }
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
        if branch:
            cmd.extend(["-b", branch])
        if depth:
            cmd.extend(["--depth", str(depth)])
        cmd.extend([url, str(target_path)])

        # Git 可克隆到空目录，用排他创建确定本次操作的清理范围。
        create = asyncio.create_task(asyncio.to_thread(target_path.mkdir, parents=True))
        try:
            await asyncio.shield(create)
        except FileExistsError:
            logger.warning(f"克隆目标已存在: {target_path}")
            return {
                "success": False, "error": "克隆目标已存在", "status_code": 409,
                "mirror_used": mirror_type, "attempts": 0, "url": url,
            }
        except asyncio.CancelledError:
            await create
            await asyncio.to_thread(target_path.rmdir)
            raise

        completed = False
        try:
            await report(20, f"正在从 {mirror_name} 克隆仓库...")
            try:
                process = await _run_git_process(cmd)
            except subprocess.TimeoutExpired:
                error = "克隆超时（超过 5 分钟）"
            except FileNotFoundError:
                error = "Git 未安装或不在 PATH 中"
            else:
                if process.returncode == 0:
                    await report(82, f"已从 {mirror_name} 克隆完成，正在校验插件文件...")
                    logger.info(f"成功克隆仓库: {owner}/{repo} -> {target_path}")
                    completed = True
                    return {
                        "success": True, "path": str(target_path), "mirror_used": mirror_type,
                        "attempts": 1, "url": url, "branch": branch or "default",
                    }
                error = f"Git 克隆失败: {process.stderr.strip() or process.stdout.strip()}"

            logger.error(f"克隆 {owner}/{repo} 失败: {error}")
            return {"success": False, "error": error, "mirror_used": mirror_type, "attempts": 1, "url": url}
        finally:
            if not completed:
                # _run_git_process 在取消和超时时也会先终止 Git 进程树。
                await asyncio.to_thread(shutil.rmtree, target_path)


# 全局服务实例
_git_mirror_service: Optional[GitMirrorService] = None


def get_git_mirror_service() -> GitMirrorService:
    """获取 Git 镜像源服务实例（单例）"""
    global _git_mirror_service
    if _git_mirror_service is None:
        _git_mirror_service = GitMirrorService()
    return _git_mirror_service
