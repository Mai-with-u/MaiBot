"""外部 Agent 回传文件登记测试：工作目录、data URI、公开 HTTP(S) 与各项安全边界。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Sequence, Tuple, cast

import asyncio
import base64
import os

import pytest

from src.agent import files as agent_files
from src.agent import messaging as agent_messaging
from src.agent.service import AgentService

_PROC_FD_AVAILABLE = os.path.isdir("/proc/self/fd")
requires_handle_ownership = pytest.mark.skipif(
    not _PROC_FD_AVAILABLE,
    reason="工作目录路径按句柄确认归属，需要 /proc/self/fd",
)


class _FakeAsset:
    def __init__(self, file_ref: str, name: str, mime_type: str, size: int) -> None:
        self.file_ref = file_ref
        self.name = name
        self.mime_type = mime_type
        self.size = size


class _FakeFileService:
    def __init__(self, *, enabled: bool = True, max_file_mib: int = 1, reader_slots: int = 4) -> None:
        self.removed: List[str] = []
        self.store = SimpleNamespace(
            config=SimpleNamespace(
                max_file_mib=max_file_mib,
                transfer_timeout=30,
                trusted_download_origins=["https://trusted.example.com"],
            ),
            remove=self._remove,
        )
        self._enabled = enabled
        self.reader_slots = reader_slots
        self.active_readers = 0
        self.acquire_calls = 0
        self.release_calls = 0
        self.created: List[Dict[str, Any]] = []

    def _remove(self, file_ref: str) -> None:
        self.removed.append(file_ref)

    def require_enabled(self) -> None:
        if not self._enabled:
            raise PermissionError("文件功能已关闭")

    def acquire_read(self) -> bool:
        self.acquire_calls += 1
        if self.active_readers >= self.reader_slots:
            return False
        self.active_readers += 1
        return True

    def release_read(self) -> None:
        if self.active_readers <= 0:
            raise RuntimeError("文件读取名额重复释放")
        self.active_readers -= 1
        self.release_calls += 1

    async def create(
        self,
        session_id: str,
        name: str,
        content: bytes,
        mime_type: str = "application/octet-stream",
    ) -> _FakeAsset:
        if len(content) > self.store.config.max_file_mib * 1024**2:
            raise ValueError("文件超过单文件上限")
        asset = _FakeAsset(f"ref{len(self.created)}", name, mime_type, len(content))
        self.created.append({"session_id": session_id, "name": name, "content": content, "mime_type": mime_type})
        return asset


def _service(workspace: Path) -> AgentService:
    """只提供被测代码用到的属性，用 cast 满足类型检查。"""
    return cast(
        AgentService,
        SimpleNamespace(
            agent_id="__maibot_agent__",
            name="Muse",
            relay_tool="agent_talk",
            relay_kind="agent_relay",
            workspace=workspace,
            require_agent=lambda: SimpleNamespace(),
        ),
    )


def _patch_file_service(monkeypatch: pytest.MonkeyPatch, fake: _FakeFileService) -> _FakeFileService:
    monkeypatch.setattr(agent_files, "get_file_service", lambda: fake)
    return fake


@requires_handle_ownership
@pytest.mark.asyncio
async def test_resolve_inbound_files_registers_workspace_data_uri_and_http(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "report.txt").write_bytes(b"hello workspace")
    fake = _patch_file_service(monkeypatch, _FakeFileService())
    calls: List[Tuple[str, Sequence[str], int]] = []

    async def fake_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        # 下载开始前必须已经拿到与现有文件传输共用的并发名额。
        assert fake.active_readers == 1
        calls.append((url, list(trusted_origins), timeout))
        yield b"pdf-"
        yield b"bytes"

    monkeypatch.setattr(agent_files, "download_chunks", fake_download_chunks)

    payload = base64.b64encode(b"inline-bytes").decode()
    registered = await agent_files.resolve_inbound_files(
        _service(tmp_path),
        "chat_1",
        [
            " report.txt ",
            f"data:text/plain;name=note.txt;base64,{payload}",
            "https://example.com/manual.pdf",
        ],
    )

    assert [item["name"] for item in registered] == ["report.txt", "note.txt", "manual.pdf"]
    assert [item["size"] for item in registered] == [15, 12, 9]
    assert registered[0]["mime_type"] == "text/plain"
    assert registered[2]["mime_type"] == "application/pdf"
    assert [entry["session_id"] for entry in fake.created] == ["chat_1"] * 3
    assert fake.created[1]["content"] == b"inline-bytes"
    # 下载必须走文件服务自带的逐跳来源校验与 DNS 校验通道，并沿用配置的受信任来源与超时。
    assert calls == [("https://example.com/manual.pdf", ["https://trusted.example.com"], 30)]
    # 名额用完即释放，不影响后续登记与其他传输。
    assert (fake.acquire_calls, fake.release_calls, fake.active_readers) == (1, 1, 0)


@pytest.mark.asyncio
async def test_http_download_requires_shared_transfer_slot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake = _patch_file_service(monkeypatch, _FakeFileService(reader_slots=0))
    started: List[str] = []

    async def fake_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        started.append(url)
        yield b"x"

    monkeypatch.setattr(agent_files, "download_chunks", fake_download_chunks)

    with pytest.raises(RuntimeError, match="文件传输并发数已满"):
        await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", ["https://example.com/a.bin"])
    # 名额不可用时不得启动任何网络传输。
    assert started == []
    assert (fake.acquire_calls, fake.release_calls, fake.active_readers) == (1, 0, 0)


@pytest.mark.asyncio
async def test_http_download_releases_slot_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    async def failing_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        yield b"partial"
        raise RuntimeError("下载中断")

    monkeypatch.setattr(agent_files, "download_chunks", failing_download_chunks)

    with pytest.raises(RuntimeError, match="下载中断"):
        await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", ["https://example.com/a.bin"])
    # 失败路径同样要释放名额。
    assert (fake.acquire_calls, fake.release_calls, fake.active_readers) == (1, 1, 0)


@requires_handle_ownership
@pytest.mark.asyncio
async def test_partial_batch_failure_discards_files_registered_in_this_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "first.txt").write_bytes(b"first-bytes")
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    async def failing_download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncIterator[bytes]:
        raise RuntimeError("下载中断")
        yield b""  # pragma: no cover - 仅用于满足异步生成器签名

    monkeypatch.setattr(agent_files, "download_chunks", failing_download_chunks)

    with pytest.raises(RuntimeError, match="下载中断"):
        await agent_files.resolve_inbound_files(
            _service(tmp_path), "chat_1", ["first.txt", "https://example.com/second.bin"]
        )

    # 前一个文件已登记但整批未交接，必须清理，拒绝在目标会话留下孤儿原件。
    assert [entry["name"] for entry in fake.created] == ["first.txt"]
    assert fake.removed == ["ref0"]


@requires_handle_ownership
@pytest.mark.asyncio
async def test_workspace_symlink_inside_workspace_still_allowed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "real.txt").write_bytes(b"inner-bytes")
    (workspace / "alias.txt").symlink_to(workspace / "real.txt")
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    registered = await agent_files.resolve_inbound_files(_service(workspace), "chat_1", ["alias.txt"])

    # 文件名沿用解析后的真实文件名（与改动前一致），内容取自符号链接目标。
    assert registered[0]["name"] == "real.txt"
    assert fake.created[0]["content"] == b"inner-bytes"


@requires_handle_ownership
@pytest.mark.asyncio
async def test_legitimate_name_with_deleted_suffix_is_not_rewritten(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inside = workspace / "report (deleted)"
    inside.write_bytes(b"inside-bytes")
    # 同目录下另有指向工作区外的同名截断文件：归属判定不能靠裁剪字符串后缀来做。
    (tmp_path / "report").write_bytes(b"outside-bytes")
    (workspace / "report").symlink_to(tmp_path / "report")
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    registered = await agent_files.resolve_inbound_files(_service(workspace), "chat_1", ["report (deleted)"])

    assert registered[0]["name"] == "report (deleted)"
    assert fake.created[0]["content"] == b"inside-bytes"


@pytest.mark.asyncio
async def test_rejects_when_handle_ownership_cannot_be_confirmed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "a.txt").write_bytes(b"payload")
    fake = _patch_file_service(monkeypatch, _FakeFileService())
    monkeypatch.setattr(agent_files, "_opened_path", lambda fd: None)

    with pytest.raises(ValueError, match="无法按句柄确认回传文件归属"):
        await agent_files.resolve_inbound_files(_service(tmp_path), "chat_1", ["a.txt"])
    # 无法按句柄确认归属时不得读取，也不得登记。
    assert fake.created == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="当前平台不支持 mkfifo")
@pytest.mark.asyncio
async def test_workspace_fifo_is_rejected_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    os.mkfifo(workspace / "pipe")
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    with pytest.raises(ValueError, match="回传目标不是普通文件"):
        # 非阻塞打开后由 fstat 拒绝；若仍会阻塞，这里会超时而不是挂住整条测试。
        await asyncio.wait_for(
            agent_files.resolve_inbound_files(_service(workspace), "chat_1", ["pipe"]),
            timeout=10,
        )
    assert fake.created == []


def test_opened_path_reports_handle_target_through_symlink(tmp_path: Path) -> None:
    if not _PROC_FD_AVAILABLE:
        pytest.skip("当前平台没有 /proc/self/fd")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    link = workspace / "link.txt"
    link.symlink_to(outside)

    with open(link, "rb") as handle:
        opened = agent_files._opened_path(handle.fileno())

    # 能力可用时必须真的拿到句柄目标，不能因为被测函数返回 None 而静默跳过。
    assert opened is not None
    # 校验必须基于句柄实际指向的对象，而不是请求的路径名。
    assert not opened.is_relative_to(workspace.resolve())


@pytest.mark.asyncio
async def test_resolve_inbound_files_rejects_workspace_escape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret")
    (workspace / "escape.txt").symlink_to(outside)
    _patch_file_service(monkeypatch, _FakeFileService())
    service = _service(workspace)

    for reference in ("../secret.txt", str(outside), "escape.txt", "missing.txt"):
        with pytest.raises(
            (ValueError, FileNotFoundError),
            match="回传文件必须位于当前 Agent 工作目录内|工作目录中没有该文件|No such file or directory",
        ):
            await agent_files.resolve_inbound_files(service, "chat_1", [reference])


@pytest.mark.asyncio
async def test_resolve_inbound_files_enforces_limits_and_argument_shape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "big.bin").write_bytes(b"x" * (1024 * 1024 + 1))
    fake = _patch_file_service(monkeypatch, _FakeFileService(max_file_mib=1))
    service = _service(tmp_path)

    with pytest.raises(ValueError, match="文件超过单文件上限"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["big.bin"])
    oversized_payload = base64.b64encode(b"y" * (1024 * 1024 + 16)).decode()
    with pytest.raises(ValueError, match="data URI 超过上限"):
        await agent_files.resolve_inbound_files(
            service, "chat_1", [f"data:application/octet-stream;base64,{oversized_payload}"]
        )
    with pytest.raises(ValueError, match="data URI 只支持 base64 编码"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["data:text/plain,not-base64"])
    with pytest.raises(ValueError, match="单次传话最多登记"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["a.txt"] * (agent_files.MAX_INBOUND_FILES + 1))
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", "a.txt")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", {"a.txt": 1})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="files 必须是非空文件引用组成的列表"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["  "])
    assert fake.created == []
    assert await agent_files.resolve_inbound_files(service, "chat_1", []) == []

    _patch_file_service(monkeypatch, _FakeFileService(enabled=False))
    with pytest.raises(PermissionError, match="文件功能已关闭"):
        await agent_files.resolve_inbound_files(service, "chat_1", ["big.bin"])


@requires_handle_ownership
@pytest.mark.asyncio
async def test_tell_registers_files_without_sending_and_guides_files_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    (tmp_path / "out.zip").write_bytes(b"zip-bytes")
    fake = _patch_file_service(monkeypatch, _FakeFileService())
    tasks: List[Dict[str, Any]] = []

    class _FakeRuntime:
        def enqueue_internal_task(
            self, *, source_kind: str, text: str, reason: str, images: List[Any]
        ) -> Dict[str, Any]:
            tasks.append({"source_kind": source_kind, "text": text, "reason": reason, "images": images})
            return {"queued": True}

    async def fake_get_chat(session_id: str) -> Any:
        assert session_id == "chat_1"
        return _FakeRuntime()

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", fake_get_chat)
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))
    monkeypatch.setattr(agent_messaging.chat_manager, "get_session_name", lambda session_id: "测试群", raising=False)

    receipt = await agent_messaging.tell(_service(tmp_path), "__maibot_agent__", "", "chat_1", [], ["out.zip"])

    assert receipt["files"] == [{"file_ref": "ref0", "name": "out.zip", "mime_type": "application/zip", "size": 9}]
    assert fake.created[0]["session_id"] == "chat_1"
    assert fake.removed == []
    relay_text = tasks[0]["text"]
    assert "附件（已登记，尚未发送到群里）" in relay_text
    assert "ref0" in relay_text
    assert "files_send" in relay_text
    assert "不要声称附件已发送" in relay_text


@requires_handle_ownership
@pytest.mark.asyncio
async def test_tell_discards_registered_files_when_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    (tmp_path / "out.zip").write_bytes(b"zip-bytes")
    fake = _patch_file_service(monkeypatch, _FakeFileService())

    async def failing_get_chat(session_id: str) -> Any:
        raise RuntimeError("无法创建聊天运行实例")

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", failing_get_chat)
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))

    with pytest.raises(RuntimeError, match="无法创建聊天运行实例"):
        await agent_messaging.tell(_service(tmp_path), "__maibot_agent__", "", "chat_1", [], ["out.zip"])

    # 传话未入队即未交接：本次登记的附件必须清理，原样抛出原始错误。
    assert fake.removed == ["ref0"]


@pytest.mark.asyncio
async def test_tell_rejects_files_from_chat_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _patch_file_service(monkeypatch, _FakeFileService())
    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda session_id: SimpleNamespace(session_id=session_id))

    with pytest.raises(PermissionError, match="files 只能由外部 Agent 回传到聊天"):
        await agent_messaging.tell(_service(tmp_path), "chat_1", "你好", "", [], ["out.zip"])
