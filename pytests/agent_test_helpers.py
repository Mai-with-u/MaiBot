"""Agent 治理、权限、传输与会话控制测试共用桩和辅助函数。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio

import pytest

from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.agent.service import AgentService
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolProvider,
    ToolSpec,
)


class _FakeMCPServer:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.port = 41235

    async def start(self) -> Dict[str, Any]:
        return {
            "type": "http",
            "name": "maibot-agent",
            "url": "http://127.0.0.1:41235/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer test-secret-token"}],
        }

    async def close(self) -> None:
        return None


class _SequencedFakeACPConnection:
    """按模拟响应的到达次序分配接收序，开会话回调在返回响应之前执行。"""

    process = None
    _active_update_seq = 0
    _inbound_seq = 0

    def _received(self, result: Any, on_response: Optional[Callable[[int, Any], None]]) -> Tuple[Any, int]:
        self._inbound_seq += 1
        if on_response is not None:
            on_response(self._inbound_seq, result)
        return result, self._inbound_seq

    async def open_session_with_seq(
        self: Any, *args: Any, on_response: Optional[Callable[[int, Any], None]] = None, **kwargs: Any
    ) -> Tuple[Dict[str, Any], int]:
        return self._received(await self.open_session(*args, **kwargs), on_response)

    async def select_model_with_seq(
        self: Any, *args: Any, on_response: Optional[Callable[[int, Any], None]] = None, **kwargs: Any
    ) -> Tuple[Optional[Dict[str, Any]], int]:
        return self._received(await self.select_model(*args, **kwargs), on_response)

    async def request_with_seq(
        self: Any, *args: Any, on_response: Optional[Callable[[int, Any], None]] = None, **kwargs: Any
    ) -> Tuple[Any, int]:
        return self._received(await self.request(*args, **kwargs), on_response)


class _GovernanceFakeACPConnection(_SequencedFakeACPConnection):
    """支持权限回调、modes/configOptions 与挂载记录的假 ACP 连接。"""

    def __init__(
        self,
        update: Callable[[Dict[str, Any]], Awaitable[None]],
        *,
        capabilities: Optional[Dict[str, Any]] = None,
        session_payload: Optional[Dict[str, Any]] = None,
        prompt_handler: Optional[
            Callable[
                ["_GovernanceFakeACPConnection", str, List[Dict[str, Any]], asyncio.Event],
                Awaitable[Dict[str, Any]],
            ]
        ] = None,
    ) -> None:
        self.update = update
        self.permission_handler: Optional[Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None
        self.failure: Optional[Exception] = None
        self.capabilities = capabilities or {
            "mcpCapabilities": {"http": True},
            "promptCapabilities": {"image": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }
        self._session_payload = session_payload or {}
        self._prompt_handler = prompt_handler
        self._seq = 0
        self.mounts: List[Dict[str, Any]] = []
        self.mode_requests: List[Tuple[str, str]] = []
        self.config_requests: List[Dict[str, Any]] = []
        self.permission_outcomes: List[Dict[str, Any]] = []
        self._cancel_events: Dict[str, asyncio.Event] = {}

    async def initialize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.capabilities

    async def open_session(
        self,
        cwd: str,
        mount: Dict[str, Any],
        session_id: Optional[str],
        timeout: Optional[float],
        *,
        resume_method: str = "resume",
    ) -> Dict[str, Any]:
        _ = (cwd, timeout, resume_method)
        self.mounts.append(dict(mount))
        if session_id:
            return {"sessionId": session_id, **self._session_payload}
        self._seq += 1
        return {"sessionId": f"gov-sess-{self._seq}", **self._session_payload}

    async def select_model(self, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return None

    async def notify(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        if method == "session/cancel":
            ev = self._cancel_events.get(str(params["sessionId"]))
            if ev is not None:
                ev.set()

    async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        _ = timeout
        if method == "session/close":
            return {}
        if method == "session/set_mode":
            self.mode_requests.append((str(params["sessionId"]), str(params["modeId"])))
            return {}
        if method == "session/set_config_option":
            self.config_requests.append(dict(params))
            return {
                "configOptions": [
                    {
                        "id": params["configId"],
                        "name": "思考深度",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": str(params["value"]),
                        "options": [
                            {"value": "low", "name": "低"},
                            {"value": "high", "name": "高"},
                        ],
                    }
                ]
            }
        if method == "session/prompt":
            sid = str(params["sessionId"])
            prompt = list(params["prompt"])
            cancel_event = asyncio.Event()
            self._cancel_events[sid] = cancel_event
            try:
                if self._prompt_handler is not None:
                    return await self._prompt_handler(self, sid, prompt, cancel_event)
                return {"stopReason": "end_turn"}
            finally:
                self._cancel_events.pop(sid, None)
        raise AssertionError(f"Unexpected method: {method}")

    async def ask_permission(self, params: Dict[str, Any]) -> Dict[str, Any]:
        assert self.permission_handler is not None
        outcome = await self.permission_handler(params)
        self.permission_outcomes.append(outcome)
        return outcome

    async def close(self, timeout: float) -> None:
        _ = timeout


async def _wait_for_permission_waiters(agent: AcpAgent, expected: int = 1, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while len(agent._permission_waiters) < expected and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.005)


def _make_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: AgentConfig,
    *,
    chat_names: Optional[Dict[str, str]] = None,
) -> AgentService:
    service = AgentService(tmp_path)
    monkeypatch.setattr(AgentService, "config", property(lambda self: config))
    monkeypatch.setattr(service, "policy", lambda: "POLICY_V1")

    async def fake_context() -> str:
        return "CTX"

    monkeypatch.setattr(service, "context", fake_context)
    names = chat_names or {}
    monkeypatch.setattr(service, "resolve_chat_name", lambda cid: names.get(cid, ""))
    return service


class _EchoToolProvider(ToolProvider):
    provider_name = "echo_test"
    provider_type = "test"

    async def list_tools(self, context: Optional[ToolAvailabilityContext] = None) -> List[ToolSpec]:
        _ = context
        return [
            ToolSpec(
                name="ping_bridge",
                description="Echo ping for MCP stdio bridge test",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "delay": {"type": "number"},
                    },
                    "required": ["text"],
                },
            )
        ]

    async def invoke(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        _ = context
        delay = float(invocation.arguments.get("delay") or 0)
        if delay > 0:
            await asyncio.sleep(delay)
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=True,
            content=f"pong:{invocation.arguments.get('text', '')}",
        )

    async def close(self) -> None:
        return None
