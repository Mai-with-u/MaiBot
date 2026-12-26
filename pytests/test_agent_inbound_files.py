"""外部 Agent 回传文件登记测试：工作目录、data URI、公开 HTTP(S)、流式并发与跨平台安全边界。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, cast

from aiohttp import ClientResponseError, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from sqlalchemy import Engine, create_engine
from sqlmodel import SQLModel, Session
from yarl import URL

import anyio
import asyncio
import base64
import os
import sys
import threading
import time

import pytest

from src.agent import files as agent_files
from src.agent import messaging as agent_messaging
from src.agent.provider import AgentToolProvider
from src.agent.service import AgentService
from src.core.tooling import ToolAvailabilityContext, ToolExecutionContext, ToolInvocation
from src.files.config import FilesConfig
from src.files.models import FileAsset
from src.files.service import FileService
from src.files.store import FileBusyError, FileLimitError, FileStore

_PROC_FD_AVAILABLE = sys.platform != "win32" and os.path.isdir("/proc/self/fd")
requires_handle_ownership = pytest.mark.skipif(
    not _PROC_FD_AVAILABLE,
    reason="工作目录路径按句柄确认归属，需要 Linux /proc/self/fd",
)

FileServiceFactory = Callable[..., FileService]


@pytest.fixture
def make_file_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FileServiceFactory]:
    """构建绑定真实 SQLite FileStore 的 FileService，退出时释放全部连接（兼容 Windows）。"""
    engines: List[Engine] = []
    counter = 0

    def _create(
        *,
        enabled: bool = True,
        max_file_mib: int = 1,
        max_concurrent_transfers: int = 4,
        trusted_download_origins: Optional[List[str]] = None,
        valid_sessions: Sequence[str] = ("chat_1",),
    ) -> FileService:
        nonlocal counter
        counter += 1
        root = tmp_path / f"file_store_{counter}"
        root.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{root / 'files_test.db'}")
        engines.append(engine)
        tables = [SQLModel.metadata.tables[name] for name in ("file_assets", "file_bindings", "file_parses")]
        SQLModel.metadata.create_all(engine, tables=tables)
        cfg = FilesConfig(
            max_file_mib=max_file_mib,
            max_storage_gib=1,
            max_concurrent_transfers=max_concurrent_transfers,
            transfer_timeout=30,
            trusted_download_origins=list(
                ["http://127.0.0.1:9000"] if trusted_download_origins is None else trusted_download_origins
            ),
        )
        store = FileStore(root / "blobs", engine, cfg, config_provider=lambda: cfg)
        file_service = FileService(store, enabled_provider=lambda: enabled)
        valid = set(valid_sessions)

        def _require_session(session_id: str) -> Any:
            if session_id not in valid:
                raise ValueError("聊天流不存在")
            return SimpleNamespace(session_id=session_id)

        monkeypatch.setattr(file_service, "require_session", _require_session)
        monkeypatch.setattr(agent_files, "get_file_service", lambda: file_service)
        return file_service

    try:
        yield _create
    finally:
        agent_files._clear_deferred_removals()
        for engine in engines:
            engine.dispose()


def _service(workspace: Path, *, allow_users: Optional[List[str]] = None) -> AgentService:
    """只提供被测代码用到的属性，用 cast 满足类型检查。"""
    config = SimpleNamespace(
        enabled=True,
        allow_users=list(allow_users or []),
        allow_groups=[],
        allow_reset_in_chat=False,
    )
    return cast(
        AgentService,
        SimpleNamespace(
            agent_id="__maibot_agent__",
            name="Muse",
            relay_tool="agent_talk",
            relay_kind="agent_relay",
            workspace=workspace,
            config=config,
            require_agent=lambda: SimpleNamespace(),
            require_owner=lambda sid: None,
        ),
    )


def test_sanitize_filename_handles_controls_rtlo_dots_and_preserves_extension() -> None:
    cases = [
        ("\x01 \x01", "attachment.bin"),
        (".. \x00", "attachment.bin"),
        (".." + " " * 120 + "x", "attachment.bin"),
        ("dir/sub\\report.txt", "report.txt"),
        ("evil\u202egnp.exe", "evilgnp.exe"),
        ("\u200b\u202e", "attachment.bin"),
    ]
    for raw, expected in cases:
        cleaned = agent_files.sanitize_filename(raw)
        assert cleaned == expected
        assert FileStore.normalize_name(cleaned) == cleaned

    # 截断后绝不能退化为 ".."，且超长文件名保留扩展名。
    padded_dot = agent_files.sanitize_filename(".." + " " * 118 + "x.txt")
    assert padded_dot not in {".", ".."}
    assert padded_dot.endswith(".txt")
    assert FileStore.normalize_name(padded_dot) == padded_dot

    long_zip = agent_files.sanitize_filename("a" * 150 + ".zip")
    assert len(long_zip) == agent_files.MAX_FILENAME_LENGTH
    assert long_zip.endswith(".zip")
    assert FileStore.normalize_name(long_zip) == long_zip


@pytest.mark.asyncio
async def test_resolve_inbound_files_streams_data_uri_and_http_across_platforms(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    file_service = make_file_service(max_file_mib=4)
    calls: List[Tuple[str, Sequence[str], int]] = []
    loop_thread_id = threading.get_ident()
    guess_thread_ids: List[int] = []
    real_guess_type = agent_files.mimetypes.guess_type

    def spy_guess_type(url: Any, strict: bool = True) -> Tuple[Optional[str], Optional[str]]:
        guess_thread_ids.append(threading.get_ident())
        return real_guess_type(url, strict=strict)

    monkeypatch.setattr(agent_files.mimetypes, "guess_type", spy_guess_type)

    async def fake_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        # 下载必须走 FileStore 的 DB 级并发槽位，绝不占用读池 acquire_read()。
        assert file_service._active_readers == 0
        calls.append((url, list(trusted_origins), timeout))
        yield b"pdf-"
        yield b"bytes"

    monkeypatch.setattr(agent_files, "download_chunks", fake_download_chunks)

    payload = base64.b64encode(b"inline-bytes").decode()
    # 验证 28 空格前置 data:、25 空格前置 https:// 与尾部全角空格 U+3000 均正常识别。
    data_uri_dq = f'{" " * 28}data:text/plain;name="note.txt";base64,{payload}\u3000'
    data_uri_sq = f"data:text/plain;name='single%20quote.txt';base64,{payload}"
    urlsplit_calls: List[str] = []
    real_urlsplit = agent_files.urlsplit

    def spy_urlsplit(url: str, *args: Any, **kwargs: Any) -> Any:
        urlsplit_calls.append(url)
        return real_urlsplit(url, *args, **kwargs)

    monkeypatch.setattr(agent_files, "urlsplit", spy_urlsplit)
    registered = await agent_files.resolve_inbound_files(
        _service(tmp_path),
        "chat_1",
        [
            data_uri_dq,
            data_uri_sq,
            f"{' ' * 25}https://example.com/manual.pdf ",
        ],
    )

    assert [item["name"] for item in registered] == ["note.txt", "single quote.txt", "manual.pdf"]
    assert [item["size"] for item in registered] == [12, 12, 9]
    assert registered[0]["mime_type"] == "text/plain"
    assert registered[2]["mime_type"] == "application/pdf"
    # 校验落盘内容真实完整。
    assert file_service.store.path(registered[0]["file_ref"]).read_bytes() == b"inline-bytes"
    assert file_service.store.path(registered[2]["file_ref"]).read_bytes() == b"pdf-bytes"
    # 外部 Agent URL 严禁透传管理员的内网 trusted_download_origins 白名单。
    assert calls == [("https://example.com/manual.pdf", [], 30)]
    assert file_service._active_readers == 0
    # 只有 HTTP(S) 分支才会调用 urlsplit，data URI 不得进入 urllib.parse 的全局 128 槽 LRU。
    assert urlsplit_calls == ["https://example.com/manual.pdf"]
    # HTTP 的 mimetypes.guess_type 必须在线程池执行，避免冷启动阻塞事件循环。
    assert len(guess_thread_ids) == 1
    assert guess_thread_ids[0] != loop_thread_id


@requires_handle_ownership
@pytest.mark.asyncio
async def test_resolve_inbound_files_streams_workspace_files_into_real_store(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "report.txt").write_bytes(b"hello workspace")
    # 以 ~$ 开头的合法文件名不得被 Path.expanduser() 破坏。
    (workspace / "~$report.docx").write_bytes(b"word-lock-bytes")
    file_service = make_file_service(max_file_mib=4)

    registered = await agent_files.resolve_inbound_files(
        _service(workspace),
        "chat_1",
        [
            " report.txt ",
            "~$report.docx",
        ],
    )

    assert [item["name"] for item in registered] == ["report.txt", "~$report.docx"]
    assert [item["size"] for item in registered] == [15, 15]
    assert registered[0]["mime_type"] == "text/plain"
    assert file_service.store.path(registered[0]["file_ref"]).read_bytes() == b"hello workspace"
    assert file_service.store.path(registered[1]["file_ref"]).read_bytes() == b"word-lock-bytes"
    assert file_service._active_readers == 0


@pytest.mark.asyncio
async def test_http_rejects_trusted_intranet_origin_and_closes_stream_on_early_exit(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    file_service = make_file_service(max_file_mib=1, trusted_download_origins=["http://127.0.0.1:9000"])
    service = _service(tmp_path)

    # 1. 即便管理员配置了内网适配器白名单，外部 Agent 的 HTTP URL 也绝不能访问内网。
    with pytest.raises(PermissionError, match="禁止访问内网地址"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["http://127.0.0.1:9000/internal.bin"])
    assert file_service.store.list("chat_1") == []

    # 2. 消费端因超限提前中断暂停在 yield 的异步生成器时，aclosing 必须在退出前立即执行 finally。
    early_closed = False

    async def oversized_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        nonlocal early_closed
        try:
            yield b"x" * (1024 * 1024 + 16)
            yield b"never-reached"
        finally:
            early_closed = True

    monkeypatch.setattr(agent_files, "download_chunks", oversized_chunks)
    with pytest.raises(ValueError, match=r"文件超过单文件上限（1 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["https://example.com/huge.bin"])
    assert early_closed is True
    assert file_service.store.list("chat_1") == []

    # 3. aiohttp.ClientResponseError 必须转换为脱敏 RuntimeError 且切断异常链，并触发上传回滚。
    async def failing_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        yield b"partial"
        req_info = RequestInfo(URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url))
        raise ClientResponseError(req_info, (), status=404, message="Not Found")

    monkeypatch.setattr(agent_files, "download_chunks", failing_chunks)
    with pytest.raises(RuntimeError, match="外部附件下载失败：ClientResponseError") as exc_info:
        await agent_files.resolve_inbound_files(service, "chat_1", ["https://example.com/missing.bin?token=secret"])
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert file_service.store.list("chat_1") == []


@pytest.mark.asyncio
async def test_http_shares_file_store_concurrency_pool_without_starting_download(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    file_service = make_file_service(max_concurrent_transfers=1)
    # 先用 FileStore 原生通道占满唯一并发槽位。
    held = file_service.store.begin_upload("chat_1", "occupied.bin")
    started: List[str] = []

    async def fake_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        started.append(url)
        yield b"x"

    monkeypatch.setattr(agent_files, "download_chunks", fake_download_chunks)
    try:
        with pytest.raises(FileLimitError, match="文件传输并发数已满"):
            await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", ["https://example.com/a.bin"])
        assert started == []
        assert file_service._active_readers == 0
    finally:
        file_service.store.fail(held.file_ref, held.transfer_id, "test cleanup")


@pytest.mark.asyncio
async def test_data_uri_validation_limits_and_anti_dos(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    # 1. max_file_mib=1 (< MAX_DATA_URI_BYTES=2 MiB)：必须诚实报 1 MiB 配置上限，不谎报 2 MiB。
    file_service_1m = make_file_service(max_file_mib=1)
    payload_over_1m = base64.b64encode(b"y" * (1024 * 1024 + 16)).decode()
    with pytest.raises(ValueError, match=r"文件超过单文件上限（1 MiB）") as exc_1m:
        await agent_files.resolve_inbound_files(
            service, "chat_1", [f"data:application/octet-stream;base64,{payload_over_1m}"]
        )
    assert "2 MiB" not in str(exc_1m.value)
    assert file_service_1m.store.list("chat_1") == []

    # 2. max_file_mib=10 (> MAX_DATA_URI_BYTES=2 MiB)：真正命中 2 MiB data URI 专用上限。
    file_service_10m = make_file_service(max_file_mib=10)
    payload_over_2m = base64.b64encode(b"z" * (agent_files.MAX_DATA_URI_BYTES + 16)).decode()
    with pytest.raises(ValueError, match=r"data URI 超过上限（2 MiB），请改用工作目录路径或公开 HTTP\(S\) 链接"):
        await agent_files.resolve_inbound_files(
            service, "chat_1", [f"data:application/octet-stream;base64,{payload_over_2m}"]
        )

    # 3. 单次调用多条合法 data URI（2 × 1.5 MiB）累计超过 2 MiB 总上限：拒绝且回滚首条已登记文件。
    payload_1_5m = base64.b64encode(b"m" * (1536 * 1024)).decode()
    uri_1_5m = f"data:application/octet-stream;name=part.bin;base64,{payload_1_5m}"
    with pytest.raises(ValueError, match=r"单次传话的 data URI 总大小超过上限（2 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", [uri_1_5m, uri_1_5m])
    assert file_service_10m.store.list("chat_1") == []

    # 4. base64=false、无 base64、超长头部均必须拒绝。
    with pytest.raises(ValueError, match="data URI 只支持 base64 编码"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["data:text/plain;base64=false,aGVsbG8="])
    with pytest.raises(ValueError, match="data URI 只支持 base64 编码"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["data:text/plain,not-base64"])
    with pytest.raises(ValueError, match="data URI 格式无效"):
        await agent_files.resolve_inbound_files(
            service, "chat_1", ["data:text/plain;name=" + ("a" * 2048) + ";base64,YQ=="]
        )

    # 5. 前置/尾随巨型空白与 split 放大载荷在 strip/partition/split 之前即被 O(1) 拒绝。
    trailing_spaces = "data:text/plain;base64,YQ==" + (" " * 3_200_000)
    with pytest.raises(ValueError, match=r"data URI 超过上限（2 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", [trailing_spaces])
    leading_spaces = (" " * 3_200_000) + "data:text/plain;base64,YQ=="
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", [leading_spaces])
    huge_spaces = "data:text/plain;base64," + (" " * 5_000_000) + "YQ=="
    with pytest.raises(ValueError, match=r"data URI 超过上限（2 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", [huge_spaces])
    split_bomb = "data:text/plain;base64," + ("ab " * 1_500_000)
    with pytest.raises(ValueError, match=r"data URI 超过上限（2 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", [split_bomb])


@pytest.mark.asyncio
async def test_partial_batch_failure_discards_files_across_all_platforms(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    file_service = make_file_service()

    async def failing_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        raise RuntimeError("下载中断")
        yield b""  # pragma: no cover

    monkeypatch.setattr(agent_files, "download_chunks", failing_download_chunks)
    first_uri = f"data:text/plain;name=first.txt;base64,{base64.b64encode(b'first-bytes').decode()}"

    with pytest.raises(RuntimeError, match="下载中断"):
        await agent_files.resolve_inbound_files(
            _service(tmp_path), "chat_1", [first_uri, "https://example.com/second.bin"]
        )
    # 整批未交接：已登记的 first.txt 必须被清理，目标会话不留孤儿。
    assert file_service.store.list("chat_1") == []


@pytest.mark.asyncio
async def test_cancellation_rollback_propagation_and_deferred_daemon_cleanup(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()

    # 1. 模拟 disk_call(store.finish) 已提交 ready 后抛出 CancelledError：必须立即移除刚提交的 local 原件。
    file_service = make_file_service()
    real_disk_call = agent_files.disk_call
    committed_refs: List[str] = []

    async def cancel_after_finish(func: Any, *args: Any, **kwargs: Any) -> Any:
        result = await real_disk_call(func, *args, **kwargs)
        if func == file_service.store.finish:
            committed_refs.append(result.file_ref)
            raise asyncio.CancelledError()
        return result

    monkeypatch.setattr(agent_files, "disk_call", cancel_after_finish)
    data_uri = f"data:text/plain;name=orphan.txt;base64,{base64.b64encode(b'orphan-bytes').decode()}"
    with pytest.raises(asyncio.CancelledError):
        await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", [data_uri])
    assert len(committed_refs) == 1
    assert file_service.store.list("chat_1") == []
    assert not file_service.store.path(committed_refs[0]).exists()

    # 2. 原生 asyncio 取消打断正常异常回滚时：必须先完成清理，再传播 CancelledError（不吞取消）。
    monkeypatch.setattr(agent_files, "disk_call", real_disk_call)
    file_service2 = make_file_service()
    first_started = asyncio.Event()
    real_remove = file_service2.store.remove

    def slow_remove(file_ref: str, *, cache_only: bool = False) -> None:
        loop.call_soon_threadsafe(first_started.set)
        time.sleep(0.05)
        real_remove(file_ref, cache_only=cache_only)

    monkeypatch.setattr(file_service2.store, "remove", slow_remove)
    second_bad_uri = "data:text/plain,not-base64"
    task = asyncio.create_task(
        agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", [data_uri, second_bad_uri])
    )
    await asyncio.wait_for(first_started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled() is True
    assert file_service2.store.list("chat_1") == []

    # 3. anyio.CancelScope 下：清理零高频自旋，且即便回滚中 get_file_service() 抛 OSError 也不得漏掉取消。
    file_service3 = make_file_service()
    shield_calls = 0
    real_shield = agent_files.asyncio.shield

    def counting_shield(arg: Any) -> Any:
        nonlocal shield_calls
        shield_calls += 1
        return real_shield(arg)

    monkeypatch.setattr(agent_files.asyncio, "shield", counting_shield)
    refs3 = []
    for idx in range(2):
        a = file_service3.store.begin_upload("chat_1", f"anyio_{idx}.txt")
        file_service3.store.append(a.file_ref, a.transfer_id, b"data")
        file_service3.store.finish(a.file_ref, a.transfer_id)
        refs3.append(a.file_ref)

    real_remove3 = file_service3.store.remove

    def slow_remove3(file_ref: str, *, cache_only: bool = False) -> None:
        time.sleep(0.04)
        real_remove3(file_ref, cache_only=cache_only)

    monkeypatch.setattr(file_service3.store, "remove", slow_remove3)
    after_ran = False
    with anyio.CancelScope() as scope:
        scope.cancel()
        await agent_files.discard_registered_files(refs3)
        after_ran = True
    assert scope.cancelled_caught is True
    assert after_ran is False
    # 屏蔽期间不得触发数百次高频重派（外层 _run_shielded 仅 1 次 shield，内部 3 次 disk_call 各 1 次）。
    assert shield_calls <= 6
    assert file_service3.store.list("chat_1") == []

    # 首次 get_file_service() 途中被 anyio 取消时，同样零高频自旋并传播取消。
    shield_calls = 0
    init_started = asyncio.Event()
    orig_get_fs = agent_files.get_file_service

    def slow_get_fs() -> FileService:
        loop.call_soon_threadsafe(init_started.set)
        time.sleep(0.05)
        return orig_get_fs()

    monkeypatch.setattr(agent_files, "get_file_service", slow_get_fs)
    scope_init = anyio.CancelScope()

    async def _cancel_after_start() -> None:
        await asyncio.wait_for(init_started.wait(), timeout=5)
        scope_init.cancel()

    canceller = asyncio.create_task(_cancel_after_start())
    try:
        with scope_init:
            await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", [data_uri])
    finally:
        await canceller
    assert scope_init.cancelled_caught is True
    assert shield_calls <= 4

    # 第一条成功、第二条失败进入回滚时：沿用登记时持有的 FileStore，即使 get_file_service 之后抛错也能立刻删净附件且不漏掉取消。
    file_service_err = make_file_service()
    get_fs_count = 0

    def fail_after_first_get_fs() -> FileService:
        nonlocal get_fs_count
        get_fs_count += 1
        if get_fs_count == 1:
            return file_service_err
        raise OSError("rollback db unavailable")

    monkeypatch.setattr(agent_files, "get_file_service", fail_after_first_get_fs)
    real_discard = agent_files.discard_registered_files
    with anyio.CancelScope() as scope_rb:

        async def cancel_before_discard(file_refs: Sequence[str], *, store: Any = None) -> None:
            scope_rb.cancel()
            await real_discard(file_refs, store=store)

        monkeypatch.setattr(agent_files, "discard_registered_files", cancel_before_discard)
        await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", [data_uri, second_bad_uri])
    assert scope_rb.cancelled_caught is True
    assert get_fs_count == 1
    assert file_service_err.store.list("chat_1") == []
    monkeypatch.setattr(agent_files, "discard_registered_files", real_discard)

    # 无 store 直接调用 discard_registered_files 时，get_file_service 暂时抛 OSError：既传播取消又入队，恢复后删净。
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_INITIAL_DELAY", 0.01)
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_MAX_DELAY", 0.02)
    file_service_late = make_file_service()
    late_asset = file_service_late.store.begin_upload("chat_1", "late.txt")
    file_service_late.store.append(late_asset.file_ref, late_asset.transfer_id, b"late-bytes")
    file_service_late.store.finish(late_asset.file_ref, late_asset.transfer_id)
    late_calls = 0

    def flaky_get_fs() -> FileService:
        nonlocal late_calls
        late_calls += 1
        if late_calls == 1:
            raise OSError("temporary get_file_service outage")
        if late_calls == 2:
            raise FileNotFoundError("temporary data dir missing")
        return file_service_late

    monkeypatch.setattr(agent_files, "get_file_service", flaky_get_fs)
    with anyio.CancelScope() as scope_late:
        scope_late.cancel()
        await agent_files.discard_registered_files([late_asset.file_ref])
    assert scope_late.cancelled_caught is True
    assert await asyncio.to_thread(agent_files._wait_deferred_removals, 5.0) is True
    assert late_calls == 3
    assert file_service_late.store.list("chat_1") == []
    monkeypatch.setattr(agent_files.asyncio, "shield", real_shield)

    # 4. 短重试遇 FileBusyError -> OSError，入队后连续 6 次 OSError 再恢复，且不依赖原事件循环仍能删净原件。
    monkeypatch.setattr(agent_files, "_INLINE_BUSY_RETRY_DELAYS", (0.01,))
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_INITIAL_DELAY", 0.01)
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_MAX_DELAY", 0.02)
    file_service4 = make_file_service()
    busy_asset = file_service4.store.begin_upload("chat_1", "busy.txt")
    file_service4.store.append(busy_asset.file_ref, busy_asset.transfer_id, b"busy-bytes")
    file_service4.store.finish(busy_asset.file_ref, busy_asset.transfer_id)
    with Session(file_service4.store.engine) as session:
        row = session.get(FileAsset, busy_asset.file_ref)
        assert row is not None
        row.open_readers = 1
        session.add(row)
        session.commit()

    real_remove4 = file_service4.store.remove
    flaky_calls = 0

    def flaky_remove(file_ref: str, *, cache_only: bool = False) -> None:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls == 1:
            raise FileBusyError("reader active")
        if flaky_calls <= 8:
            raise OSError("temporary disk lock")
        real_remove4(file_ref, cache_only=cache_only)

    monkeypatch.setattr(file_service4.store, "remove", flaky_remove)
    await agent_files.discard_registered_files([busy_asset.file_ref])
    assert busy_asset.file_ref in agent_files._deferred_removals

    # 释放读租约后，守护线程在经历连续 6+ 次 OSError 后仍保留记录，恢复即彻底删净原件与磁盘文件。
    with Session(file_service4.store.engine) as session:
        row = session.get(FileAsset, busy_asset.file_ref)
        assert row is not None
        row.open_readers = 0
        session.add(row)
        session.commit()
    drained = await asyncio.to_thread(agent_files._wait_deferred_removals, 5.0)
    assert drained is True
    assert flaky_calls >= 9
    assert file_service4.store.list("chat_1") == []
    assert not file_service4.store.path(busy_asset.file_ref).exists()

    # 5. 上传未 finish 时 store.fail() 连续抛 OSError，transfer_id 保留在延迟记录中，恢复后先 fail 释放槽位再 remove。
    file_service5 = make_file_service(max_concurrent_transfers=1)
    aborted_asset = file_service5.store.begin_upload("chat_1", "aborted.bin")
    real_fail5 = file_service5.store.fail
    fail_attempts = 0

    def flaky_fail(file_ref: str, transfer_id: str, error: str) -> None:
        nonlocal fail_attempts
        fail_attempts += 1
        if fail_attempts in (1, 3):
            raise FileNotFoundError("temporary partial dir missing")
        if fail_attempts == 2:
            raise OSError("transient fail error")
        real_fail5(file_ref, transfer_id, error)

    monkeypatch.setattr(file_service5.store, "fail", flaky_fail)
    await agent_files._abort_upload(file_service5.store, aborted_asset.file_ref, aborted_asset.transfer_id, "test")
    assert await asyncio.to_thread(agent_files._wait_deferred_removals, 5.0) is True
    assert fail_attempts == 4
    assert file_service5.store.list("chat_1") == []
    # 传输槽位已释放：可立刻发起新的上传。
    next_asset = file_service5.store.begin_upload("chat_1", "next.bin")
    file_service5.store.fail(next_asset.file_ref, next_asset.transfer_id, "cleanup")

    # 6. 新条目入队不得打断已在退避中的旧条目的重试间隔。
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(agent_files, "_DEFERRED_REMOVE_MAX_DELAY", 0.4)
    file_service6 = make_file_service()
    old_asset = file_service6.store.begin_upload("chat_1", "old.txt")
    file_service6.store.append(old_asset.file_ref, old_asset.transfer_id, b"old")
    file_service6.store.finish(old_asset.file_ref, old_asset.transfer_id)
    old_calls = 0
    real_remove6 = file_service6.store.remove

    def counting_busy_remove(file_ref: str, *, cache_only: bool = False) -> None:
        nonlocal old_calls
        if file_ref == old_asset.file_ref:
            old_calls += 1
            if old_calls <= 2:
                raise FileBusyError("still busy")
        real_remove6(file_ref, cache_only=cache_only)

    monkeypatch.setattr(file_service6.store, "remove", counting_busy_remove)
    agent_files._schedule_deferred_removal(file_service6.store, old_asset.file_ref)
    # 等旧条目至少尝试一次进入退避后，连续注入 5 条新记录，旧条目不应被立即反复重扫。
    await asyncio.sleep(0.08)
    calls_before_burst = old_calls
    for idx in range(5):
        fresh = file_service6.store.begin_upload("chat_1", f"fresh_{idx}.txt")
        file_service6.store.append(fresh.file_ref, fresh.transfer_id, b"x")
        file_service6.store.finish(fresh.file_ref, fresh.transfer_id)
        agent_files._schedule_deferred_removal(file_service6.store, fresh.file_ref)
        await asyncio.sleep(0.005)
    assert old_calls <= calls_before_burst + 1
    assert await asyncio.to_thread(agent_files._wait_deferred_removals, 5.0) is True
    assert file_service6.store.list("chat_1") == []


@requires_handle_ownership
@pytest.mark.asyncio
async def test_workspace_symlink_inside_workspace_and_deleted_suffix_name(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "real.txt").write_bytes(b"inner-bytes")
    (workspace / "alias.txt").symlink_to(workspace / "real.txt")
    (workspace / "report (deleted)").write_bytes(b"inside-bytes")
    (tmp_path / "report").write_bytes(b"outside-bytes")
    (workspace / "report").symlink_to(tmp_path / "report")
    file_service = make_file_service()

    # 打开普通文件后必须恢复为阻塞模式，且使用句柄对应的真实文件名 opened.name。
    handle, opened_name, _ = agent_files._open_verified_workspace_file(_service(workspace), "alias.txt", 1024)
    try:
        assert opened_name == "real.txt"
        assert os.get_blocking(handle.fileno()) is True
    finally:
        handle.close()

    registered = await agent_files.resolve_inbound_files(
        _service(workspace), "chat_1", ["alias.txt", "report (deleted)"]
    )
    assert [item["name"] for item in registered] == ["real.txt", "report (deleted)"]
    assert file_service.store.path(registered[0]["file_ref"]).read_bytes() == b"inner-bytes"
    assert file_service.store.path(registered[1]["file_ref"]).read_bytes() == b"inside-bytes"


@pytest.mark.asyncio
async def test_rejects_when_handle_ownership_cannot_be_confirmed_and_on_simulated_win32(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(b"payload")
    file_service = make_file_service()
    service = _service(workspace)

    # 非 Linux / _opened_path 返回 None 时统一报无法按句柄确认归属。
    monkeypatch.setattr(agent_files, "_opened_path", lambda fd: None)
    with pytest.raises(ValueError, match="无法按句柄确认回传文件归属"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["a.txt"])
    assert file_service.store.list("chat_1") == []

    # 模拟 win32：不碰 O_NONBLOCK；越界路径仍先按越界拒绝，工作区内文件报无法按句柄确认。
    monkeypatch.setattr(agent_files.sys, "platform", "win32")
    with pytest.raises(ValueError, match="回传文件必须位于当前 Agent 工作目录内"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["../outside.txt"])
    with pytest.raises(ValueError, match="无法按句柄确认回传文件归属"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["a.txt"])
    assert file_service.store.list("chat_1") == []


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "mkfifo"), reason="当前平台不支持 mkfifo")
@pytest.mark.asyncio
async def test_workspace_fifo_is_rejected_without_blocking(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows 不支持 mkfifo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    os.mkfifo(workspace / "pipe")
    file_service = make_file_service()

    # S_ISREG 校验在 _opened_path 之前执行，Linux 与 macOS 均直接拒收非普通文件且不阻塞。
    with pytest.raises(ValueError, match="回传目标不是普通文件"):
        await asyncio.wait_for(
            agent_files.resolve_inbound_files(_service(workspace), "chat_1", ["pipe"]),
            timeout=10,
        )
    assert file_service.store.list("chat_1") == []


def test_opened_path_reports_handle_target_through_symlink_without_post_resolve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if not _PROC_FD_AVAILABLE:
        pytest.skip("当前平台没有 /proc/self/fd")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    expected_outside = outside.resolve()
    expected_workspace = workspace.resolve()
    link = workspace / "link.txt"
    link.symlink_to(outside)

    # _opened_path 内禁止在身份核验后对路径字符串二次调用 Path.resolve()。
    def forbid_resolve(self: Path, strict: bool = False) -> Path:
        raise AssertionError("禁止在 _opened_path 内二次调用 Path.resolve()")

    with open(link, "rb") as handle:
        monkeypatch.setattr(Path, "resolve", forbid_resolve)
        opened = agent_files._opened_path(handle.fileno())

    assert opened is not None
    assert opened == expected_outside
    assert not opened.is_relative_to(expected_workspace)


@pytest.mark.asyncio
async def test_resolve_inbound_files_rejects_workspace_escape_across_platforms(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret")
    make_file_service()
    service = _service(workspace)

    with pytest.raises(ValueError, match="回传文件必须位于当前 Agent 工作目录内"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["../secret.txt"])
    with pytest.raises(ValueError, match="回传文件必须位于当前 Agent 工作目录内"):
        await agent_files.resolve_inbound_files(service, "chat_1", [str(outside)])
    try:
        (workspace / "escape.txt").symlink_to(outside)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="回传文件必须位于当前 Agent 工作目录内"):
            await agent_files.resolve_inbound_files(service, "chat_1", ["escape.txt"])


@requires_handle_ownership
@pytest.mark.asyncio
async def test_workspace_file_enforces_size_empty_and_missing_limits(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "big.bin").write_bytes(b"x" * (1024 * 1024 + 1))
    (workspace / "empty.txt").write_bytes(b"")
    file_service = make_file_service(max_file_mib=1)
    service = _service(workspace)

    with pytest.raises(ValueError, match=r"文件超过单文件上限（1 MiB）"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["big.bin"])
    with pytest.raises(ValueError, match="回传文件的内容为空"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["empty.txt"])
    with pytest.raises(FileNotFoundError):
        await agent_files.resolve_inbound_files(service, "chat_1", ["missing.txt"])
    assert file_service.store.list("chat_1") == []


@pytest.mark.asyncio
async def test_resolve_inbound_files_enforces_argument_shape_and_feature_toggle(
    make_file_service: FileServiceFactory,
    tmp_path: Path,
) -> None:
    file_service = make_file_service()
    service = _service(tmp_path)

    with pytest.raises(ValueError, match="单次传话最多登记"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["a.txt"] * (agent_files.MAX_INBOUND_FILES + 1))
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", "a.txt")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", {"a.txt": 1})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["  "])
    assert file_service.store.list("chat_1") == []
    assert await agent_files.resolve_inbound_files(service, "chat_1", []) == []

    make_file_service(enabled=False)
    with pytest.raises(PermissionError, match="文件功能已关闭"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["data:text/plain;base64,YQ=="])


@pytest.mark.asyncio
async def test_provider_schema_and_file_only_invoke_contract(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    file_service = make_file_service()
    service = _service(tmp_path)
    provider = AgentToolProvider(service)

    chat_tools = await provider.list_tools(ToolAvailabilityContext(session_id="chat_1"))
    chat_talk = next(t for t in chat_tools if t.name == "agent_talk")
    assert chat_talk.parameters_schema is not None
    assert "files" not in chat_talk.parameters_schema["properties"]
    assert "双向图文与文件" not in chat_talk.description
    assert "回传文件" not in chat_talk.description

    agent_tools = await provider.list_tools(ToolAvailabilityContext(session_id="__maibot_agent__"))
    agent_talk = next(t for t in agent_tools if t.name == "agent_talk")
    assert agent_talk.parameters_schema is not None
    assert "files" in agent_talk.parameters_schema["properties"]
    assert agent_talk.parameters_schema["required"] == []

    tasks: List[Dict[str, Any]] = []

    class _FakeRuntime:
        def enqueue_internal_task(
            self, *, source_kind: str, text: str, reason: str, images: List[Any]
        ) -> Dict[str, Any]:
            tasks.append({"source_kind": source_kind, "text": text, "reason": reason, "images": images})
            return {"queued": True}

    async def fake_get_chat(session_id: str) -> Any:
        return _FakeRuntime()

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", fake_get_chat)
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))
    monkeypatch.setattr(agent_messaging.chat_manager, "get_session_name", lambda session_id: "私聊测试", raising=False)

    # 省略 text 仅传 files 时，AgentToolProvider.invoke 不得因 args["text"] 报 KeyError。
    data_uri = f"data:application/zip;name=out.zip;base64,{base64.b64encode(b'zip-bytes').decode()}"
    res = await provider.invoke(
        ToolInvocation("agent_talk", {"target": "chat_1", "files": [data_uri]}),
        ToolExecutionContext(session_id="__maibot_agent__"),
    )
    assert res.success is True
    assert res.structured_content is not None
    assert len(res.structured_content["files"]) == 1
    assert res.structured_content["files"][0]["name"] == "out.zip"
    relay_text = tasks[0]["text"]
    assert "附件（已登记，尚未发送到当前聊天）" in relay_text
    assert "群里" not in relay_text
    assert "files_send" in relay_text
    assert "不要声称附件已发送" in relay_text
    assert len(file_service.store.list("chat_1")) == 1

    # 空正文 + 空列表必须拒收，普通聊天强传 files 必须被权限拦截。
    empty_res = await provider.invoke(
        ToolInvocation("agent_talk", {"target": "chat_1", "files": []}),
        ToolExecutionContext(session_id="__maibot_agent__"),
    )
    assert empty_res.success is False
    assert "传话内容不能为空" in empty_res.error_message

    chat_res = await provider.invoke(
        ToolInvocation("agent_talk", {"text": "你好", "files": ["out.zip"]}),
        ToolExecutionContext(session_id="chat_1"),
    )
    assert chat_res.success is False
    assert "files 只能由外部 Agent 回传到聊天" in chat_res.error_message

    # HTTP ClientResponseError 在 provider.invoke 中必须脱敏返回，且回执不得包含带签名的原始 URL。
    async def err_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        req_info = RequestInfo(URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url))
        raise ClientResponseError(req_info, (), status=500, message="Server Error")
        yield b""  # pragma: no cover

    monkeypatch.setattr(agent_files, "download_chunks", err_chunks)
    err_res = await provider.invoke(
        ToolInvocation(
            "agent_talk",
            {"target": "chat_1", "files": ["https://example.com/500.bin?token=super-secret-token"]},
        ),
        ToolExecutionContext(session_id="__maibot_agent__"),
    )
    assert err_res.success is False
    assert "外部附件下载失败：ClientResponseError" in err_res.error_message
    assert "super-secret-token" not in err_res.error_message
    assert "https://example.com/500.bin" not in err_res.error_message


@pytest.mark.asyncio
async def test_tell_checks_runtime_before_registering_and_cleans_on_enqueue_error(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    file_service = make_file_service()
    data_uri = f"data:application/zip;name=out.zip;base64,{base64.b64encode(b'zip-bytes').decode()}"
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))

    # 1. 目标会话拒绝创建运行实例时，不得先触发任何附件登记。
    resolve_called = False
    real_resolve = agent_files.resolve_inbound_files

    async def spy_resolve(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        nonlocal resolve_called
        resolve_called = True
        return await real_resolve(*args, **kwargs)

    async def failing_get_chat(session_id: str) -> Any:
        raise RuntimeError("无法创建聊天运行实例")

    monkeypatch.setattr(agent_files, "resolve_inbound_files", spy_resolve)
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", failing_get_chat)
    with pytest.raises(RuntimeError, match="无法创建聊天运行实例"):
        await agent_messaging.tell(_service(tmp_path), "__maibot_agent__", "", "chat_1", [], [data_uri])
    assert resolve_called is False
    assert file_service.store.list("chat_1") == []

    # 2. 运行实例就绪但入队抛错时，必须清理本次已登记附件并原样抛错。
    class _FailingRuntime:
        def enqueue_internal_task(self, **kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError("入队失败")

    async def ok_get_chat(session_id: str) -> Any:
        return _FailingRuntime()

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", ok_get_chat)
    with pytest.raises(RuntimeError, match="入队失败"):
        await agent_messaging.tell(_service(tmp_path), "__maibot_agent__", "", "chat_1", [], [data_uri])
    assert resolve_called is True
    assert file_service.store.list("chat_1") == []


@pytest.mark.asyncio
async def test_tell_rejects_files_from_chat_caller(
    make_file_service: FileServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    make_file_service()
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))

    with pytest.raises(PermissionError, match="files 只能由外部 Agent 回传到聊天"):
        await agent_messaging.tell(_service(tmp_path), "chat_1", "你好", "", [], ["out.zip"])
