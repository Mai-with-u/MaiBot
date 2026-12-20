"""独立的 stdio ↔ Streamable HTTP MCP 桥接进程。

当外部 ACP Agent 未声明 mcpCapabilities.http 能力时，由麦麦自动作为标准 ACP stdio MCP
服务器挂载；通过环境变量读取目标地址与 Bearer 令牌（不经命令行参数传递，防止进程列表泄露）。
请求强制绕过系统/环境变量代理直连本机回环，并通过线程池并发转发避免多工具调用队头阻塞。
"""

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Set
from urllib import error as urllib_error
from urllib import request as urllib_request

import json
import math
import os
import sys
import threading

ENV_BRIDGE_URL = "MAIBOT_MCP_BRIDGE_URL"
ENV_BRIDGE_TOKEN = "MAIBOT_MCP_BRIDGE_TOKEN"
ENV_BRIDGE_TIMEOUT = "MAIBOT_MCP_BRIDGE_TIMEOUT"

_MAX_CONCURRENT_REQUESTS = 8
_QUEUE_MULTIPLIER = 4
# 显式使用空 ProxyHandler，避免 HTTP_PROXY / ALL_PROXY / 系统代理劫持 127.0.0.1 本机 MCP 回连。
_NO_PROXY_OPENER = urllib_request.build_opener(urllib_request.ProxyHandler({}))


def parse_sse_payloads(body: bytes) -> List[bytes]:
    """从 text/event-stream 响应体中提取所有非空 JSON-RPC data 载荷。"""
    payloads: List[bytes] = []
    event_data_lines: List[str] = []

    def flush_event() -> None:
        if not event_data_lines:
            return
        joined = "\n".join(event_data_lines).strip()
        event_data_lines.clear()
        if joined:
            payloads.append(joined.encode("utf-8"))

    for raw_line in body.decode("utf-8", errors="replace").splitlines():
        if raw_line == "":
            flush_event()
            continue
        if raw_line.startswith("data:"):
            event_data_lines.append(raw_line[5:].lstrip(" "))
    flush_event()
    return payloads


def _make_jsonrpc_error(request_id: Any, message: str, *, code: int = -32000) -> bytes:
    payload: Dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def forward_jsonrpc_message(
    raw_line: bytes,
    *,
    url: str,
    token: str = "",
    timeout: float = 60.0,
) -> List[bytes]:
    """将单条 NDJSON MCP 消息 POST 到 Streamable HTTP 端点，并返回需要写回 stdout 的载荷列表。"""
    stripped = raw_line.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [_make_jsonrpc_error(None, f"无效的 JSON-RPC 请求：{exc}", code=-32700)]

    has_id = isinstance(parsed, dict) and "id" in parsed and parsed["id"] is not None
    request_id = parsed["id"] if has_id else None

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib_request.Request(url, data=stripped, headers=headers, method="POST")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            content_type = str(resp.headers.get("Content-Type", "")).lower()
            body = resp.read()
    except urllib_error.HTTPError as exc:
        if not has_id:
            return []
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            detail = ""
        summary = f"MCP HTTP 桥接返回状态 {exc.code}" + (f"：{detail[:300]}" if detail else "")
        return [_make_jsonrpc_error(request_id, summary)]
    except Exception as exc:
        if not has_id:
            return []
        return [_make_jsonrpc_error(request_id, f"MCP HTTP 桥接请求失败：{exc}")]

    if status in {202, 204} or not body.strip():
        return []
    if "text/event-stream" in content_type:
        return parse_sse_payloads(body)
    return [body.strip()]


def run_bridge(
    *,
    url: str,
    token: str = "",
    timeout: float = 60.0,
    stdin_buffer: Optional[Any] = None,
    stdout_buffer: Optional[Any] = None,
    max_workers: int = _MAX_CONCURRENT_REQUESTS,
) -> int:
    """主循环：持续从 stdin 读取 NDJSON 并受限并发转发到麦麦本机 MCP HTTP 服务。"""
    in_stream = stdin_buffer if stdin_buffer is not None else sys.stdin.buffer
    out_stream = stdout_buffer if stdout_buffer is not None else sys.stdout.buffer
    workers = max(1, max_workers)
    write_lock = threading.Lock()
    inflight_lock = threading.Lock()
    inflight: Set[Future[None]] = set()
    slots = threading.BoundedSemaphore(workers * _QUEUE_MULTIPLIER)

    def _write_payloads(responses: Sequence[bytes]) -> None:
        if not responses:
            return
        with write_lock:
            for payload in responses:
                single_line = b" ".join(payload.splitlines()).strip()
                if not single_line:
                    continue
                out_stream.write(single_line + b"\n")
            out_stream.flush()

    def dispatch_one(line_bytes: bytes) -> None:
        try:
            responses = forward_jsonrpc_message(line_bytes, url=url, token=token, timeout=timeout)
            _write_payloads(responses)
        except Exception as exc:
            # 兜底捕获未预期异常，尽量按 JSON-RPC 请求语义返回错误，避免异常滞留在 Future 中静默丢失。
            req_id: Any = None
            has_id = False
            try:
                parsed = json.loads(line_bytes.decode("utf-8"))
                if isinstance(parsed, dict) and "id" in parsed and parsed["id"] is not None:
                    has_id = True
                    req_id = parsed["id"]
            except Exception:
                pass
            if has_id:
                try:
                    _write_payloads([_make_jsonrpc_error(req_id, f"MCP stdio 桥接内部异常：{exc}")])
                except Exception:
                    pass
        finally:
            slots.release()

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="maibot-mcp-bridge")
    try:
        for raw_line in in_stream:
            if not raw_line:
                break
            if not raw_line.strip():
                continue
            slots.acquire()
            try:
                fut = pool.submit(dispatch_one, raw_line)
            except Exception:
                slots.release()
                raise
            with inflight_lock:
                inflight.add(fut)

            def _cleanup(done: Future[None]) -> None:
                with inflight_lock:
                    inflight.discard(done)

            fut.add_done_callback(_cleanup)
    finally:
        # stdin 到达 EOF 后取消尚未开始执行的排队任务，仅等待已在途请求结束。
        pool.shutdown(wait=True, cancel_futures=True)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ = argv
    url = os.environ.get(ENV_BRIDGE_URL, "").strip()
    if not url:
        sys.stderr.write(f"缺少环境变量 {ENV_BRIDGE_URL}，无法启动 MaiBot MCP stdio 桥接。\n")
        sys.stderr.flush()
        return 2
    token = os.environ.get(ENV_BRIDGE_TOKEN, "").strip()
    raw_timeout = os.environ.get(ENV_BRIDGE_TIMEOUT, "60").strip()
    try:
        parsed_timeout = float(raw_timeout)
        timeout = max(1.0, parsed_timeout) if math.isfinite(parsed_timeout) else 60.0
    except ValueError:
        timeout = 60.0
    return run_bridge(url=url, token=token, timeout=timeout)


if __name__ == "__main__":
    raise SystemExit(main())
