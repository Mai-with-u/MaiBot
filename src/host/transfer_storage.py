"""宿主停机窗口内的导出快照和可恢复导入；所有目标必须属于指定 Bot。"""
from pathlib import Path
from typing import Any, Optional, Set
from uuid import uuid4

from pydantic import ValidationError

import errno
import json
import os
import shutil
import tempfile
import tomlkit
import zipfile

from src.common.logger import get_logger
from src.common.process_lease import ProcessLease
from src.config.shared_models import CATALOG_FILENAME, merge_catalog, read_catalog
from src.config.shared_settings import merge_retention, read_retention, strip_retention

from .config_migration import strip_host_settings
from .config_transaction import write_private
from .layout import import_journal_path, pending_import_error
from .model_migration import plan_model_catalog
from .registry import BotRecord, Registry


logger = get_logger("host.transfer_storage")


def portable_config(bot: BotRecord, host: Path, staging: Path):
    """导出任务实际使用的公共定义，避免带入其他 Bot 专用的模型凭据。"""
    files, excluded = [], set()
    model_path = _target(bot, host, "config/model_config.toml")
    if model_path.exists():
        with ProcessLease(host / "model-config.lock"):
            model = merge_catalog(tomlkit.parse(model_path.read_text(encoding="utf-8")).unwrap(), read_catalog(host / CATALOG_FILENAME))
        names = set()
        def collect(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "model_list":
                        names.update(value)
                    else:
                        collect(value)
        tasks = model.get("model_task_config", {})
        for key, task in tasks.items():
            if key != "web_search":
                collect(task)
        model["models"] = [entry for entry in model["models"] if entry["name"] in names]
        providers = {entry["api_provider"] for entry in model["models"]}
        model["api_providers"] = [entry for entry in model["api_providers"] if entry["name"] in providers]
        selected = set(tasks.get("web_search", {}).get("model_list", []))
        model["web"]["services"] = {name: entry for name, entry in model["web"]["services"].items() if name in selected}
        target = staging / "model_config.toml"
        write_private(target, tomlkit.dumps(model))
        files.append((target, "config/model_config.toml", target.stat().st_size))
        excluded.add(model_path.resolve())
    bot_path = _target(bot, host, "config/bot_config.toml")
    if bot_path.exists():
        doc = merge_retention(tomlkit.parse(bot_path.read_text(encoding="utf-8")).unwrap(), read_retention(host / "config.toml"))
        target = staging / "bot_config.toml"
        write_private(target, tomlkit.dumps(doc))
        files.append((target, "config/bot_config.toml", target.stat().st_size))
        excluded.add(bot_path.resolve())
    # 历史配置副本可能含已失效的模型密钥，不作为当前实例恢复数据导出。
    excluded.add((bot.directory / "config" / "old").resolve())
    return files, excluded


def _target(bot: BotRecord, host: Path, name: str) -> Path:
    if name == "@catalog":
        return host / CATALOG_FILENAME
    relative = Path(name)
    if relative.is_absolute() or not relative.parts or relative.parts[0] not in {"config", "data", "plugins", "logs"} or ".." in relative.parts:
        raise ValueError("导入目标不属于当前 Bot")
    target = bot.directory / relative
    if not target.resolve().is_relative_to(bot.directory.resolve()):
        raise ValueError("导入目标越过实例目录")
    # 即使链接指向实例内部，也不能让两个文件名成为同一个写入目标。
    for path in (target, *target.parents):
        if path == bot.directory.parent:
            break
        if path.is_symlink() or path.is_junction():
            raise ValueError("导入目标不能经过符号链接或目录联接")
    return target


def _replace_file(source: Path, target: Path) -> None:
    try:
        os.replace(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        descriptor, name = tempfile.mkstemp(dir=target.parent)
        os.close(descriptor)
        temporary = Path(name)
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        source.unlink(missing_ok=True)


def recover_import(bot: BotRecord, host: Path) -> None:
    """调用方持有实例和公共模型租约，回滚结束后才移除事务记录。"""
    journal = import_journal_path(bot)
    try:
        record = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    work = journal.parent / record["id"]
    if not work.resolve().is_relative_to(journal.parent.resolve()):
        raise ValueError("无效的导入恢复目录")
    logger.warning(f"开始回滚 Bot {bot.name} 的未完成导入，事务目录 {work}")
    for index, entry in reversed(list(enumerate(record["files"]))):
        target = _target(bot, host, entry["name"])
        backup, staged = work / "backup" / str(index), work / "prepared" / str(index)
        if entry["existed"]:
            if backup.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                _replace_file(backup, target)
        elif not staged.exists():
            target.unlink(missing_ok=True)
    journal.unlink()
    logger.info(f"Bot {bot.name} 导入回滚完成，事务目录 {work}")


def _cleanup_dir(path: Optional[Path]) -> None:
    if path is None or not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        logger.warning(f"清理导入中间目录失败: {path}, error={exc}")


def import_archive(bot: BotRecord, host: Path, service: Any, archive_path: Path, parts: Set[str], job: Any) -> None:
    journal = import_journal_path(bot)
    base = journal.parent
    work = base / uuid4().hex
    incoming = work / "incoming"
    isolated: Optional[Path] = None
    journal_written = False
    # 一次只修改目标 Bot；共享目录锁覆盖读取、增量合并、提交和回滚。
    with ProcessLease(host / "model-config.lock"):
        recover_import(bot, host)
        try:
            incoming.mkdir(parents=True)
            with zipfile.ZipFile(archive_path) as archive:
                job.manifest = service._load_archive_manifest(archive)
                service._validate_archive_members(archive)
                seen = set()
                for member in archive.infolist():
                    top, relative = service._safe_zip_member_path(member.filename)
                    if top not in parts or not relative or member.is_dir():
                        continue
                    name = f"{top}/{relative}"
                    normalized = os.path.normcase(str(Path(name)))
                    if normalized in seen:
                        raise ValueError(f"导入包存在重复路径: {name}")
                    seen.add(normalized)
                    if name.startswith("config/old/") or name.endswith(".lock"):
                        continue
                    _target(bot, host, name)
                    target = incoming / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
            # 旧包只决定当前 Bot 的业务配置；公共网络、凭据和保留策略绝不从包覆盖。
            bot_config = incoming / "config" / "bot_config.toml"
            if bot_config.exists():
                doc = tomlkit.parse(bot_config.read_text(encoding="utf-8"))
                strip_retention(doc)
                strip_host_settings(doc)
                write_private(bot_config, tomlkit.dumps(doc))
            catalog = host / CATALOG_FILENAME
            staged_catalog = None
            if (incoming / "config" / "model_config.toml").exists():
                isolated = work / "catalog-merge"
                (isolated / "host").mkdir(parents=True)
                staged_catalog = isolated / "host" / CATALOG_FILENAME
                shutil.copyfile(catalog, staged_catalog)
                try:
                    local_path = bot.directory / "config" / "model_config.toml"
                    local = tomlkit.parse((incoming / "config" / "model_config.toml").read_text(encoding="utf-8"))
                    shared = tomlkit.parse(staged_catalog.read_text(encoding="utf-8"))
                    plan_model_catalog(shared, [bot], {local_path: local})
                    write_private(staged_catalog, tomlkit.dumps(shared))
                    write_private(incoming / "config" / "model_config.toml", tomlkit.dumps(local))
                except ValidationError as exc:
                    details = "; ".join(item["msg"] for item in exc.errors(include_input=False, include_context=False, include_url=False))
                    raise ValueError(f"导入模型配置无效: {details}") from None
            entries = [(path, path.relative_to(incoming).as_posix()) for path in incoming.rglob("*") if path.is_file() and not path.relative_to(incoming).as_posix().startswith("config/old/")]
            # 覆盖 SQLite 主文件时清除旧实例遗留的旁路日志，不能混用两个快照的 WAL。
            removals = []
            incoming_names = {name for _, name in entries}
            for source, name in entries:
                with source.open("rb") as stream:
                    sqlite_file = stream.read(16) == b"SQLite format 3\x00"
                if sqlite_file:
                    for suffix in ("-wal", "-shm", "-journal"):
                        sidecar = name + suffix
                        if sidecar not in incoming_names and _target(bot, host, sidecar).exists():
                            removals.append((None, sidecar))
            entries.extend(removals)
            if staged_catalog is not None and staged_catalog.read_bytes() != catalog.read_bytes():
                # 其他实例尚未回滚的公共目录备份可能覆盖这次增量合并。
                for other in Registry(host.parent).list_bots():
                    if (host / "archives" / other.bot_id / "record.json").is_file():
                        continue
                    if blocker := pending_import_error(other):
                        raise ValueError(blocker)
                entries.append((staged_catalog, "@catalog"))
            (work / "prepared").mkdir()
            (work / "backup").mkdir()
            records = []
            for index, (source, name) in enumerate(entries):
                target = _target(bot, host, name)
                if target.exists() and not target.is_file():
                    raise ValueError(f"导入目标不是普通文件: {name}")
                if source is not None:
                    os.replace(source, work / "prepared" / str(index))
                if target.exists():
                    shutil.copyfile(target, work / "backup" / str(index))
                records.append({"name": name, "existed": target.exists(), "delete": source is None})
            write_private(journal, json.dumps({"id": work.name, "files": records}, ensure_ascii=False))
            journal_written = True
            _cleanup_dir(incoming)
            _cleanup_dir(isolated)
            job.total_files = len(records)
            try:
                for index, record in enumerate(records):
                    target = _target(bot, host, record["name"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if record["delete"]:
                        target.unlink()
                    else:
                        _replace_file(work / "prepared" / str(index), target)
                    job.processed_files = index + 1
                    job.progress = int(100 * job.processed_files / max(1, job.total_files))
                # 保留原始文件与清单，便于用户检查；不把旧包导入任务误报为全工作区恢复。
                write_private(work / "backup-manifest.json", json.dumps(records, ensure_ascii=False))
                journal.unlink()
                _cleanup_dir(work / "prepared")
            except BaseException:
                recover_import(bot, host)
                raise
        finally:
            if not journal_written:
                _cleanup_dir(work)
            else:
                _cleanup_dir(incoming)
                _cleanup_dir(isolated)
